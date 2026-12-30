#!/usr/bin/env python3
"""server.py —— 把 harness 包成本地 API，任何前端都能接

为什么非要这一层
    「发布出去的应用」不能是「一个 Python 脚本 + 一个窗口」：
    界面和内核焊死在一起，换前端要重写，多窗口不可能，将来要远程也不可能。
    拆成「后端提供 API / 前端只消费」之后：
      · 现在用 Electron 做窗口，将来换网页、换平板都不用动内核；
      · 界面崩了不影响任务（任务在独立进程里跑，界面只是读者）；
      · 同一个人可以开两个窗口看同一个会话。

    ★ 这条边界也回答了另一个问题：**界面永远不持有状态**。
      所有答案都从文件来（events.jsonl / charter.json / done.json），
      接口只做"聚合与转述"，不做缓存。界面显示的和实际发生的不一致，
      是最坏的一类 bug —— 人照着它做决定，它在骗人。

接口（全部 /api 前缀，无状态）
    GET  /api/health                    活着没
    GET  /api/state                     档位、每轮字符、预算、带了哪几层
    GET  /api/sessions?limit=50         会话列表（按修改时间倒序）
    GET  /api/sessions/<id>/events?after=N   增量事件（N 之后的部分）
    POST /api/v2/conversations/threads  创建现行会话
    POST /api/v2/conversations/threads/<id>/send   发起或续接 L0
    POST /api/sessions/<id>/stop        请求暂停（写 control.json）
    GET  /api/sessions/<id>/summary     这一轮的索引（如果写过）
    POST /api/mode                      {"mode": "lean", "confirm": false}

安全（三层，别混着算）
    ① 只绑 127.0.0.1 —— 局域网里别人碰不到。
    ② **有鉴权**：没有钥匙的请求一律 401（`X-Harness-Token` 或 `Authorization: Bearer`）。
       钥匙在数据目录的 `api-token` 里，外壳开窗口时放进 query 带进来，页面读完就从地址栏抹掉。
       命令行看钥匙：`python bin/server.py --token`。
    ③ CORS 保留 `*` **不是**安全边界（`file://` 的 Origin 是 `null`，按来源白名单等于谁都放），
       真正的边界是 ②。别把这一条当成"只允许本机页面"。
    ★ 这条说明曾经写着"现在没有鉴权、发布前必须补"—— 鉴权 2026-10-26 就做了，
      文档晚了一天才改。以后改安全相关实现，顺手改这一段。

用法
    python bin/server.py --port 8788
"""
# 主要引用或加载入口包括 `owned-process.py` 和 `harness_core.py`。
# 当前桌面请求从 bridge-v2.cjs 到本服务。这里负责 HTTP 鉴权、旧请求重放和响应落账，
# 工作间与现行会话的业务分派由 loop/workbench.py 负责。

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import email.parser
import hashlib
import json
import logging
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def _extract_cli_data_dir(argv: list[str] | None) -> str:
    """Scan CLI args for --data-dir before module-level paths cache data_root()."""
    if not argv:
        return ""
    value = ""
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            break
        if arg == "--data-dir" and idx + 1 < len(argv):
            value = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--data-dir="):
            value = arg.split("=", 1)[1]
        idx += 1
    return value.strip()


if __name__ == "__main__" or (sys.argv and Path(sys.argv[0]).name in ("server.py", "server")):
    _early_data_dir = _extract_cli_data_dir(sys.argv[1:])
    if _early_data_dir:
        os.environ["HARNESS_DATA"] = str(Path(_early_data_dir).expanduser().resolve())

# ★ 程序根 / 数据根（2026-10-26）：打包后代码在 asar 里（只读，python 还读不到），
#   而 runs/、memory/、.harness/*.json 都要写 ⇒ 必须分成两个。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from loop.observability import get_logger, scrub
from loop import paths as P                       # noqa: E402
APP = P.app_root()
ROOT = P.data_root()                              # 数据根（开发时 == 程序根）

from loop import charter as CH
from loop import control as CTRL        # noqa: E402
from loop import protocol as PROTOCOL
from loop import event_index as EI
from loop import runtime as RT
from loop import isolate as ISO
from loop import operations as OPS
from loop import outbound_events as OE
from loop import scoped_auth as SA
from loop import win_efficiency
from loop.core_runtime import command as core_command
from loop.filelock import atomic_json, FileLock, read_text
from loop.legacy_job_archive import LegacyJobArchive
from loop.session import fmt_event      # noqa: E402
class _SelfModuleProxy:  # Fallback live module view when loaded via spec without sys.modules registration
    pass
_SELF_FALLBACK = _SelfModuleProxy()
_SELF_FALLBACK.__dict__ = globals()
def _self_mod():
    return sys.modules.get(__name__, _SELF_FALLBACK)

INSTANCE_ID = uuid.uuid4().hex
RUNS = ROOT / "runs"
JOBS = RUNS / "jobs"
SKILL_ARCHIVE_LIMIT = 30 * 1024 * 1024
SKILL_ARCHIVE_JSON_LIMIT = 4 * ((SKILL_ARCHIVE_LIMIT + 2) // 3) + 4096
SKILL_INSTALL_ROUTE = "/api/v2/skills/install"
SKILL_REMOVE_ROUTE = "/api/v2/skills/remove"

VOICE_AUDIO_MAX_BYTES = 16 * 1024 * 1024
VOICE_TRANSCRIBE_JSON_LIMIT = 4 * ((VOICE_AUDIO_MAX_BYTES + 2) // 3) + 65536
VOICE_TRANSCRIBE_MULTIPART_LIMIT = VOICE_AUDIO_MAX_BYTES + 262144
VOICE_TRANSCRIBE_ROUTE = "/api/v2/voice/transcribe"
ONBOARDING_STATUS_ROUTE = "/api/v2/onboarding/status"
ONBOARDING_COMPLETE_ROUTE = "/api/v2/onboarding/complete"

_VOICE_MIME_TO_EXT: dict[str, str] = {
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

ONBOARDING_STARTER_TASKS: tuple[dict[str, str], ...] = (
    {
        "id": "workspace_tour",
        "titleZh": "认识当前工作环境",
        "titleEn": "Inspect your workspace",
        "summaryZh": "检查目录结构、可用工具与关键文件，3 分钟快速上手。",
        "summaryEn": "Inspect directory layout, available tools, and key files in minutes.",
        "promptZh": "请帮我快速概览当前工作目录的结构、常用开发工具以及可以立刻开始的下一步建议。",
        "promptEn": "Please give me a concise overview of the current working directory, available tools, and recommended next steps.",
    },
    {
        "id": "repo_health",
        "titleZh": "体检项目改动与风险",
        "titleEn": "Review recent changes & risks",
        "summaryZh": "梳理近期代码状态、待办事项与潜在隐患并列出清单。",
        "summaryEn": "Summarize recent changes, open risks, and a prioritized checklist.",
        "promptZh": "请检查当前目录（若是 Git 仓库则查看最近状态与改动），总结核心模块职责并列出优先级最高的 3 条改进建议。",
        "promptEn": "Inspect the current folder (and git status/recent diffs if it is a git repo), summarize the core modules, and list the top 3 improvements.",
    },
    {
        "id": "quick_script",
        "titleZh": "写一个可验证的小工具",
        "titleEn": "Build & verify a quick utility",
        "summaryZh": "生成一个自包含脚本并附上运行与自测命令。",
        "summaryEn": "Create a self-contained helper script with a verification command.",
        "promptZh": "请用 Python 写一个轻量的本地目录统计小脚本（按文件类型统计数量与体积），并运行一次验证结果。",
        "promptEn": "Write a lightweight Python utility script that summarizes file counts and sizes by extension in the working directory, then run it to verify.",
    },
)


def _voice_mime_to_ext(raw_mime: str) -> tuple[str, str]:
    base = str(raw_mime or "").split(";", 1)[0].strip().lower()
    if base in _VOICE_MIME_TO_EXT:
        return base, _VOICE_MIME_TO_EXT[base]
    return "audio/webm", ".webm"


def _sanitize_voice_language(raw: object) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() == "auto":
        return ""
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}", val):
        return val
    return ""


def _redact_secret_text(text: str, *secrets: str) -> str:
    out = str(text or "")
    for sec in secrets:
        s = str(sec or "").strip()
        if len(s) >= 6:
            out = out.replace(s, "[REDACTED]")
    return scrub(out)


def _read_voice_stt_file() -> dict:
    cfg = _read_json(P.data_root() / "voice_stt.json", {})
    return cfg if isinstance(cfg, dict) else {}


def _resolve_voice_stt_provider() -> dict | None:
    file_cfg = _read_voice_stt_file()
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


def _resolve_local_stt_cmd() -> list[str]:
    file_cfg = _read_voice_stt_file()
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


def _voice_stt_timeout(env_name: str, default: float = 45.0) -> float:
    raw = (os.environ.get(env_name) or "").strip()
    try:
        val = float(raw) if raw else default
    except ValueError:
        val = default
    return max(5.0, min(120.0, val))


def _build_stt_multipart(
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


def _transcribe_via_openai_compat(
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

    body_bytes, content_type = _build_stt_multipart(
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
    timeout_sec = _voice_stt_timeout("HARNESS_STT_TIMEOUT", 45.0)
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
        err_safe = _redact_secret_text(err_raw, api_key)[:300]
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
        reason = _redact_secret_text(str(getattr(err, "reason", err)), api_key)[:240]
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


def _transcribe_via_local_cmd(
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
            "timeout": _voice_stt_timeout("HARNESS_LOCAL_STT_TIMEOUT", 45.0),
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
            "error": f"本地语音识别命令无法启动：{_redact_secret_text(str(err))[:200]}",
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
        detail = _redact_secret_text(stderr_txt or stdout_txt)[:240]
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


def _voice_transcribe_bytes(
    audio_bytes: bytes,
    *,
    mime_type: str,
    language: str,
) -> tuple[int, dict]:
    if not audio_bytes:
        return 400, {
            "ok": False,
            "code": "empty_audio",
            "errorCode": "empty_audio",
            "error": "未收到有效音频数据。",
            "errorEn": "No audio data received.",
        }
    if len(audio_bytes) > VOICE_AUDIO_MAX_BYTES:
        return 413, {
            "ok": False,
            "code": "audio_too_large",
            "errorCode": "audio_too_large",
            "error": "音频体积超过 16 MiB 上限。",
            "errorEn": "Audio payload exceeds the 16 MiB limit.",
        }

    clean_mime, ext = _voice_mime_to_ext(mime_type)
    clean_lang = _sanitize_voice_language(language)
    provider_cfg = _resolve_voice_stt_provider()
    local_cmd = _resolve_local_stt_cmd()

    if isinstance(provider_cfg, dict) and provider_cfg.get("invalid"):
        return 400, {
            "ok": False,
            "code": "invalid_stt_config",
            "errorCode": "invalid_stt_config",
            "error": str(provider_cfg.get("error") or "STT 服务地址配置无效"),
            "errorEn": "Invalid STT provider base URL configuration.",
        }

    # Priority 1a: Explicit STT provider always runs first.
    if provider_cfg and provider_cfg.get("explicit"):
        code, payload, _ = _transcribe_via_openai_compat(
            audio_bytes,
            mime_type=clean_mime,
            ext=ext,
            language=clean_lang,
            cfg=provider_cfg,
        )
        return code, payload

    # Priority 2 when user explicitly configured local STT command and no explicit cloud STT.
    if local_cmd:
        return _transcribe_via_local_cmd(
            audio_bytes,
            ext=ext,
            language=clean_lang,
            cmd_argv=local_cmd,
        )

    # Priority 1b: Reuse configured OpenAI-compatible main model provider.
    if provider_cfg:
        code, payload, unsupported = _transcribe_via_openai_compat(
            audio_bytes,
            mime_type=clean_mime,
            ext=ext,
            language=clean_lang,
            cfg=provider_cfg,
        )
        if unsupported:
            return 503, {
                "ok": False,
                "code": "stt_provider_not_configured",
                "errorCode": "stt_provider_not_configured",
                "error": "当前默认模型端点不支持 /audio/transcriptions，请配置 HARNESS_STT_BASE_URL / HARNESS_STT_API_KEY 或 HARNESS_LOCAL_STT_CMD。",
                "errorEn": "The active model endpoint does not support /audio/transcriptions. Configure HARNESS_STT_BASE_URL / HARNESS_STT_API_KEY or HARNESS_LOCAL_STT_CMD.",
            }
        return code, payload

    return 503, {
        "ok": False,
        "code": "stt_provider_not_configured",
        "errorCode": "stt_provider_not_configured",
        "error": "未配置语音识别（STT）服务。请配置兼容 OpenAI /audio/transcriptions 的模型接口（HARNESS_STT_BASE_URL / HARNESS_STT_API_KEY）或本地转写命令（HARNESS_LOCAL_STT_CMD）。",
        "errorEn": "Voice transcription (STT) is not configured. Configure an OpenAI-compatible /audio/transcriptions endpoint (HARNESS_STT_BASE_URL / HARNESS_STT_API_KEY) or a local STT command (HARNESS_LOCAL_STT_CMD).",
    }


def _onboarding_file() -> Path:
    return P.data_root() / "onboarding.json"


def _read_onboarding_record() -> dict:
    raw = _read_json(_onboarding_file(), {})
    return raw if isinstance(raw, dict) else {}


def _build_onboarding_status(*, refresh: bool = False) -> dict:
    record = _read_onboarding_record()
    conversation_count = 0
    try:
        from loop import workbench as _WB
        reg = _WB.registry()
        threads = reg.get("threads") if isinstance(reg, dict) else {}
        if isinstance(threads, dict):
            conversation_count = sum(
                1
                for row in threads.values()
                if isinstance(row, dict) and not row.get("subtaskOf")
            )
    except Exception:
        conversation_count = 0

    raw_engines: list[dict] = []
    try:
        from loop import cli_engines as _CE
        summary = _CE.list_all_engines_summary(include_quota=False, force=bool(refresh))
        if isinstance(summary, dict) and isinstance(summary.get("engines"), list):
            raw_engines = [row for row in summary["engines"] if isinstance(row, dict)]
    except Exception:
        raw_engines = []

    normalized_engines: list[dict] = []
    for row in raw_engines:
        installed = bool(row.get("installed"))
        auth = row.get("authStatus") if isinstance(row.get("authStatus"), dict) else None
        authenticated = bool(auth["authenticated"]) if auth and "authenticated" in auth else None
        if installed and authenticated is True:
            eng_status = "ready"
        elif installed and authenticated is False:
            eng_status = "needs_login"
        elif installed:
            eng_status = "installed"
        else:
            eng_status = "not_installed"
        models_out = []
        for m in (row.get("models") or [])[:12]:
            if isinstance(m, dict) and m.get("id"):
                models_out.append({
                    "id": str(m.get("id") or ""),
                    "label": str(m.get("label") or m.get("id") or ""),
                })
        normalized_engines.append({
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or row.get("id") or ""),
            "vendor": str(row.get("vendor") or ""),
            "shortBadge": str(row.get("shortBadge") or ""),
            "tier": int(row.get("tier") or 3),
            "installed": installed,
            "enabled": bool(row.get("enabled", True)),
            "authenticated": authenticated,
            "authDetail": str((auth or {}).get("detail") or "") if auth else "",
            "status": eng_status,
            "version": str(row.get("version") or ""),
            "defaultModel": str(row.get("defaultModel") or ""),
            "defaultEffort": str(row.get("defaultEffort") or ""),
            "installHint": str(row.get("installHint") or ""),
            "docsUrl": str(row.get("docsUrl") or ""),
            "models": models_out,
        })

    _status_rank = {"ready": 0, "needs_login": 1, "installed": 2, "not_installed": 3}
    normalized_engines.sort(key=lambda item: (_status_rank.get(item["status"], 9), item["tier"], item["id"]))

    perm_mode = "ask"
    perm_rev = 1
    try:
        from loop import permissions as _PERM
        prof = _PERM.default_profile()
        perm_mode = str(prof.get("mode") or "ask")
        perm_rev = int(prof.get("revision") or 1)
    except Exception:
        pass

    has_api_model = False
    main_api_model = ""
    try:
        from loop import models as _MD
        mpub = _MD.public()
        eff_main = (mpub.get("effective") or {}).get("main") or {}
        main_api_model = str(eff_main.get("model") or "")
        has_api_model = bool(main_api_model and eff_main.get("source") != "none")
    except Exception:
        pass

    saved_engine = record.get("selectedEngine")
    if saved_engine:
        default_engine = saved_engine
    else:
        first_ready = next((e for e in normalized_engines if e["status"] == "ready"), None)
        first_installed = next((e for e in normalized_engines if e["installed"]), None)
        if first_ready:
            default_engine = {
                "kind": "cli",
                "engine": first_ready["id"],
                "model": first_ready["defaultModel"],
                "effort": first_ready["defaultEffort"],
            }
        elif has_api_model:
            default_engine = {"kind": "api", "engine": "modot", "model": main_api_model}
        elif first_installed:
            default_engine = {
                "kind": "cli",
                "engine": first_installed["id"],
                "model": first_installed["defaultModel"],
                "effort": first_installed["defaultEffort"],
            }
        else:
            default_engine = {"kind": "api", "engine": "modot", "model": main_api_model}

    completed = record.get("completed") is True
    skipped = record.get("skipped") is True
    should_show = (not completed) and (not skipped) and (conversation_count == 0)

    return {
        "ok": True,
        "shouldShow": should_show,
        "completed": completed,
        "skipped": skipped,
        "completedAt": record.get("completedAt"),
        "selectedEngine": saved_engine,
        "selectedPermissionMode": record.get("selectedPermissionMode"),
        "conversationCount": conversation_count,
        "defaultEngine": default_engine,
        "permissionMode": perm_mode,
        "permissionRevision": perm_rev,
        "hasApiModel": has_api_model,
        "mainApiModel": main_api_model,
        "engines": normalized_engines,
        "installedCount": sum(1 for e in normalized_engines if e["installed"]),
        "readyCount": sum(1 for e in normalized_engines if e["status"] == "ready"),
        "needsLoginCount": sum(1 for e in normalized_engines if e["status"] == "needs_login"),
        "starterTasks": list(ONBOARDING_STARTER_TASKS),
    }


def _normalize_onboarding_engine(raw: object) -> dict | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        val = raw.strip().lower()
        if not val:
            return None
        if val in ("api", "modot"):
            return {"kind": "api", "engine": "modot"}
        return {"kind": "cli", "engine": val}
    if isinstance(raw, dict):
        kind = str(raw.get("kind") or "").strip().lower()
        engine = str(raw.get("engine") or "").strip().lower()
        if kind not in ("cli", "api"):
            kind = "api" if engine in ("", "api", "modot") else "cli"
        out: dict[str, str] = {"kind": kind, "engine": engine or ("modot" if kind == "api" else "")}
        if isinstance(raw.get("model"), str) and raw["model"].strip():
            out["model"] = raw["model"].strip()
        if isinstance(raw.get("effort"), str) and raw["effort"].strip():
            out["effort"] = raw["effort"].strip()
        return out if out["engine"] else None
    return None


def _save_onboarding_complete(body: dict) -> tuple[int, dict]:
    if not isinstance(body, dict):
        return 400, {"ok": False, "code": "invalid_request", "errorCode": "invalid_request", "error": "请求体必须是 JSON 对象"}

    skipped = body.get("skipped") is True
    completed = body.get("completed") is True if "completed" in body else (not skipped)
    selected_engine = _normalize_onboarding_engine(body.get("selectedEngine"))

    raw_perm = body.get("selectedPermissionMode")
    selected_perm: str | None = None
    if raw_perm is not None and raw_perm != "":
        perm_str = str(raw_perm).strip().lower()
        if perm_str not in ("ask", "auto", "full"):
            return 400, {
                "ok": False,
                "code": "invalid_permission",
                "errorCode": "invalid_permission",
                "error": "权限档位必须是 ask、auto 或 full。",
            }
        selected_perm = perm_str

    eff_perm_mode = "ask"
    eff_perm_rev = 1
    try:
        from loop import permissions as _PERM, workbench as _WB
        cur_prof = _PERM.default_profile()
        eff_perm_mode = str(cur_prof.get("mode") or "ask")
        eff_perm_rev = int(cur_prof.get("revision") or 1)
        if selected_perm and not skipped and selected_perm != eff_perm_mode:
            updated = _PERM.change_preset(
                {
                    "mode": selected_perm,
                    "expectedRevision": eff_perm_rev,
                    "confirm": body.get("confirmFullAccess") is True,
                }
            )
            eff_perm_mode = str(updated.get("mode") or selected_perm)
            eff_perm_rev = int(updated.get("revision") or eff_perm_rev)
    except Exception as exc:
        status = int(getattr(exc, "status", 500) or 500)
        code = str(getattr(exc, "code", "permission_error") or "permission_error")
        msg = str(getattr(exc, "message", str(exc)) or "权限更新失败")
        if 400 <= status < 500:
            return status, {"ok": False, "code": code, "errorCode": code, "error": msg}

    record = {
        "completed": completed,
        "skipped": skipped,
        "completedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "selectedEngine": selected_engine,
        "selectedPermissionMode": selected_perm or eff_perm_mode,
    }
    try:
        atomic_json(_onboarding_file(), record)
    except OSError as exc:
        return 500, {
            "ok": False,
            "code": "onboarding_write_failed",
            "errorCode": "onboarding_write_failed",
            "error": f"无法保存引导状态：{exc}",
        }

    return 200, {
        "ok": True,
        "shouldShow": False,
        **record,
        "permissionMode": eff_perm_mode,
        "permissionRevision": eff_perm_rev,
    }


def _read_json(p, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _job_archive():
    return LegacyJobArchive(RUNS, JOBS)


def _jobs_index(*, workspace=None):
    return _job_archive().index(workspace=workspace)


def _job_round_events(jid, n, after=0, offset=0, limit=0):
    return _job_archive().round_events(jid, n, after, offset, limit, read_events=_events)


def _job_history_response(path, query):
    """Resolve retired task history routes after the caller authenticates the request."""
    if path == "/api/jobs":
        return 200, _jobs_index()
    archive = _job_archive()
    job_id = re.match(r"/api/jobs/([A-Za-z0-9._-]+)(?:/|$)", path)
    if job_id and (job_id[1] in {".", ".."} or archive.managed(JOBS / job_id[1])):
        return 404, {"code": "not_found", "error": "没有这个旧任务"}
    overview = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)", path)
    if overview:
        return 200, archive.overview(overview.group(1))
    round_events = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/round/(\d+)/events", path)
    if round_events:
        try:
            after = int((query.get("after") or ["0"])[0])
            off = int((query.get("offset") or ["0"])[0])
            lim = int((query.get("limit") or ["0"])[0])
        except ValueError:
            return 400, {"error": "after / offset / limit 必须是整数"}
        return 200, _job_round_events(round_events.group(1), int(round_events.group(2)), after, offset=off, limit=lim)
    round_detail = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/round/(\d+)", path)
    if round_detail:
        return 200, archive.round_detail(round_detail.group(1), int(round_detail.group(2)))
    contract = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/contract", path)
    if contract:
        return 200, archive.contract(contract.group(1))
    return None


_WT_LOCK = RUNS / "watchtower.pid"
_WT_ON = False


def _watchtower_start(every: int = 10) -> bool:
    """起一个常驻线程，盯着"两个委托同时改同一个文件"（实现见 `bin/watchtower.py`）。

    ★ 为什么放在服务里，而不是等人手起一条命令：
      "等人想起来去查一次"正是这件事现在失效的原因 —— 它必须自己在那儿。
    ★ 为什么还要 pid 心跳：同时开两个服务（8799 / 8788）会有两个哨兵，
      同一件事的通知会投两遍。60 秒内有心跳的那个算活的，后来的不起。
      判据和租约同一条：**看心跳，不看文件在不在**。
    ★ 关掉的办法：`HARNESS_WATCHTOWER=0`。它是旁路，不该在排查问题时挡路。
    """
    global _WT_ON
    if str(os.environ.get("HARNESS_WATCHTOWER", "1")) == "0":
        return False
    try:
        if _WT_LOCK.exists() and (time.time() - _WT_LOCK.stat().st_mtime) < 60:
            return False
    except OSError:
        pass
    try:
        from bin import watchtower as _WT
    except Exception:
        return False

    def _loop():
        while True:
            try:
                _WT.scan_once()
            except Exception:
                pass                 # 哨兵自己出错不许带崩服务
            try:
                _WT_LOCK.parent.mkdir(parents=True, exist_ok=True)
                _WT_LOCK.write_text(str(os.getpid()), encoding="utf-8")
            except OSError:
                pass
            time.sleep(max(2, every))

    threading.Thread(target=_loop, daemon=True, name="watchtower").start()
    _WT_ON = True
    return True


GFLOW_CFG = ROOT / "harness" / "gitflow.json"
GFLOW_DEFAULT = {
    "codeowners": ("# 目录级负责人：谁最懂这块，谁就是这块的默认评审人\n"
                   "# 例：app/       @you\n"
                   "#     docs/      @colleague\n"),
    "pr_template": ("## 这次改了什么\n\n"
                    "## 什么时候 rebase 到最新 main 的\n\n"
                    "## 跑了什么测试（结果）\n\n"
                    "## 有没有冲突，怎么取舍的\n"),
}


def _gflow_config() -> dict:
    d = _read_json(GFLOW_CFG, {}) or {}
    return {"codeowners": str(d.get("codeowners") or GFLOW_DEFAULT["codeowners"]),
            "pr_template": str(d.get("pr_template") or GFLOW_DEFAULT["pr_template"])}


def _gflow_config_save(body: dict) -> tuple[int, dict]:
    co = str(body.get("codeowners") or "")
    pr = str(body.get("pr_template") or "")
    if len(co) > 20000 or len(pr) > 20000:
        return 400, {"error": "模板太长了（单份上限 20000 字）"}
    try:
        GFLOW_CFG.parent.mkdir(parents=True, exist_ok=True)
        GFLOW_CFG.write_text(json.dumps({"codeowners": co, "pr_template": pr},
                                        ensure_ascii=False, indent=1) + "\n",
                             encoding="utf-8")
    except OSError as e:
        return 500, {"error": "写不进去：%s" % e}
    return 200, {"ok": True, "note": "模板已保存（harness/gitflow.json）"}


# ★ 门禁级别是**进程级配置**，不是每请求参数。改它要重启服务 ——
#   这是刻意的：放宽权限应该是"人做的一个动作"，不是"某个请求带了个字段"。
POLICY = "workspace"
POLICY_CHOICES = ("readonly", "workspace", "trusted")
POLICY_CN = {"readonly": "只读", "workspace": "工作目录内", "trusted": "信任·底线仍在"}

# 每个被这个服务启动的会话 → Popen。**只用来判断"还在不在跑"和"要不要回收"**，
# 不存任务内容、不存进度 —— 那些都在文件里。
PROCS: dict[str, subprocess.Popen] = {}
_PROC_OWNERSHIP: dict[str, tuple[subprocess.Popen, str | None, object | None]] = {}
_PROC_OWNERSHIP_LOCK = threading.Lock()
_ATTACH_PROC_FAMILY = False
_DESKTOP_EFFICIENCY = win_efficiency.DesktopEfficiency()
_ATLAS_WRITEBACK_JOBS: set[tuple[str, int]] = set()
_ATLAS_WRITEBACK_LOCK = threading.Lock()


def _track_owned_proc(sid: str, proc: subprocess.Popen) -> None:
    """Record creation identity and (in headless/supervised Windows mode) a Job Object for a spawned Popen."""
    if not isinstance(proc, subprocess.Popen):
        return
    ident = RT.identity(proc.pid)
    family = None
    if _ATTACH_PROC_FAMILY and os.name == "nt":
        try:
            from loop.process_family import Family

            family = Family(proc)
        except Exception:
            family = None
    old_family = None
    with _PROC_OWNERSHIP_LOCK:
        prev = _PROC_OWNERSHIP.get(sid)
        if prev is not None and prev[0] is not proc:
            old_family = prev[2]
        _PROC_OWNERSHIP[sid] = (proc, ident, family)
    if old_family is not None:
        try:
            old_family.close()
        except Exception:
            pass


def _release_owned_proc(sid: str, proc: subprocess.Popen | None = None) -> None:
    """Release tracked ownership metadata and Job Object handle after a spawned Popen has exited."""
    family = None
    with _PROC_OWNERSHIP_LOCK:
        rec = _PROC_OWNERSHIP.get(sid)
        if rec is not None and (proc is None or rec[0] is proc):
            _PROC_OWNERSHIP.pop(sid, None)
            family = rec[2]
    if family is not None:
        try:
            family.close()
        except Exception:
            pass


def _schedule_atlas_writeback(directory, process):
    run = RT.read(directory)
    if run.get("pid") != process.pid or run.get("phase") != "finished" or not run.get("run_id"):
        return
    job = directory.name, process.pid
    with _ATLAS_WRITEBACK_LOCK:
        if job in _ATLAS_WRITEBACK_JOBS:
            return
        _ATLAS_WRITEBACK_JOBS.add(job)

    def dispatch():
        try:
            from loop.native_atlas import sidecar_after_writeback

            sidecar_after_writeback(directory, run["run_id"])
        except Exception as error:
            logging.getLogger(__name__).warning("Atlas writeback dispatch failed (%s)", type(error).__name__)
        finally:
            with _ATLAS_WRITEBACK_LOCK:
                _ATLAS_WRITEBACK_JOBS.discard(job)

    try:
        threading.Thread(target=dispatch, daemon=True, name="atlas-writeback").start()
    except RuntimeError as error:
        with _ATLAS_WRITEBACK_LOCK:
            _ATLAS_WRITEBACK_JOBS.discard(job)
        logging.getLogger(__name__).warning("Atlas writeback dispatch failed (%s)", type(error).__name__)


def _emit_outbound_event(event_type: str, *, session_id=None, run_id=None, payload=None) -> None:
    """Best-effort publication to the outbound event bus; never disrupts primary API paths."""
    try:
        OE.publish(event_type, session_id=session_id, run_id=run_id, payload=payload)
    except Exception:
        pass


def _peer_disconnected(sock) -> bool:
    """Non-blocking check for whether an HTTP SSE client has closed its TCP connection."""
    if sock is None:
        return False
    try:
        readable, _, errored = select.select([sock], [], [sock], 0.0)
    except (OSError, ValueError, TypeError):
        return False
    if errored:
        return True
    if not readable:
        return False
    try:
        peek = sock.recv(1, socket.MSG_PEEK)
        return peek == b""
    except (BlockingIOError, TimeoutError):
        return False
    except OSError:
        return True


class WorkbenchHTTPServer(ThreadingHTTPServer):
    # Buffer simultaneous renderer connections while the server accepts them.
    request_queue_size = 64

    # 定期核对本机持有的会话子进程，回收已退出项并处理其待续接状态。
    def service_actions(self):
        now = time.monotonic()
        if now < getattr(self, "_next_process_reap", 0):
            return
        self._next_process_reap = now + 0.5
        _DESKTOP_EFFICIENCY.refresh(_desktop_work_active)
        try:
            if OE.get_event_bus().has_consumers():
                OE.poll_pending_approvals(P.data_root())
        except Exception:
            pass
        if not PROCS:
            return
        from loop import agent_gateway, conversation_record, workbench

        # Share the launch lock so child-task callers can first take a reference
        # to their original process. Existing waiters retain their own handle.
        if not workbench._lock.acquire(blocking=False):
            return
        try:
            for ident, process in list(PROCS.items()):
                if process.poll() is not None:
                    run_snap = RT.read(RUNS / ident)
                    rc = process.returncode
                    run_state = str(run_snap.get("state") or "")
                    run_outcome = str(run_snap.get("outcome") or "")
                    is_failed = (
                        run_state == "failed"
                        or run_outcome in ("error", "failed")
                        or (rc not in (0, None) and run_state not in ("completed", "interrupted", "waiting_approval"))
                    )
                    _emit_outbound_event(
                        "run.failed" if is_failed else "run.completed",
                        session_id=ident,
                        run_id=run_snap.get("run_id"),
                        payload={
                            "pid": process.pid,
                            "exitCode": rc,
                            "state": run_state or ("failed" if is_failed else "completed"),
                            "outcome": run_outcome or None,
                        },
                    )
                    agent_gateway.retire(ident, pid=process.pid)
                    try:
                        from loop import cli_engines as _ce
                        _ce.revoke_run_mcp_token(conversation_id=ident)
                    except Exception:
                        pass
                    _schedule_atlas_writeback(RUNS / ident, process)
                    del PROCS[ident]
                    _release_owned_proc(ident, process)
                    conversation_record.schedule(RUNS / ident)
        finally:
            workbench._lock.release()

# ── 接口的钥匙（2026-10-26）─────────────────────────────────────────────
# ★ 为什么必须有：这个服务能读任意会话、改凭据、起任务、跑命令。
#   它挂在 127.0.0.1 上，而 127.0.0.1 **不等于"只有这个应用能调"** ——
#   本机任何程序、以及浏览器里的一页恶意 JS（同源策略挡不住"发出去"）都能打它。
#   所以"本机 = 安全边界"这个假设是不成立的，钥匙是补这一刀用的。
#
# ★ 钥匙放哪：`data_root()/api-token`（打包后在用户目录，开发时在仓库根，已进 .gitignore）。
#   每台机器一份，不是写死的常量 —— 写死等于没有。
# ★ `HARNESS_TOKEN` 可以覆盖它：验收和一个进程的测试用得上（也让"改钥匙"这件事可测）。
# ★ 唯一的白名单是 `GET /api/health`（只回"我在跑"）：外壳要靠它判断服务起没起，
#   而那时候它还没有钥匙可读。它**不返回任何路径/数据**；要看细节得带钥匙问 `?full=1`。
TOKEN_PATH = P.token_file()
TOKEN = ""            # 进程内一份；main() 里定，别在每次请求时读盘


def load_token(mint: bool = True) -> tuple[str, str]:
    """定这把钥匙：(token, 来源)。来源写进启动日志，别让人猜"到底认哪一把"。"""
    env = (os.environ.get("HARNESS_TOKEN") or os.environ.get("HARNESS_AUTH_TOKEN") or "").strip()
    if env:
        return env, "环境变量 HARNESS_TOKEN"
    try:
        if TOKEN_PATH.exists():
            t = TOKEN_PATH.read_text(encoding="utf-8", errors="replace").strip()
            if t:
                return t, str(TOKEN_PATH)
    except OSError:
        pass
    if not mint:
        return "", ""
    import secrets
    t = secrets.token_urlsafe(24)
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_text(t + "\n", encoding="utf-8")
    except OSError as e:
        # ★ 写不进去要说，而且**不能退回"没钥匙也能用"** —— 那样失败的方式最坏：
        #   看起来一切正常，实际上门是开的。这里直接让调用方把服务起失败。
        get_logger(__name__).error("✗ 钥匙写不进去（%s）：%s" % (TOKEN_PATH, e))
        raise
    return t, str(TOKEN_PATH)


def _is_sess_dir(d: Path) -> bool:
    """这像个会话目录吗。

    ★ 不能只认 events.jsonl：任务在建 Session 之前就失败（比如缺凭据，
      provider 初始化在 run-task 里排在 session 前面）时，目录里只有 task.md 和 run.log。
      只认 events.jsonl 的后果是——**恰恰是失败的那些，你查不到**，
      而它们才是最需要看的。

    ★ 下划线开头的**一律不算**：那是我们自己的临时目录
      （验收的 `_t_*`、回收站 `_trash`、日志 `_acc`）。
      不加这条的后果实测过：跑一次验收，左栏就会冒出一串陌生会话、
      跑完又自己消失 —— 人看到的是"它莫名其妙开了些会话又关了"。
      真实会话 id 是 `app-YYYYMMDD-HHMMSS` 或人起的名字，不会以下划线开头。
    """
    return any((d / f).exists() for f in ("events.jsonl", "run.log", "task.md"))


def _is_visible(d: Path) -> bool:
    """要不要出现在**左栏列表**里。比 `_is_sess_dir` 更严，两个方向必须分清：

    ★ 2026-10-26 修的是「**看得见但打不开**」：原来只看 `d.name`，
      于是 `runs/_trash/api-fake-123` 漏进列表（带下划线的是它父目录），
      点删除报「没有这个会话」—— 因为列表用 rglob 扫两层、删除只认一层。

    现在的分工：
      · **看得见 ⊆ 打得开**：列表只放 `runs/<id>` 这一层、且路径上任何一段都不带下划线；
      · 反过来"打得开但看不见"是允许的 —— 验收/探针的 `_probe_*` 目录要能自己调接口，
        但不该占左栏。这两个方向不要混成一个判定。
    """
    try:
        rel = d.relative_to(RUNS)
    except ValueError:
        return False
    if len(rel.parts) != 1:
        return False
    if any(part.startswith("_") for part in rel.parts):
        return False
    return _is_sess_dir(d)


def _resolve_sid(sid: str) -> Path | None:
    """会话 id → 目录。只允许 runs/ 下面一层，不许 `../` 跳出去。

    ★ 这不是洁癖：接口会把目录里的文件内容读出来给人看，
      路径可控就等于任意文件读取。发布前必须守住这条。
    """
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    d = RUNS / sid
    return d if d.is_dir() and _is_sess_dir(d) else None


def _legacy_events(d: Path, after: int) -> list[dict]:
    """把**老格式轨迹**（`trace.jsonl`）折成事件列表。

    ★ 为什么需要（2026-10-26，用户问「这些会话是什么情况，有些是一片空白」）：
      10-24 之前的会话，轨迹是一整行 JSON（`{status, final, actions:[...]}`），
      循环结束才落盘；之后的改成了逐行事件 `events.jsonl`（带 `seq`）。
      这里只读 `events.jsonl`，于是 10-24 那批会话**列表里有、点开全白** ——
      文件明明在，人看到的是"这个会话什么都没发生"。
      ★ 这和「文件被删了」长得一样，但处置完全不同：前者要救，后者要重跑。

    折法：动作数组按下标编号当 `seq`；末尾把 `final` 补成一条 say
    （老轨迹的 final 只在对象顶层，动作数组里可能没有对应那条）。
    """
    p = d / "trace.jsonl"
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    acts = raw.get("actions") or []
    if not isinstance(acts, list):
        return []
    out: list[dict] = []
    seq = 0
    last_say = ""
    for a in acts:
        if not isinstance(a, dict):
            continue
        seq += 1
        r = dict(a)
        r["seq"] = seq
        r["legacy"] = True
        if r.get("act") == "say":
            last_say = str(r.get("text") or "")
        out.append(r)
    fin = str(raw.get("final") or "")
    if fin and fin.strip() != last_say.strip():
        seq += 1
        out.append({"seq": seq, "t": "", "act": "say", "text": fin, "legacy": True})
    if raw.get("status"):
        seq += 1
        # ★ 结尾补一条 end：列表的状态列读的是它，不补的话老会话永远是"未知"。
        out.append({"seq": seq, "t": "", "act": "end",
                    "status": raw.get("status"), "why": raw.get("why") or "",
                    "turns": raw.get("turns") or 0, "legacy": True})
    return [r for r in out if (r.get("seq") or 0) > after]


# 从持久事件流按原游标返回可重放页，不以现有进程是否启动决定历史可用性。
def _events(d: Path, after: int, limit: int = 0) -> list[dict]:
    out = []
    p = d / "events.jsonl"
    if not p.exists():
        # ★ 老格式也要算 `line`（人话摘要）。只折成事件不给摘要的话，
        #   界面上那些行会是一串没有标题的工具调用 —— "救回来了"和"救了一半"差别很大。
        rows = _legacy_events(d, after)
        for r in rows:
            r["line"] = fmt_event(r)
        return rows
    indexed, _ = EI.rows(p, after=after, limit=limit)
    for r in indexed:
        r["line"] = fmt_event(r)
        out.append(r)

    return out


def _tail_status(ev: Path, size: int = 8192) -> str:
    """从事件文件**尾部**推断这个会话现在是什么状态。

    返回 "needs_human" / "success" / "error" / "paused" / ""（说不清）。

    ★ 为什么只看尾部：状态由**最后一条**有结论意义的事件决定（end / ask_human），
      之前的历史再多也不影响它。全文读一遍纯属浪费 —— 而这是一个每秒都要跑的接口。

    ★ 为什么优先找 end：loop 里 ask_human 之后紧接着就会 _done("needs_human")，
      它会再 emit 一条 end(status=needs_human)。所以正常情况下"最后一条 end"就是答案。
      只有两种情况需要看 ask_human：
        ① 采访那条路（run-task 先 emit ask_human，再 emit status），
        ② 进程在两步之间被杀了。
    """
    try:
        with ev.open("rb") as f:
            f.seek(0, 2)
            total = f.tell()
            f.seek(max(0, total - size))
            raw = f.read()
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").splitlines()
    # 从中间切进来的第一行可能是半条（字节位置不对齐）—— 丢掉，免得解析出半截 JSON
    if total > size and lines:
        lines = lines[1:]
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        act = e.get("act")
        if act == "end":
            return str(e.get("status") or "")
        if act == "ask_human":
            # 见到它还没见到 end ⇒ 它停在这儿等人（或者进程刚好停在这一步）
            return "needs_human"
    return ""


# 汇总可见的历史会话与当前运行记录，保留分页与归属。
def _sessions(limit: int) -> list[dict]:
    rows = []
    if not RUNS.is_dir():
        return rows
    # ★ 只看直接子目录（2026-10-26）：和 `_resolve_sid` 同一套范围。
    #   原来用 rglob 扫两层，但删除/打开只认一层 ⇒ "看得见、点不动"。
    for d in sorted(RUNS.iterdir() if RUNS.is_dir() else []):
        if not d.is_dir() or not _is_visible(d):
            continue
        stamps = [ (d / f).stat().st_mtime for f in ("events.jsonl", "run.log", "task.md")
                   if (d / f).exists() ]
        n = 0
        count_info = {}
        ev = d / "events.jsonl"
        if ev.exists():
            try:
                count_info = EI.count_snapshot(ev)
                n = count_info["count"]
            except OSError:
                pass
        else:
            # ★ 老格式（trace.jsonl）：整段折成事件再数，不然列表里写着 0 条，
            #   而点开其实有一整轮 —— 数字和事实对不上比没有数字更坏。
            n = len(_legacy_events(d, 0))
        proc = _active_proc(d)
        # ★ 项目 = 会话干活的那个文件夹（session.json 里一直存着 cwd）。
        #   所以"多个会话归一个项目"不需要新字段、不需要新概念 —— 按它就分组。
        #   读不到就按仓库根算，宁可归错组，也不要让会话在界面上消失。
        _cwd = ""
        _sj = d / "session.json"
        if _sj.exists():
            try:
                _cwd = json.loads(_sj.read_text(encoding="utf-8")).get("cwd") or ""
            except Exception:
                pass
        # ★ 界面上不该出现 `app-20261025-001727` 这种东西。
        #   它是**目录名**，是我们的实现细节；人要看的是"这个会话在干什么"。
        #
        # ★★ 标题的优先级（2026-10-26 加了重命名）：
        #   ① `title.txt` —— 人**手动改过**的名字，最高优先
        #   ② `task.md` 第一行 —— 用户自己写的那句话
        #   ③ "新对话"
        #   ★ 为什么单开一个文件、不塞进 session.json：session.json 是**运行状态的存档**
        #     （msgs、cwd、模式…），run-task 每次续跑都会整体重写它。
        #     人在界面上改的名字不该被一次续跑洗掉 —— 一个文件只放一件事，
        #     这样谁写谁清楚，不需要"记得保留别人的字段"。
        _title = ""
        try:
            _nf = d / "title.txt"
            if _nf.exists():
                _t1 = _nf.read_text(encoding="utf-8", errors="replace").strip()
                _title = (_t1.splitlines() or [""])[0].strip()[:40]
        except Exception:
            _title = ""
        if not _title:
            try:
                _tk = d / "task.md"
                if _tk.exists():
                    _t0 = _tk.read_text(encoding="utf-8", errors="replace").strip()
                    _title = (_t0.splitlines() or [""])[0].strip()[:28]
            except Exception:
                _title = ""
        # ★ 读最后一个 end/ask_human 事件,推断会话状态（needs_human / success / error 等）。
        #   客户端需要这个字段来决定是否弹出 ask_human 对话框。
        #
        # ★★ 只读文件**尾部**（2026-10-26）：原来是 readlines() 全文读 ——
        #   而 /api/sessions 界面每秒调一次、一次 60 个会话，
        #   最大的 events.jsonl 有 700KB。这等于每秒把几 MB 从磁盘搬一遍，
        #   只为看最后一条事件。尾部 8KB 足够放最后几十条。
        _status = ""
        if ev.exists():
            _status = _tail_status(ev)
        elif (d / "trace.jsonl").exists():
            # 老格式：状态在 trace 顶层。不读它，老会话在列表里永远是"未知"。
            try:
                _tj = json.loads((d / "trace.jsonl").read_text(
                    encoding="utf-8", errors="replace"))
                _status = str(_tj.get("status") or "") if isinstance(_tj, dict) else ""
            except Exception:
                _status = ""
        if RT.status(d)["state"] == "unknown":
            _status = "unknown"
        rows.append({"id": d.name, "title": _title or "新对话",
                     "dir": str(d), "events": n,
                     "eventsCountIncomplete": bool(count_info.get("catchingUp") or count_info.get("incompleteLine") or count_info.get("skippedLines")),
                     "cwd": _cwd or str(APP),
                     "mtime": int(max(stamps) if stamps else 0),
                     "running": bool(proc and proc.poll() is None),
                      "runtime": RT.status(d),
                      "effective_policy": RT.read(d).get("policy"),
                     "pending_unknown": (d / PENDING_CLAIMED).exists() and not (d / PENDING_RESULT).exists(),
                     "status": _status,
                     # ★ 老格式（只有 trace.jsonl，没有 session.json）**读得出、续不了**。
                     #   界面要能一眼看到，不然人会点「继续」然后收到一条看不懂的报错。
                     "legacy": (not ev.exists()) and (d / "trace.jsonl").exists(),
                     # ★ 置顶：照 WorkBuddy 左栏那个「置顶 (2)」分组（2026-10-26）。
                     #   用**空文件**当标记，不塞 session.json —— 后者每次续跑整体重写。
                     #   一个文件只放一件事：存在=置顶，不存在=没置顶，没有第三种状态。
                     "pinned": (d / "pinned").exists(),
                     # ★ 一条事件都没有 = 多半没跑起来。让界面能一眼分出来，
                     #   而不是让人对着一个空会话猜。
                     "empty": n == 0,
                     # ★ 档位（2026-10-29）：界面上的三个人该显示谁，取决于这一档
                     #   有没有规划者。它原来只在命令行参数里，界面上无从知道。
                     "crew": ((d / "crew.txt").read_text(encoding="utf-8").strip()
                              if (d / "crew.txt").exists() else ""),
                     # ★ 测试者**跑过没有**（2026-10-29 用户：「显示测试者没跑，实际上跑了」）。
                     #   界面原来靠 `_benniSince` / `_lastBenniMs` 判断，而它们是**运行时状态**：
                     #   重开一个已经完成的会话时，那些事件早在 `seen` 之前、不会被重新处理，
                     #   于是两个值都是 0 ⇒ 界面上写「未跑」。
                     #   有没有跑过是**事实**，应该由后端从落盘的记录里给，不靠前端现算。
                     "benni": (d / "benni-record.json").exists()})
    rows.sort(key=lambda x: -x["mtime"])
    return rows[:limit]


def _policy_file():
    return P.data_root() / "harness" / "policy.json"


def _load_policy() -> str:
    """上次选的档位（没有就空串）。★ 只在没给 `--policy` 时才用。"""
    try:
        d = json.loads(_policy_file().read_text(encoding="utf-8"))
        v = str(d.get("policy") or "")
        return v if v in POLICY_CHOICES else ""
    except Exception:
        return ""


def _save_policy(v: str) -> str:
    """记住这一档（下次启动仍然用它）。写不进去就返回原因，不影响本次生效。"""
    try:
        f = _policy_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"policy": v, "at": time.strftime("%Y-%m-%d %H:%M")},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(f))
        return ""
    except OSError as e:
        return "记不住（%s），本次仍然生效，但重启会回到上一档" % e


def _state() -> dict:
    return {"policy": POLICY}


# 启动前经 `workbench.py` 按实际工作区核对是否已有写入者。
def _start(task: str, min_reads=None, min_chars=None, max_turns=None,
           policy: str = "workspace", cwd: str = "", blank: bool = False,
           ctx=None, crew: str = "l0", *, reserved_sid=None) -> tuple[int, dict]:
    from loop import workbench
    with workbench._lock:
        if reserved_sid is not None:
            if not blank or not re.fullmatch(r"app-schedule-[a-f0-9]{32}", reserved_sid):
                return 400, {"error": "定时任务会话身份无效"}
            return _start_unlocked(task, policy=policy, cwd=cwd, blank=True, reserved_sid=reserved_sid)
        if not blank and policy != "readonly" and crew != "l4":
            with FileLock(workbench.writer_lock_path(cwd or APP)):
                try:
                    workbench.guard_workspace_writer(cwd or APP, _self_mod())
                except workbench.Problem as e:
                    return e.status, {"error":e.message,"code":e.code}
                return _start_unlocked(task,min_reads,min_chars,max_turns,policy,cwd,blank,ctx,crew)
        return _start_unlocked(task,min_reads,min_chars,max_turns,policy,cwd,blank,ctx,crew)


def _start_unlocked(task: str, min_reads=None, min_chars=None, max_turns=None,
           policy: str = "workspace", cwd: str = "", blank: bool = False,
           ctx=None, crew: str = "l0", *, reserved_sid=None) -> tuple[int, dict]:
    """blank=True ⇒ 只建一个空会话，不启动进程。

    ★ 为什么要这个：用户点「新对话」时，界面上必须**立刻**多出一条会话。
      原来的做法是只清空视图、等他说第一句话才真的建目录 ——
      于是他点了没反应，以为按钮坏了（原话：「我点击新对话并不会新产生一个对话窗口」）。
      WorkBuddy 那种做法就是"点了就有一条新的"，这里照它。
    """
    task = (task or "").strip()
    if not task and not blank:
        return 400, {"error": "任务不能是空的"}
    sid = reserved_sid or "app-" + time.strftime("%Y%m%d-%H%M%S")
    d = RUNS / sid
    # 同一秒连点两次也不撞：撞了就等到下一秒
    _n = 2
    while reserved_sid is None and d.exists():
        sid = "app-" + time.strftime("%Y%m%d-%H%M%S") + "-" + str(_n)
        d = RUNS / sid
        _n += 1
    if reserved_sid and (d.is_symlink() or not d.resolve().is_relative_to(RUNS.resolve())):
        return 409, {"error": "原定时会话目录已移动"}
    d.mkdir(parents=True, exist_ok=True)
    task_file = d / "task.md"
    if reserved_sid is None or not task_file.exists():
        task_file.write_text(task + "\n", encoding="utf-8", newline="\n")
    # ★ 把档位**落到会话目录**（2026-10-29 联调时撞到）：
    #   它原来只作为命令行参数传给 run-task，于是界面上根本不知道
    #   这个会话是哪一档 —— 用户选了 L2，界面上却写「规划者未接入」。
    #   参数不进数据，就是"界面上显示的东西"和"实际在跑的东西"对不上。
    crew_file = d / "crew.txt"
    if reserved_sid is None or not crew_file.exists():
        try:
            crew_file.write_text(str(crew or "l0"), encoding="utf-8")
        except Exception:
            pass
    if blank:
        cwd_file = d / "cwd.txt"
        if cwd and (reserved_sid is None or not cwd_file.exists()):
            try:
                cwd_file.write_text(str(Path(cwd).resolve()), encoding="utf-8")
            except OSError:
                pass
        return 200, {"session": sid, "dir": str(d), "blank": True}
    args = core_command("run-task.py", "--task", str(d / "task.md"),
            "--out", str(d / "out.md"), "--session", str(d), "--stream",
            # ★ 轨迹必须落到会话目录里。
            #   没有这一行，run-task 的 trace 就是 None ⇒ 它不写轨迹 ⇒
            #   本我（review.py）拿不到 --trace ⇒ **退回它自己的默认值**，
            #   而那个默认值指向仓库里别人的旧文件 —— 于是本我审的是上一件事，
            #   却给出一份看起来完全正常的批注。实测就是审了 10 月 23 日那一轮。
            "--trace", str(d / "trace.jsonl"),
            # ★ 权限级别由**服务端启动参数**决定，不接受请求传参。
            #   让请求能传 trusted，等于任何前端（包括一个被诱导的页面）
            #   都能把门禁关掉 —— 那这道门就没装。
            "--policy", policy)
    # 判据门槛可以让调用方覆盖。★ 界面不该暴露这三个参数 ——
    # 它们默认意味着"真的读过、真的产出"，放松了就等于把验收变成走过场。
    # 这里开放是给自动化和演练用的。
    if min_reads is not None:
        args += ["--min-reads", str(int(min_reads))]
    if min_chars is not None:
        args += ["--min-chars", str(int(min_chars))]
    if max_turns is not None:
        args += ["--max-turns", str(int(max_turns))]
    # ★ 上下文档位由界面拖动条决定（300K / 600K / 1M，2026-10-28）：
    #   不传它，run-task 会去问接口拿真实窗口 —— 那条路会让拖动条变成摆设。
    if ctx:
        args += ["--ctx", str(int(ctx))]
    # ★ 项目 = 一个文件夹。会话在哪个目录里干活，就属于哪个项目。
    #   校验 is_dir 而不是只拼字符串：路径可控就等于能把它指到任何地方，
    #   而 workspace 门禁是按这个目录划界的 —— 界线划错，门禁就形同虚设。
    if cwd:
        _cd = Path(cwd)
        if not _cd.is_dir():
            return 400, {"error": "这个目录不存在：%s" % cwd}
        args += ["--cwd", str(_cd)]
    # ★ 独立进程，不阻塞这个服务。任务是长活，HTTP 请求不能挂在上面等。
    # ★★ 输出必须落到 run.log，不能丢 DEVNULL。
    #   原来丢掉之后的后果：缺凭据时 provider 在 run-task 里抛异常，进程直接退出，
    #   会话目录里**一个事件都没有**。界面上看到的是"多了个空会话，然后什么都没发生"。
    #   点了没反应是最难查的一种失败 —— 用户不知道是没配好、还是卡住了、还是坏了。
    log_path = d / "run.log"
    from loop.process_log import spawn
    _env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    with _DESKTOP_EFFICIENCY.starting_run():
        p = spawn(args, cwd=str(APP), log=log_path, env=_env)
        PROCS[sid] = p
        _track_owned_proc(sid, p)
    reg = RT.register(RUNS / sid, p.pid, policy=policy)
    _emit_outbound_event(
        "run.started",
        session_id=sid,
        run_id=reg.get("run_id"),
        payload={"pid": p.pid, "policy": policy, "source": "start"},
    )
    return 200, {"session": sid, "dir": str(d), "pid": p.pid}


def _save_images(d: Path, images) -> "tuple[list, str]":
    """把前端传来的图片落成**会话目录里的文件**，返回（路径列表, 给任务用的附注）。

    ★ 为什么落盘而不是直接塞进任务文本：agent 读图只有一个入口（read_image 工具），
      它只认**路径**。base64 塞进任务文本，模型看不到图，只会看到一坨字符。
    ★ 为什么放会话目录（runs/<id>/）：删会话就一起删了，不会在别处留垃圾；
      而且"这张图属于这一轮"这件事，在文件位置上一眼可见。
    """
    out, notes = [], []
    for i, it in enumerate(images or [], 1):
        try:
            data = str((it or {}).get("data") or "")
            name = str((it or {}).get("name") or ("img-%d" % i))
            m = re.match(r"data:image/([a-z0-9.+-]+);base64,(.*)$", data, re.S)
            if not m:
                continue
            ext = m.group(1).lower()
            ext = {"jpeg": "jpg", "svg+xml": "svg"}.get(ext, ext)
            if ext not in ("png", "jpg", "gif", "webp", "bmp", "svg", "avif", "ico"):
                continue
            raw = base64.b64decode(m.group(2))
            if len(raw) > 8 * 1024 * 1024:
                continue
            f = d / ("img-%d.%s" % (i, ext))
            f.write_bytes(raw)
            out.append(f)
            notes.append("（附图 %d：%s —— 这是我给的图，用 read_image 看它）"
                         % (i, f))
        except Exception:
            continue
    return out, ("\n\n" + "\n".join(notes) if notes else "")


_QUEUED: set = set()
_QUEUE_LOCK = threading.Lock()


def _queue_after(d, proc, fn, limit: float | None = 1800):
    """这一轮还在跑时**排队**，而不是拒绝（2026-10-28）。

    ★ 为什么（用户实测）：点完「允许」应该接着跑，结果什么都没发生。
      查下来是这一轮还在**收尾**（本我复核，实测 20 秒到 3 分钟），
      服务端就回了「还在跑，等它停下再点」—— 而那句话没显示给人看，
      人看到的只是「已允许（只这一次）· 重新发一次同样的动作才会用掉它」。
      再点一次还是同样拒绝。于是一路看着像"批了就不动了"。

    ★ 为什么不阻塞等待：HTTP 请求会被前端超时掐掉，而收尾动辄几分钟。
      所以丢到后台线程里等，接口当场返回「已排队」。
    ★ 普通排队上限 30 分钟：真卡死时不要永远挂着这个线程。
      插话传 `limit=None`：工作进度优先，等当前轮自然做完，不设时间上限。
    """
    # 每个会话只需要一个等待线程；已接收的各条输入分别保存在磁盘队列中。
    global _QUEUED
    with _QUEUE_LOCK:
        if d.name in _QUEUED:
            return False
        _QUEUED.add(d.name)

    def _go():
        try:
            # `None` 就是真的不限时（插话专用）；普通排队仍有自己的兜底上限。
            if proc is not None:
                proc.wait() if limit is None else proc.wait(timeout=limit)
        except Exception:
            pass
        # ★ 先放掉"排队中"再跑：跑起来之后 PROCS 里就有新进程了，
        #   这时的并防交给 PROCS 判断，不需要再占着名额。
        with _QUEUE_LOCK:
            _QUEUED.discard(d.name)
        try:
            fn()
        except Exception as e:
            try:
                with (Path(d) / "run.log").open("a", encoding="utf-8") as _f:
                    _f.write("\n[排队续跑失败] %s: %s\n" % (type(e).__name__, e))
            except OSError:
                pass
    threading.Thread(target=_go, daemon=True, name="queued-run").start()
    return True


PENDING_NAME = OPS.PENDING_HEAD
PENDING_CLAIMED = "pending-after.claimed.json"
PENDING_RESULT = "pending-after.result.json"


def _save_pending(d: Path, kind: str, request: dict, *, append=False) -> bool:
    """先把待办原子落盘，再允许停止当前任务。已有待办时不覆盖人的上一句。"""
    p = d / PENDING_NAME
    rec = {"version": 1, "kind": kind, "state": "waiting",
           "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "request": request}
    # HTTP 是多线程的：检查“有没有待办”和落盘必须在同一小段锁里，
    # 否则两句同时到时可能互相覆盖，后一句把前一句悄悄冲掉。
    with _QUEUE_LOCK, FileLock(d / "pending.lock"):
        if (d / PENDING_CLAIMED).exists() and not (d / PENDING_RESULT).exists():
            # 正常派发窗口内（当前派发进程仍在运行）允许 append=True 追加到队尾，避免连续 Steer 吃 409 queue_full；
            # 异常重启后未确认的孤儿 claimed 仍拒绝覆写等待人工核对。
            claimed_rec = _read_json(d / PENDING_CLAIMED, {}) or {}
            disp = claimed_rec.get("dispatcher") or {}
            live_dispatch = (
                append and bool(disp.get("pid"))
                and disp.get("pid") == os.getpid()
                and disp.get("identity") == RT.identity(os.getpid())
            )
            if not live_dispatch:
                return False
        waiting = OPS.waiting_inputs(d)
        if waiting and not append:
            return False
        try:
            if waiting or ((d / PENDING_CLAIMED).exists() and not (d / PENDING_RESULT).exists()):
                tail = d / OPS.PENDING_TAIL
                tail.mkdir(exist_ok=True)
                sequence = (int(waiting[-1].stem) + 1
                            if waiting and waiting[-1].parent == tail else 1)
                p = tail / f"{sequence:020d}.json"
            atomic_json(p, rec)
            return True
        except OSError:
            return False


def _claim_pending(d: Path) -> dict | None:
    """原子认领：只有改名成功的一方可以执行，重启不会盲目重放 claimed。"""
    with FileLock(d / "pending.lock"):
        waiting = OPS.waiting_inputs(d)
        claimed, result = d / PENDING_CLAIMED, d / PENDING_RESULT
        if not waiting or (claimed.exists() and not result.exists()):
            return None
        src = waiting[0]
        try:
            rec = json.loads(src.read_text(encoding="utf-8"))
            if claimed.exists():
                # The previous receipt must survive slot reuse, including a restart
                # between writing its result file and committing the operation.
                previous, outcome = _read_json(claimed, {}), _read_json(result, {})
                if not previous or not outcome:
                    return None
                prev_id = (previous.get("request") or {}).get("_request_id")
                existing_op = OPS.get(ROOT, prev_id) if prev_id else None
                if not existing_op or existing_op.get("state") in ("processing", "queued"):
                    _publish_pending(previous, outcome)
                claimed.unlink()
            result.unlink(missing_ok=True)
            rec["claimed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            rec["dispatcher"] = {"pid": os.getpid(), "identity": RT.identity(os.getpid())}
            atomic_json(src, rec)
            os.replace(src, claimed)
            if len(waiting) > 1:
                os.replace(waiting[1], d / PENDING_NAME)
            return rec
        except (OSError, ValueError):
            return None


# 领取一次已保存的续接请求后启动；结果关联原记录，应由回执核对。
def _publish_pending(rec, result):
    request = rec.get("request") or {}
    if result.get("reconciled"):
        state = "unknown"
    elif (result.get("out") or {}).get("code") == "archived_conversation":
        state = "not_dispatched"
    else:
        state = "completed" if result.get("ok") else "failed"
    response = OPS.followup_receipt(request, result)
    OPS.finish(ROOT, request.get("_request_id"), result.get("code", 409 if state == "unknown" else 500), response, state)


def _blocking_subtasks(d: Path) -> list[dict]:
    from loop import subtasks as _subtasks, workbench as _wb

    if not (_wb.home() / "subtasks" / d.name).is_dir():
        return []
    try:
        rows = _subtasks.listing(d.name)
    except Exception:
        return []
    return [
        r for r in rows
        if r.get("state") in _subtasks.ACTIVE and not _subtasks.task_scoped(r)
    ]


def _wait_subtasks_settled(d: Path, *, cancel_ordinary: bool = False, timeout: float = 10.0) -> None:
    """在获取 workbench._lock / launch_admission 之前等待本会话非跨轮活动子任务收尾，避免与 _worker 互锁。"""
    from loop import subtasks as _subtasks, workbench as _wb

    if not (_wb.home() / "subtasks" / d.name).is_dir():
        return
    sv = _self_mod()
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        blocking = _blocking_subtasks(d)
        if not blocking:
            return
        if cancel_ordinary:
            for r in blocking:
                if r.get("state") in {"queued", "preparing", "running", "unknown"} and not r.get("stopRequested"):
                    try:
                        _subtasks.cancel(
                            d.name,
                            r["id"],
                            sv,
                            code="user_interrupt",
                            reason="用户插话打断父任务，停止上轮子任务",
                        )
                    except Exception:
                        pass
        if any(r.get("id") not in _subtasks._workers for r in blocking):
            try:
                _subtasks.settle_interrupted_children(d.name, sv)
            except Exception:
                pass
            blocking = _blocking_subtasks(d)
            if not blocking:
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    try:
        _subtasks.settle_interrupted_children(d.name, sv)
    except Exception:
        pass


_PENDING_SUBTASK_DEFERS: dict[str, int] = {}
_PENDING_SUBTASK_MAX_DEFERS = 6
_PENDING_SUBTASK_DEFER_DELAY = 2.0


def _run_pending(d: Path) -> None:
    from loop import workbench
    waiting_before = OPS.waiting_inputs(d)
    if not waiting_before:
        with _QUEUE_LOCK:
            _PENDING_SUBTASK_DEFERS.pop(d.name, None)
        return
    waited_before = False
    if _active_proc(d) is None:
        head_before = _read_json(waiting_before[0], {}) or {}
        head_kind = str(head_before.get("kind") or "")
        if head_kind in ("interrupt", "say"):
            _wait_subtasks_settled(d, cancel_ordinary=(head_kind == "interrupt"), timeout=10.0)
            waited_before = True
    for attempt in range(2):
        need_wait_kind = ""
        defer_subtasks = False
        with workbench.launch_admission(d, wait_for_launch=True) as admitted:
            if not admitted:
                _recover_one(d)
                return
            waiting_now = OPS.waiting_inputs(d)
            if not waiting_now:
                with _QUEUE_LOCK:
                    _PENDING_SUBTASK_DEFERS.pop(d.name, None)
                return
            proc = _active_proc(d)
            if proc is None:
                head_now = _read_json(waiting_now[0], {}) or {}
                head_kind_now = str(head_now.get("kind") or "")
                if head_kind_now in ("interrupt", "say") and _blocking_subtasks(d):
                    if attempt == 0 and not waited_before:
                        need_wait_kind = head_kind_now
                    else:
                        with _QUEUE_LOCK:
                            defer_count = _PENDING_SUBTASK_DEFERS.get(d.name, 0)
                            if defer_count < _PENDING_SUBTASK_MAX_DEFERS:
                                _PENDING_SUBTASK_DEFERS[d.name] = defer_count + 1
                                defer_subtasks = True
                            else:
                                _PENDING_SUBTASK_DEFERS.pop(d.name, None)
                if not need_wait_kind and not defer_subtasks:
                    with _QUEUE_LOCK:
                        _PENDING_SUBTASK_DEFERS.pop(d.name, None)
                    rec = _claim_pending(d)
                    if rec is None:
                        return
                    _dispatch_pending(d, rec)
                    if not OPS.waiting_inputs(d):
                        return
                    proc = _active_proc(d)
            if not need_wait_kind and not defer_subtasks:
                # B14：若队首待办是新的插话（kind == "interrupt"），按原请求保存的 after_turn/interrupt_model
                # 补发停止信号，并绑定当前新进程 PID 与 run_id，避免误切立即急停或被子进程迟到初始化擦掉。
                waiting_next = OPS.waiting_inputs(d)
                if proc is not None and waiting_next:
                    head_rec = _read_json(waiting_next[0], {}) or {}
                    if head_rec.get("kind") == "interrupt":
                        head_req = head_rec.get("request") or {}
                        after_turn = bool(head_req.get("after_turn", True))
                        interrupt_model = bool(head_req.get("interrupt_model", False))
                        try:
                            from loop.control import request_stop
                            request_stop(
                                d,
                                why="工作台用户立即插话重审" if interrupt_model else "用户追加了新的插话",
                                after_turn=after_turn,
                                interrupt_model=interrupt_model,
                                target_pid=proc.pid,
                                target_run_id=RT.read(d).get("run_id"),
                            )
                        except Exception:
                            pass
                        if interrupt_model:
                            try:
                                from loop import cli_warm_pool as _cwp_next
                                _cwp_next.abort_conversation_everywhere(d.name)
                            except Exception:
                                pass
                            try:
                                from loop import subtasks as _sub_next
                                if (workbench.home() / "subtasks" / d.name).is_dir():
                                    _sub_next.cancel_all(
                                        d.name,
                                        _self_mod(),
                                        code="user_interrupt",
                                        reason="用户立即打断重审",
                                    )
                            except Exception:
                                pass
                _queue_after(d, proc, lambda: _run_pending(d), limit=None)
                return
        if defer_subtasks:
            _recover_one(d, delay=_PENDING_SUBTASK_DEFER_DELAY)
            return
        if need_wait_kind:
            _wait_subtasks_settled(d, cancel_ordinary=(need_wait_kind == "interrupt"), timeout=10.0)
            waited_before = True


def _dispatch_pending(d, rec):
    kind = str(rec.get("kind") or "")
    req = rec.get("request") or {}
    try:
        if rec.get("cancelled"):
            code, out = 409, OPS.ARCHIVED_INPUT
        elif kind == "pause":
            _write_interrupt(d, str(req.get("note") or ""))
            code, out = 200, {"ok": True, "paused": True}
        elif kind == "desktop_resume":
            from loop import desktop_tools, execution_policy

            handoff = desktop_tools._load_wait(d, req["operationId"])
            if not handoff or not handoff.get("userResumed"):
                code, out = 409, {"error": "没有对应的交还记录"}
            elif handoff.get("reconciledEvent"):
                # The original runner finished the operation while we queued.
                code, out = 200, {"operationId": handoff["id"], "alreadyResumed": True}
            else:
                code, out = _continue(
                    d, "用户已交还操作，请根据交接回执继续原任务。原目标仍在时先重新观察，若已关闭，由你结合任务决定重新打开或询问用户。",
                    user_input=False, from_pending=True, handoff_id=handoff["id"],
                    execution_config=execution_policy.for_send(d.name, {}))
        elif kind in ("interrupt", "say"):
            text = str(req.get("text") or "")
            if (req.get("crew", "l0") != "l0"
                    or (req.get("execution_config") or {}).get("crew", "l0") != "l0"):
                code, out = 409, {"error": "旧档位的待办已退役", "code": "execution_retired"}
            else:
                code, out = _continue(
                    d, text, req.get("min_reads"), req.get("min_chars"),
                    req.get("max_turns"), images=req.get("images"), ctx=req.get("ctx"),
                    policy=req.get("policy"), execution_config=req.get("execution_config"),
                    user_input=not req.get("internal_grant_resume"), steering=kind == "interrupt", from_pending=True,
                    attachment_ids=req.get("attachment_ids"), github_context=req.get("github_context"),
                    relayed_from=req.get("relayed_from"))
        else:
            code, out = 400, {"error": "不认识的待办类型：%s" % kind}
        result = {"ok": code == 200, "code": code, "out": out,
                  "finished_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    except Exception as e:
        result = {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                  "finished_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    atomic_json(d / PENDING_RESULT, result)
    _publish_pending(rec, result)


def _acknowledge_pending(d: Path, *, wait_for_launch=True) -> tuple[int, dict]:
    """Release an ambiguous queue slot after explicit human reconciliation.

    Preserve the claimed request and mark acknowledgement separately from outcome.
    This never replays a command or asserts that its side effect succeeded.
    """
    from contextlib import ExitStack
    from loop import workbench

    with ExitStack() as locks:
        try:
            locks.enter_context(FileLock(d / "launch.lock", timeout=10 if wait_for_launch else 0))
        except TimeoutError:
            if wait_for_launch:
                raise
            return workbench.launch_busy()
        locks.enter_context(FileLock(d / "pending.lock"))
        if _active_proc(d) is not None:
            return 409, {"error": "运行仍存活或无法确认，不能归档待办"}
        claimed = d / PENDING_CLAIMED
        if not claimed.exists() or (d / PENDING_RESULT).exists():
            return 409, {"error": "没有需要归档的未知待办"}
        rec = _read_json(claimed, {}) or {}
        owner = rec.get("dispatcher") or {}
        if owner.get("pid"):
            actual = RT.identity(owner["pid"])
            if actual == "unknown" or (actual is not None and actual == owner.get("identity")):
                return 409, {"error": "派发进程仍存活或无法确认，不能归档待办"}
        result = {"ok": False, "reconciled": True, "outcome": "unknown",
                  "note": "用户已核对产出并归档待办；没有自动重跑",
                  "finished_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        # Preserve evidence before the next claim reuses the fixed filenames.
        archive = d / ("pending-archive-" + uuid.uuid4().hex + ".json")
        atomic_json(archive, {"claimed": rec, "acknowledgement": result})
        atomic_json(d / PENDING_RESULT, result)
        OPS.finish(ROOT, (rec.get("request") or {}).get("_request_id"), 409, result, "unknown")
        if OPS.waiting_inputs(d):
            _recover_one(d)
        return 200, {"ok": True, "reconciled": True, "outcome": "unknown"}


# 从持久待续接记录安排后续启动，事件流仍可独立读取。
def _queue_pending(d: Path, proc, kind: str, request: dict) -> bool:
    append = kind in ("say", "interrupt", "desktop_resume") and not request.get("internal_grant_resume")
    if not _save_pending(d, kind, request, append=append):
        return False
    # Another waiter for this session will drain the same durable FIFO.
    _queue_after(d, proc, lambda: _run_pending(d), limit=None)
    return True


def _recover_one(d: Path, *, delay: float = 0.0) -> bool:
    """服务重启或子任务延后重排后恢复一个 waiting：按租约等旧进程，而不是拿内存 Popen。"""
    global _QUEUED
    with _QUEUE_LOCK:
        if d.name in _QUEUED:
            return False
        _QUEUED.add(d.name)

    def _go():
        from loop.lease import Lease
        try:
            if delay > 0:
                time.sleep(float(delay))
            while _active_proc(d) is not None:
                time.sleep(0.5)
        except Exception:
            pass
        with _QUEUE_LOCK:
            _QUEUED.discard(d.name)
        _run_pending(d)

    threading.Thread(target=_go, daemon=True, name="pending-recover").start()
    return True


def _recover_pending() -> None:
    """只恢复 waiting；claimed 是已认领未确认，自动重放可能重复起任务。"""
    try:
        dirs = [d for d in RUNS.iterdir()
                if d.is_dir() and OPS.waiting_inputs(d)]
    except OSError:
        dirs = []
    # Claimed without a result is ambiguous: dispatch may already have happened.
    for d in RUNS.iterdir() if RUNS.is_dir() else []:
        claimed = d / PENDING_CLAIMED
        if d.is_dir() and claimed.exists():
            try:
                with FileLock(d / "pending.lock"):
                    if not claimed.exists():
                        continue
                    result_path = d / PENDING_RESULT
                    rec = _read_json(claimed, {}) or {}
                    ident = (rec.get("request") or {}).get("_request_id")
                    result = _read_json(result_path, {}) or {}
                    if not result and rec.get("cancelled"):
                        # Archive cancelled this input before it was claimed. A restart in
                        # the middle of draining it cannot turn that fact into an unknown launch.
                        result = {"ok": False, "code": 409, "out": OPS.ARCHIVED_INPUT}
                        atomic_json(result_path, result)
                    existing_op = OPS.get(ROOT, ident) if ident else None
                    if result:
                        if not existing_op or existing_op.get("state") in ("processing", "queued"):
                            _publish_pending(rec, result)
                        claimed.unlink(missing_ok=True)
                        result_path.unlink(missing_ok=True)
                    else:
                        if not existing_op or existing_op.get("state") in ("processing", "queued"):
                            OPS.finish(ROOT, ident, 202, {"error": "服务中断时请求已认领，结果未确认；请核对后处理"}, "unknown")
            except OSError:
                pass

    for d in dirs:
        _recover_one(d)


def _write_interrupt(d: Path, note: str, run_id=None) -> None:
    """把"中断时做到哪了"摆成材料，供重开时的规划者重新收揽。

    这一层**不调模型**：整理语言由重开时的规划者做（用户要的就是"从规划者重新收揽"）。
    这里只负责把事实摆齐：它说过什么、做过哪些动作、人新补了什么要求。
    被中断的正文也留在 said_tail 里 —— 重开后的执行者要把它**整合**进最终答复。
    """
    said, tools = [], []
    try:
        ev = d / "events.jsonl"
        if ev.exists():
            for ln in ev.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                if run_id and r.get("run_id") != run_id:
                    continue
                if r.get("act") == "say":
                    t = str(r.get("text") or "").strip()
                    if t:
                        said.append(t[:700])
                elif r.get("act") == "tool":
                    tools.append("%s(%s)" % (r.get("tool") or "?",
                                             "成" if r.get("ok") else "败"))
    except OSError:
        pass
    obj = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "note": note,
           "runId": run_id, "said_tail": said[-6:], "tools_tail": tools[-12:]}
    (d / "interrupt.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2),
                                      encoding="utf-8")


# 只认本服务仍持有且未退出的原子进程。
def _active_proc(d):
    p = PROCS.get(d.name)
    if p and p.poll() is None:
        return p
    return RT.RecoveredProcess(d) if RT.status(d)["active"] else None


def _active_run_count() -> int:
    """统计本服务当前仍在执行的会话子进程数量，供桌面端决定闲置后台是否切入效率模式。"""
    return sum(1 for p in list(PROCS.values()) if p is not None and p.poll() is None)


def _desktop_work_active() -> bool:
    from loop import check_sessions, project_processes, workbench

    atlas_sidecar = sys.modules.get("loop.atlas_sidecar")
    atlas_active = bool(atlas_sidecar and atlas_sidecar.active_summary()["active"])
    return bool(PROCS or _ATLAS_WRITEBACK_JOBS or workbench._processes
                or check_sessions.owned_jobs(include_finalizing=True) or project_processes.owned_jobs()
                or atlas_active
                or any(pid != os.getpid() for pid in win_efficiency.job_process_ids()))


# 给实际会话子进程准备运行意图和工具桥身份，再由 `process_log.py` 启动。
def _spawn_conversation(d, args, policy, launch_intent, *, stdin=None):
    from loop import agent_gateway
    from loop.process_log import spawn

    if (previous := PROCS.get(d.name)) is not None and previous.poll() is not None:
        _schedule_atlas_writeback(d, previous)
    # 启动新子进程前由宿主先行清掉旧轮次遗留的 control.json，避免子进程迟到初始化时误删发给自己的停止信号。
    CTRL.clear(d)
    grant = agent_gateway.environment(d.name)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    env.pop("HARNESS_MAIN_PROFILE_ID", None)
    env.pop("HARNESS_CLI_ENGINE_BINDING", None)
    env.pop("MODOT_MCP_TOKEN", None)
    env.pop("MODOT_MCP_URL", None)
    env.update(grant)
    env.update(launch_intent or {})
    mcp_token = ""
    if env.get("HARNESS_CLI_ENGINE_BINDING") and agent_gateway.origin:
        from loop import cli_engines as _ce, permissions as _perm_tok
        eff_tok_pm = str(policy or "workspace")
        try:
            _p_prof = _perm_tok.profile(d.name)
            if isinstance(_p_prof, dict) and _p_prof.get("mode"):
                eff_tok_pm = str(_p_prof["mode"])
        except Exception:
            pass
        mcp_token = _ce.issue_run_mcp_token(
            d.name,
            run_id="",
            permission_mode=eff_tok_pm,
        )
        env["MODOT_MCP_TOKEN"] = mcp_token
        env["MODOT_MCP_URL"] = agent_gateway.origin.rstrip("/") + "/api/v2/cli-engines/mcp-call"
    try:
        with _DESKTOP_EFFICIENCY.starting_run():
            process = spawn(args, cwd=str(APP), log=d / "run.log", env=env, stdin=stdin)
            PROCS[d.name] = process
            _track_owned_proc(d.name, process)
    except BaseException:
        agent_gateway.retire(d.name, token=grant.get("HARNESS_AGENT_TOKEN"))
        if mcp_token:
            try:
                from loop import cli_engines as _ce
                _ce.revoke_run_mcp_token(token=mcp_token)
            except Exception:
                pass
        raise
    agent_gateway.bind(d.name, process)
    run_id = RT.register(d, process.pid, policy=policy)["run_id"]
    _emit_outbound_event(
        "run.started",
        session_id=d.name,
        run_id=run_id,
        payload={"pid": process.pid, "policy": policy, "source": "conversation"},
    )
    if (launch_intent or {}).get("HARNESS_TRACK_CONVERSATION") == "1":
        from loop import conversation_recovery, workbench
        thread = workbench.registry()["threads"].get(d.name, {})
        if conversation_recovery.ordinary(thread):
            conversation_recovery.track_run(d, run_id)
    return process, run_id


# 普通发送、转向和委派续接都核对原会话与工作区占用后，才走对应启动路径。
def _continue(d: Path, text: str, min_reads=None, min_chars=None,
              max_turns=None, images=None, ctx=None, crew: str = "l0", policy=None, execution_config=None, *,
              user_input=True, steering=False, worker_wake=None, scheduled_start=False, wait_for_launch=True, from_pending=False,
              attachment_ids=None, github_context=None, handoff_id=None, restart_run=None, allow_paused=False,
              relayed_from=None):
    from contextlib import nullcontext
    from loop import execution_policy, workbench
    # The FIFO worker holds the same admission gate across claim, spawn and receipt.
    gate = nullcontext(True) if from_pending else workbench.launch_admission(d, wait_for_launch=wait_for_launch)
    with gate as admitted:
        if not admitted:
            return workbench.launch_busy()
        if not from_pending and OPS.waiting_inputs(d):
            return 409, {"error": "会话已有排队消息，请等待按序派发。", "code": "input_queued"}
        if _active_proc(d):
            return 409, {"error": "当前运行尚未结束或状态待核对"}
        if not from_pending and (d / PENDING_CLAIMED).exists() and not (d / PENDING_RESULT).exists():
            return 409, {"error": "存在上次中断未确认的待办请求，请先核对日志与产出并归档待办后再发送", "code": "pending_unknown"}
        if worker_wake is not None:
            from loop.worker_plugins import claim_wake
            try:
                execution_config=claim_wake(d,worker_wake)
            except workbench.Problem as error:
                return error.status, {"error":error.message,"code":error.code}
        checkpoint = workbench.read(d / 'session.json')
        saved = execution_policy.checkpoint_config(d, checkpoint)
        if restart_run:
            from loop import conversation_recovery
            if not conversation_recovery.eligible(
                d, restart_run, checkpoint, _self_mod(), allow_paused=allow_paused
            ):
                return 409, {"code": "not_resumable"}
            execution_config = saved
            policy = RT.read(d).get("policy") or POLICY
        config = execution_config or {}
        drafting = execution_policy.delegation_draft(config)
        jid = config.get('delegationId')
        native_message = bool(user_input and (text.strip() or attachment_ids or images) and crew == 'l0' and execution_config)
        if (crew != 'l0'
                or config.get('crew', crew) != crew
                or execution_policy.retired_checkpoint(saved) and not native_message):
            return 409, {"error": "旧运行已退役，请发送新的 L0 任务", "code": "execution_retired"}
        delegated_input = None
        if jid:
            from loop import delegations
            material = delegations.controller_material(text, jid)
            if not delegations.controller_owns(jid) or not material:
                return 409, {"error": "请在会话的持续委托面板继续", "code": "delegation_required"}
            same = execution_policy.same_delegation(saved, jid, material["contract"]["version"])
            delegated_input = ("answer" if delegations.controller_answer() else "resume") if same else "new"
        fresh_native = native_message and (
            scheduled_start or execution_policy.legacy_checkpoint(saved) or delegated_input == "new")
        changing_purpose = (drafting != execution_policy.delegation_draft(saved)
                            or jid != saved.get('delegationId'))
        from contextlib import ExitStack
        from loop.code_service import reconcile_interrupted_writes, selected_write_paths
        own_directory = workbench.recorded_directory(d, _self_mod())
        targets = [own_directory] + selected_write_paths(d.name)
        parallel = workbench.parallel_project_chat(workbench.registry()["threads"].get(d.name))
        with ExitStack() as ownership:
            # 自己的会话目录仍然独占。其他会话正在写项目时，可以先聊天和读文件，
            # 只对本次取得锁的检出核对中断回执。
            locks = {path: str(workbench.writer_lock_path(path)) for path in targets}
            held = set()
            for target in sorted(set(locks.values())):
                try:
                    ownership.enter_context(FileLock(target, timeout=0))
                    held.add(target)
                except TimeoutError:
                    if not parallel or target == locks[own_directory]:
                        return 409, {"error": "检出目录正在写入或准备副本，请稍后继续", "code": "writer_busy"}
            try:
                settled_subtasks = []
                if restart_run:
                    from loop import subtasks as _subtasks
                    settled_subtasks = _subtasks.settle_interrupted_children(
                        d.name, _self_mod(), parent_run_id=restart_run
                    )
                policy = workbench.guard_continuation(d, policy or POLICY, _self_mod())
                recovered = reconcile_interrupted_writes(d.name, [p for p in targets if locks[p] in held])
                from loop import projects, permissions
                original = (
                    (text if (text and text.strip()) else ("[附件消息]" if (attachment_ids or images) else text))
                    if user_input else None
                )
                display = None
                if jid:
                    display = delegations.controller_display()
                    if display is not None:
                        original = delegations.controller_answer()
                launch_intent = permissions.launch_intent(d, original)
                if restart_run:
                    launch_intent["HARNESS_RESTART_RUN"] = restart_run
                    if allow_paused:
                        launch_intent["HARNESS_RESTART_ALLOW_PAUSED"] = "1"
                    if settled_subtasks:
                        launch_intent["HARNESS_RESTART_INTERRUPTED_SUBTASKS"] = json.dumps(
                            settled_subtasks, ensure_ascii=False
                        )
                if (restart_run or native_message) and not (jid or drafting or scheduled_start):
                    launch_intent["HARNESS_TRACK_CONVERSATION"] = "1"
                if delegated_input:
                    launch_intent["HARNESS_TASK_INPUT_KIND"] = delegated_input
                if github_context:
                    launch_intent["HARNESS_GITHUB_WORKROOM_PAGE"] = json.dumps(github_context, ensure_ascii=False)
                if isinstance(relayed_from, dict):
                    launch_intent["HARNESS_RELAYED_FROM"] = json.dumps(relayed_from, ensure_ascii=False)
                if scheduled_start:
                    launch_intent["HARNESS_SCHEDULE_NEW_TASK"] = "1"
                    sched_thread = workbench.registry()["threads"].get(d.name) or {}
                    sched_run = sched_thread.get("scheduledRun") or {}
                    sched_model_pid = sched_run.get("modelProfileId")
                    if isinstance(sched_model_pid, str) and sched_model_pid.strip():
                        mp = sched_model_pid.strip()
                        if mp.startswith("cli:"):
                            parts = mp.split(":", 2)
                            eng = parts[1].strip().lower() if len(parts) > 1 else ""
                            mod = parts[2].strip() if len(parts) > 2 else ""
                            if eng:
                                launch_intent["HARNESS_CLI_ENGINE_BINDING"] = json.dumps(
                                    {"kind": "cli", "engine": eng, "model": mod, "effort": ""}, ensure_ascii=False
                                )
                        else:
                            launch_intent["HARNESS_MAIN_PROFILE_ID"] = mp
                    sched_eb = sched_run.get("engineBinding")
                    if isinstance(sched_eb, dict) and sched_eb.get("kind") == "cli" and sched_eb.get("engine"):
                        launch_intent["HARNESS_CLI_ENGINE_BINDING"] = json.dumps(sched_eb, ensure_ascii=False)
                cur_thread = workbench.registry()["threads"].get(d.name) or {}
                cur_eb = cur_thread.get("engineBinding")
                if isinstance(cur_eb, dict):
                    if (cur_eb.get("kind") == "cli" and cur_eb.get("engine")
                            and "HARNESS_CLI_ENGINE_BINDING" not in launch_intent):
                        launch_intent["HARNESS_CLI_ENGINE_BINDING"] = json.dumps(cur_eb, ensure_ascii=False)
                    elif (cur_eb.get("kind") == "api" and cur_eb.get("profileId")
                            and "HARNESS_MAIN_PROFILE_ID" not in launch_intent):
                        launch_intent["HARNESS_MAIN_PROFILE_ID"] = str(cur_eb["profileId"]).strip()
                kind = None
                is_external_cli = bool(launch_intent.get("HARNESS_CLI_ENGINE_BINDING"))
                if steering and not is_external_cli and not (fresh_native or changing_purpose):
                    _write_interrupt(d, text, checkpoint.get("run_id"))
                if display is None and user_input:
                    from loop.task_input import classify
                    kind = 'new' if fresh_native or changing_purpose else classify(text, checkpoint, steering=steering, directory=d)
                    launch_intent["HARNESS_TASK_INPUT_KIND"] = kind
                if worker_wake is not None:
                    launch_intent['HARNESS_TASK_INPUT_KIND']='resume'
                if handoff_id:
                    launch_intent['HARNESS_TASK_INPUT_KIND'] = 'handoff:' + handoff_id
                answer = original
                if restart_run:
                    # No synthetic user instruction or attachment selection on restart.
                    text = json.dumps(recovered[:10], ensure_ascii=False) if recovered else ""
                else:
                    text = projects.prepare_turn(d, text, user_input=user_input and bool(answer)
                                                 and kind in {None, 'answer', 'answer_amend'},
                                                 answer_text=answer, display_text=display, recovered_writes=recovered,
                                                 attachment_ids=attachment_ids)
            except workbench.Problem as e:
                return e.status, {"error":e.message,"code":e.code}
            return _continue_unlocked(d, text, min_reads, min_chars, max_turns, images, ctx, crew, policy, execution_config,
                                      launch_intent=launch_intent, fresh_native=fresh_native)


def _continue_unlocked(d: Path, text: str, min_reads=None, min_chars=None,
              max_turns=None, images=None, ctx=None, crew: str = "l0", policy=None, execution_config=None, *,
              launch_intent=None, fresh_native=False) -> tuple[int, dict]:
    """在已有会话里接着说一句。历史原样接上，末尾追加这条。

    ★ 为什么不复用 _start：_start 会新建目录、写新的 task.md、重定产物路径 ——
      那是"开一轮新活"。而这里只是"接着聊"，契约、判据、产物都不该变。
      两者混成一个接口，迟早有天要区分，那时候已经分不开了。
    """
    # ★ 空会话（刚点「新对话」建出来的）还没有存档 —— 这时候 --resume 会被拒，
    #   这句话就是它的第一轮任务。判据只有一个：有没有 session.json。
    # ★ 判据是"有没有可续的消息"，不是"有没有 session.json"。
    #   实测踩到：开工前采访（needs_human）退出时 session.json 已经写出来了，
    #   但 msgs 是空的 —— 于是用户回答那句话走了 --resume，被"没有存档的消息"拒掉，
    #   界面表现为"说完没反应"。
    from loop.session import ensure_event_capacity
    try:
        ensure_event_capacity(d)
    except RuntimeError as error:
        return 409, {"error": str(error), "code": "history_capacity"}
    _has_msgs = False
    try:
        if (d / "session.json").exists():
            _st0 = json.loads((d / "session.json").read_text(encoding="utf-8"))
            _has_msgs = bool(_st0.get("msgs"))
    except Exception:
        _has_msgs = False
    if not (_has_msgs or fresh_native):
        # ★★★ 先分清两种"还没有消息"的情况（2026-10-27 用户报「我的输出它直接读不到了，
        #   怎么输入都为空」）：
        #   ① **点「新对话」建出来的空会话**：task.md 里只有一个换行。
        #      用户这句话**就是这一轮的任务书**。
        #   ② **采访之后的回答**：task.md 里已经有原任务书，不能覆盖
        #      （覆盖它等于把原任务冲掉 —— 用户实测过"回答覆盖任务正文"）。
        _t0 = ""
        try:
            _t0 = (d / "task.md").read_text(encoding="utf-8").strip()
        except OSError:
            _t0 = ""
        if not _t0:
            # ① 这句话就是任务书本身。**必须写进 task.md**：
            #   下面启动 run-task 时只传 `--task task.md`，如果这里还把它塞进
            #   interview.json 的 answer，那一轮读到的任务就是空的 ——
            #   契约会回头问「这次要做什么」，而人**刚刚才说过**。
            #   界面上看就是"输入被吞了"，其实是送错了地方。
            try:
                _files, _note = _save_images(d, images)
                (d / "task.md").write_text(text + (_note or "") + "\n", encoding="utf-8", newline="\n")
            except OSError as e:
                return 500, {"error": "任务书写不进去：%s" % e}
        else:
            # ② 采访之后的第一句回答。**不能覆盖 task.md** ——
            #   task.md 是人写的原始任务书，覆盖它等于把原任务冲掉
            #   （用户实测：interview.json 里 questions 还在、answer 是空串，
            #    而 task.md 变成了那三行回答，"回答覆盖任务正文"说的就是这个）。
            #   ⇒ 回答写进 interview.json 的 answer 字段；run-task 开工前会读它
            #     （见 _interview_recall），拼在任务书后面一起给模型。
            try:
                _iw = d / "interview.json"
                _ob = json.loads(_iw.read_text(encoding="utf-8")) if _iw.exists() else {}
                if not isinstance(_ob, dict):
                    _ob = {}
                _ob["answer"] = text
                _files, _note = _save_images(d, images)
                if _note:
                    _ob["answer"] = text + _note
                _iw.write_text(json.dumps(_ob, ensure_ascii=False, indent=2),
                               encoding="utf-8")
            except Exception:
                # 写不进备忘也不能丢这句话：退回到"追加到任务书末尾"，**不覆盖**
                try:
                    with (d / "task.md").open("a", encoding="utf-8") as f:
                        f.write("\n\n补充：%s\n" % text)
                except OSError:
                    pass
        args = core_command("run-task.py", "--task", str(d / "task.md"),
                "--out", str(d / "out.md"), "--session", str(d), "--policy", (policy or POLICY),
                "--trace", str(d / "trace.jsonl"))
        if execution_config is not None:
            args += ['--execution-config', json.dumps(execution_config)]
        # Blank sessions have no session.json yet; honor the registered cwd on
        # their first turn, exactly as on subsequent --resume turns.
        from loop import workbench
        args += ["--cwd", workbench.recorded_directory(d, _self_mod())]
        if min_reads is not None:
            args += ["--min-reads", str(int(min_reads))]
        if min_chars is not None:
            args += ["--min-chars", str(int(min_chars))]
        if max_turns is not None:
            args += ["--max-turns", str(int(max_turns))]
        # ★ 上下文档位由界面拖动条决定（300K / 600K / 1M，2026-10-28）：
        #   不传它，run-task 会去问接口拿真实窗口 —— 那条路会让拖动条变成摆设。
        if ctx:
            args += ["--ctx", str(int(ctx))]
        process, run_id = _spawn_conversation(d, args, policy or POLICY, launch_intent)
        return 200, {"session": d.name, "pid": process.pid, "fresh": True, "runId": run_id}

    # ★ 图片先落盘，再把路径附进这句话 —— 只在**这一次**的任务里带，不写进 task.md。
    _files, _note = _save_images(d, images)
    if _note:
        text = text + _note

    args = core_command("run-task.py", "--resume", str(d), "--say-stdin") + [
            "--out", str(d / "out.md"), "--policy", (policy or POLICY),
            # ★ 接着说也要写轨迹：不写的话这一轮的 trace 是空的，
            #   本我又会退回它自己的默认文件（别人的旧轨迹）。
            "--trace", str(d / "trace.jsonl")]
    if execution_config is not None:
        args += ['--execution-config', json.dumps(execution_config)]
    # 轮数上限和判据门槛跟新会话一样可控 —— 否则"接着说一句"又会跑满 20 轮
    if min_reads is not None:
        args += ["--min-reads", str(int(min_reads))]
    if min_chars is not None:
        args += ["--min-chars", str(int(min_chars))]
    if max_turns is not None:
        args += ["--max-turns", str(int(max_turns))]
    # ★ 上下文档位由界面拖动条决定（300K / 600K / 1M，2026-10-28）：
    #   不传它，run-task 会去问接口拿真实窗口 —— 那条路会让拖动条变成摆设。
    if ctx:
        args += ["--ctx", str(int(ctx))]
    # Windows 命令行长度包含引号转义。把拼好的本轮输入交给子进程读，
    # 用临时文件作标准输入，启动线程无需等子进程读完长正文。
    with tempfile.TemporaryFile() as followup:
        followup.write(text.encode("utf-8"))
        followup.seek(0)
        process, run_id = _spawn_conversation(d, args, policy or POLICY, launch_intent, stdin=followup)
    return 200, {"session": d.name, "pid": process.pid, "continued": True, "runId": run_id}


# ★ 凭据的**写入口只有一个**：`loop/models.py`（写 `models.json`）。
#   原来这里还有一套「界面直接改 credentials.env」的读写实现（`_creds_write` 等），
#   而档案制的优先级高于那个文件 —— 于是"在旧面板里改了一处，跑起来没变化"。
#   那正是这个仓库反复踩的那种坑：两条路都能写，只有一条能生效。
#   ⇒ 2026-10-26 删掉。`credentials.env` 现在**只读不写**（provider 还认它，作最后兜底），
#     要改模型请走界面「档案」或 `python -c` 直接编辑那个文件（然后**不要**再选着档案）。
class H(BaseHTTPRequestHandler):
    server_version = "harness/0.1"

    def _cors(self):
        # CORS 仅用于 file:// 界面读取响应体；真正边界是下面的鉴权令牌。
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Harness-Token, Authorization, X-Request-ID, X-Harness-Client-Version, Range, Last-Event-ID")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, PUT, DELETE, OPTIONS")

    def _key(self) -> str:
        """请求里带的钥匙。支持两种写法（curl 用前者更省事）。"""
        t = (self.headers.get("X-Harness-Token") or "").strip()
        if t:
            return t
        a = (self.headers.get("Authorization") or "").strip()
        if a.lower().startswith("bearer "):
            return a[7:].strip()
        return ""

    # 受控工具桥、桌面根钥匙与分层作用域令牌统一在此验证身份。
    def _authed(self) -> bool:
        self._principal = None
        req_path = urllib.parse.urlparse(self.path).path.rstrip("/")
        internal = SA.authorize_internal_route(self, req_path, _self_mod())
        if internal is not None:
            return internal
        import hmac
        got, want = self._key(), TOKEN
        if not want or not got:
            return False
        if hmac.compare_digest(got, want):
            self._principal = SA.root_principal()
            return True
        self._principal = SA.authenticate_token(got, want, data_root=P.data_root())
        return self._principal is not None

    def _check_scope(self, path: str, q=None, body=None) -> bool:
        denied = SA.authorize_request(getattr(self, "_principal", None), self.command, path, query=q, body=body, data_root=P.data_root())
        if denied is not None:
            self._json(denied[1], denied[0])
            return False
        return True

    def _deny(self):
        """401。故意不回"钥匙错了"还是"没带钥匙"—— 那是给猜的人送信息。"""
        return self._json({
            "error": "这个接口要钥匙。界面从应用里打开就有；"
                     "命令行用 `python bin/server.py --token` 看这把钥匙，"
                     "然后带 header `X-Harness-Token`。",
            "auth": True}, 401)

    # 先落账，再往 HTTP 连接写字节。连接中断时，客户端仍可用原请求编号查结果。
    # humanActionId 关联服务登记的人工动作，request_id 沿用调用方的 X-Request-ID。
    def _record_response_receipts(self, obj, code):
        human_id = getattr(self,"_human_action_id",None)
        if human_id:
            from loop import human_actions
            try:
                human_actions.finish(human_id,code,obj)
                obj=dict(obj,humanActionId=human_id)
            except Exception:
                obj=dict(state="unknown",humanActionId=human_id,error="操作回执留底未确认，请核对实际产出；系统不会自动重放")
                code=202
            self._human_action_id=None
        request_id = getattr(self, "_operation_id", None)
        if request_id:
            obj = dict(obj, request_id=request_id)
            OPS.finish(ROOT, request_id, code, obj, "unknown" if code == 202 and obj.get("state") == "unknown" else None)
            self._operation_id = None
        return obj, code

    def _json(self, obj, code: int = 200):
        obj, code = self._record_response_receipts(obj, code)
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # ★ 客户端先走了（界面关掉、探针跑完），这不是错误。
            #   不接住的话每关一次窗口就吐一整段 traceback ——
            #   而"日志里天天有红字"会让真正的故障淹在里面（这一条今天就在噪音里泡过）。
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_DELETE(self):
        self._operation_id = None
        self._human_action_id = None
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path.rstrip("/")
        if not self._authed():
            self.close_connection = True
            return self._deny()
        if not self._check_scope(path, q):
            return
        if _is_shutting_down(getattr(self, "server", None)):
            self.close_connection = True
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新请求"}, 503)
        if SA.dispatch_delete(self, path, q, P.data_root()):
            return
        if path == "/api/v2/events/callbacks" or path.startswith("/api/v2/events/callbacks/"):
            return self._delete_event_callback(path, q)
        hc_match = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/host-context", path)
        if hc_match:
            return self._delete_host_context(hc_match.group(1))
        if path == "/api/v2/host/mcp-servers" or path.startswith("/api/v2/host/mcp-servers/"):
            from loop import workbench
            code, result = workbench.handle("DELETE", path, q, {}, _self_mod())
            return self._json(result, code)
        if path.startswith("/api/"):
            return self._json({"error": "不支持该路径的 DELETE 请求"}, 405)
        return self._json({"error": "没有这个接口"}, 404)

    def do_PUT(self):
        self._operation_id = None
        self._human_action_id = None
        u = urllib.parse.urlparse(self.path)
        path = u.path.rstrip("/")
        if not self._authed():
            self.close_connection = True
            return self._deny()
        if not self._check_scope(path, urllib.parse.parse_qs(u.query)):
            return
        if _is_shutting_down(getattr(self, "server", None)):
            self.close_connection = True
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新请求"}, 503)
        hc_match = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/host-context", path)
        if hc_match:
            body, error_response = self._read_json_body(path, allow_list=True)
            if body is None:
                return error_response
            return self._put_host_context(hc_match.group(1), body)
        if path.startswith("/api/"):
            return self._json({"error": "不支持该路径的 PUT 请求"}, 405)
        return self._json({"error": "没有这个接口"}, 404)

    def _inject_media_stream_url(self, code: int, result):
        if (
            code == 200
            and isinstance(result, dict)
            and isinstance(result.get("streamPath"), str)
            and result["streamPath"].startswith("/api/v2/media/stream/")
            and not result.get("streamUrl")
        ):
            srv = getattr(self, "server", None)
            port = getattr(srv, "server_port", None)
            if not port and srv is not None and getattr(srv, "server_address", None):
                port = srv.server_address[1]
            if port:
                result = dict(
                    result,
                    streamUrl="http://127.0.0.1:%d%s" % (int(port), result["streamPath"]),
                )
        return result

    _EPHEMERAL_VIDEO_TICKET_RE = re.compile(
        r"^/api/v2/(?:workroom/linked-file/video-ticket"
        r"|conversations/threads/[^/]+/artifacts/[^/]+/versions/[^/]+/video-ticket)$"
    )

    @classmethod
    def _is_ephemeral_video_ticket_route(cls, path: str) -> bool:
        return bool(cls._EPHEMERAL_VIDEO_TICKET_RE.fullmatch(path or ""))

    def _maybe_revoke_media_stream(self, path: str, body) -> None:
        m = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/(delete|archive|scope|permissions)", path)
        if not m:
            m = re.fullmatch(r"/api/v2/workspaces/[^/]+/threads/([^/]+)/(archive)", path)
        if m:
            cid, action = m.group(1), m.group(2)
            if action == "archive" and isinstance(body, dict) and body.get("archived") is False:
                return
            try:
                from loop import media_stream
                media_stream.revoke_conversation(cid)
            except Exception:
                pass
            return
        pm = re.fullmatch(r"/api/v2/projects/([^/]+)/resources/([^/]+)/permission", path)
        if pm:
            pid, rid = pm.group(1), pm.group(2)
            if isinstance(body, dict) and (
                body.get("permission") == "none"
                or body.get("write") is False
                or body.get("execute") is False
            ):
                try:
                    from loop import media_stream
                    media_stream.revoke_resource(pid, rid)
                except Exception:
                    pass
            return
        proj_m = re.fullmatch(r"/api/v2/projects/([^/]+)/(delete|visibility)", path)
        if proj_m:
            pid, action = proj_m.group(1), proj_m.group(2)
            if action == "delete" or (isinstance(body, dict) and body.get("removed") is True):
                try:
                    from loop import media_stream
                    media_stream.revoke_project(pid)
                except Exception:
                    pass

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        from loop import media_stream
        ticket = media_stream.match_stream_ticket(u.path)
        if ticket is not None:
            return media_stream.serve_stream(self, ticket, head_only=True)
        if not self._authed():
            code = 401
        else:
            denied = SA.authorize_request(getattr(self, "_principal", None), "HEAD", u.path.rstrip("/"), query=urllib.parse.parse_qs(u.query), data_root=P.data_root())
            code = denied[0] if denied is not None else 404
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    # 读取会话和工作间事实；API 路径确定应交给的状态或历史模块。
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        from loop import media_stream
        stream_ticket = media_stream.match_stream_ticket(u.path)
        if stream_ticket is not None:
            return media_stream.serve_stream(self, stream_ticket, head_only=False)
        path = u.path.rstrip("/")

        # ★ 白名单只有**一个**：`GET /api/health`（不带 full）—— 外壳靠它判断"服务起没起"，
        #   而那一刻它还没读到钥匙。其余一律先要钥匙，**默认拒绝**。
        #   写成"先放行唯一一个、其余默认拒"而不是"列一堆要保护的接口"：
        #   后者只要有人新加一个接口忘了登记，它就是敞开的，而且没人会发现。
        if not (path == "/api/health" and "full" not in q):
            if not self._authed():
                return self._deny()
            if not self._check_scope(path, q):
                return

        if SA.dispatch_get(self, path, q, P.data_root(), _self_mod()):
            return
        if path == "/api/v2/events/stream":
            return self._get_outbound_event_stream(q)
        if path == "/api/v2/events/callbacks":
            return self._get_event_callbacks()
        if path.startswith("/api/v2/events/callbacks/"):
            return self._get_event_callback_one(path)
        if path == ONBOARDING_STATUS_ROUTE:
            return self._get_onboarding_status(q)
        hc_match = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/host-context", path)
        if hc_match:
            return self._get_host_context(hc_match.group(1))

        managed_skills = path == "/api/v2/skills" or path.startswith("/api/v2/skills/")
        managed_tools = path == "/api/v2/external-tools" or path.startswith("/api/v2/external-tools/")
        if managed_skills:
            path = "/api/skills" + path[len("/api/v2/skills"):]
        elif managed_tools:
            path = "/api/mcp" + path[len("/api/v2/external-tools"):]

        if path.startswith("/api/v2/"):
            from loop import workbench
            code, result = workbench.handle("GET", path, q, {}, _self_mod())
            return self._json(result, code)

        if path.startswith("/api/operations/"):
            return self._get_operation_receipt(path)

        if path == "/api/jobs" or path.startswith("/api/jobs/"):
            response = _job_history_response(path, q)
            if response is not None:
                code, result = response
                return self._json(result, code)
        if path == "/api/gflow/config":
            return self._json(_gflow_config())

        if path == "/api/models":
            return self._get_model_profiles()

        if path == "/api/context":
            return self._get_context_snapshot(q)

        if path == "/api/skills" or path.startswith("/api/skills/"):
            return self._get_skill_catalog(path, q, managed_skills)

        if path == "/api/sessions" or path.startswith("/api/sessions/"):
            return self._get_session_history(path, q)

        if path == "/api/commands" or path.startswith("/api/commands/"):
            return self._get_slash_command(path)

        if path == "/api/mcp" or (path.startswith("/api/mcp/") and path.endswith("/probe")):
            return self._get_external_tools(path, managed_tools)

        if path == "/api/health":
            return self._get_health(q)
        if path == "/api/state":
            return self._json(_state())
        if path == "/api/probe":
            return self._get_judge_probe(q)

        if path == "/api/memory":
            return self._get_legacy_memory()
        if path == "/api/grants":
            return self._get_grants()

        if path == "/api/facts":
            return self._get_legacy_facts(u.query)

        if path == "/api/habits":
            return self._get_legacy_habits()
        if path == "/api/config":
            return self._get_global_config()
        return self._json({"error": "没有这个接口"}, 404)

    def _get_health(self, q):
        # ★ 不带 full 的 health **只回"我在跑"**（2026-10-26 加鉴权时收窄的）：
        #   它是唯一免钥匙的接口，所以不能顺带把路径、数据根、目录结构一起吐出来 ——
        #   那等于用"要不要鉴权"换来一份侦察情报。
        if "full" not in q:
            return self._json({"ok": True, "time": int(time.time()), "auth": True})
        # ★ 带 full 才给两个根：打包后"写不进数据目录"是第一种故障，
        #   而它表现成"保存失败""会话列表空"，从界面完全看不出是路径问题。
        return self._json({"ok": True, "time": int(time.time()),
                           "paths": P.describe(), "instance": INSTANCE_ID,
                           "protocol": PROTOCOL.PROTOCOL_VERSION,
                           "agentFirstClient":2,
                           "activeRuns": _active_run_count(),
                           "dataFormat": __import__("loop.legacy_migration",fromlist=["format_state"]).format_state(),
                           "features": PROTOCOL.FEATURES,
                           "isolation": {"required": bool(ISO._cfg().get("require_container")),
                                         "scope": "per-command; Python/MCP may be ineligible"}})

    def _get_judge_probe(self, q):
        # 判据体检：造一个"什么都没做"的世界，看判据还绿不绿。
        # 同步跑（每条判据 4 次、单次上限 45 秒），整体封顶 240 秒 ——
        # 超过就报"太慢"，不能把界面卡死。
        _sid = (q.get("id") or [""])[0]
        _args = core_command("probe_judge.py", "--json")
        if _sid:
            _args += ["--dir", str(RUNS / _sid)]
        try:
            _pr = subprocess.run(_args, cwd=str(APP), capture_output=True,
                                 timeout=240,
                                 env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            _txt = (_pr.stdout or b"").decode("utf-8", "replace").strip()
            _obj = json.loads(_txt) if _txt.startswith("{") else {
                "error": "体检没输出", "raw": _txt[:300],
                "err": (_pr.stderr or b"").decode("utf-8", "replace")[:300]}
        except subprocess.TimeoutExpired:
            _obj = {"error": "体检超过 240 秒，这条判据太慢了"}
        except Exception as e:
            _obj = {"error": "%s: %s" % (type(e).__name__, e)}
        return self._json(_obj)

    def _post_diagnostics(self, body):
        # ★ 打一个诊断包（2026-10-26）。为什么要有这个接口，而不只是命令行：
        #   出问题时人正在看这一页，让他去开终端、找路径、记得加 --no-logs，
        #   等于把「自救」变成一道考试。这里只做一件事：**按默认参数打一个包，返回路径**。
        #   ★ 它不收任何路径参数 —— 收路径就等于开一个"把任意文件打进包里"的输入框。
        from loop import diagnose as _Dg
        _r = _Dg.build(with_logs=bool(body.get("logs", True)),
                       keep_dir=bool(body.get("dir", False)))
        return self._json(_r)

    def _get_context_snapshot(self, q):
        # ★ 上下文构成（2026-10-27）：**只读会话里那份快照**，不现算。
        #   现算等于第二套口径 —— 注入了没有、工具死了几个、MCP 连上没有，
        #   都要重新判断一遍，而只要有一处不同，面板显示的就不是真正发出去的那份。
        #   快照由 `loop` 在调模型之前写（`runs/<会话>/context.json`）。
        from loop import context as _CTX
        _sid = (q.get("session") or [""])[0]
        _base = ROOT / "runs"
        if _sid:
            # 会话 id 只当目录名用：不许带路径分隔符（否则顺着 `../` 读别处）
            if "/" in _sid or "\\" in _sid or ".." in _sid:
                return self._json({"ok": False, "why": "会话 id 不合法"}, 400)
            # ★ 两种落法都要试：`runs/<id>` 和 `runs/sessions/<id>`。
            #   只认第一种的话，命令行跑的会话在界面上永远"没有上下文" ——
            #   而它明明是有的，只是我们找错了地方。
            _d = _base / _sid
            if not _d.is_dir():
                _alt = _base / "sessions" / _sid
                if _alt.is_dir():
                    _d = _alt
        else:
            # 没给就取最近一次真跑过的（按会话目录的修改时间）。
            # ★ 会话有两种落法：`runs/<id>`（界面起的）和 `runs/sessions/<id>`
            #   （命令行走的）。只扫一层就永远看不到另一种 —— 这个错今天已经在
            #   备份清单和这里各出现一次，所以按"两层都扫"写，不按名字猜。
            _cands = []
            for _b in (_base, _base / "sessions"):
                try:
                    _items = list(_b.iterdir())
                except OSError:
                    continue
                for _x in _items:
                    if _x.is_dir() and not _x.name.startswith("_") \
                            and (_x / "context.json").exists():
                        _cands.append((_x.stat().st_mtime, _x))
            _d = sorted(_cands)[-1][1] if _cands else None
        if _d is None:
            return self._json({"ok": False, "why": "还没有会话跑过，暂时没有上下文可看"})
        _out = _CTX.read(_d)
        _out["session"] = _d.name
        return self._json(_out)

    def _get_session_history(self, path, q):
        if "/diff/" in path:
            # 读一次改动的 diff 全文（界面上点开那一行时拉取）。
            # ★ 全文不进事件流：一条 400 行的 diff 足以让 events.jsonl 涨几 MB，
            #   而人只在点开时才需要它。
            sid, _, fn = path[len("/api/sessions/"):].partition("/diff/")
            sid = urllib.parse.unquote(sid.strip("/"))
            fn = urllib.parse.unquote(fn.strip("/"))
            # ★ 只认我们自己写出来的文件名格式 —— 不校验的话
            #   `../../xxx` 就能顺着这个接口读到仓库外的东西。
            if not re.fullmatch(r"\d{4,}\.diff", fn or ""):
                return self._json({"error": "文件名不对：%s" % fn}, 400)
            d = ROOT / "runs" / sid / "diff" / fn
            if not d.is_file():
                return self._json({"error": "没有这份 diff：%s" % fn}, 404)
            return self._json({"ok": True, "text": d.read_text(
                encoding="utf-8", errors="replace")})

        if path == "/api/sessions":
            try:
                lim = max(1, min(int((q.get("limit") or ["50"])[0]), 200))
            except ValueError:
                lim = 50
            return self._json({"sessions": _sessions(lim)})

        rest = path[len("/api/sessions/"):].split("/")
        d = _resolve_sid(rest[0])
        if d is None:
            return self._json({"error": "没有这个会话"}, 404)
        if len(rest) == 2 and rest[1] == "runtime":
            runtime = RT.status(d)
            return self._json({"id": d.name, "running": _active_proc(d) is not None,
                "runtime": runtime, "status": "unknown" if runtime['state']=='unknown' else _tail_status(d/'events.jsonl'),
                "pending_unknown": (d/PENDING_CLAIMED).exists() and not (d/PENDING_RESULT).exists()})
        from loop import workbench
        if workbench.registry()["threads"].get(d.resolve().name, {}).get("projectless"):
            return self._json({"error": "此会话请从工作台读取记录", "code": "use_workbench"}, 404)
        if len(rest) == 2 and rest[1] == "events":
            try:
                after = int((q.get("after") or ["0"])[0])
            except ValueError:
                after = 0
            try:
                limit=max(0,min(1000,int((q.get("limit") or ["0"])[0])))
            except ValueError:
                return self._json({"error":"Invalid event limit"},400)
            rows=_events(d,after,limit+1 if limit else 0)
            more=bool(limit and len(rows)>limit)
            if more: rows=rows[:limit]
            return self._json({"events":rows,"has_more":more,
                               "next_after":max((r.get("seq",0) for r in rows),default=after)})
        if len(rest) == 2 and rest[1] == "summary":
            p = d / "summary.json"
            if not p.exists():
                return self._json({"error": "这一轮还没写索引"}, 404)
            return self._json(json.loads(p.read_text(encoding="utf-8")))
        if len(rest) == 2 and rest[1] == "live":
            # 思考草稿 + 正文流**一次给**（2026-10-27 前端优化）：
            #   原来前端每 120ms 发两个请求，跑起来就是 16 次/秒；
            #   合一个接口，一次拿两样。
            # ★ 而且**不截尾**（用户：不要在读取和输出上做限制）——
            #   原来 stream 只给末尾 4000 字，长回复的开头会在界面上直接消失。
            def _rd(name):
                p = d / name
                return (p.read_text(encoding="utf-8", errors="replace")
                        if p.exists() else "")
            return self._json({"think": _rd("think.txt"),
                               "stream": _rd("stream.txt")})
        if len(rest) == 2 and rest[1] == "stream":
            # 正在生成的正文（流式打字用）。和 think 同理：
            # 事件要整轮结束才写，靠这个文件才能边生成边出字。
            p = d / "stream.txt"
            if not p.exists():
                return self._json({"text": ""})
            return self._json(
                {"text": p.read_text(encoding="utf-8", errors="replace")})
        if len(rest) == 2 and rest[1] == "think":
            # ★ 正在进行的思考（实时草稿）。llm 事件要整轮结束才写，
            #   这个文件是"边想边落盘"，界面靠它让人看见过程。
            p = d / "think.txt"
            if not p.exists():
                return self._json({"text": ""})
            txt = p.read_text(encoding="utf-8", errors="replace")
            return self._json({"text": txt})
        # ── 子 agent 的过程（2026-10-26）──
        #    /api/sessions/<id>/sub/<n>          元信息 + 结论全文
        #    /api/sessions/<id>/sub/<n>/events   它自己的过程流
        #   ★ 为什么单独开一个接口、而不是把子事件塞进父的 events.jsonl：
        #     父流里放的是"结论"和"派了谁"，子流里是"它翻了哪些文件"。
        #     混在一起，父流会被三倍的过程噪音撑爆，而人真正要看的父流只有几行。
        if len(rest) >= 3 and rest[1] == "sub":
            no = rest[2]
            if not re.fullmatch(r"\d{1,4}", no):
                return self._json({"error": "子任务号不对"}, 400)
            sd = d / "sub" / no
            if not sd.is_dir():
                return self._json({"error": "没有这个子任务"}, 404)
            if len(rest) == 3:
                meta = {}
                mp = sd / "meta.json"
                if mp.exists():
                    try:
                        meta = json.loads(mp.read_text(encoding="utf-8"))
                    except Exception:
                        meta = {}
                res = ""
                rp = sd / "result.md"
                if rp.exists():
                    res = rp.read_text(encoding="utf-8", errors="replace")
                return self._json({"sub": int(no), "meta": meta, "result": res})
            if len(rest) == 4 and rest[3] == "events":
                try:
                    after = int((q.get("after") or ["0"])[0])
                except ValueError:
                    after = 0
                return self._json({"events": _events(sd, after)})
        if len(rest) == 2 and rest[1] == "log":
            # 子进程的原样输出。★ 界面在"一条事件都没有"的时候必须看它 ——
            # 那多半意味着 python 那边一启动就失败了，原因只在这里。
            p = d / "run.log"
            if not p.exists():
                return self._json({"log": ""})
            from loop.process_log import status
            with p.open("rb") as stream:
                stream.seek(max(0, p.stat().st_size - 16000))
                txt = stream.read(16000).decode("utf-8", "replace")
            capacity = status(p)
            notice = capacity.get("notice", "")
            return self._json({"log": (notice + "\n" if notice else "") + txt[-4000:], "size": p.stat().st_size, **capacity})

        return self._json({"error": "没有这个接口"}, 404)

    def _get_skill_catalog(self, path, q, managed_skills):
        if path == "/api/skills":
            # 技能清单（名字 + 一句用途 + 从哪来的）。正文不在这里 ——
            # 列表要给界面用，正文是模型按需 load_skill 取的。
            from loop import skills as _SK
            items = _SK.scan(ROOT)
            if managed_skills:
                for item in items:
                    try:
                        item["source"] = _SK.source_token(Path(item["dir"]) / _SK.SKILL_FILE)
                    except OSError:
                        item["source"] = None
            return self._json({"ok": True, "skills": items,
                               "roots": [{"level": lv, "dir": str(p)}
                                         for lv, p in _SK.roots(ROOT)]})

        # 看某个技能的正文（面板里点「看正文」用）。
        # ★ 只回这一个技能的，不顺手把全部正文都塞回来 —— 列表要轻。
        from loop import skills as _SK
        nm = urllib.parse.unquote(path[len("/api/skills/"):].strip("/"))
        expected = q.get("source", [None])[0] if managed_skills else None
        out = _SK.load(nm, ROOT, model=False, expected_source=expected)
        return self._json(out, 200 if out.get("ok") else 409 if out.get("code") == "skill_changed" else 404)

    def _get_external_tools(self, path, managed_tools):
        if path == "/api/mcp":
            # 外部工具（MCP）的配置概览。★ 这里**只读配置，不连接** ——
            #   面板一打开就去连所有 server 的话，一个卡住的 server 会让整页转圈；
            #   而"我配了哪些"这件事读文件就够。要真连，走下面的 /probe。
            from loop import mcp as _MCP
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
                    # ★ 把"要不要人点头"的**结论**直接给界面算出来，
                    #   而不是让前端再实现一遍那套三层优先 ——
                    #   两处各算一次，迟早一处漏掉（比如只认 allow 不认 approval_mode）。
                    "deny": list(cfg.get("deny") or []),
                    "allow": list(cfg.get("allow") or []),
                    "approval": str(cfg.get("default_tools_approval_mode") or "prompt"),
                    "budget": int(cfg.get("output_token_limit") or 8000),
                })
            return self._json({"ok": True, "servers": rows,
                               "config": str(_MCP._cfg_path())})

        # 真连一次，看它到底给了哪些工具、哪些会被 deny 掉。
        # ★ 这一步慢（要起进程或发请求），所以按需触发，不跟着列表一起做。
        from loop import mcp as _MCP
        from loop.evidence_redaction import redact
        nm = urllib.parse.unquote(
            path[len("/api/mcp/"):-len("/probe")].strip("/"))
        cfg = _MCP.load_config().get(nm)
        if not isinstance(cfg, dict):
            return self._json({"error": "没有这个服务器：%s" % nm}, 404)
        client = (_MCP.HttpClient(nm, cfg, ROOT) if cfg.get("url")
                  else _MCP.StdioClient(nm, cfg, ROOT))
        try:
            if not client.start():
                return self._json({"ok": False, "error": redact(client.err or "连不上")}, 502 if managed_tools else 200)
            client.err = ""
            tools = client.list_tools()
            if client.err:
                return self._json({"ok": False, "error": redact(client.err)}, 502 if managed_tools else 200)
        finally:
            client.close()
        out = []
        for t in tools:
            tn = str(t.get("name") or "").strip()
            if not tn:
                continue
            denied = _MCP._is_denied(tn, cfg)
            out.append({"name": tn,
                        "desc": str(t.get("description") or "")[:160],
                        "denied": denied,
                        "need_approval": False if denied else _MCP._need_approval(tn, cfg)})
        return self._json({"ok": True, "tools": out})

    # 先识别请求身份与受控入口，再分派工作间、会话和遗留操作；可追踪请求保留最终回执。
    def do_POST(self):
        self._operation_id = None
        self._human_action_id = None
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path.rstrip("/")
        # Authenticate and check route scope before reading any body.
        if not self._authed():
            self.close_connection = True
            return self._deny()
        if not self._check_scope(path, q):
            self.close_connection = True
            return
        if path == VOICE_TRANSCRIBE_ROUTE:
            if _is_shutting_down(getattr(self, "server", None)):
                self.close_connection = True
                return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新任务"}, 503)
            return self._post_voice_transcribe(q)
        body, error_response = self._read_post_body(path)
        if body is None:
            return error_response

        # 读请求体期间，Agent 工具能力或会话作用域需再次核对。
        if not self._authed():
            return self._deny()
        if not self._check_scope(path, q, body):
            return

        if _is_shutting_down(getattr(self, "server", None)) and path not in (
            "/api/v2/lifecycle",
            "/api/operations/reconcile",
            "/api/v2/cli-engines/warm-stop",
            "/api/v2/cli-engines/warm-status",
            "/api/v2/desktop/efficiency",
        ):
            self.close_connection = True
            if path == "/api/v2/cli-engines/warm-turn":
                return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新派发", "submitted": False, "safeFallback": False}, 503)
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新任务"}, 503)

        if SA.dispatch_post(self, path, q, body, P.data_root(), _self_mod()):
            return

        if path == "/api/v2/desktop/efficiency":
            background, revision = body.get("background"), body.get("revision")
            if type(background) is not bool or type(revision) is not int or revision < 1:
                return self._json({"error": "无效的桌面窗口状态"}, 400)
            _DESKTOP_EFFICIENCY.visibility(background, revision, _desktop_work_active)
            return self._json({"ok": True})

        if path == "/api/v2/events/callbacks":
            return self._post_event_callback(body)
        if path in (ONBOARDING_COMPLETE_ROUTE, ONBOARDING_STATUS_ROUTE):
            return self._post_onboarding_complete(body)

        legacy_stop = path.startswith("/api/sessions/") and path.endswith("/stop")
        if legacy_stop:
            try:
                PROTOCOL.validate_command(body)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        from loop import legacy_migration as _MIG, workbench as _WB
        from loop.human_actions import safe_stop
        if not safe_stop(path,body):
            try:
                _MIG.check_client(path,self.headers.get("X-Harness-Client-Version"))
            except _WB.Problem as error:
                return self._json({"ok":False,"code":error.code,"error":error.message},error.status)
        if path == "/api/jobs" or path.startswith("/api/jobs/"):
            return self._json({"code": "execution_retired", "error": "旧任务仅供查看，请在会话中建立持续委托"}, 410)
        if path == "/api/operations/reconcile":
            return self._post_operation_reconciliation(body)

        request_id = self.headers.get("X-Request-ID")
        if path == "/api/agent-tools":
            from loop import agent_gateway, workbench
            authorized_ident = agent_gateway.authorize(self.headers.get("X-Harness-Agent-Token"), _self_mod())
            try:
                agent_gateway.validate_call(authorized_ident, body, request_id or "")
            except workbench.Problem as error:
                return self._json({"ok":False,"code":error.code,"error":error.message}, error.status)
        if request_id and not self._is_ephemeral_video_ticket_route(path):
            claimed, response = self._claim_request_operation(path, body, request_id)
            if not claimed:
                return response

        # Replay an already accepted request above before rejecting new calls to these retired routes.
        if path == "/api/sessions" or re.fullmatch(
            r"/api/sessions/[^/]+/(say|interrupt|pin|rename|delete)", path
        ):
            return self._json({
                "code": "legacy_session_write_retired",
                "error": "旧会话写入口已停用，请使用 /api/v2/conversations/threads。旧记录可继续查看。",
            }, 410)

        if path == "/api/agent-tools":
            return self._post_agent_tools(body)

        if path == "/api/v2/cli-engines/mcp-call":
            from loop import cli_engines as _ce
            auth_ctx = getattr(self, "_mcp_auth", None) or _ce.authorize_mcp_token(
                self.headers.get("X-Modot-Mcp-Token") or ""
            )
            if auth_ctx is None:
                return self._deny()
            result = _ce.dispatch_mcp_call(auth_ctx, body if isinstance(body, dict) else {}, _self_mod())
            status = 200 if result.get("ok") else int(result.get("httpStatus") or 400)
            return self._json(result, status)

        if path == "/api/v2/cli-engines/warm-turn":
            from loop import agent_gateway as _ag_warm, cli_engines as _ce, cli_warm_pool as _cwp
            auth_ctx = getattr(self, "_mcp_auth", None) or _ce.authorize_mcp_token(
                self.headers.get("X-Modot-Mcp-Token") or ""
            )
            if auth_ctx is None or not isinstance(body, dict):
                return self._deny()
            conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
            if not conv_id:
                return self._json({"ok": False, "error": "missing_conversation_id", "submitted": False, "safeFallback": True}, 400)
            engine_id = str(body.get("engineId") or "agy").strip().lower()
            pool = _cwp.get_pool(engine_id)
            if pool is None:
                return self._json(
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
                return self._json(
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
                return self._json(
                    {"ok": False, "code": "dispatch_conflict", "error": str(exc), "submitted": False, "safeFallback": False},
                    409,
                )
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Modot-Dispatch-Id", rec.dispatch_id)
            self._cors()
            self.end_headers()
            self.close_connection = True
            try:
                for line in _cwp.DISPATCH_MANAGER.stream_dispatch(rec, from_seq=0, include_attach_header=False):
                    self.wfile.write((line + "\n").encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                # 执行层与传输层解耦：断流仅释放当前 HTTP 连接，不强杀后台派发，客户端可凭 dispatchId 续接或查询终态
                pass
            except Exception as exc:
                try:
                    err_line = json.dumps({"_modot_warm_end": True, "error": str(exc)[:600]}, ensure_ascii=False) + "\n"
                    self.wfile.write(err_line.encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    pass
            return None

        if path == "/api/v2/cli-engines/warm-attach":
            from loop import cli_engines as _ce, cli_warm_pool as _cwp
            auth_ctx = getattr(self, "_mcp_auth", None) or _ce.authorize_mcp_token(
                self.headers.get("X-Modot-Mcp-Token") or ""
            )
            if auth_ctx is None or not isinstance(body, dict):
                return self._deny()
            conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
            engine_id = str(body.get("engineId") or "").strip().lower()
            dispatch_id = str(body.get("dispatchId") or "").strip()
            try:
                from_seq = max(0, int(body.get("fromSeq") or 0))
            except (TypeError, ValueError):
                from_seq = 0
            rec = _cwp.DISPATCH_MANAGER.get_dispatch(dispatch_id, conversation_id=conv_id, engine_id=engine_id)
            if rec is None:
                return self._json({"ok": False, "found": False, "code": "dispatch_not_found"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Modot-Dispatch-Id", rec.dispatch_id)
            self._cors()
            self.end_headers()
            self.close_connection = True
            try:
                for line in _cwp.DISPATCH_MANAGER.stream_dispatch(rec, from_seq=from_seq, include_attach_header=True):
                    self.wfile.write((line + "\n").encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return None

        if path == "/api/v2/cli-engines/warm-status":
            from loop import cli_engines as _ce, cli_warm_pool as _cwp
            auth_ctx = getattr(self, "_mcp_auth", None) or _ce.authorize_mcp_token(
                self.headers.get("X-Modot-Mcp-Token") or ""
            )
            if auth_ctx is None or not isinstance(body, dict):
                return self._deny()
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
                return self._json({"ok": False, "found": False, "code": "dispatch_not_found"}, 404)
            return self._json(snap, 200)

        if path == "/api/v2/cli-engines/warm-stop":
            from loop import cli_engines as _ce, cli_warm_pool as _cwp
            auth_ctx = getattr(self, "_mcp_auth", None) or _ce.authorize_mcp_token(
                self.headers.get("X-Modot-Mcp-Token") or ""
            )
            if auth_ctx is None:
                return self._deny()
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
            return self._json({"ok": True, **stop_res}, 200)

        if not path.startswith("/api/v2/"):
            from loop import human_actions
            try:
                self._human_action_id=human_actions.begin(path,body)
            except Exception:
                if not safe_stop(path,body):
                    return self._json({"error":"人工操作留底不可用，尚未开始新操作"},503)
        if path.startswith("/api/v2/") and path not in (SKILL_INSTALL_ROUTE, SKILL_REMOVE_ROUTE):
            from loop import workbench
            q = (
                urllib.parse.parse_qs(u.query)
                if (path == "/api/v2/host/mcp-servers" or path.startswith("/api/v2/host/mcp-servers/"))
                else {}
            )
            code, result = workbench.handle("POST", path, q, body, _self_mod())
            result = self._inject_media_stream_url(code, result)
            if code == 200:
                self._maybe_revoke_media_stream(path, body)
                self._emit_post_lifecycle_event(path, body, code, result)
                if isinstance(result, dict) and result.get("serverShuttingDown"):
                    self.close_connection = True
            return self._json(result, code)

        pending_match = re.fullmatch(r"/api/sessions/([A-Za-z0-9._-]+)/pending/resolve", path)
        if pending_match:
            return self._post_legacy_pending_resolution(pending_match.group(1), body)

        if path == "/api/gflow/config":
            code, out = _gflow_config_save(body)
            return self._json(out, code)

        apply_match = re.fullmatch(r"/api/sessions/([^/]+)/sub/(\d{1,4})/apply", path)
        if apply_match:
            return self._post_legacy_child_apply(apply_match.group(1), apply_match.group(2))

        if path == "/api/rules/exception/revoke":
            return self._post_rule_exception_revoke(body)

        if path == "/api/habits" or path.startswith("/api/habits/"):
            result = self._post_legacy_habits(path, body)
            if result is not None:
                return self._json(result)

        steer_match = re.fullmatch(r"/api/sessions/([^/]+)/sub/(\d{1,4})/steer", path)
        if steer_match:
            return self._post_legacy_child_steer(steer_match.group(1), steer_match.group(2), body)

        if legacy_stop:
            return self._post_legacy_stop(path, body)

        if path in ("/api/skills/install", SKILL_INSTALL_ROUTE):
            return self._post_skill_install(body)

        if path == "/api/commands/expand":
            return self._post_slash_command_expand(body)

        if path in ("/api/skills/remove", SKILL_REMOVE_ROUTE):
            return self._post_skill_remove(path, body)

        if path == "/api/diagnose":
            return self._post_diagnostics(body)

        if path == "/api/grants":
            return self._post_grant_decision(body)

        if path in ("/api/facts/drop", "/api/facts/edit", "/api/facts/prune"):
            return self._post_legacy_facts(path, body)

        if path == "/api/memory/revert":
            return self._post_legacy_memory_revert(body)

        if path == "/api/policy":
            return self._post_legacy_policy(body)

        if path == "/api/models":
            return self._post_model_profiles(body)

        return self._json({"error": "没有这个接口"}, 404)

    def _read_post_body(self, path):
        """Read a JSON object or send the error and return its response."""
        return self._read_json_body(path, allow_list=False)

    def _read_json_body(self, path, *, allow_list: bool = False):
        """Read a bounded JSON object (or array when allow_list=True) with socket read timeout."""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return None, self._json({"error": "Transfer-Encoding is not supported"}, 400)
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if len(lengths) > 1:
                raise ValueError("duplicate Content-Length")
            n = int(lengths[0]) if lengths else 0
            if n < 0:
                raise ValueError("negative Content-Length")
        except ValueError:
            self.close_connection = True
            return None, self._json({"error": "Invalid Content-Length"}, 400)
        maximum_body = SKILL_ARCHIVE_JSON_LIMIT if path == SKILL_INSTALL_ROUTE else 32 * 1024 * 1024
        if n > maximum_body:
            self.close_connection = True
            message = "技能压缩包超过 30 MiB" if path == SKILL_INSTALL_ROUTE else "Request body exceeds 32 MiB"
            return None, self._json({"error": message}, 413)
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(15)
            raw = self.rfile.read(n) if n else b""
            if len(raw) != n:
                raise ValueError("incomplete request body")
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            if not isinstance(body, (dict, list) if allow_list else dict):
                raise ValueError("JSON object required")
        except (TimeoutError, OSError):
            self.close_connection = True
            return None, self._json({"error": "Request body read timed out"}, 408)
        except (ValueError, UnicodeError):
            self.close_connection = True
            return None, self._json({"error": "Invalid JSON request body"}, 400)
        finally:
            self.connection.settimeout(previous_timeout)
        return body, None

    def _get_outbound_event_stream(self, q):
        if _is_shutting_down(getattr(self, "server", None)):
            self.close_connection = True
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新连接"}, 503)
        header_last_id = (self.headers.get("Last-Event-ID") or "").strip()
        query_last_id = (q.get("lastEventId") or [""])[0].strip()
        raw_last_id = header_last_id if header_last_id else (query_last_id if query_last_id else None)
        session_id = (q.get("sessionId") or [""])[0].strip() or None
        raw_types = q.get("types")
        keepalive_sec = OE.DEFAULT_SSE_KEEPALIVE_SEC
        raw_ka = (q.get("keepalive") or [""])[0].strip()
        if raw_ka:
            try:
                keepalive_sec = max(0.1, min(60.0, float(raw_ka)))
            except ValueError:
                return self._json({"ok": False, "code": "invalid_keepalive", "error": "keepalive 必须是数字"}, 400)
        try:
            sub = OE.get_event_bus().subscribe(
                last_event_id=raw_last_id,
                session_id=session_id,
                types=raw_types,
            )
        except OE.OutboundEventError as exc:
            return self._json(
                {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
                exc.status,
            )
        with sub:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self._cors()
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return None
            next_keepalive = time.monotonic() + keepalive_sec
            try:
                while True:
                    if _is_shutting_down(getattr(self, "server", None)):
                        break
                    now = time.monotonic()
                    wait_slice = min(0.1, max(0.01, next_keepalive - now))
                    kind, ev = sub.next(timeout=wait_slice)
                    if kind == "event" and ev is not None:
                        self.wfile.write(OE.format_sse_event(ev))
                        self.wfile.flush()
                        next_keepalive = time.monotonic() + keepalive_sec
                        continue
                    if kind == "closed":
                        break
                    if _is_shutting_down(getattr(self, "server", None)):
                        break
                    if _peer_disconnected(getattr(self, "connection", None)):
                        break
                    try:
                        OE.poll_pending_approvals(P.data_root())
                    except Exception:
                        pass
                    if time.monotonic() >= next_keepalive:
                        self.wfile.write(OE.format_sse_keepalive())
                        self.wfile.flush()
                        next_keepalive = time.monotonic() + keepalive_sec
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
        return None

    def _get_event_callbacks(self):
        return self._json({"ok": True, "callbacks": OE.list_callbacks()}, 200)

    def _get_event_callback_one(self, path):
        cid = urllib.parse.unquote(path[len("/api/v2/events/callbacks/"):].strip("/"))
        if not cid or "/" in cid:
            return self._json({"ok": False, "code": "not_found", "error": "没有这个回调接口"}, 404)
        cb = OE.get_event_bus().get_callback(cid)
        if cb is None:
            return self._json({"ok": False, "code": "not_found", "error": "未找到该事件回调"}, 404)
        return self._json({"ok": True, "callback": cb}, 200)

    def _post_event_callback(self, body):
        url = body.get("url") if "url" in body else body.get("callbackUrl")
        try:
            cb = OE.register_callback(
                url,
                types=body.get("types"),
                session_id=body.get("sessionId"),
                secret=body.get("secret"),
                callback_id=body.get("id"),
            )
        except OE.OutboundEventError as exc:
            return self._json(
                {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
                exc.status,
            )
        return self._json({"ok": True, "callback": cb}, 201)

    def _delete_event_callback(self, path, q):
        if path == "/api/v2/events/callbacks":
            cid = (q.get("id") or [""])[0].strip()
        else:
            cid = urllib.parse.unquote(path[len("/api/v2/events/callbacks/"):].strip("/"))
        if not cid or "/" in cid:
            return self._json(
                {"ok": False, "code": "invalid_callback", "errorCode": "invalid_callback", "error": "缺少有效的回调 ID"},
                400,
            )
        if not OE.delete_callback(cid):
            return self._json({"ok": False, "code": "not_found", "error": "未找到该事件回调"}, 404)
        return self._json({"ok": True, "deleted": True, "id": cid}, 200)

    def _get_host_context(self, raw_sid):
        sid = urllib.parse.unquote(raw_sid)
        try:
            slot = OE.get_host_context(sid, data_root=P.data_root())
        except OE.OutboundEventError as exc:
            return self._json(
                {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
                exc.status,
            )
        return self._json({"ok": True, **slot}, 200)

    def _put_host_context(self, raw_sid, body):
        sid = urllib.parse.unquote(raw_sid)
        try:
            slot = OE.set_host_context(sid, body, data_root=P.data_root(), emit_event=True)
        except OE.OutboundEventError as exc:
            return self._json(
                {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
                exc.status,
            )
        return self._json({"ok": True, **slot}, 200)

    def _delete_host_context(self, raw_sid):
        sid = urllib.parse.unquote(raw_sid)
        try:
            slot = OE.clear_host_context(sid, data_root=P.data_root(), emit_event=True)
        except OE.OutboundEventError as exc:
            return self._json(
                {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
                exc.status,
            )
        return self._json({"ok": True, **slot}, 200)

    def _read_bounded_raw_body(self, max_bytes: int, too_large_message: str) -> tuple[bytes | None, object]:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return None, self._json(
                {"ok": False, "code": "unsupported_transfer_encoding", "errorCode": "unsupported_transfer_encoding", "error": "Transfer-Encoding is not supported"},
                400,
            )
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if len(lengths) > 1:
                raise ValueError("duplicate Content-Length")
            n = int(lengths[0]) if lengths else 0
            if n < 0:
                raise ValueError("negative Content-Length")
        except ValueError:
            self.close_connection = True
            return None, self._json(
                {"ok": False, "code": "invalid_content_length", "errorCode": "invalid_content_length", "error": "Invalid Content-Length"},
                400,
            )
        if n > max_bytes:
            self.close_connection = True
            return None, self._json(
                {"ok": False, "code": "audio_too_large", "errorCode": "audio_too_large", "error": too_large_message},
                413,
            )
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(20)
            raw = self.rfile.read(n) if n else b""
            if len(raw) != n:
                raise ValueError("incomplete request body")
        except (TimeoutError, OSError):
            self.close_connection = True
            return None, self._json(
                {"ok": False, "code": "request_timeout", "errorCode": "request_timeout", "error": "Request body read timed out"},
                408,
            )
        except ValueError:
            self.close_connection = True
            return None, self._json(
                {"ok": False, "code": "invalid_request", "errorCode": "invalid_request", "error": "Incomplete request body"},
                400,
            )
        finally:
            self.connection.settimeout(previous_timeout)
        return raw, None

    def _post_voice_transcribe(self, q):
        content_type = (self.headers.get("Content-Type") or "application/json").strip()
        ct_lower = content_type.split(";", 1)[0].strip().lower()
        language = (q.get("language") or [self.headers.get("X-Audio-Language") or ""])[0]
        mime_type = self.headers.get("X-Audio-Mime-Type") or "audio/webm"
        audio_bytes = b""

        if ct_lower == "application/json" or ct_lower == "":
            raw, err_resp = self._read_bounded_raw_body(
                VOICE_TRANSCRIBE_JSON_LIMIT,
                "音频体积超过 16 MiB 上限。",
            )
            if raw is None:
                return err_resp
            try:
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                if not isinstance(body, dict):
                    raise ValueError("JSON object required")
            except (ValueError, UnicodeError):
                return self._json(
                    {"ok": False, "code": "invalid_request", "errorCode": "invalid_request", "error": "请求体必须是合法 JSON 对象。"},
                    400,
                )
            b64_raw = body.get("audioBase64")
            if not isinstance(b64_raw, str) or not b64_raw.strip():
                return self._json(
                    {"ok": False, "code": "missing_audio", "errorCode": "missing_audio", "error": "缺少 audioBase64 音频字段。"},
                    400,
                )
            b64_clean = b64_raw.strip()
            if b64_clean.startswith("data:"):
                header, sep, payload_part = b64_clean.partition(",")
                if not sep or ";base64" not in header.lower():
                    return self._json(
                        {"ok": False, "code": "invalid_audio_base64", "errorCode": "invalid_audio_base64", "error": "无效的音频 data URL。"},
                        400,
                    )
                if not body.get("mimeType"):
                    mime_match = header[5:].split(";", 1)[0].strip()
                    if mime_match:
                        mime_type = mime_match
                b64_clean = payload_part.strip()
            b64_compact = re.sub(r"\s+", "", b64_clean)
            if not b64_compact:
                return self._json(
                    {"ok": False, "code": "empty_audio", "errorCode": "empty_audio", "error": "未收到有效音频数据。"},
                    400,
                )
            # Fast bound check before decoding huge base64 strings
            if len(b64_compact) > 4 * ((VOICE_AUDIO_MAX_BYTES + 2) // 3) + 16:
                return self._json(
                    {"ok": False, "code": "audio_too_large", "errorCode": "audio_too_large", "error": "音频体积超过 16 MiB 上限。"},
                    413,
                )
            try:
                audio_bytes = base64.b64decode(b64_compact, validate=True)
            except Exception:
                return self._json(
                    {"ok": False, "code": "invalid_audio_base64", "errorCode": "invalid_audio_base64", "error": "音频 Base64 编码无效。"},
                    400,
                )
            if isinstance(body.get("mimeType"), str) and body["mimeType"].strip():
                mime_type = body["mimeType"].strip()
            if isinstance(body.get("language"), str) and body["language"].strip():
                language = body["language"].strip()
        elif ct_lower == "multipart/form-data":
            raw, err_resp = self._read_bounded_raw_body(
                VOICE_TRANSCRIBE_MULTIPART_LIMIT,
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
                    elif field_name in ("mimetype", "mime_type"):
                        mime_type = payload.decode("utf-8", "replace").strip() or mime_type
            except Exception:
                return self._json(
                    {"ok": False, "code": "invalid_multipart", "errorCode": "invalid_multipart", "error": "无法解析 multipart 音频请求。"},
                    400,
                )
        elif ct_lower.startswith("audio/") or ct_lower in ("video/webm", "application/octet-stream"):
            raw, err_resp = self._read_bounded_raw_body(
                VOICE_AUDIO_MAX_BYTES,
                "音频体积超过 16 MiB 上限。",
            )
            if raw is None:
                return err_resp
            audio_bytes = raw
            if ct_lower != "application/octet-stream":
                mime_type = content_type
        else:
            return self._json(
                {"ok": False, "code": "unsupported_media_type", "errorCode": "unsupported_media_type", "error": "不支持的音频请求 Content-Type。"},
                415,
            )

        code, result = _voice_transcribe_bytes(
            audio_bytes,
            mime_type=mime_type,
            language=language,
        )
        return self._json(result, code)

    def _get_onboarding_status(self, q):
        refresh = (q.get("refresh") or ["0"])[0].strip().lower() in ("1", "true", "yes")
        return self._json(_build_onboarding_status(refresh=refresh), 200)

    def _post_onboarding_complete(self, body):
        code, result = _save_onboarding_complete(body)
        return self._json(result, code)

    def _emit_post_lifecycle_event(self, path, body, code, result):
        if code != 200:
            return
        try:
            perm_m = re.fullmatch(r"/api/v2/permissions/(?:requests/([^/]+)/decide|([^/]+))", path)
            if perm_m and isinstance(body, dict) and body.get("decision"):
                req_id = urllib.parse.unquote(perm_m.group(1) or perm_m.group(2))
                row = {}
                try:
                    from loop import permissions as _perm_ev
                    with _perm_ev.database() as db:
                        found = db.execute("SELECT data FROM requests WHERE id=?", (req_id,)).fetchone()
                        if found:
                            row = json.loads(found[0])
                except Exception:
                    row = {}
                OE.mark_approval_seen(req_id)
                _emit_outbound_event(
                    "approval.decided",
                    session_id=row.get("sessionId"),
                    run_id=row.get("runId"),
                    payload={
                        "requestId": req_id,
                        "decision": body.get("decision"),
                        "state": row.get("state") or body.get("decision"),
                        "reviewer": row.get("reviewer") or "human",
                    },
                )
                return
            art_m = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/artifacts", path)
            if art_m and isinstance(result, dict) and result.get("id"):
                ver = result.get("version") if isinstance(result.get("version"), dict) else {}
                src = ver.get("source") if isinstance(ver.get("source"), dict) else {}
                _emit_outbound_event(
                    "artifact.created",
                    session_id=urllib.parse.unquote(art_m.group(1)),
                    run_id=src.get("runId"),
                    payload={
                        "artifactId": result.get("id"),
                        "title": result.get("title"),
                        "versionId": ver.get("id"),
                        "mime": ver.get("mime"),
                        "bytes": ver.get("bytes"),
                    },
                )
        except Exception:
            pass

    def _get_operation_receipt(self, path):
        ident = path.rsplit("/", 1)[-1]
        operation = OPS.get(ROOT, ident)
        return self._json({"operation": operation}, 200 if operation else 404)

    def _post_operation_reconciliation(self, body):
        # ids 来自桌面端挂起的请求回执。sealMissing 还允许给查无记录的请求
        # 登记 not_dispatched，使随后到达的同编号请求无法开始执行。
        ids = body.get("ids")
        seal_missing = body.get("sealMissing", False)
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 256
                or any(not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", ident)
                       for ident in ids) or type(seal_missing) is not bool):
            return self._json({"error": "Invalid operation reconciliation request"}, 400)
        return self._json({"states": OPS.reconcile(ROOT, ids, seal_missing)})

    # path 是归一化后的 HTTP 路径，body 是当前请求的参数，request_id 来自请求头。
    # 首次认领后把编号放入内部参数，工作间可以把排队结果关联回这一笔 HTTP 操作。
    def _claim_request_operation(self, path, body, request_id):
        """Claim a new operation or return the receipt already sent."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
            return False, self._json({"error": "Invalid X-Request-ID"}, 400)
        try:
            fresh, old = OPS.claim(ROOT, request_id, path, body)
        except ValueError as e:
            return False, self._json({"error": str(e)}, 409)
        if not fresh:
            if old["response"] is not None:
                return False, self._json(old["response"], old["code"])
            return False, self._json({"request_id": request_id, "state": old["state"],
                                     "error": "原请求结果待确认，请查询操作状态，不要重复执行"}, 202)
        self._operation_id = request_id
        body["_request_id"] = request_id
        return True, None

    def _post_agent_tools(self, body):
        from loop import agent_gateway, workbench
        ident = agent_gateway.authorize(self.headers.get("X-Harness-Agent-Token"), _self_mod())
        if not ident:
            return self._deny()
        try:
            directory = _resolve_sid(ident)
            watch = CTRL.StopWatch(CTRL.path(directory)) if directory else None
            def validate_live():
                if (agent_gateway.authorize(self.headers.get("X-Harness-Agent-Token"), _self_mod()) != ident
                        or not watch or watch.immediate()):
                    raise workbench.Problem("expired_run", "所属运行已结束或能力已轮换，未启动新操作", 403)
            return self._json(agent_gateway.dispatch(ident, body, validate_live, _self_mod()))
        except workbench.Problem as error:
            return self._json({"ok":False,"code":error.code,"error":error.message}, error.status)

    def _post_skill_install(self, body):
        # 装一个技能包（前端把 .zip 读成 base64 传过来）。
        # ★ 为什么走接口而不是让界面直接解压写盘：解压逻辑只该有一份
        #   （安全边界在 skills.install_zip 里），而界面没有 Node 权限。
        import base64 as _b64
        from loop import skills as _SK
        raw64 = str(body.get("data") or "")
        if raw64.startswith("data:"):                 # 容忍 dataURL 前缀
            raw64 = raw64.split(",", 1)[-1]
        try:
            blob = _b64.b64decode(raw64, validate=False)
        except Exception as e:
            return self._json({"error": "包体解不开：%s" % e}, 400)
        if not blob:
            return self._json({"error": "没收到包体"}, 400)
        if len(blob) > SKILL_ARCHIVE_LIMIT:
            return self._json({"error": "压缩包超过 30 MiB，没装"}, 413)
        level = "project" if body.get("level") == "project" else "user"
        out = _SK.install_zip(blob, level=level, repo_root=ROOT,
                              overwrite=bool(body.get("overwrite")))
        return self._json(out, 200 if out.get("ok") else
                          (409 if out.get("already") else 400))

    def _post_skill_remove(self, path, body):
        # 卸一个技能。★ 这是**不可逆**动作（把目录删了），所以两道关：
        #   显式 confirm + 只许删技能根目录下的子目录（不许顺着 name 跑到别处去）。
        from loop import skills as _SK
        nm = str(body.get("name") or "").strip()
        confirmed = body.get("confirm") is True if path == SKILL_REMOVE_ROUTE else bool(body.get("confirm"))
        if not confirmed:
            return self._json({"error": "卸载要带 confirm: true"}, 400)
        if not nm:
            return self._json({"error": "没说要卸哪个"}, 400)
        hit = [x for x in _SK.scan(ROOT) if x["name"] == nm]
        if not hit:
            return self._json({"error": "没有这个技能：%s" % nm}, 404)
        directory = Path(hit[0]["dir"])
        if directory.is_symlink() or directory.is_junction():
            return self._json({"error": "此技能目录为链接，请在文件系统中管理原目录"}, 400)
        target = directory.resolve()
        # 只允许删"某个技能根目录的直接子目录"
        ok_root = False
        for _lv, _r in _SK.roots(ROOT):
            try:
                _rr = Path(_r).resolve()
            except OSError:
                continue
            if target.parent == _rr:
                ok_root = True
                break
        if not ok_root:
            return self._json({"error": "这个路径不在技能目录下，不删：%s" % target}, 400)
        if path == SKILL_REMOVE_ROUTE:
            try:
                current = _SK.source_token(target / _SK.SKILL_FILE)
            except OSError:
                current = None
            if not current or body.get("source") != current:
                return self._json({"code": "skill_changed", "error": "技能来源或正文已变化，请重新打开技能确认"}, 409)
        try:
            shutil.rmtree(target)
        except OSError as e:
            return self._json({"error": "删不掉：%s" % e}, 500)
        return self._json({"ok": True, "name": nm})

    def _get_slash_command(self, path):
        if path == "/api/commands":
            # 斜杠命令清单（名字 + 一句说明 + 参数提示）。
            # ★ 正文不在这里：列表要轻，正文只在真要用时取。
            from loop import commands as _CMD
            return self._json({"ok": True, "commands": _CMD.scan(ROOT),
                               "roots": [{"level": lv, "dir": str(p)}
                                         for lv, p in _CMD.roots(ROOT)]})

        from loop import commands as _CMD
        nm = urllib.parse.unquote(path[len("/api/commands/"):].strip("/"))
        out = _CMD.load(nm, ROOT)
        return self._json(out, 200 if out.get("ok") else 404)

    def _post_slash_command_expand(self, body):
        # 把一个 `/name 参数` 展开成最终要发出去的文本。
        # ★ 展开规则**只在 Python 那一份**（loop/commands.render）。
        #   前端再实现一遍就是第二套规则：两处一处改了忘另一处，
        #   不报错，只是同一个命令发出去的内容不一样。
        from loop import commands as _CMD
        nm = str(body.get("name") or "").strip()
        out = _CMD.render(nm, str(body.get("args") or ""), ROOT)
        return self._json(out, 200 if out.get("ok") else 404)

    def _get_model_profiles(self):
        # ★ 模型档案（2026-10-26）：界面上那两个下拉的数据源。
        #   回的是「有哪些档案 + 现在自我/本我各用哪一份 + 是不是被环境变量盖了」。
        #   key 只给掩码 —— 同一个理由：这个响应会被截图。
        from loop import models as _MD
        return self._json(_MD.public())

    def _post_model_profiles(self, body):
        # ★ 五个动作（2026-10-26）：save / del / select / swap / import_env。
        #   ★ 这里**没有**「把 key 读出来给我」这一类动作 —— 只有写和掩码。
        from loop import models as _MD
        r = _MD.user_action(body)
        if r.get("ok"):
            r["state"] = _MD.public()
        return self._json(r)

    def _get_global_config(self):
        # ★ 配置的实际生效值 + **写错的地方**（2026-10-26）。
        #   把这些只留在日志里，等于"改错了也算改过了" ——
        #   那和"配置读了没人用"是同一种毛病：看起来配了，其实没生效。
        from loop import settings as _SET
        c = _SET.load()
        return self._json({"agents": c["agents"], "sandbox": c["sandbox"],
                           "warns": c["warns"], "path": str(_SET.CONFIG)})

    def _post_legacy_policy(self, body):
        global POLICY

        # ★ 改门禁档位（2026-10-27 用户：「权限这个按钮能不能直接出下拉选」）。
        #   原来是启动参数，进程起来就定了，界面上只能看不能改。
        #   ★ 这条是**人的入口**：要带钥匙（默认拒绝那一层已经挡住 agent），
        #     而且改到 trusted 必须显式带 confirm —— 它意味着「不再逐条问你」。
        want = str(body.get("policy") or "").strip()
        if want not in POLICY_CHOICES:
            return self._json({"ok": False,
                               "error": "不认识的档位：%s（只认 %s）"
                                        % (want or "空", " / ".join(POLICY_CHOICES))}, 400)
        if want == "trusted" and not body.get("confirm"):
            return self._json({"ok": False, "need_confirm": True,
                               "why": "trusted = 不再逐条问你。底线清单仍然拦凭据读写、"
                                      "写系统目录、改放权配置这三类 —— 但其余都不问了。"})
        if want == POLICY:
            return self._json({"ok": True, "policy": POLICY,
                               "note": "本来就是「%s」" % POLICY_CN[want]})
        _bad = _save_policy(want)
        if _bad:
            return self._json({"ok":False,"error":_bad,"policy":POLICY,"note":"保存失败，旧有效权限保留"},503)
        POLICY = want
        return self._json({"ok": True, "policy": POLICY,
                           "note": "已改成「%s」，只影响**后面开始**的轮次" % POLICY_CN[want]
                                   + ("；" + _bad if _bad else "")})

    def _get_legacy_memory(self):
        # ★ 三层记忆的状态（2026-10-26）。界面要能一眼看出：
        #   哪层有东西、哪层是空的、哪层该整理了 —— 三层混在一起看，
        #   人分不清"没写"和"写了但没生效"。
        from loop import agents as _AGm
        from loop import facts as _Fm
        from loop import habits as _HBm
        from loop import memperms as _MPm
        rows = []
        try:
            # ★ 主这一半也在列表里（2026-10-26）：它有自己的事实目录
            #   （`agent-memory/main/`），不列出来的话"agent 记下的东西
            #   在哪"这个问题在界面上没有答案。
            _r0 = _Fm.read("project", "main", ROOT)
            rows.append({"kind": "main", "scope": "project",
                         "who": "主 agent（人这一半）",
                         "path": _r0["path"], "exists": _r0["exists"],
                         "chars": len(_r0["text"]), "files": _r0["listed"],
                         "stale_days": _r0["stale_days"], "note": _r0["note"]})
            for a in _AGm.scan(ROOT):
                if not a.get("memory"):
                    continue
                r = _Fm.read(a["memory"], a["name"], ROOT)
                rows.append({"kind": a["name"], "scope": a["memory"],
                             "who": a.get("desc") or "",
                             "path": r["path"], "exists": r["exists"],
                             "chars": len(r["text"]), "files": r["listed"],
                             "stale_days": r["stale_days"], "note": r["note"]})
        except Exception as e:
            rows = [{"error": "%s: %s" % (type(e).__name__, e)}]
        # ★ 权限表 + 留痕（2026-10-26）：
        #   ① 每个区现在是哪一档（以及主 agent 的档位）；
        #   ② `edit` 档改过什么 —— 没有这张表，那一档就是**看不见的权力**。
        _tiers = {"main": _MPm.main_tiers(), "types": []}
        try:
            for a in _AGm.scan(ROOT):
                _tiers["types"].append({"name": a["name"],
                                        "mem": a.get("mem") or {},
                                        "text": _MPm.describe(a.get("mem") or {})})
        except Exception:
            pass
        _aud = []
        try:
            _aud = _MPm.all_audit(ROOT, 30)
        except Exception:
            pass
        return self._json({"habits": _HBm.outline(), "facts": rows,
                           "tiers": _tiers, "audit": _aud,
                           "regions": {k: list(v) for k, v in _MPm.GRANTS.items()}})

    def _get_legacy_facts(self, query):
        # ★ 事实区的**每一条**（2026-10-26 收口）。之前只给"这个类型有多少字"，
        #   于是"删掉一条过期的"只能去翻文件 —— 而人不会翻，于是没人清。
        from loop import facts as _Ff
        q = urllib.parse.parse_qs(query)
        sc = (q.get("scope") or ["project"])[0]
        kd = (q.get("kind") or ["main"])[0]
        return self._json(_Ff.entries(sc, kd, ROOT))

    def _get_legacy_habits(self):
        # ★ 习惯区（跨项目）—— 和记忆树分开展示：它们的作用域不同，
        #   混成一个列表会让人以为"都是本项目的"。
        from loop import habits as _HAB
        return self._json(_HAB.outline())

    def _post_legacy_habits(self, path, body):
        if path == "/api/habits/add":
            # ★ 人力手写的这一条，意思就是要它生效 —— 所以同名死记录会被摘掉、
            #   白名单模式下会被显式勾上（否则"写了没反应"，而屏幕上毫无提示）。
            from loop import habits as _Ha
            return _Ha.add(str(body.get("title") or ""),
                           str(body.get("body") or ""),
                           str(body.get("group") or ""))

        if path == "/api/habits/body":
            from loop import habits as _Hb
            return _Hb.edit_body(str(body.get("title") or ""),
                                 str(body.get("body") or ""))

        if path == "/api/habits/remove":
            # ★ 删一条要**连开关表那条一起删**，否则表里多一个死名字，
            #   下次写同名习惯会被上一条的开关状态接管。
            from loop import habits as _Hd
            return _Hd.remove(str(body.get("title") or ""))

        if path == "/api/habits/prune":
            # 只清开关表里的死名字，不动文件。
            from loop import habits as _Hp
            return _Hp.prune()

        if path == "/api/habits/rename":
            # ★ 改名必须**和开关表一起搬**（2026-10-26）。开关是按标题映射的，
            #   只改文件不改表 = 那条习惯悄悄变回"默认开"，而人以为自己只是改了个名字。
            from loop import habits as _Hr
            return _Hr.rename(str(body.get("old") or ""),
                              str(body.get("new") or ""))

        if path == "/api/habits/toggle":
            # ★ 开关是**用户级、跨项目一份**（2026-10-26 用户拍板）：
            #   一份表意味着只有一份真源，改一条所有会话立刻生效。
            from loop import habits as _Ht
            return _Ht.toggle(str(body.get("title") or ""))

        # ★ 建一份习惯区模板（2026-10-26）。**只在人点了「建一个」时**才写文件 ——
        #   读的时候偷偷创建，等于替人做了决定（那会变成一份没人认领的配置）。
        if path == "/api/habits" and body.get("create"):
            from loop import habits as _HAB
            return _HAB.ensure()
        return None

    def _post_legacy_facts(self, path, body):
        # ★ 三个改事实的动作。**删/改都先备份**，且都是"人按的"——
        #   所以这里不做"要不要人确认"的判断，界面那一侧用两次点击上膛。
        from loop import facts as _Ff
        sc = str(body.get("scope") or "project")
        kd = str(body.get("kind") or "")
        if not kd:
            return self._json({"ok": False, "error": "要指明是哪个类型的事实"}, 400)
        if path.endswith("/drop"):
            r = _Ff.drop(sc, kd, int(body.get("n") or 0), ROOT)
        elif path.endswith("/edit"):
            r = _Ff.edit_entry(sc, kd, int(body.get("n") or 0),
                               str(body.get("text") or ""), ROOT)
        else:
            _d = body.get("days")
            r = _Ff.prune(sc, kd, int(_d) if _d not in (None, "") else None, ROOT)
        return self._json(r, 200 if r.get("ok") else 400)

    def _post_legacy_memory_revert(self, body):
        # ★ 回退：拿一份备份盖回记忆文件（2026-10-26）。
        #   这是**唯一**能覆盖记忆文件的接口，所以它的边界校验收在最里面
        #   （`memperms.target_ok`）：只认 HABITS.md / tree/*.md / agent-memory*/MEMORY.md。
        from loop import memperms as _MPr
        r = _MPr.revert(str(body.get("region") or ""), str(body.get("file") or ""),
                        str(body.get("backup") or ""),
                        str(body.get("why") or ""), ROOT)
        return self._json(r, 200 if r.get("ok") else 400)

    def _get_grants(self):
        # ★ 一次性许可（2026-10-26）：界面上那个「允许这一次」按钮的数据源。
        #   没有它，人只能去改规则文件 —— 而"改规则文件"是永久许可，
        #   代价比"就这一次"大得多，于是人会干脆把闸关掉。
        from loop import grants as _Gg
        from loop import sandbox_rules as _Sg
        from loop import ruleedit as _REg
        d = _Gg.listing()
        d["rules"] = _Sg.explain()
        # ★「以后这类都别问」的例外清单（2026-10-26）：和一次性许可放在一起，
        #   因为它们回答的是同一个问题 ——「现在有哪些不问的地方」。
        #   分开两页的话，人只记得看其中一页，而"看不见的权力"就等于没有。
        try:
            d["exceptions"] = _REg.listing()
        except Exception as _eE:
            d["exceptions"] = {"count": 0, "items": [], "error": str(_eE)}
        # ★ 底线命中次数（2026-10-26）：它和"现在有哪些不问的地方"是同一类信息 ——
        #   一个说"哪里放开了"，一个说"哪里一直在被挡"。两者都要能看见，
        #   否则人会只知道闸存在，不知道它到底在工作还是在误伤。
        try:
            from loop import baseline as _BLg
            d["baseline_hits"] = _BLg.stats(7)
        except Exception as _eB:
            d["baseline_hits"] = {"error": str(_eB)}
        return self._json(d)

    def _post_grant_decision(self, body):
        # 旧审批入口可批准、拒绝、撤回，或提出待采纳的规则例外。
        #   `allow` 之后如果带 `session`，就**顺手把那句话续上去** ——
        #   不续的话，人点完按钮还得自己再打一句"继续"，而"点完没反应"
        #   会让人以为按钮坏了（这一条在别的功能上已经踩过一次）。
        from loop import grants as _Gg
        act = str(body.get("act") or "allow").strip().lower()
        sig = str(body.get("sig") or "").strip()
        why = str(body.get("why") or "").strip() or "界面里点的"
        label = str(body.get("label") or "").strip()
        if act == "revoke":
            r = _Gg.revoke(sig, why=why, src="ui")
        elif act == "deny":
            r = _Gg.deny(sig, why=why, src="ui", label=label)
        elif act == "never":
            # ★★「以后这类都别问」（2026-10-26）：一次做两件事。
            #   ① 这一步**现在就放行**（人已经看过它了，明确表示同意）。
            #      不这么做的话人要点两次 —— 先"允许这一次"、再"以后别问"，
            #      而第二次点的东西**还没生效**，下一次照样问他。那种摩擦
            #      会把人推回"把闸整个关掉"，而那是不可逆的。
            #   ② 记一条**待采纳**的免问提案（不直接改规则文件）——
            #      扩大权力那一步必须留一次人的复核，界面上看得见、能撤。
            r = _Gg.grant(sig, kind=str(body.get("kind") or ""), mode=_Gg.ONCE,
                          ttl=int(body.get("ttl") or _Gg.DEFAULT_TTL),
                          why=why + "（并且要求：以后这类都别问）", src="ui",
                          label=label)
            if r.get("ok"):
                _sc = body.get("scope")
                if isinstance(_sc, dict) and _sc.get("domain"):
                    from loop import proposals as _PRv
                    from loop import ruleedit as _REv
                    # ★ 提案阶段就验一遍（2026-10-26 端到端走查），
                    #   否则待采纳区会先冒出一条"以后读 ~/.ssh 不问"，
                    #   而人只会把它读成"这系统居然能提这种提案"。
                    _v = _REv.validate_scope(_sc)
                    if not _v.get("ok"):
                        r["proposal"] = {"ok": False, "error": _v.get("error")}
                    else:
                        _txt = _REv.describe_scope(_sc)
                        _pr = _PRv.add(CH.rules_store(), None, "", _txt["title"],
                                       _txt["body"], why=why, src="ui", allow=_sc)
                        r["proposal"] = _pr
                        r["scope"] = _sc
                else:
                    r["proposal"] = {"ok": False,
                                     "error": "这一步没能算出「这类」的范围，"
                                              "只给了这一次许可"}
        else:
            mode = _Gg.TTL if str(body.get("mode") or "") == _Gg.TTL else _Gg.ONCE
            r = _Gg.grant(sig, kind=str(body.get("kind") or ""), mode=mode,
                          ttl=int(body.get("ttl") or _Gg.DEFAULT_TTL),
                          why=why, src="ui", label=label)
        sid = str(body.get("session") or "").strip()
        if r.get("ok") and sid and act in ("allow", "deny", "never"):
            d = _resolve_sid(sid)
            if d is None:
                r["resume"] = {"error": "没有这个会话（许可已经记下了）"}
            else:
                # ★★ 先把"该跟它说什么"拼好，再决定立刻发还是排队（2026-10-28）。
                #   上一版把排队那段放在拼话之前，`text` 那时还不存在 ——
                #   lambda 会在**后台线程里**炸 NameError，而那个异常没人看得见，
                #   表现就是"批了以后什么都不发生"。
                if act in ("allow", "never"):
                    # ★ 秒 → 分钟（`ttl` 存秒；说给人听用分钟）
                    word = ("只放行这一次" if r.get("mode") == _Gg.ONCE
                            else "接下来 %d 分钟内不再问"
                                 % max(1, round(int(r.get("ttl") or 0) / 60)))
                    text = ("人已经允许了这一步（%s）：%s\n"
                            "现在**重新执行刚才被拦下的那一步**，"
                            "内容一个字都别改 —— 许可是按内容签名的，"
                            "改了就变成另一步，又要重新问一遍。做完继续原来的活。"
                            % (word, label or sig))
                    if act == "never":
                        # ★ 这句必须说：人点的是「以后别问」，但那条**还没生效**。
                        #   不说的话，模型会以为"以后这类都免了"，然后开始
                        #   连做十次 —— 而第九次会被重新拦，人会觉得"它疯了"。
                        _pf = r.get("proposal") or {}
                        text += ("\n另外：人把它记成了一条**待采纳**的"
                                 "「以后这类都别问」。**它现在还没生效**"
                                 "（要人采纳才不问），所以后面同样的动作照旧可能被拦，"
                                 "被拦了就照旧等 —— 别当成已经放开了。")
                else:
                    text = ("人**不同意**这一步：%s\n"
                            "不要换个写法再试同一件事（那等于绕过人的决定），"
                            "也不要换别的工具达到同样效果。"
                            "直接给结论：这件事为什么做不到、需要人做什么。"
                            % (label or sig))
                proc = _active_proc(d)
                if proc and proc.poll() is None:
                    # ★ 这一轮还在**收尾**（本我复核，常见 20 秒~3 分钟）。
                    #   原来这里直接拒绝，而拒绝理由界面不显示 —— 人看到的只有
                    #   「已允许 · 重新发一次同样的动作才会用掉它」，再点也一样拒绝。
                    #   ⇒ 改成排队：收完自动接着跑。
                    _ctxq = body.get("ctx")
                    _q2 = _queue_pending(d, proc, "say",
                                         {"text": text, "ctx": _ctxq, "internal_grant_resume": True,
                                          "_request_id": body.get("_request_id")})
                    r["resume"] = ({"queued": True,
                                    "note": "这一轮还在收尾，收完自动接着跑"} if _q2 else
                                   {"error": "已有其他请求在排队；许可已保存，但本次续跑没有排入"})
                else:
                    code, out = _continue(d, text, ctx=body.get("ctx"), user_input=False)
                    r["resume"] = out if code == 200 else {"error": out}
        if r.get("ok"):
            _emit_outbound_event(
                "approval.decided",
                session_id=sid or None,
                payload={"act": act, "sig": sig, "mode": r.get("mode"), "source": "legacy_grant"},
            )
        # ★ 这一行被我在 2026-10-28 重排那段时误删过一次，后果是
        #   `/api/grants` 的请求一路落到文件末尾的「没有这个接口」（404）——
        #   而界面把它读成"没批成"，端到端探针也当场红了。
        #   凡是"分支末尾的 return"，重排时最容易一起被带走。
        return self._json(r, 200 if r.get("ok") else 400)

    def _post_rule_exception_revoke(self, body):
        # ★ 撤一条「以后这类都别问」（2026-10-26）。**必须能撤**：
        #   例外是"以后不问"，它唯一的安全阀就是"随时能收回"。
        #   不能撤的例外，用一周就变成没人敢动的既成事实。
        from loop import ruleedit as _REr
        return self._json(_REr.revoke(rid=str(body.get("id") or ""),
                                      domain=str(body.get("domain") or ""),
                                      key=str(body.get("key") or "")))

    def _post_legacy_pending_resolution(self, session_id, body):
        d = _resolve_sid(session_id)
        if d is None:
            return self._json({"error": "没有这个会话"}, 404)
        if body.get("confirm") is not True:
            return self._json({"error": "核对日志和产出后才能确认归档"}, 400)
        code, out = _acknowledge_pending(d)
        return self._json(out, code)

    def _post_legacy_child_apply(self, session_id, child_id):
        # ★ 把子任务的改动**应用**到工作区（2026-10-26）。
        #   为什么先 `--check`：diff 是它当时看到的那份内容算出来的，工作区可能已经变了。
        #   check 不过就把 git 的原话交回去 —— 不猜、不强行、不做"部分应用"。
        #   ★ 没有"自动合并"按钮是刻意的：合并冲突让人决定，机器猜错的代价比多一次点击大得多。
        d = _resolve_sid(session_id)
        if d is None:
            return self._json({"error": "没有这个会话"}, 404)
        sd = d / "sub" / child_id
        if not sd.is_dir():
            return self._json({"error": "没有这个子任务"}, 404)
        dp = sd / "change.diff"
        if not dp.exists():
            return self._json({"error": "这趟没有改动可应用"}, 400)
        diff = dp.read_text(encoding="utf-8")
        if not diff.strip() or "没有改任何文件" in diff:
            return self._json({"error": "这趟没有改动可应用"}, 400)
        mp = sd / "meta.json"
        meta = {}
        if mp.exists():
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        if meta.get("applied"):
            return self._json({"ok": True, "already": True,
                               "note": "这份改动已经应用过了"})
        cwd = ""
        sj = d / "session.json"
        if sj.exists():
            try:
                cwd = json.loads(sj.read_text(encoding="utf-8")).get("cwd") or ""
            except Exception:
                cwd = ""
        cwd = cwd or str(ROOT)

        def _git(args, data=None):
            return subprocess.run(["git", "-C", cwd] + args, input=data,
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")

        if _git(["rev-parse", "--is-inside-work-tree"]).returncode != 0:
            return self._json({"error": "这个工作区不是 git 仓库，用不了 git apply。",
                               "hint": "diff 在 %s，可以手动对比。" % dp}, 400)
        chk = _git(["apply", "--check", "--whitespace=nowarn", "-"], diff)
        if chk.returncode != 0:
            return self._json({"ok": False,
                               "error": "这段 diff 现在应用不上（工作区可能已经变了）",
                               "detail": (chk.stderr or "")[:1200],
                               "hint": "让子任务重跑一遍，或者手动合并。"}, 409)
        got = _git(["apply", "--whitespace=nowarn", "-"], diff)
        if got.returncode != 0:
            return self._json({"ok": False, "error": "应用时失败",
                               "detail": (got.stderr or "")[:1200]}, 500)
        meta["applied"] = True
        meta["applied_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        except Exception:
            pass
        return self._json({"ok": True,
                           "note": "已应用到工作区（再 git diff 看一眼更安心）"})

    def _post_legacy_child_steer(self, session_id, child_id, body):
        # ★ 对**运行中**的子任务补一句（2026-10-26，steer）。
        #   和"叫停再重派"的区别不是省事，是省 token：方向上偏了一点，
        #   重来要把它已经翻过的文件、跑过的命令全部再花一遍。
        d = _resolve_sid(session_id)
        if d is None:
            return self._json({"error": "没有这个会话"}, 404)
        sd = d / "sub" / child_id
        if not sd.is_dir():
            return self._json({"error": "没有这个子任务"}, 404)
        txt = str(body.get("text") or "").strip()
        if not txt:
            return self._json({"error": "没写要说什么"}, 400)
        if len(txt) > 2000:
            return self._json({"error": "插话上限 2000 字 —— 长的请叫停重派，"
                                        "插话只该改方向，不该重写任务"}, 413)
        meta = {}
        mp = sd / "meta.json"
        if mp.exists():
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        st = str(meta.get("status") or "")
        if st and st != "running":
            # ★ 已经跑完就明说"这句没用上"，不要假装送达 ——
            #   人以为它看到了，结果复盘时完全对不上。
            return self._json({"ok": False, "late": True,
                               "error": "它已经跑完了（%s），这句话没用上" % st}, 409)
        try:
            with (sd / "steer.txt").open("a", encoding="utf-8") as f:
                f.write(txt + "\n")
        except Exception as e:
            return self._json({"error": "没写进去：%s" % e}, 500)
        return self._json({"ok": True, "note": "下一次模型调用前它会看到"})

    def _post_legacy_stop(self, path, body):
        # 旧子任务通过磁盘上的 stop 标记接收停止请求。
        child_stop = re.fullmatch(r"/api/sessions/([^/]+)/sub/(\d{1,4})/stop", path)
        if child_stop:
            d = _resolve_sid(child_stop.group(1))
            if d is None:
                return self._json({"error": "没有这个会话"}, 404)
            sd = d / "sub" / child_stop.group(2)
            if not sd.is_dir():
                return self._json({"error": "没有这个子任务"}, 404)
            try:
                (sd / "stop").write_text("1", encoding="utf-8")
            except Exception as e:
                return self._json({"error": "叫停没落下去：%s" % e}, 500)
            return self._json({"ok": True,
                               "note": "下一轮开头就停；正在跑的那条命令要等它自己结束"})

        d = _resolve_sid(path[len("/api/sessions/"):-len("/stop")].strip("/"))
        if d is None:
            return self._json({"error": "没有这个会话"}, 404)
        proc = _active_proc(d)
        if proc and proc.poll() is None:
            # 先落盘，再发停止：服务在等待期间重启也能恢复这份待办。
            _req = {"note": "暂停前的任务继续；没有新增需求，先收揽已完成工作再接着做。",
                    "_request_id": body.get("_request_id")}
            if not _queue_pending(d, proc, "pause", _req):
                return self._json({"error": "已经有一份暂停/插话在等待"}, 409)
            CTRL.request_stop(d, why=body.get("why") or "界面请求步边界暂停",
                              after_turn=True, target_pid=proc.pid,
                              target_run_id=RT.read(d).get("run_id"))
            return self._json({"ok": True, "queued": True,
                               "note": "将在当前执行步完成后暂停；继续时会先收揽断点前的进度"})
        # 没有活动进程时也留一份步边界控制记录（命令行/探针同一条路径），
        # 但不生成待办，避免下次普通发言被误当成暂停恢复。
        CTRL.request_stop(d, why=body.get("why") or "界面请求步边界暂停",
                          after_turn=True)
        return self._json({"ok": True, "note": "当前没有在跑的任务"})

    def log_message(self, *a):
        return


def _port_busy(port: int) -> bool:
    """这个端口上已经有人在听吗。

    ★ 为什么非得查（2026-10-26 实测）：`ThreadingHTTPServer` 默认
      `allow_reuse_address=1`，而 **Windows 上它允许两个进程绑同一个端口** ——
      于是新旧两个服务同时活着，请求落到先来的那个上。
      表现是"代码改了、功能没出现"，而且两边日志都是正常的。
      这个坑我今天就踩了一次（`/api/memory` 少了新字段），查了十分钟。
    """
    import socket
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _install_shutdown_signals(srv):
    """注册 SIGTERM（及 Windows SIGBREAK）信号处理器，触发优雅关闭流程，避免跳过共享收尾清理。"""
    triggered = threading.Event()

    def _handle_shutdown(signum, frame):
        if triggered.is_set():
            return
        triggered.set()
        # 不能在 serve_forever() 所在主线程的信号回调中直接调用 srv.shutdown()（会死锁），
        # 通过共享优雅关闭入口先拒收新任务、再由轻量 daemon 线程唤醒主循环进入 finally。
        if not _request_shutdown(delay=0.0):
            threading.Thread(target=srv.shutdown, daemon=True, name="server-signal-shutdown").start()

    installed = []
    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_shutdown)
            installed.append(sig)
        except (OSError, ValueError, RuntimeError):
            pass
    return installed, _handle_shutdown


_ACTIVE_SERVER: WorkbenchHTTPServer | None = None
_ACTIVE_SERVER_LOCK = threading.Lock()
_SHUTDOWN_REQUESTED_SERVER: object | None = None
_SERVER_SERVE_STATE = "stopped"  # "starting" | "serving" | "stopped"
_SERVER_RUN_COUNT = 0


def _set_active_server(srv: WorkbenchHTTPServer | None) -> None:
    global _ACTIVE_SERVER, _SHUTDOWN_REQUESTED_SERVER, _SERVER_SERVE_STATE
    with _ACTIVE_SERVER_LOCK:
        _ACTIVE_SERVER = srv
        if srv is None:
            _SHUTDOWN_REQUESTED_SERVER = None
            _SERVER_SERVE_STATE = "stopped"
        else:
            srv._shutting_down = False
            srv._owned_cleanup_done = False
            _SHUTDOWN_REQUESTED_SERVER = None
            _SERVER_SERVE_STATE = "starting"


def _mark_shutting_down(srv: WorkbenchHTTPServer | None = None) -> bool:
    """Stop accepting new mutating work on the active server immediately."""
    with _ACTIVE_SERVER_LOCK:
        target = srv if srv is not None else _ACTIVE_SERVER
        if target is None:
            return False
        target._shutting_down = True
    try:
        OE.get_event_bus().close_subscribers()
    except Exception:
        pass
    return True


def _mark_owned_cleanup_done(srv: WorkbenchHTTPServer | None = None) -> None:
    """Record that owned-resource stop already completed after shutdown began."""
    with _ACTIVE_SERVER_LOCK:
        target = srv if srv is not None else _ACTIVE_SERVER
        if target is not None and getattr(target, "_shutting_down", False):
            target._owned_cleanup_done = True


def _is_shutting_down(srv: object | None = None) -> bool:
    if srv is not None:
        return bool(getattr(srv, "_shutting_down", False))
    with _ACTIVE_SERVER_LOCK:
        return bool(getattr(_ACTIVE_SERVER, "_shutting_down", False)) if _ACTIVE_SERVER is not None else False


def _enter_serve_loop(srv: WorkbenchHTTPServer) -> bool:
    """Atomically transition starting -> serving unless shutdown was already requested."""
    global _SERVER_SERVE_STATE
    with _ACTIVE_SERVER_LOCK:
        if _ACTIVE_SERVER is not srv:
            return False
        if _SHUTDOWN_REQUESTED_SERVER is srv or getattr(srv, "_shutting_down", False):
            _SERVER_SERVE_STATE = "stopped"
            return False
        _SERVER_SERVE_STATE = "serving"
        return True


def _leave_serve_loop(srv: WorkbenchHTTPServer) -> None:
    global _SERVER_SERVE_STATE
    with _ACTIVE_SERVER_LOCK:
        if _ACTIVE_SERVER is srv:
            _SERVER_SERVE_STATE = "stopped"


def _request_shutdown(delay: float = 0.05) -> bool:
    """Thread-safe graceful server shutdown trigger with a brief yield so HTTP 200 flushes."""
    global _SHUTDOWN_REQUESTED_SERVER
    with _ACTIVE_SERVER_LOCK:
        srv = _ACTIVE_SERVER
        if srv is None:
            return False
        srv._shutting_down = True
        if _SHUTDOWN_REQUESTED_SERVER is srv:
            return True
        _SHUTDOWN_REQUESTED_SERVER = srv
        should_call_shutdown = _SERVER_SERVE_STATE == "serving"

    try:
        OE.get_event_bus().close_subscribers()
    except Exception:
        pass

    if not should_call_shutdown:
        return True

    def _do_shutdown():
        if delay and delay > 0:
            time.sleep(float(delay))
        try:
            srv.shutdown()
        except Exception:
            pass

    threading.Thread(target=_do_shutdown, daemon=True, name="server-graceful-shutdown").start()
    return True


def _bind_data_dir(data_dir: str | Path) -> Path:
    """Bind HARNESS_DATA and refresh cached module-level data-root paths."""
    global ROOT, RUNS, JOBS, _WT_LOCK, GFLOW_CFG, TOKEN_PATH
    resolved = Path(data_dir).expanduser().resolve()
    os.environ["HARNESS_DATA"] = str(resolved)
    ROOT = P.data_root()
    RUNS = ROOT / "runs"
    JOBS = RUNS / "jobs"
    _WT_LOCK = RUNS / "watchtower.pid"
    GFLOW_CFG = ROOT / "harness" / "gitflow.json"
    TOKEN_PATH = P.token_file()
    CH.ROOT = ROOT
    for mod_name, attrs in (
        ("loop.settings", (("ROOT", ROOT), ("CONFIG", ROOT / "harness" / "charter.json"))),
        ("loop.session", (("ROOT", ROOT), ("SESSIONS", ROOT / "runs" / "sessions"))),
        ("loop.claims", (("ROOT", ROOT), ("DIR", ROOT / "runs" / "claims"))),
        ("loop.distill", (("ROOT", ROOT), ("INBOX", ROOT / "memory" / "inbox"))),
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            for attr, val in attrs:
                setattr(mod, attr, val)
    return ROOT


def _ready_file_lock_path(ready_path: Path) -> Path:
    """Return a short-lived cross-process lock file path keyed on the canonical ready-file path."""
    resolved = ready_path.expanduser().resolve()
    canonical = os.path.normcase(str(resolved))
    key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return resolved.parent / f".ready-{key}.lock"


def _retry_win_replace(src: str, dst: str, timeout: float = 1.0, *, before_publish=None) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if before_publish is not None and not before_publish():
            return False
        try:
            os.replace(src, dst)
            return True
        except PermissionError as error:
            if (
                os.name != "nt"
                or getattr(error, "winerror", None) not in (5, 32, 33)
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.01)


def _retry_win_unlink(target: Path, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            target.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as error:
            if (
                os.name != "nt"
                or getattr(error, "winerror", None) not in (5, 32, 33)
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.01)


def _write_ready_file(
    ready_path: Path,
    payload: dict,
    *,
    before_publish=None,
    enter_service=None,
    lock_timeout: float = 10.0,
) -> Path | None:
    """Atomically write headless server readiness metadata under a short-lived path lock.

    Never includes raw auth tokens and never holds the lock beyond publish.
    """
    resolved = ready_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _ready_file_lock_path(resolved)
    with FileLock(lock_path, timeout=lock_timeout):
        if before_publish is not None and not before_publish():
            return None
        previous = None
        if enter_service is not None and resolved.is_file():
            try:
                previous = json.loads(read_text(resolved))
            except (FileNotFoundError, ValueError):
                pass
        fd, tmp_name = tempfile.mkstemp(
            dir=str(resolved.parent),
            prefix=".ready-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            if not _retry_win_replace(tmp_name, str(resolved), before_publish=before_publish):
                return None
            if enter_service is not None:
                # Commit the handoff before releasing the same lock used by old
                # owners and subsequent publishers. A failed start cannot evict A.
                committed = False
                try:
                    committed = enter_service()
                finally:
                    if not committed:
                        try:
                            current = json.loads(read_text(resolved))
                        except (OSError, ValueError):
                            current = None
                        if isinstance(current, dict) and current.get("instanceId") == payload["instanceId"]:
                            pid = previous.get("pid") if isinstance(previous, dict) else None
                            dead = isinstance(pid, int) and pid > 0 and RT.identity(pid) is None
                            if isinstance(previous, dict) and previous.get("instanceId") and not dead:
                                atomic_json(resolved, previous)
                            else:
                                _retry_win_unlink(resolved)
                if not committed:
                    return None
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    return resolved


def _cleanup_ready_file(
    ready_path: Path,
    expected_instance_id: str,
    *,
    lock_timeout: float = 10.0,
) -> bool:
    """Remove ready_path under the shared path lock ONLY if its instanceId still matches ours.

    Leaves missing, corrupted, or re-owned files untouched without error or stuck locks.
    """
    if not expected_instance_id:
        return False
    try:
        resolved = ready_path.expanduser().resolve()
    except OSError:
        return False
    if not resolved.parent.is_dir():
        return False
    lock_path = _ready_file_lock_path(resolved)
    try:
        with FileLock(lock_path, timeout=lock_timeout, create_parent=False):
            if not os.path.lexists(resolved) or not resolved.is_file():
                return False
            try:
                raw = read_text(resolved)
                data = json.loads(raw)
            except (OSError, ValueError):
                return False
            if not isinstance(data, dict) or data.get("instanceId") != expected_instance_id:
                return False
            _retry_win_unlink(resolved)
            return True
    except (OSError, TimeoutError):
        return False


def _win32_pid_exists(pid: int) -> bool:
    """Fallback Windows process existence check when OpenProcess(SYNCHRONIZE) gets ACCESS_DENIED."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        err = ctypes.get_last_error()
        return err == 5  # ERROR_ACCESS_DENIED => process exists under higher privilege
    try:
        exit_code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


class _ParentProcessMonitor:
    """Early-bound parent process monitor with creation-identity & kernel-handle pinning."""

    def __init__(self, parent_pid: int, *, identity_fn=None):
        self.pid = int(parent_pid or 0)
        self.initial_ppid = os.getppid() if hasattr(os, "getppid") else 0
        self._identity_fn = identity_fn or RT.identity
        self._custom_identity = identity_fn is not None
        self._lock = threading.Lock()
        self._handle = None
        self._k32 = None
        self._in_use = 0
        self._close_requested = False
        self._access_denied_fallback = False
        self.identity: str | None = None
        self.alive_at_bind = False

    def _init_win32_k32(self):
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        return k32

    def bind(self) -> bool:
        """Bind parent identity & handle as early as possible; returns False if parent is already gone."""
        if self.pid <= 0:
            self.alive_at_bind = False
            return False
        if self._custom_identity:
            ident = self._identity_fn(self.pid)
            if ident is None:
                self.alive_at_bind = False
                return False
            self.identity = ident
            self.alive_at_bind = True
            return True
        if os.name == "nt":
            import ctypes

            SYNCHRONIZE = 0x00100000
            QUERY_LIMITED = 0x1000
            WAIT_OBJECT_0 = 0x00000000
            ERROR_ACCESS_DENIED = 5
            ERROR_INVALID_PARAMETER = 87

            k32 = self._init_win32_k32()
            self._k32 = k32
            handle = k32.OpenProcess(SYNCHRONIZE | QUERY_LIMITED, False, self.pid)
            if handle:
                vals = [ctypes.c_ulonglong() for _ in range(4)]
                if k32.GetProcessTimes(handle, *(ctypes.byref(v) for v in vals)):
                    if vals[1].value != 0:
                        k32.CloseHandle(handle)
                        self.alive_at_bind = False
                        return False
                    self.identity = str(vals[0].value)
                else:
                    if k32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
                        k32.CloseHandle(handle)
                        self.alive_at_bind = False
                        return False
                    self.identity = "unknown"
                self._handle = handle
                self.alive_at_bind = True
                return True

            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                self.alive_at_bind = False
                return False
            handle = k32.OpenProcess(SYNCHRONIZE, False, self.pid)
            if handle:
                if k32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
                    k32.CloseHandle(handle)
                    self.alive_at_bind = False
                    return False
                self._handle = handle
                self.identity = self._identity_fn(self.pid)
                self.alive_at_bind = True
                return True
            if err == ERROR_ACCESS_DENIED or _win32_pid_exists(self.pid):
                self._access_denied_fallback = err == ERROR_ACCESS_DENIED
                self.identity = self._identity_fn(self.pid)
                self.alive_at_bind = True
                return True
            self.alive_at_bind = False
            return False

        # POSIX
        if self.initial_ppid and self.pid == self.initial_ppid:
            try:
                if os.getppid() == 1:
                    self.alive_at_bind = False
                    return False
            except OSError:
                pass
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            self.alive_at_bind = False
            return False
        except PermissionError:
            pass
        except OSError:
            self.alive_at_bind = False
            return False
        self.identity = self._identity_fn(self.pid)
        self.alive_at_bind = True
        return True

    def _acquire_handle(self):
        with self._lock:
            if not self._handle or self._close_requested:
                return None
            self._in_use += 1
            return self._handle

    def _release_handle(self):
        to_close = None
        with self._lock:
            self._in_use = max(0, self._in_use - 1)
            if self._close_requested and self._in_use == 0 and self._handle:
                to_close = self._handle
                self._handle = None
        if to_close and self._k32 is not None:
            try:
                self._k32.CloseHandle(to_close)
            except Exception:
                pass

    def is_alive(self) -> bool:
        if not self.alive_at_bind:
            return False
        if self._custom_identity:
            cur = self._identity_fn(self.pid)
            if cur is None:
                return False
            if self.identity not in (None, "unknown") and cur != self.identity:
                return False
            return True
        if os.name == "nt":
            WAIT_OBJECT_0 = 0x00000000
            WAIT_TIMEOUT = 0x00000102
            handle = self._acquire_handle()
            if handle:
                try:
                    res = self._k32.WaitForSingleObject(handle, 0)
                    if res == WAIT_OBJECT_0:
                        return False
                    if res == WAIT_TIMEOUT:
                        return True
                finally:
                    self._release_handle()
            if not self._access_denied_fallback and self.identity not in (None, "unknown"):
                return self._identity_fn(self.pid) == self.identity
            return _win32_pid_exists(self.pid)
        if self.initial_ppid and self.pid == self.initial_ppid:
            try:
                if os.getppid() == 1:
                    return False
            except OSError:
                pass
        if self.identity not in (None, "unknown"):
            cur = self._identity_fn(self.pid)
            if cur is None or (cur != "unknown" and cur != self.identity):
                return False
        try:
            os.kill(self.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def wait_until_exit(self, stop_event: threading.Event, poll_interval: float = 0.25) -> bool:
        """Block until the bound parent exits (returns True) or stop_event is set (returns False)."""
        if not self.alive_at_bind:
            return not stop_event.is_set()
        if not self._custom_identity and os.name == "nt":
            WAIT_OBJECT_0 = 0x00000000
            WAIT_TIMEOUT = 0x00000102
            wait_ms = max(50, min(250, int(poll_interval * 1000)))
            while not stop_event.is_set():
                handle = self._acquire_handle()
                if not handle:
                    break
                try:
                    res = self._k32.WaitForSingleObject(handle, wait_ms)
                finally:
                    self._release_handle()
                if res == WAIT_OBJECT_0:
                    return True
                if res != WAIT_TIMEOUT:
                    if not self.is_alive():
                        return True
                    stop_event.wait(poll_interval)
            if stop_event.is_set():
                return False
        while not stop_event.is_set():
            if not self.is_alive():
                return True
            stop_event.wait(poll_interval)
        return False

    def close(self) -> None:
        to_close = None
        with self._lock:
            self._close_requested = True
            if self._in_use == 0 and self._handle:
                to_close = self._handle
                self._handle = None
        if to_close and self._k32 is not None:
            try:
                self._k32.CloseHandle(to_close)
            except Exception:
                pass


def _start_parent_watchdog(
    parent_pid: int,
    on_parent_exit,
    *,
    stop_event: threading.Event | None = None,
    poll_interval: float = 0.25,
    monitor: _ParentProcessMonitor | None = None,
    identity_fn=None,
) -> threading.Thread | None:
    """Monitor parent_pid cross-platform and invoke on_parent_exit() cleanly when it exits."""
    ppid = int(parent_pid or 0)
    if ppid <= 0:
        return None
    stop = stop_event or threading.Event()
    owns_monitor = monitor is None
    mon = monitor if monitor is not None else _ParentProcessMonitor(ppid, identity_fn=identity_fn)
    if owns_monitor:
        mon.bind()

    def _trigger():
        if not stop.is_set():
            try:
                on_parent_exit()
            except Exception:
                pass

    def _watch():
        try:
            if mon.wait_until_exit(stop, poll_interval=poll_interval):
                _trigger()
        finally:
            if owns_monitor:
                mon.close()

    thread = threading.Thread(target=_watch, daemon=True, name="parent-pid-watchdog")
    thread.start()
    return thread


def _stop_owned_procs(*, grace_seconds: float = 1.5) -> None:
    """Terminate only Popen handles owned by this server, verifying identity before any signal.

    Never kills recovered bare PIDs, never kills by process name or directory, and never writes
    control.json for ordinary conversations so conversation_recovery stays eligible on restart.
    """
    from loop import agent_gateway, delegations, subtasks

    has_cooperative = bool(getattr(subtasks, "_workers", None) or getattr(delegations, "_controllers", None))
    if has_cooperative and grace_seconds > 0:
        deadline = time.monotonic() + float(grace_seconds)
        while time.monotonic() < deadline:
            alive_any = any(
                isinstance(p, subprocess.Popen) and p.poll() is None
                for p in list(PROCS.values())
            )
            if not alive_any:
                break
            time.sleep(0.05)

    for sid, proc in list(PROCS.items()):
        meta = None
        with _PROC_OWNERSHIP_LOCK:
            rec = _PROC_OWNERSHIP.get(sid)
            if rec is not None and rec[0] is proc:
                meta = _PROC_OWNERSHIP.pop(sid, None)
        if not isinstance(proc, subprocess.Popen):
            continue
        family = meta[2] if meta is not None else None
        saved_ident = meta[1] if meta is not None else None
        if proc.poll() is None:
            identity_ok = True
            if saved_ident not in (None, "unknown"):
                cur_ident = RT.identity(proc.pid)
                if cur_ident != saved_ident:
                    identity_ok = False
            if identity_ok:
                if family is not None:
                    try:
                        family.close()
                    except Exception:
                        pass
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
                    except OSError:
                        pass
        elif family is not None:
            try:
                family.close()
            except Exception:
                pass
        PROCS.pop(sid, None)
        try:
            agent_gateway.retire(sid, pid=proc.pid)
        except Exception:
            pass
        try:
            from loop import cli_engines as _ce

            _ce.revoke_run_mcp_token(conversation_id=sid)
        except Exception:
            pass

    # Allow subtask worker threads (never our own thread) to observe child exit and settle rows.
    me = threading.current_thread()
    workers = [w for w in list(getattr(subtasks, "_workers", {}).values()) if w is not me and w.is_alive()]
    if workers:
        deadline = time.monotonic() + 2.0
        for worker in workers:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            worker.join(timeout=rem)


def _shutdown_server_resources(
    sv,
    srv: WorkbenchHTTPServer | None,
    *,
    drain_timeout: float = 8.0,
) -> None:
    """Shared, idempotent, re-entrant shutdown cleanup for lifecycle, parent-watchdog, and signal exits."""
    _mark_shutting_down(srv)
    try:
        from loop import workbench as _wb  # noqa: F401
        from loop.workbench_parts import workspace_routes as _wsr

        already_stopped = bool(getattr(srv, "_owned_cleanup_done", False)) if srv is not None else False
        if not already_stopped or _wsr._has_active_owned_resources(sv):
            _wsr.stop_owned_resources(sv)
            if srv is not None:
                srv._owned_cleanup_done = True
        _wsr.drain_owned_resources(sv, timeout=drain_timeout)
    except Exception:
        pass
    try:
        _stop_owned_procs(grace_seconds=1.5)
    except Exception:
        pass
    try:
        from loop import cli_warm_pool as _cwp_exit

        _cwp_exit.shutdown_all()
    except Exception:
        pass
    try:
        OE.get_event_bus().shutdown(timeout=1.5)
    except Exception:
        pass


def _reload_host_mcp_from_config(config_arg: str | None) -> None:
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


def _start_cli_quota_prewarm(*, delay: float = 1.5, stop_event: threading.Event | None = None) -> threading.Thread:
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


# 启动本机 HTTP 服务并恢复未结束的持久操作，程序退出时回收实际拥有的进程。
def main(argv=None) -> int:
    global POLICY, SCHEDULED_TASKS, TOKEN, INSTANCE_ID, _SERVER_RUN_COUNT, _ATTACH_PROC_FAMILY
    ap = argparse.ArgumentParser(description="harness 本地 API")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--data-dir", default=None,
                    help="覆盖可写数据目录（等同于设置 HARNESS_DATA）")
    ap.add_argument("--ready-file", default=None,
                    help="绑定监听成功后原子写入就绪元信息 JSON 的路径，退出时清理")
    ap.add_argument("--headless", action="store_true",
                    help="无头嵌入模式：跳过图谱副核心预加载、watchtower 和 CLI 额度预热")
    ap.add_argument("--host-mcp-config", default=None,
                    help="宿主注入 MCP 配置文件路径或 JSON（设置 MODOT_HOST_MCP_CONFIG 并启动加载）")
    ap.add_argument("--parent-pid", type=int, default=0,
                    help="监听宿主父进程 PID，父进程退出后自动优雅关闭服务")
    ap.add_argument("--policy", default=None,
                    choices=POLICY_CHOICES,
                    help="门禁级别（进程级默认）。不给就用上次在界面上选的那一档，"
                         "再没有就是 workspace。trusted 只给调试用 —— "
                         "它意味着模型能读写工作目录外的任何东西")
    ap.add_argument("--token", action="store_true",
                    help="只打印这把钥匙然后退出（命令行调试用；不启动服务）")
    a = ap.parse_args(argv)

    if a.data_dir:
        _bind_data_dir(a.data_dir)

    if a.headless:
        os.environ.setdefault("MODOT_DISABLE_CLI_PREWARM", "1")

    # ★ 钥匙要在起服务**之前**定下来：起完之后再定，中间那几毫秒是敞开的。
    try:
        TOKEN, _src = load_token(mint=True)
    except OSError:
        get_logger(__name__).error("✗ 没有可用的钥匙，服务不起（不能退回「裸奔」）")
        return 2
    if a.token:
        # 只打印钥匙本身，方便 `TOKEN=$(python bin/server.py --token)`。
        print(TOKEN)
        return 0
    if a.port < 0 or a.port > 65535:
        get_logger(__name__).error("✗ 无效端口：%d（须在 0~65535 之间）" % a.port)
        return 2
    # 顺手把端口占用也查了（今天实测：两个进程蹲同一个端口，请求落到旧的那个上，
    # 表现是"更新了但功能没出现"）。--port 0 为系统分配临时端口，跳过占用检查。
    if a.port != 0 and _port_busy(a.port):
        get_logger(__name__).error('✗ 端口 %d 已经被别的进程占着 —— 先关掉它，或换个 --port。' % a.port)
        return 2

    parent_monitor: _ParentProcessMonitor | None = None
    if a.parent_pid and a.parent_pid > 0:
        parent_monitor = _ParentProcessMonitor(a.parent_pid)
        if not parent_monitor.bind():
            parent_monitor.close()
            get_logger(__name__).error("父进程已退出，取消无头服务启动。")
            return 0

    if _SERVER_RUN_COUNT > 0:
        INSTANCE_ID = uuid.uuid4().hex
    _SERVER_RUN_COUNT += 1
    run_instance_id = INSTANCE_ID

    _prev_attach_family = _ATTACH_PROC_FAMILY
    _ATTACH_PROC_FAMILY = bool(a.headless or (a.parent_pid and a.parent_pid > 0))
    srv: WorkbenchHTTPServer | None = None
    imagine_jobs = None
    _prewarm_stop = threading.Event()
    _watchdog_stop = threading.Event()
    watchdog_thread: threading.Thread | None = None
    ready_file_path: Path | None = None
    try:
        # 首次开图会并发读取图谱和副核心状态。先在主线程加载两者共用的运行时（无头模式跳过）。
        if not a.headless:
            from loop import atlas_sidecar  # noqa: F401

        POLICY = a.policy or _load_policy() or "workspace"
        # ★ 打包形态第一次启动：把模板/记忆树/配置从程序目录拷到数据目录（只拷缺的）。
        #   开发形态下这是空操作（两个根是同一个）。
        _sd = P.seed()
        if _sd.get("copied"):
            print("首次启动：把模板拷到数据目录 —— %s" % "；".join(_sd["copied"]))
        if _sd.get("error"):
            print("✗ 数据目录有问题：%s" % _sd["error"])
        if parent_monitor is not None and not parent_monitor.is_alive():
            return 0
        # Snapshot before the queue can create tickets for this process's new sends.
        from loop import conversation_recovery
        tickets = conversation_recovery.candidates(RUNS)
        # 恢复上次服务退出时仍在等待的暂停/插话；claimed 不自动重放，防止重复起任务。
        OPS.recover(ROOT)
        try:
            from loop import change_history
            change_history.recover_pending_cli_changes()
        except Exception:
            logging.getLogger(__name__).exception("Pending CLI change recovery failed")
        _recover_pending()
        from loop import check_sessions, project_processes
        check_sessions.recover()
        project_processes.recover()
        if parent_monitor is not None and not parent_monitor.is_alive():
            return 0
        # 旁路观察：跨委托的文件争用（只记、只投通知，不拦任何写；无头模式跳过）。
        if not a.headless:
            _watchtower_start()
        _reload_host_mcp_from_config(a.host_mcp_config)
        srv = WorkbenchHTTPServer(("127.0.0.1", a.port), H)
        bound_host = str(srv.server_address[0])
        bound_port = int(srv.server_address[1])
        base_url = "http://%s:%d" % (bound_host, bound_port)
        _set_active_server(srv)
        _install_shutdown_signals(srv)
        if parent_monitor is not None:
            if not parent_monitor.is_alive():
                _mark_shutting_down(srv)
                return 0
            watchdog_thread = _start_parent_watchdog(
                a.parent_pid,
                lambda: _request_shutdown(delay=0.0),
                stop_event=_watchdog_stop,
                monitor=parent_monitor,
            )
        from loop import agent_gateway
        agent_gateway.origin = base_url
        from loop import conversation_record, imagine_jobs as _imagine_jobs, repository_staging, scheduled_tasks, subtasks
        imagine_jobs = _imagine_jobs
        if _is_shutting_down(srv) or (parent_monitor is not None and not parent_monitor.is_alive()):
            _mark_shutting_down(srv)
            return 0
        SCHEDULED_TASKS = scheduled_tasks.Scheduler(_self_mod())
        SCHEDULED_TASKS.start()
        threading.Thread(target=imagine_jobs.recover, args=(_resolve_sid,), daemon=True).start()
        threading.Thread(target=conversation_record.recover, args=(_resolve_sid,), daemon=True).start()
        threading.Thread(target=repository_staging.recover, name="repository-staging-recovery", daemon=True).start()
        from loop import project_task_view, project_transaction

        def recover_projects(store):
            if _is_shutting_down(srv):
                return
            project_transaction.recover(store)
            subtasks.recover(_self_mod())
            conversation_recovery.recover(_self_mod(), tickets)

        threading.Thread(target=recover_projects, args=(project_task_view.store(),),
                         name="project-write-staging-recovery", daemon=True).start()
        from loop import checkout_reclaim
        checkout_reclaim.start(_self_mod())
        from loop import sandbox_lifecycle
        sandbox_lifecycle.start_recovery(P.data_root())
        print("harness 接口：%s/api/health" % base_url)
        # ★ 说清钥匙从哪来，但**不打印钥匙本身**：控制台会被截图、会进日志。
        print("接口钥匙：%s（`python bin/server.py --token` 查看）" % _src)
        print("门禁：%s（%s）" % (POLICY, "工作目录内自由，出界拒绝"
                                  if POLICY == "workspace" else POLICY))
        if not a.headless and os.environ.get("MODOT_DISABLE_CLI_PREWARM") != "1":
            _start_cli_quota_prewarm(delay=1.5, stop_event=_prewarm_stop)
        if a.ready_file:
            ready_payload = {
                "pid": os.getpid(),
                "port": bound_port,
                "host": bound_host,
                "baseUrl": base_url,
                "instanceId": run_instance_id,
                "protocol": "v2",
                "headless": bool(a.headless),
                "tokenPath": str(TOKEN_PATH),
            }
            ready_file_path = _write_ready_file(
                Path(a.ready_file),
                ready_payload,
                before_publish=lambda: (
                    not _is_shutting_down(srv)
                    and (parent_monitor is None or parent_monitor.is_alive())
                ),
                enter_service=lambda: (
                    (parent_monitor is None or parent_monitor.is_alive()) and _enter_serve_loop(srv)
                ),
            )
            if ready_file_path is None:
                _mark_shutting_down(srv)
                return 0
        if ready_file_path is not None or _enter_serve_loop(srv):
            try:
                srv.serve_forever()
            finally:
                _leave_serve_loop(srv)
    except KeyboardInterrupt:
        print("\n停了。")
    finally:
        _watchdog_stop.set()
        _prewarm_stop.set()
        if watchdog_thread is not None and watchdog_thread is not threading.current_thread():
            watchdog_thread.join(timeout=1.0)
        if srv is not None:
            _shutdown_server_resources(_self_mod(), srv)
            _set_active_server(None)
        if imagine_jobs is not None:
            try:
                imagine_jobs.close()
            except Exception:
                pass
        scheduler_obj = globals().get("SCHEDULED_TASKS")
        if scheduler_obj is not None:
            try:
                scheduler_obj.close()
            except Exception:
                pass
        if srv is not None:
            try:
                srv.server_close()
            except Exception:
                pass
        try:
            from loop import verification_workspace

            verification_workspace.cleanup()
        except Exception:
            pass
        if ready_file_path is not None:
            _cleanup_ready_file(ready_file_path, run_instance_id)
        if parent_monitor is not None:
            parent_monitor.close()
        _ATTACH_PROC_FAMILY = _prev_attach_family
    return 0


if __name__ == "__main__":
    sys.exit(main())
