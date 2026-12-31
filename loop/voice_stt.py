"""Local-first 4-tier voice dictation STT engine.

Routing tiers (mode="auto"):
  1. Explicit host/settings STT (`HARNESS_STT_BASE_URL` / `voice_stt.json` / `HARNESS_LOCAL_STT_CMD`).
  2. Smart auto-reuse of configured `models.json` profiles with protocol/model mapping.
  3. Zero-key offline neural STT (`sherpa-onnx` + `SenseVoiceSmall int8`) with CN-mirror download manager.
  4. Zero-download Day-0 OS native fallback (Windows SAPI persistent worker / macOS Speech hook).
"""
from __future__ import annotations

import array, atexit, base64, contextlib, hashlib, io, json, math, os, platform, re
import shlex, shutil, socket, subprocess, sys, tarfile, tempfile, threading, time
import urllib.error, urllib.parse, urllib.request, uuid, wave, zipfile
from pathlib import Path
from typing import Any, Iterator

VOICE_AUDIO_MAX_BYTES = 16 * 1024 * 1024
VOICE_MODES: tuple[str, ...] = ("auto", "local_neural", "provider", "custom", "os_native")
TARGET_SAMPLE_RATE, MAX_DECODED_SAMPLES = 16000, 16000 * 180
MIN_RECORDING_DURATION_MS, MIN_AUDIO_PEAK, MIN_AUDIO_RMS = 250, 120, 18.0
DEFAULT_WORKER_IDLE_SEC, MAX_EXTRACT_BYTES, UNSUPPORTED_CACHE_TTL_SEC = 300.0, 600 * 1024 * 1024, 1800.0
LOCAL_MODEL_ID, LOCAL_MODEL_DISPLAY_NAME, LOCAL_MODEL_ESTIMATED_MB = "sense-voice-small-int8", "SenseVoiceSmall (int8)", 228
SHERPA_VERSION = "2.0.4"

# Verified live CN-reachable mirrors + official fallbacks (probed HTTP 200).
MODEL_FILES_SPEC: tuple[dict[str, Any], ...] = (
    {
        "filename": "model.int8.onnx", "size": 239233841,
        "sha256": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
        "mirrors": (
            ("modelscope.cn", "https://www.modelscope.cn/models/pengzhendong/sherpa-onnx-sense-voice-zh-en-ja-ko-yue/resolve/master/model.int8.onnx"),
            ("hf-mirror.com", "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/model.int8.onnx"),
        ),
    },
    {
        "filename": "tokens.txt", "size": 315894,
        "sha256": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
        "mirrors": (
            ("modelscope.cn", "https://www.modelscope.cn/models/pengzhendong/sherpa-onnx-sense-voice-zh-en-ja-ko-yue/resolve/master/tokens.txt"),
            ("hf-mirror.com", "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/tokens.txt"),
        ),
    },
)
MODEL_ARCHIVE_FALLBACK: dict[str, Any] = {
    "mirror": "github.com", "size": 162500000,
    "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2",
}
RUNTIME_PACKAGE_MIRRORS: tuple[tuple[str, str], ...] = (
    ("pypi.tuna.tsinghua.edu.cn", "https://pypi.tuna.tsinghua.edu.cn/packages/"),
    ("mirrors.aliyun.com", "https://mirrors.aliyun.com/pypi/packages/"),
    ("files.pythonhosted.org", "https://files.pythonhosted.org/packages/"),
)
RUNTIME_SIMPLE_MIRRORS: tuple[tuple[str, str], ...] = (
    ("pypi.tuna.tsinghua.edu.cn", "https://pypi.tuna.tsinghua.edu.cn/simple/"),
    ("mirrors.aliyun.com", "https://mirrors.aliyun.com/pypi/simple/"),
    ("pypi.org", "https://pypi.org/simple/"),
)
RUNTIME_WHEELS: dict[tuple[str, str], tuple[str, tuple[str, int, str], tuple[str, int, str]]] = {
    ("win32", "amd64"): ("win_amd64", ("17/1c/c257f40d17c228c627961f7d65fbb2aa4397c7393cb6779b99eeb32f9947/sherpa_onnx_core-2.0.4-py3-none-win_amd64.whl", 18346926, "c4ae7a06bedc35b52f1278c2dbddd5d33758ae0573a11357bcf87577c8502574"), ("2a/75/c07ceae87b318f2dd462fb43914a4311ec2b050897a3708b603a390b724e/sherpa_onnx-2.0.4-cp313-cp313-win_amd64.whl", 2837009, "b2ebde323122c5fc999fc12c86c928366345821b919055b6b46e5d172fea17c8")),
    ("win32", "arm64"): ("win_arm64", ("3c/de/545af9003993f8e0ba6b282c35dfe3c239e9527a8641ee48c0a28ac8da17/sherpa_onnx_core-2.0.4-py3-none-win_arm64.whl", 17480540, "426811f4dccde002b962a422e4baa77e17f4089f3eac018621fc0d8701244d43"), ("78/21/b6e02027f6a49ee2146b0a66b19b2582de61c26fef415f7c25a7d879f461/sherpa_onnx-2.0.4-cp313-cp313-win_arm64.whl", 2759172, "499e4525747e6f60ad626f8283cd73b14126d4f270a8c9e6dcfbb33d11e5ced1")),
    ("darwin", "arm64"): ("macosx_11_0_arm64", ("23/9b/28d6b76762ced68a3f90328b14117edece2e833f276526b4ef24a1d1197e/sherpa_onnx_core-2.0.4-py3-none-macosx_11_0_arm64.whl", 10553817, "e5ee190b0ec1ffb00b8bacb1b4b3aed1ad6ae4d4d16b9a4f245244cfe9c18e4a"), ("37/65/86a158fb7f9b1b5722d9cc74b88b78a48eaa882c2c2ae8071d71120627a0/sherpa_onnx-2.0.4-cp313-cp313-macosx_11_0_arm64.whl", 2856194, "64f2aec8f62cc26ce3c70575325e87fe1ecbfc17d83ba07c3eaa426b7364e812")),
    ("darwin", "x86_64"): ("macosx_10_15_x86_64", ("45/a3/2f56430a1ee89285ff7777d340a1ea243cec3344e72d2c57b8987477fdb2/sherpa_onnx_core-2.0.4-py3-none-macosx_10_15_x86_64.whl", 11987278, "aa987e6d3bc75b09608cb15b77d6310f5ca68e20c0ed0fd47cf973b1b3f852ca"), ("bf/a3/14e160ce7be68f55d1c308393dea04832ebf97e506686e96be4351010537/sherpa_onnx-2.0.4-cp313-cp313-macosx_10_15_x86_64.whl", 3137956, "641a86769ebc0dfd21618952ed4e4d1688f37ea4aa786f8195cab17759d37d9c")),
    ("linux", "x86_64"): ("manylinux2014_x86_64", ("eb/49/72fc824414b42d3f0729f9b6ed7f43c1c506b085b0f927f6217ebcbe6c02/sherpa_onnx_core-2.0.4-py3-none-manylinux2014_x86_64.whl", 11797675, "085a997fd0d12f1b0dcc98c72dfeed8127be31d88399fb28122c524cb4585698"), ("6a/ca/f4ddeaa7ac802ff2097fa5535149ece68765334f6dc707d8e6373fe7a36e/sherpa_onnx-2.0.4-cp313-cp313-manylinux2014_x86_64.manylinux_2_17_x86_64.whl", 5155286, "95bdde099e4dceb73d8579ee4a3840d0493522434345b80408f12cd1e2137079")),
    ("linux", "arm64"): ("manylinux2014_aarch64", ("5a/70/2f2e7e829a55e445dd63ab1833e4fdb7853f22eb35d165dff7175356ffec/sherpa_onnx_core-2.0.4-py3-none-manylinux2014_aarch64.whl", 14456127, "a3660eb06de68740740877fc9362ef871f2ea37f9bc4b9daf1b6309f5ede54a0"), ("1d/98/85fec18177d519e7a78f5dfea45455334785c65a99017c4231559c0aaac4/sherpa_onnx-2.0.4-cp313-cp313-manylinux2014_aarch64.manylinux_2_17_aarch64.whl", 4901122, "e6d37cbc0c68f944e22dd920b26dcabf7a83c395ed05d99165c06ab8c1fc83e8")),
}
VOICE_MIME_TO_EXT: dict[str, str] = {
    "audio/webm": ".webm", "video/webm": ".webm", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/wave": ".wav", "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a",
    "audio/m4a": ".m4a", "audio/x-m4a": ".m4a", "audio/ogg": ".ogg", "audio/opus": ".ogg",
    "audio/flac": ".flac", "audio/aac": ".aac", "application/octet-stream": ".webm",
}
KNOWN_UNSUPPORTED_STT_HOSTS: tuple[str, ...] = (
    "anthropic.com", "deepseek.com", "moonshot.cn", "minimax.cn",
    "minimaxi.com", "minimax.io", "x.ai", "cohere.ai", "perplexity.ai",
)
PROVIDER_STT_RULES: tuple[tuple[tuple[str, ...], str, str, str, str, str, str, str, bool], ...] = (
    (("siliconflow.cn", "siliconflow.com"), "siliconflow", "SiliconFlow", "openai_transcriptions", "FunAudioLLM/SenseVoiceSmall", "", "provider_siliconflow", "硅基流动 (SenseVoiceSmall)", False),
    (("bigmodel.cn",), "zhipu", "智谱 GLM", "openai_transcriptions", "glm-asr-2512", "", "provider_zhipu", "智谱清言 (GLM-ASR)", True),
    (("groq.com",), "groq", "Groq", "openai_transcriptions", "whisper-large-v3-turbo", "", "provider_groq", "Groq (Whisper Large v3 Turbo)", False),
    (("openai.com",), "openai", "OpenAI", "openai_transcriptions", "gpt-4o-mini-transcribe", "whisper-1", "provider_openai", "OpenAI (gpt-4o-mini-transcribe)", False),
)
_SENSEVOICE_TAG_RX = re.compile(r"<\|[^|<>]{1,24}\|>")
_UNSUPPORTED_LOCK = threading.Lock()
_UNSUPPORTED_ENDPOINT_CACHE: dict[tuple[str, str], float] = {}

class AudioDecodeError(Exception):
    """Raised when raw audio bytes cannot be decoded into PCM."""

# ── Helpers ─────────────────────────────────────────────────────────────────

def voice_mime_to_ext(raw_mime: str) -> tuple[str, str]:
    base = str(raw_mime or "").split(";", 1)[0].strip().lower()
    return (base, VOICE_MIME_TO_EXT[base]) if base in VOICE_MIME_TO_EXT else ("audio/webm", ".webm")

def sanitize_voice_language(raw: object) -> str:
    val = str(raw or "").strip()
    return val if (val and val.lower() != "auto" and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}", val)) else ""

def _mask_api_key(key: str) -> str:
    k = str(key or "").strip()
    return "" if not k else ("•" * len(k) if len(k) <= 8 else f"{k[:4]}…{k[-4:]}")

def _redact_secret_text(text: str, *secrets: str) -> str:
    out = str(text or "")
    for sec in secrets:
        s = str(sec or "").strip()
        if len(s) >= 6:
            out = out.replace(s, "[REDACTED]")
    try:
        from loop.evidence_redaction import redact as _ev_redact
        out = str(_ev_redact(out))
    except Exception:
        pass
    return out

def _validate_http_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    if any(ord(c) < 33 for c in cleaned) or "\\" in cleaned:
        raise ValueError("URL 包含无效空白或控制字符")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("地址必须以 http:// 或 https:// 开头")
    _ = parsed.port
    return cleaned.rstrip("/")

def _voice_timeout(env_name: str, default: float = 45.0) -> float:
    try:
        val = float((os.environ.get(env_name) or "").strip() or default)
    except ValueError:
        val = default
    return max(5.0, min(120.0, val))

def _make_error(
    code: str, error_zh: str, error_en: str, *, detail: str = "", suggestion: str = "",
    audio_metrics: dict[str, Any] | None = None, upstream_status: int | None = None,
    can_download_local: bool | None = None, http_status: int | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "code": code, "errorCode": code, "error": error_zh, "message": error_zh, "errorEn": error_en}
    if detail:
        out["detail"] = detail
    if suggestion:
        out["suggestion"] = suggestion
    if audio_metrics is not None:
        out["audioMetrics"] = audio_metrics
    if upstream_status is not None:
        out["upstreamStatus"] = int(upstream_status)
    if can_download_local is not None:
        out["canDownloadLocalModel"] = bool(can_download_local)
    if http_status is not None:
        out["httpStatus"] = int(http_status)
    return out

def _make_success(
    *, text: str, engine: str, engine_label: str, accuracy_tier: str, provider: str, model: str,
    language: str, elapsed_ms: int, audio_metrics: dict[str, Any] | None = None,
    fallback_notice: dict[str, Any] | None = None,
) -> dict[str, Any]:
    metrics = audio_metrics or {"durationMs": elapsed_ms, "rms": 0.0, "peak": 0, "sampleRate": TARGET_SAMPLE_RATE, "channels": 1}
    out: dict[str, Any] = {
        "ok": True, "text": text, "engine": engine, "engineLabel": engine_label, "accuracyTier": accuracy_tier,
        "provider": provider, "model": model, "language": language,
        "durationMs": int(metrics.get("durationMs") if audio_metrics else elapsed_ms), "elapsedMs": int(elapsed_ms),
        "rms": float(metrics.get("rms") or 0.0), "peak": int(metrics.get("peak") or 0), "audioMetrics": metrics,
    }
    if fallback_notice:
        out["fallbackNotice"] = fallback_notice
    return out

def _platform_arch_key() -> tuple[str, str]:
    plat = "linux" if sys.platform.startswith("linux") else sys.platform
    mach = (platform.machine() or "").lower()
    arch = ("amd64" if plat == "win32" else "x86_64") if mach in ("amd64", "x86_64", "x64") else ("arm64" if mach in ("arm64", "aarch64") else mach)
    return plat, arch

@contextlib.contextmanager
def _temp_audio_file(raw_bytes: bytes, prefix: str, suffix: str) -> Iterator[Path]:
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=prefix, suffix=suffix, delete=False) as tf:
            tf.write(raw_bytes)
            tmp = Path(tf.name)
        yield tmp
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

def _subproc_run(argv: list[str], *, timeout: float, input_bytes: bytes | None = None, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict[str, Any] = {"shell": False, "capture_output": True, "timeout": timeout}
    if input_bytes is not None:
        kwargs["input"] = input_bytes
    if extra_env is not None:
        kwargs["env"] = {**os.environ, **extra_env}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(argv, **kwargs)

def _parse_json_transcript(raw_txt: str, default_lang: str) -> tuple[str, str]:
    text, lang = raw_txt, default_lang
    if raw_txt.startswith("{"):
        try:
            parsed = json.loads(raw_txt)
            if isinstance(parsed, dict):
                text = str(parsed.get("text") or parsed.get("transcript") or "").strip()
                if isinstance(parsed.get("language"), str) and parsed["language"].strip():
                    lang = parsed["language"].strip()
        except ValueError:
            pass
    return text, lang

# ── Audio Decoder (Stdlib Wave + Bundled PyAV + Optional FFmpeg, Zero NumPy) ─

def _packed_bytes_to_mono(raw: bytes, typecode: str, channels: int, scale: float, *, swap_be: bool = False) -> list[float]:
    arr = array.array(typecode)
    arr.frombytes(raw)
    if swap_be and sys.byteorder == "big":
        arr.byteswap()
    if channels == 1:
        return list(arr) if scale == 1.0 else [x * scale for x in arr]
    inv = scale / channels
    return [sum(arr[i : i + channels]) * inv for i in range(0, len(arr), channels)]

def _decode_wav_stdlib(raw_bytes: bytes) -> tuple[list[float], int]:
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            ch, sw, rate, nframes = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
            if ch <= 0 or rate <= 0 or sw not in (1, 2, 3, 4):
                raise AudioDecodeError("不支持的 WAV PCM 参数")
            raw_pcm = wf.readframes(min(nframes, int(max(1, (MAX_DECODED_SAMPLES / TARGET_SAMPLE_RATE) * rate)) + rate))
    except AudioDecodeError:
        raise
    except Exception as exc:
        raise AudioDecodeError(f"WAV 解析失败: {exc}") from exc
    fb = ch * sw
    raw_pcm = raw_pcm[: (len(raw_pcm) // fb) * fb]
    if not raw_pcm:
        return [], rate
    if sw == 2:
        return _packed_bytes_to_mono(raw_pcm, "h", ch, 1.0 / 32768.0, swap_be=True), rate
    if sw == 4:
        return _packed_bytes_to_mono(raw_pcm, "i", ch, 1.0 / 2147483648.0, swap_be=True), rate
    if sw == 1:
        inv = 1.0 / (128.0 * ch)
        return ([(b - 128) * inv for b in raw_pcm] if ch == 1 else [sum(raw_pcm[i + c] - 128 for c in range(ch)) * inv for i in range(0, len(raw_pcm), ch)]), rate
    out, inv = [], 1.0 / (8388608.0 * ch)
    for i in range(0, len(raw_pcm), fb):
        acc = 0
        for c in range(ch):
            o = i + c * 3
            v = raw_pcm[o] | (raw_pcm[o + 1] << 8) | (raw_pcm[o + 2] << 16)
            acc += v - 0x1000000 if (v & 0x800000) else v
        out.append(acc * inv)
    return out, rate

def _frame_to_mono_floats(frame: Any) -> list[float]:
    fmt = frame.format
    fmt_name, is_planar = str(getattr(fmt, "name", "") or ""), bool(getattr(fmt, "is_planar", False))
    n, ch = int(getattr(frame, "samples", 0) or 0), max(1, int(getattr(frame.layout, "nb_channels", 1) or 1))
    if n <= 0:
        return []
    base = fmt_name[:-1] if (is_planar and fmt_name.endswith("p")) else fmt_name
    if base == "u8":
        if is_planar:
            ps = [bytes(frame.planes[c])[:n] for c in range(min(ch, len(frame.planes)))]
            return [sum(p[i] - 128 for p in ps) / (128.0 * max(1, len(ps))) for i in range(n)]
        raw = bytes(frame.planes[0])[: n * ch]
        return [sum(raw[i + c] - 128 for c in range(ch)) / (128.0 * ch) for i in range(0, len(raw), ch)]
    tmap = {"flt": ("f", 4, 1.0), "dbl": ("d", 8, 1.0), "s16": ("h", 2, 1.0 / 32768.0), "s32": ("i", 4, 1.0 / 2147483648.0)}
    if base not in tmap:
        raise AudioDecodeError(f"不支持的音频采样格式: {fmt_name}")
    tc, sz, scale = tmap[base]
    if is_planar:
        arrs = []
        for c in range(min(ch, len(frame.planes))):
            a = array.array(tc); a.frombytes(bytes(frame.planes[c])[: n * sz]); arrs.append(a)
        if not arrs:
            return []
        if len(arrs) == 1:
            return list(arrs[0]) if scale == 1.0 else [x * scale for x in arrs[0]]
        inv = scale / len(arrs)
        return [sum(p[i] for p in arrs) * inv for i in range(n)]
    return _packed_bytes_to_mono(bytes(frame.planes[0])[: n * ch * sz], tc, ch, scale)

def _decode_with_pyav(raw_bytes: bytes, mime_type: str) -> tuple[list[float], int]:
    try:
        import av  # type: ignore
    except Exception as exc:
        raise AudioDecodeError(f"音频解码模块不可用: {exc}") from exc
    clean_mime, _ = voice_mime_to_ext(mime_type)
    hints = {"audio/webm": ["matroska,webm", None], "video/webm": ["matroska,webm", None], "audio/mp4": ["mp4", "mov", None], "audio/m4a": ["mp4", "mov", None], "audio/x-m4a": ["mp4", "mov", None], "audio/ogg": ["ogg", None], "audio/opus": ["ogg", None], "audio/mpeg": ["mp3", None], "audio/mp3": ["mp3", None]}.get(clean_mime, [None])
    last_err: Exception | None = None
    for hint in hints:
        try:
            with av.open(io.BytesIO(raw_bytes), **({"mode": "r", "format": hint} if hint else {"mode": "r"})) as container:
                stream = next((s for s in container.streams if s.type == "audio"), None)
                if stream is None:
                    raise AudioDecodeError("音频容器中未找到有效音轨")
                rate, mono = int(getattr(stream, "rate", 0) or 0), []
                max_in = int(max(1, (MAX_DECODED_SAMPLES / TARGET_SAMPLE_RATE) * max(rate, 48000))) + 48000
                for frame in container.decode(stream):
                    rate = rate or int(getattr(frame, "sample_rate", 0) or 0)
                    mono.extend(_frame_to_mono_floats(frame))
                    if len(mono) >= max_in:
                        break
                return mono, (rate if rate > 0 else 48000)
        except AudioDecodeError:
            raise
        except Exception as exc:
            last_err = exc
    raise AudioDecodeError(f"无法解码音频数据: {last_err}") from last_err

def _decode_with_ffmpeg_fallback(raw_bytes: bytes) -> tuple[list[float], int] | None:
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    try:
        proc = _subproc_run([ff, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", str(TARGET_SAMPLE_RATE), "-f", "wav", "pipe:1"], timeout=15.0, input_bytes=raw_bytes)
        if proc.returncode == 0 and proc.stdout[:4] == b"RIFF":
            return _decode_wav_stdlib(proc.stdout)
    except Exception:
        pass
    return None

def _resample_mono_to_16k(samples: list[float], src_rate: int) -> array.array:
    if not samples or src_rate <= 0:
        return array.array("h")
    if src_rate == TARGET_SAMPLE_RATE:
        floats = samples[:MAX_DECODED_SAMPLES]
    elif src_rate % TARGET_SAMPLE_RATE == 0:
        step = src_rate // TARGET_SAMPLE_RATE
        limit = min(len(samples) - (len(samples) % step), MAX_DECODED_SAMPLES * step)
        floats = [sum(samples[i : i + step]) / step for i in range(0, limit, step)]
    else:
        ratio = src_rate / float(TARGET_SAMPLE_RATE)
        out_len, last = min(MAX_DECODED_SAMPLES, max(1, int(round(len(samples) / ratio)))), len(samples) - 1
        floats = [samples[last] if int(i * ratio) >= last else samples[int(i * ratio)] * (1.0 - (i * ratio - int(i * ratio))) + samples[int(i * ratio) + 1] * (i * ratio - int(i * ratio)) for i in range(out_len)]
    pcm = array.array("h")
    for v in floats:
        iv = int(round(v * 32767.0))
        pcm.append(32767 if iv > 32767 else (-32768 if iv < -32768 else iv))
    return pcm

def _pcm16_to_wav_and_metrics(pcm: array.array, sample_rate: int = TARGET_SAMPLE_RATE) -> tuple[bytes, dict[str, Any]]:
    n = len(pcm)
    if n <= 0:
        return b"", {"durationMs": 0, "rms": 0.0, "peak": 0, "sampleRate": sample_rate, "channels": 1}
    peak, sum_sq = 0, 0.0
    for s in pcm:
        a = -s if s < 0 else s
        if a > peak:
            peak = a
        sum_sq += float(s) * float(s)
    raw_le = array.array("h", pcm)
    if sys.byteorder == "big":
        raw_le.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sample_rate); wf.writeframes(raw_le.tobytes())
    return buf.getvalue(), {"durationMs": int(round((n * 1000.0) / sample_rate)), "rms": round(math.sqrt(sum_sq / n), 2), "peak": int(peak), "sampleRate": sample_rate, "channels": 1}

def decode_audio_to_wav16k(raw_bytes: bytes, mime_type: str = "audio/webm") -> tuple[bytes, dict[str, Any]]:
    """Decode WAV/WebM/MP4/OGG/MP3 bytes into 16kHz mono PCM16 WAV + AudioMetrics."""
    if not raw_bytes or len(raw_bytes) < 12:
        raise AudioDecodeError("音频数据为空或格式不完整")
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        mono, rate = _decode_wav_stdlib(raw_bytes)
    else:
        try:
            mono, rate = _decode_with_pyav(raw_bytes, mime_type)
        except AudioDecodeError:
            fb = _decode_with_ffmpeg_fallback(raw_bytes)
            if fb is None:
                raise
            mono, rate = fb
    pcm = _resample_mono_to_16k(mono, rate)
    if len(pcm) <= 0:
        raise AudioDecodeError("音频中未解码出有效采样点")
    return _pcm16_to_wav_and_metrics(pcm, TARGET_SAMPLE_RATE)

def _check_audio_metrics_gate(metrics: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    dur, peak, rms = int(metrics.get("durationMs") or 0), int(metrics.get("peak") or 0), float(metrics.get("rms") or 0.0)
    if dur < MIN_RECORDING_DURATION_MS:
        return 400, _make_error("recording_too_short", f"录音时间过短（{dur}ms），请按住或说话至少 0.3 秒后重试。", f"Recording is too short ({dur}ms).", suggestion="请按住麦克风按钮说话后再松开，或单击开始、说完后再次点击停止。", audio_metrics=metrics)
    if peak < MIN_AUDIO_PEAK or rms < MIN_AUDIO_RMS:
        return 400, _make_error("mic_silent", "未检测到有效麦克风声音（录音为静音），请检查麦克风是否静音、系统默认输入设备是否正确或被其他应用独占。", "No microphone audio detected (digital silence).", suggestion="请检查系统声音设置中的默认麦克风并重试。", audio_metrics=metrics)
    return None

# ── Settings & Tier 1 Resolution ────────────────────────────────────────────

def _stt_root_dir(data_root: str | Path) -> Path:
    ov = (os.environ.get("HARNESS_STT_MODEL_DIR") or "").strip()
    return Path(ov) if ov else (Path(data_root) / "models" / "stt")

def _read_voice_settings_file(data_root: str | Path) -> dict[str, Any]:
    p = Path(data_root) / "voice_stt.json"
    if not p.is_file():
        return {}
    try:
        parsed = json.loads(p.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}

def _write_voice_settings_file(data_root: str | Path, data: dict[str, Any]) -> None:
    p = Path(data_root) / "voice_stt.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    os.replace(str(tmp), str(p))

def _normalize_mode(raw: object) -> str:
    val = str(raw or "").strip().lower()
    return val if val in VOICE_MODES else "auto"

def _parse_local_cmd(raw_val: object) -> list[str]:
    if isinstance(raw_val, list):
        parts = [str(x).strip() for x in raw_val if isinstance(x, str) and str(x).strip()]
        return [] if any("\x00" in p or "\r" in p or "\n" in p for p in parts) else parts
    raw = str(raw_val or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        return _parse_local_cmd(parsed) if isinstance(parsed, list) else []
    try:
        tokens = shlex.split(raw, posix=(os.name != "nt"))
    except ValueError:
        return []
    out = []
    for tok in tokens:
        t = tok.strip()
        if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"'):
            t = t[1:-1]
        if t and "\x00" not in t and "\r" not in t and "\n" not in t:
            out.append(t)
    return out

def _resolve_tier1(data_root: str | Path) -> dict[str, Any]:
    fc = _read_voice_settings_file(data_root)
    env_url, env_key = (os.environ.get("HARNESS_STT_BASE_URL") or "").strip(), (os.environ.get("HARNESS_STT_API_KEY") or "").strip()
    env_model, env_cmd = (os.environ.get("HARNESS_STT_MODEL") or "").strip(), (os.environ.get("HARNESS_LOCAL_STT_CMD") or "").strip()
    env_mirror = (os.environ.get("HARNESS_STT_MIRROR_URL") or "").strip()
    f_url, f_key = str(fc.get("baseUrl") or fc.get("base_url") or "").strip(), str(fc.get("apiKey") or fc.get("api_key") or "").strip()
    f_model, f_mirror = str(fc.get("model") or "").strip(), str(fc.get("mirrorUrl") or fc.get("mirror_url") or "").strip()
    f_cmd = fc.get("localCmd") if "localCmd" in fc else fc.get("local_cmd")

    stt_url, stt_key, stt_model = env_url or f_url, env_key or f_key, env_model or f_model or "whisper-1"
    local_cmd = _parse_local_cmd(env_cmd) if env_cmd else _parse_local_cmd(f_cmd)
    source = "env" if (env_url or env_key or env_cmd) else ("file" if (f_url or f_key or local_cmd) else "none")
    invalid_error = ""
    if stt_url:
        try:
            stt_url = _validate_http_url(stt_url)
        except ValueError as exc:
            invalid_error = f"HARNESS_STT_BASE_URL {exc}"
    effective_url = stt_url
    if not effective_url and stt_key:
        effective_url = "https://api.openai.com/v1"
        try:
            from loop import models as _md
            cand = str(_md.resolve("main").get("base_url") or "").strip()
            if (cand.startswith("http://") or cand.startswith("https://")) and not (urllib.parse.urlsplit(cand).hostname or "").lower().endswith("anthropic.com"):
                effective_url = cand.rstrip("/")
        except Exception:
            pass
    return {
        "configured": bool((effective_url and not invalid_error) or local_cmd), "invalidError": invalid_error,
        "source": source, "baseUrl": effective_url, "apiKey": stt_key, "model": stt_model, "localCmd": local_cmd,
        "mirrorUrl": env_mirror or f_mirror, "mode": _normalize_mode(fc.get("mode")),
        "language": sanitize_voice_language(fc.get("language")), "fileBaseUrl": f_url,
        "fileApiKey": f_key, "fileModel": f_model, "fileMirrorUrl": f_mirror,
    }

# ── Tier 2: Smart Auto-Reuse of models.json Profiles ────────────────────────

def _is_host_match(host: str, domain: str) -> bool:
    h, d = host.lower().strip("."), domain.lower().strip(".")
    return h == d or h.endswith("." + d)

def _classify_provider_for_stt(base_url: str, chat_model: str, *, profile_id: str = "", profile_name: str = "", api_key: str = "") -> dict[str, Any]:
    clean_base = str(base_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if clean_base.endswith(suffix):
            clean_base = clean_base[: -len(suffix)].rstrip("/")
            break
    host = (urllib.parse.urlsplit(clean_base).hostname or "").lower()
    common = {"profileId": profile_id, "baseUrl": clean_base, "apiKey": api_key}
    if any(_is_host_match(host, d) for d in KNOWN_UNSUPPORTED_STT_HOSTS):
        return {**common, "profileName": profile_name or host, "providerId": (host.split(".")[-2] if "." in host else host), "protocol": "unsupported", "sttModel": "", "fallbackModel": "", "engine": "", "engineLabel": "", "requiresWav": False, "supported": False}
    for domains, pid, dname, proto, smodel, fb_model, eng, label, req_wav in PROVIDER_STT_RULES:
        if any(_is_host_match(host, d) for d in domains):
            return {**common, "profileName": profile_name or dname, "providerId": pid, "protocol": proto, "sttModel": smodel, "fallbackModel": fb_model, "engine": eng, "engineLabel": label, "requiresWav": req_wav, "supported": True}
    if _is_host_match(host, "generativelanguage.googleapis.com"):
        gm = chat_model if chat_model.lower().startswith("gemini") else "gemini-2.5-flash"
        return {**common, "profileName": profile_name or "Google Gemini", "providerId": "gemini", "protocol": "gemini_inline", "sttModel": gm, "fallbackModel": "gemini-2.0-flash", "engine": "provider_gemini", "engineLabel": f"Google Gemini ({gm})", "requiresWav": True, "supported": True}
    env_model = (os.environ.get("HARNESS_STT_MODEL") or "").strip() or "whisper-1"
    return {**common, "profileName": profile_name or host or "OpenAI Compatible", "providerId": "openai_compat", "protocol": "openai_transcriptions", "sttModel": env_model, "fallbackModel": "", "engine": "provider_openai_compat", "engineLabel": f"模型端点复用 ({profile_name or host})", "requiresWav": False, "supported": True}

def _is_endpoint_cached_unsupported(base_url: str, model: str) -> bool:
    key = (base_url.rstrip("/").lower(), model.strip().lower())
    with _UNSUPPORTED_LOCK:
        ts = _UNSUPPORTED_ENDPOINT_CACHE.get(key)
        if ts is None:
            return False
        if (time.monotonic() - ts) > UNSUPPORTED_CACHE_TTL_SEC:
            _UNSUPPORTED_ENDPOINT_CACHE.pop(key, None)
            return False
        return True

def _mark_endpoint_unsupported(base_url: str, model: str) -> None:
    with _UNSUPPORTED_LOCK:
        _UNSUPPORTED_ENDPOINT_CACHE[(base_url.rstrip("/").lower(), model.strip().lower())] = time.monotonic()

def clear_unsupported_endpoint_cache() -> None:
    with _UNSUPPORTED_LOCK:
        _UNSUPPORTED_ENDPOINT_CACHE.clear()

def _discover_tier2_providers(data_root: str | Path) -> list[dict[str, Any]]:
    raw_entries, seen = [], set()
    def _add(u: str, k: str, m: str, pid: str, pname: str) -> None:
        u, k = str(u or "").strip().rstrip("/"), str(k or "").strip()
        if not u or not k or not (u.startswith("http://") or u.startswith("https://")):
            return
        sig = (u.lower(), hashlib.sha256(k.encode("utf-8")).hexdigest()[:16])
        if sig not in seen:
            seen.add(sig)
            raw_entries.append({"base_url": u, "api_key": k, "model": str(m or "").strip(), "id": pid, "name": pname})

    env_models = (os.environ.get("HARNESS_MODELS") or "").strip()
    cand_paths = ([Path(env_models)] if env_models else []) + [Path(data_root) / "models.json"]
    try:
        from loop import models as _md
        rm = _md.resolve("main")
        _add(rm.get("base_url") or "", rm.get("api_key") or "", rm.get("model") or "", rm.get("profileId") or "main", rm.get("name") or "main")
        if _md.path() not in cand_paths:
            cand_paths.append(_md.path())
    except Exception:
        pass
    models_data: dict[str, Any] = {}
    for mp in cand_paths:
        if mp.is_file():
            try:
                parsed = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    models_data = parsed; break
            except Exception:
                continue
    profiles = models_data.get("profiles") if isinstance(models_data.get("profiles"), list) else []
    main_id = str(models_data.get("main") or "").strip()
    for p in [x for x in profiles if isinstance(x, dict) and x.get("id") == main_id] + [x for x in profiles if isinstance(x, dict) and x.get("id") != main_id]:
        _add(str(p.get("base_url") or ""), str(p.get("api_key") or ""), str(p.get("model") or ""), str(p.get("id") or ""), str(p.get("name") or ""))
    out = []
    for it in raw_entries:
        info = _classify_provider_for_stt(it["base_url"], it["model"], profile_id=it["id"], profile_name=it["name"], api_key=it["api_key"])
        info["cachedUnsupported"] = _is_endpoint_cached_unsupported(info["baseUrl"], info["sttModel"]) if info["supported"] else False
        out.append(info)
    return out

# ── HTTP & Local Command Adapters ───────────────────────────────────────────

def _build_stt_multipart(audio_bytes: bytes, *, mime_type: str, ext: str, model: str, language: str, prompt: str = "") -> tuple[bytes, str]:
    boundary = "----ModotVoiceBoundary" + uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8") for k, v in (("model", model), ("response_format", "json"), ("language", language), ("prompt", prompt[:400])) if v]
    safe_ext = ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ".webm"
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="dictation{safe_ext}"\r\nContent-Type: {mime_type}\r\n\r\n'.encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"

def _opener_for_url(url: str) -> urllib.request.OpenerDirector:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return urllib.request.build_opener(urllib.request.ProxyHandler({})) if host in ("127.0.0.1", "localhost", "::1") else urllib.request.build_opener()

def _http_post_stt(endpoint: str, body_bytes: bytes, headers: dict[str, str], api_key: str) -> tuple[int, str | dict[str, Any], bool]:
    req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="POST")
    try:
        with _opener_for_url(endpoint).open(req, timeout=_voice_timeout("HARNESS_STT_TIMEOUT", 45.0)) as resp:
            return 200, resp.read(2 * 1024 * 1024).decode("utf-8", "replace").strip(), False
    except urllib.error.HTTPError as err:
        try:
            err_raw = err.read(2048).decode("utf-8", "replace").strip()
        except Exception:
            err_raw = ""
        code, safe = int(err.code), _redact_secret_text(err_raw, api_key)[:300]
        if code in (401, 403):
            return 502, _make_error("stt_auth_failed", "语音识别服务鉴权失败，请检查 STT API Key 配置。", "Speech-to-text authentication failed.", detail=safe, upstream_status=code, can_download_local=True), False
        if code == 429:
            return 502, _make_error("stt_rate_limited", "语音识别服务触发频率限制（HTTP 429），请稍后重试或切换本机离线模型。", "Speech-to-text rate limit exceeded (HTTP 429).", detail=safe, upstream_status=code, can_download_local=True), False
        if code in (404, 405, 501):
            return 502, _make_error("stt_unsupported_endpoint", f"该模型端点不支持语音转写接口（HTTP {code}）。", f"Endpoint does not support speech-to-text (HTTP {code}).", detail=safe, upstream_status=code, can_download_local=True), True
        return 502, _make_error("stt_upstream_error", f"语音识别服务返回错误（HTTP {code}）" + (f"：{safe}" if safe else ""), f"Speech-to-text provider returned HTTP {code}.", detail=safe, upstream_status=code, can_download_local=True), False
    except (TimeoutError, socket.timeout):
        return 504, _make_error("stt_timeout", "语音识别请求超时，请检查网络或切换本机离线模型。", "Speech-to-text request timed out.", can_download_local=True), False
    except (urllib.error.URLError, OSError) as err:
        reason = _redact_secret_text(str(getattr(err, "reason", err)), api_key)[:240]
        return 502, _make_error("stt_network_error", f"无法连接语音识别服务：{reason}", f"Could not reach speech-to-text provider: {reason}", detail=reason, can_download_local=True), False

def _transcribe_openai_compat(audio_bytes: bytes, *, mime_type: str, ext: str, language: str, prompt: str, base_url: str, api_key: str, model: str, engine: str, engine_label: str, audio_metrics: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], bool]:
    started, base = time.monotonic(), str(base_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/"); break
    endpoint = base if base.endswith("/audio/transcriptions") else (base + "/audio/transcriptions")
    body_bytes, content_type = _build_stt_multipart(audio_bytes, mime_type=mime_type, ext=ext, model=model, language=language, prompt=prompt)
    headers = {"Content-Type": content_type, "Accept": "application/json", "User-Agent": "Modot-Voice/2"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    code, res, unsup = _http_post_stt(endpoint, body_bytes, headers, api_key)
    if code != 200 or not isinstance(res, str):
        return code, (res if isinstance(res, dict) else _make_error("stt_upstream_error", "转写失败", "STT failed")), unsup
    text, det_lang = _parse_json_transcript(res, language)
    return 200, _make_success(text=text, engine=engine, engine_label=engine_label, accuracy_tier="high", provider="openai_compatible", model=model, language=det_lang, elapsed_ms=int((time.monotonic() - started) * 1000), audio_metrics=audio_metrics), False

def _transcribe_gemini_inline(wav_bytes: bytes, *, language: str, prompt: str, base_url: str, api_key: str, model: str, engine_label: str, audio_metrics: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], bool]:
    started, pb = time.monotonic(), urllib.parse.urlsplit(base_url)
    origin = f"{pb.scheme}://{pb.netloc}" if pb.netloc else "https://generativelanguage.googleapis.com"
    endpoint = f"{origin}/v1beta/models/{urllib.parse.quote(model.strip() or 'gemini-2.5-flash', safe='.-_')}:generateContent"
    instr = "Transcribe this speech audio verbatim with punctuation. Output ONLY the transcribed text without explanations or markdown." + (f" Target language hint: {language}." if language else "") + (f" Context: {prompt[:240]}." if prompt else "")
    body_bytes = json.dumps({"contents": [{"parts": [{"text": instr}, {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav_bytes).decode("ascii")}}]}], "generationConfig": {"temperature": 0.0}}, ensure_ascii=False).encode("utf-8")
    code, res, unsup = _http_post_stt(endpoint, body_bytes, {"Content-Type": "application/json", "Accept": "application/json", "x-goog-api-key": api_key, "User-Agent": "Modot-Voice/2"}, api_key)
    if code != 200 or not isinstance(res, str):
        return code, (res if isinstance(res, dict) else _make_error("stt_upstream_error", "转写失败", "STT failed")), unsup
    text = ""
    try:
        cands = (json.loads(res) or {}).get("candidates")
        if isinstance(cands, list) and cands:
            text = "".join(str(p.get("text") or "") for p in (((cands[0] or {}).get("content") or {}).get("parts") or []) if isinstance(p, dict)).strip()
    except ValueError:
        pass
    return 200, _make_success(text=text, engine="provider_gemini", engine_label=engine_label, accuracy_tier="high", provider="gemini", model=model, language=language, elapsed_ms=int((time.monotonic() - started) * 1000), audio_metrics=audio_metrics), False

def _transcribe_local_cmd(audio_bytes: bytes, *, ext: str, language: str, cmd_argv: list[str], audio_metrics: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    started, safe_ext = time.monotonic(), (ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ".webm")
    with _temp_audio_file(audio_bytes, "modot-voice-", safe_ext) as tmp_path:
        argv, replaced = [], False
        for tok in cmd_argv:
            item = tok.replace("{language}", language)
            if "{file}" in item or "{input}" in item:
                item, replaced = item.replace("{file}", str(tmp_path)).replace("{input}", str(tmp_path)), True
            argv.append(item)
        if not replaced:
            argv.append(str(tmp_path))
        try:
            proc = _subproc_run(argv, timeout=_voice_timeout("HARNESS_LOCAL_STT_TIMEOUT", 45.0), extra_env={"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        except subprocess.TimeoutExpired:
            return 504, _make_error("local_stt_timeout", "本地语音识别命令超时。", "Local speech-to-text command timed out.")
        except OSError as err:
            return 502, _make_error("local_stt_unavailable", f"本地语音识别命令无法启动：{_redact_secret_text(str(err))[:200]}", "Local speech-to-text command could not be started.")
    out_txt, err_txt = (proc.stdout or b"").decode("utf-8", "replace").strip(), (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        detail = _redact_secret_text(err_txt or out_txt)[:240]
        return 502, _make_error("local_stt_failed", f"本地语音识别执行失败（exit {proc.returncode}）" + (f"：{detail}" if detail else ""), f"Local speech-to-text failed (exit {proc.returncode}).", detail=detail)
    text, det_lang = _parse_json_transcript(out_txt, language)
    return 200, _make_success(text=text, engine="local_cmd", engine_label="自定义本地命令 STT", accuracy_tier="high", provider="local_stt", model=(Path(cmd_argv[0]).name if cmd_argv else "local"), language=det_lang, elapsed_ms=int((time.monotonic() - started) * 1000), audio_metrics=audio_metrics)

# ── Tier 3: Safe Archive Extraction & Background CN-Mirror Download Manager ─

def _validate_archive_member_path(name: str, dest_dir: Path) -> Path:
    if not name or "\x00" in name:
        raise ValueError(f"非法归档成员名: {name!r}")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"拒绝绝对路径归档成员: {name!r}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"拒绝路径穿越归档成员: {name!r}")
    root_resolved = dest_dir.resolve()
    target = (root_resolved / Path(*parts)).resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise ValueError(f"归档成员越界目标目录: {name!r}")
    return target

def _write_bounded_stream(src: Any, target: Path, total_written: int, max_bytes: int) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as dst:
        while chunk := src.read(65536):
            total_written += len(chunk)
            if total_written > max_bytes:
                raise ValueError("归档解压体积超过安全上限")
            dst.write(chunk)
    return total_written

def safe_extract_zip(archive_path: Path, dest_dir: Path, *, max_bytes: int = MAX_EXTRACT_BYTES) -> list[Path]:
    """Safely extract zip/whl rejecting path traversal, absolute paths, symlinks, and zip bombs."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted, total_written = [], 0
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"拒绝归档符号链接成员: {info.filename!r}")
            if info.is_dir() or info.filename.endswith("/"):
                _validate_archive_member_path(info.filename.rstrip("/"), dest_dir); continue
            target = _validate_archive_member_path(info.filename, dest_dir)
            with zf.open(info, "r") as src:
                total_written = _write_bounded_stream(src, target, total_written, max_bytes)
            extracted.append(target)
    return extracted

def safe_extract_tar(archive_path: Path, dest_dir: Path, *, max_bytes: int = MAX_EXTRACT_BYTES) -> list[Path]:
    """Safely extract tar/tar.bz2/tar.gz rejecting path traversal, absolute paths, and links."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted, total_written = [], 0
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(f"拒绝不安全的归档链接/设备成员: {member.name!r}")
            if member.isdir():
                if member.name not in (".", "./"):
                    _validate_archive_member_path(member.name.rstrip("/"), dest_dir)
                continue
            if not member.isfile():
                continue
            target = _validate_archive_member_path(member.name, dest_dir)
            src = tf.extractfile(member)
            if src is not None:
                with src:
                    total_written = _write_bounded_stream(src, target, total_written, max_bytes)
                extracted.append(target)
    return extracted

def _dir_disk_bytes(path: Path) -> int:
    return 0 if not path.exists() else sum((Path(r) / fn).stat().st_size for r, _ds, fs in os.walk(path) for fn in fs if (Path(r) / fn).is_file())

def _inspect_local_install(data_root: str | Path) -> dict[str, Any]:
    stt_root = _stt_root_dir(data_root)
    model_dir, runtime_dir = stt_root / "sense-voice-int8", stt_root / "runtime"
    mf, tf = model_dir / "model.int8.onnx", model_dir / "tokens.txt"
    model_ok = mf.is_file() and mf.stat().st_size > 1024 and tf.is_file() and tf.stat().st_size > 16
    lib_dir = runtime_dir / "sherpa_onnx" / "lib"
    rt_py = (runtime_dir / "sherpa_onnx" / "__init__.py").is_file() and lib_dir.is_dir() and any(p.is_file() and p.name.startswith("_sherpa_onnx") and p.suffix.lower() in (".pyd", ".so") for p in lib_dir.iterdir())
    cli_names = ("sherpa-onnx-offline.exe", "sherpa-onnx-offline") if os.name == "nt" else ("sherpa-onnx-offline",)
    rt_cli = next((sub / nm for sub in (runtime_dir, runtime_dir / "bin") for nm in cli_names if (sub / nm).is_file()), None)
    rt_ok = rt_py or (rt_cli is not None)
    return {
        "sttRoot": str(stt_root), "modelDir": str(model_dir), "runtimeDir": str(runtime_dir),
        "modelPath": str(mf), "tokensPath": str(tf), "modelInstalled": model_ok, "runtimeInstalled": rt_ok,
        "runtimeKind": "python_wheel" if rt_py else ("cli" if rt_cli else ""),
        "runtimeCliPath": str(rt_cli) if rt_cli else "", "installed": bool(model_ok and rt_ok),
        "diskBytes": _dir_disk_bytes(model_dir) + _dir_disk_bytes(runtime_dir),
    }

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(256 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()

def _resolve_dynamic_wheel_urls(pkg_name: str, py_tag: str, plat_tag: str) -> list[tuple[str, str]]:
    results, rx = [], re.compile(r'href="([^"]+)"[^>]*>([^<]+)<', re.IGNORECASE)
    for label, simple_base in RUNTIME_SIMPLE_MIRRORS:
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{simple_base}{pkg_name}/", headers={"User-Agent": "Modot-Voice/2"}), timeout=15) as resp:
                final_url, html = resp.geturl(), resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
            for href, text in rx.findall(html):
                if SHERPA_VERSION in text and plat_tag in text and (py_tag in text or "py3-none" in text) and text.endswith(".whl"):
                    results.append((label, urllib.parse.urljoin(final_url, href.split("#", 1)[0]))); break
        except Exception:
            continue
    return results

def _runtime_download_targets(custom_mirror: str = "") -> list[dict[str, Any]]:
    key = _platform_arch_key()
    entry = RUNTIME_WHEELS.get(key)
    if not entry:
        raise RuntimeError(f"当前平台 {key[0]}/{key[1]} 暂不支持自动下载 sherpa-onnx 运行时")
    plat_tag, (core_rel, core_sz, core_sha), (bind_rel, bind_sz, bind_sha) = entry
    py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    ms = lambda rel: ([(urllib.parse.urlsplit(custom_mirror).hostname or "custom", f"{custom_mirror.rstrip('/')}/{Path(rel).name}")] if custom_mirror else []) + [(lbl, pref + rel) for lbl, pref in RUNTIME_PACKAGE_MIRRORS]
    targets = [{"name": Path(core_rel).name, "size": core_sz, "sha256": core_sha, "mirrors": ms(core_rel)}]
    if py_tag == "cp313":
        targets.append({"name": Path(bind_rel).name, "size": bind_sz, "sha256": bind_sha, "mirrors": ms(bind_rel)})
    else:
        dyn = _resolve_dynamic_wheel_urls("sherpa-onnx", py_tag, plat_tag)
        if not dyn:
            raise RuntimeError(f"未找到适配 Python {py_tag} ({plat_tag}) 的 sherpa-onnx 运行时包")
        targets.append({"name": f"sherpa_onnx-{SHERPA_VERSION}-{py_tag}.whl", "size": 3500000, "sha256": "", "mirrors": dyn})
    return targets

class _DownloadCancelled(Exception):
    pass

class _DownloadTaskState:
    def __init__(self) -> None:
        self.lock, self.cancel_event = threading.Lock(), threading.Event()
        self.status, self.progress, self.downloaded_bytes, self.total_bytes = "not_installed", 0, 0, 0
        self.stage, self.active_mirror, self.error, self.thread = "", "", "", None

    def set(self, **kw: Any) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"status": self.status, "progress": self.progress, "downloadedBytes": self.downloaded_bytes, "totalBytes": self.total_bytes, "stage": self.stage, "activeMirror": self.active_mirror, "error": self.error, "alive": bool(self.thread and self.thread.is_alive())}

_DOWNLOAD_STATES_LOCK = threading.Lock()
_DOWNLOAD_STATES: dict[str, _DownloadTaskState] = {}

def _get_download_state(data_root: str | Path) -> _DownloadTaskState:
    key = str(_stt_root_dir(data_root).resolve())
    with _DOWNLOAD_STATES_LOCK:
        return _DOWNLOAD_STATES.setdefault(key, _DownloadTaskState())

def _download_with_mirrors(mirrors: list[tuple[str, str]], dest_file: Path, state: _DownloadTaskState, base_dl: int, est_total: int, expected_sha256: str = "", allow_custom_hash_skip: bool = False) -> int:
    errors: list[str] = []
    for idx, (label, url) in enumerate(mirrors):
        if state.cancel_event.is_set():
            raise _DownloadCancelled("用户取消下载")
        state.set(active_mirror=label)
        try:
            written = 0
            with _opener_for_url(url).open(urllib.request.Request(url, headers={"User-Agent": "Modot-Voice/2"}), timeout=45.0) as resp, dest_file.open("wb") as out_fh:
                try:
                    rsize = int(resp.headers.get("Content-Length") or "0")
                except ValueError:
                    rsize = 0
                if rsize > 0 and est_total > 0:
                    with state.lock:
                        state.total_bytes = max(state.total_bytes, est_total, base_dl + rsize)
                while chunk := resp.read(65536):
                    if state.cancel_event.is_set():
                        raise _DownloadCancelled("用户取消下载")
                    out_fh.write(chunk); written += len(chunk)
                    with state.lock:
                        state.downloaded_bytes = base_dl + written
                        state.progress = min(98, int((state.downloaded_bytes * 96) / max(1, state.total_bytes)))
            if written <= 0:
                raise RuntimeError("返回空文件")
            if expected_sha256 and not (allow_custom_hash_skip and idx == 0):
                actual = _sha256_file(dest_file)
                if actual != expected_sha256.lower():
                    raise RuntimeError(f"SHA-256 校验失败（期望 {expected_sha256[:12]}，实际 {actual[:12]}）")
            return written
        except _DownloadCancelled:
            raise
        except Exception as exc:
            errors.append(f"{label}: {_redact_secret_text(str(exc))[:120]}")
            dest_file.unlink(missing_ok=True)
    raise RuntimeError("所有镜像下载失败：" + "；".join(errors[-3:]))

def _atomic_swap_dir(stage_dir: Path, target_dir: Path, stt_root: Path, prefix: str) -> None:
    backup = stt_root / f"{prefix}{uuid.uuid4().hex[:6]}"
    if target_dir.exists():
        os.replace(str(target_dir), str(backup))
    os.replace(str(stage_dir), str(target_dir))
    shutil.rmtree(backup, ignore_errors=True)

def _run_local_model_download(data_root: Path, state: _DownloadTaskState, mirror_override: str) -> None:
    stt_root = _stt_root_dir(data_root)
    tmp_work = stt_root / f".dl-tmp-{uuid.uuid4().hex[:8]}"
    tmp_work.mkdir(parents=True, exist_ok=True)
    try:
        info = _inspect_local_install(data_root)
        need_rt, need_model = not info["runtimeInstalled"], not info["modelInstalled"]
        rt_targets = _runtime_download_targets(mirror_override) if need_rt else []
        est_total = sum(int(t["size"]) for t in rt_targets) + (sum(int(f["size"]) for f in MODEL_FILES_SPEC) if need_model else 0)
        state.set(total_bytes=max(1, est_total), downloaded_bytes=0, progress=1)
        completed = 0
        if need_rt:
            stage_rt = tmp_work / "runtime-extract"; stage_rt.mkdir(parents=True, exist_ok=True)
            for item in rt_targets:
                state.set(stage="runtime")
                whl = tmp_work / item["name"]
                completed += _download_with_mirrors(item["mirrors"], whl, state, completed, est_total, item.get("sha256") or "", bool(mirror_override))
                state.set(stage="extracting"); safe_extract_zip(whl, stage_rt); whl.unlink(missing_ok=True)
            _atomic_swap_dir(stage_rt, stt_root / "runtime", stt_root, ".runtime-old-")
        if need_model:
            state.set(stage="model")
            stage_model = tmp_work / "model-stage"; stage_model.mkdir(parents=True, exist_ok=True)
            direct_ok = True
            try:
                for mf in MODEL_FILES_SPEC:
                    ms = ([(urllib.parse.urlsplit(mirror_override).hostname or "custom", f"{mirror_override.rstrip('/')}/{mf['filename']}")] if mirror_override else []) + list(mf["mirrors"])
                    completed += _download_with_mirrors(ms, stage_model / mf["filename"], state, completed, est_total, mf["sha256"], bool(mirror_override))
            except _DownloadCancelled:
                raise
            except Exception:
                direct_ok = False
            if not direct_ok:
                arc = tmp_work / "sensevoice-int8.tar.bz2"
                _download_with_mirrors([(MODEL_ARCHIVE_FALLBACK["mirror"], MODEL_ARCHIVE_FALLBACK["url"])], arc, state, completed, est_total)
                state.set(stage="extracting"); ext_dir = tmp_work / "archive-extract"; safe_extract_tar(arc, ext_dir); arc.unlink(missing_ok=True)
                onnx_f, tok_f = next(ext_dir.rglob("model.int8.onnx"), None), next(ext_dir.rglob("tokens.txt"), None)
                if not onnx_f or not tok_f:
                    raise RuntimeError("模型压缩包中缺少 model.int8.onnx 或 tokens.txt")
                shutil.copy2(onnx_f, stage_model / "model.int8.onnx"); shutil.copy2(tok_f, stage_model / "tokens.txt")
            state.set(stage="verifying", progress=99)
            if not (stage_model / "model.int8.onnx").is_file() or not (stage_model / "tokens.txt").is_file():
                raise RuntimeError("下载校验失败：模型文件缺失")
            _atomic_swap_dir(stage_model, stt_root / "sense-voice-int8", stt_root, ".model-old-")
        state.set(status="installed", stage="ready", progress=100, downloaded_bytes=state.total_bytes, error="")
    except _DownloadCancelled:
        state.set(status="not_installed", stage="cancelled", progress=0, downloaded_bytes=0, error="")
    except Exception as exc:
        state.set(status="error", stage="error", error=_redact_secret_text(str(exc))[:300])
    finally:
        shutil.rmtree(tmp_work, ignore_errors=True)

# ── Tier 3 Persistent Warm Worker (sherpa-onnx wheel + CLI binary) ──────────

_SHERPA_WORKER_CODE = (
    "import array,json,os,pathlib,re,sys,threading,wave\n"
    "sys.stdin.reconfigure(encoding='utf-8'); sys.stdout.reconfigure(encoding='utf-8')\n"
    "rt,mp,tp=pathlib.Path(sys.argv[1]),sys.argv[2],sys.argv[3]; idle=float(sys.argv[4]) if len(sys.argv)>4 else 300.0\n"
    "sys.path.insert(0,str(rt)); lib=rt/'sherpa_onnx'/'lib'\n"
    "if os.name=='nt' and lib.is_dir() and hasattr(os,'add_dll_directory'): os.add_dll_directory(str(lib))\n"
    "import sherpa_onnx\n"
    "rec=sherpa_onnx.OfflineRecognizer.from_sense_voice(model=mp,tokens=tp,num_threads=max(1,min(4,os.cpu_count() or 2)),language='auto',use_itn=True,provider='cpu')\n"
    "sys.stdout.write(json.dumps({'ready':True})+'\\n'); sys.stdout.flush()\n"
    "rx,lk,tb=re.compile(r'<\\|[^|<>]{1,24}\\|>'),threading.Lock(),[None]\n"
    "def arm():\n"
    " with lk:\n"
    "  if tb[0]: tb[0].cancel()\n"
    "  t=threading.Timer(idle,lambda:os._exit(0)); t.daemon=True; t.start(); tb[0]=t\n"
    "arm()\n"
    "for raw in sys.stdin:\n"
    " arm(); ln=raw.strip()\n"
    " if not ln: continue\n"
    " try:\n"
    "  req=json.loads(ln)\n"
    "  if req.get('cmd')=='quit': break\n"
    "  with wave.open(str(req.get('wav') or ''),'rb') as wf:\n"
    "   sr=wf.getframerate(); pcm=array.array('h'); pcm.frombytes(wf.readframes(wf.getnframes()))\n"
    "   if sys.byteorder=='big': pcm.byteswap()\n"
    "  st=rec.create_stream(); st.accept_waveform(sr,[s/32768.0 for s in pcm]); rec.decode_stream(st)\n"
    "  txt=rx.sub('',str(getattr(st.result,'text','') or '')).strip()\n"
    "  sys.stdout.write(json.dumps({'ok':True,'text':txt,'language':str(getattr(st.result,'lang','') or '').strip()})+'\\n'); sys.stdout.flush()\n"
    " except Exception as e:\n"
    "  sys.stdout.write(json.dumps({'ok':False,'error':str(e)})+'\\n'); sys.stdout.flush()\n"
)

class _PersistentJsonWorker:
    """Thread-safe warm subprocess wrapper with idle shutdown and automatic crash recovery."""
    def __init__(self, *, idle_timeout: float = DEFAULT_WORKER_IDLE_SEC) -> None:
        self._lock, self._idle_timeout, self._proc, self._key, self._last_used = threading.Lock(), idle_timeout, None, (), 0.0

    def shutdown(self) -> None:
        with self._lock:
            self._kill_locked()

    def _close_proc_pipes(self, proc: subprocess.Popen[str]) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _kill_locked(self) -> None:
        proc, self._proc, self._key = self._proc, None, ()
        if proc is None:
            return
        for act in (lambda: (proc.stdin.write('{"cmd":"quit"}\n'), proc.stdin.flush(), proc.wait(timeout=1.5)) if (proc.poll() is None and proc.stdin) else None, lambda: (proc.kill(), proc.wait(timeout=2.0)) if proc.poll() is None else None):
            try:
                act()
            except Exception:
                pass
        self._close_proc_pipes(proc)

    def _readline_timeout(self, proc: subprocess.Popen[str], timeout: float) -> str:
        out, err = [], []
        def _safe() -> None:
            try:
                if proc.stdout:
                    out.append(proc.stdout.readline())
            except Exception as exc:
                err.append(exc)
        t = threading.Thread(target=_safe, daemon=True); t.start(); t.join(timeout=timeout)
        if t.is_alive():
            raise TimeoutError("语音识别子进程响应超时")
        if err:
            raise err[0]
        return out[0] if out else ""

    def request(self, key: tuple[str, ...], argv: list[str], payload: dict[str, Any], *, startup_timeout: float = 35.0, call_timeout: float = 45.0, env: dict[str, str] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and (self._proc.poll() is not None or self._key != key or (time.monotonic() - self._last_used) > self._idle_timeout):
                self._kill_locked()
            if self._proc is None:
                kwargs: dict[str, Any] = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True, "encoding": "utf-8", "errors": "replace", "shell": False}
                if env is not None:
                    kwargs["env"] = env
                if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                proc = subprocess.Popen(argv, **kwargs)
                try:
                    ready_raw = self._readline_timeout(proc, startup_timeout).strip()
                    if not ready_raw:
                        raise RuntimeError((proc.stderr.read() if proc.stderr else "").strip()[:300] or "语音识别进程未就绪")
                    ready = json.loads(ready_raw)
                    if not isinstance(ready, dict) or not ready.get("ready"):
                        raise RuntimeError(str((ready or {}).get("error") or "语音识别引擎初始化失败"))
                    self._proc, self._key = proc, key
                except Exception:
                    try:
                        proc.kill(); proc.wait(timeout=2.0)
                    except Exception:
                        pass
                    self._close_proc_pipes(proc)
                    raise
            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n"); self._proc.stdin.flush()
                resp_raw = self._readline_timeout(self._proc, call_timeout).strip()
                parsed = json.loads(resp_raw) if resp_raw else None
                if not isinstance(parsed, dict):
                    raise RuntimeError("语音识别进程意外退出或返回异常")
                self._last_used = time.monotonic()
                return parsed
            except Exception:
                self._kill_locked()
                raise

_SHERPA_WORKER, _SAPI_WORKER = _PersistentJsonWorker(), _PersistentJsonWorker()
atexit.register(_SHERPA_WORKER.shutdown)
atexit.register(_SAPI_WORKER.shutdown)

def _parse_sherpa_cli_output(stdout_txt: str, stderr_txt: str) -> str:
    for line in reversed((stdout_txt + "\n" + stderr_txt).splitlines()):
        s = line.strip()
        if s.startswith("{") and '"text"' in s:
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and isinstance(obj.get("text"), str):
                    return _SENSEVOICE_TAG_RX.sub("", obj["text"]).strip()
            except ValueError:
                pass
    lines = [ln.strip() for ln in stdout_txt.splitlines() if ln.strip() and not ln.strip().startswith("----")]
    return _SENSEVOICE_TAG_RX.sub("", lines[-1]).strip() if lines else ""

def _transcribe_local_sherpa(wav_bytes: bytes, data_root: str | Path, *, language: str, audio_metrics: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    started, info = time.monotonic(), _inspect_local_install(data_root)
    if not info["installed"]:
        return 503, _make_error("stt_provider_not_configured", "本机离线语音模型尚未安装。", "Local offline speech model is not installed.", can_download_local=True)
    with _temp_audio_file(wav_bytes, "modot-sv-", ".wav") as tmp_wav:
        if info["runtimeKind"] == "python_wheel":
            py_exe = (os.environ.get("HARNESS_STT_PYTHON") or "").strip() or sys.executable
            argv = [py_exe, "-I", "-B", "-X", "utf8", "-c", _SHERPA_WORKER_CODE, info["runtimeDir"], info["modelPath"], info["tokensPath"], str(_voice_timeout("HARNESS_STT_WORKER_IDLE", DEFAULT_WORKER_IDLE_SEC))]
            env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                resp = _SHERPA_WORKER.request(("sherpa", info["runtimeDir"], info["modelPath"], info["tokensPath"]), argv, {"wav": str(tmp_wav), "language": language}, env=env)
            except TimeoutError:
                return 504, _make_error("local_stt_timeout", "本机离线语音识别超时，请缩短录音时长后重试。", "Local offline speech recognition timed out.")
            except Exception as exc:
                d = _redact_secret_text(str(exc))[:240]
                return 502, _make_error("local_stt_failed", f"本机离线语音模型执行失败：{d}", "Local offline neural speech model failed.", detail=d)
            if not resp.get("ok"):
                d = _redact_secret_text(str(resp.get("error") or "未知错误"))[:240]
                return 502, _make_error("local_stt_failed", f"本机离线语音识别出错：{d}", f"Local offline STT error: {d}", detail=d)
            text, det_lang = _SENSEVOICE_TAG_RX.sub("", str(resp.get("text") or "")).strip(), str(resp.get("language") or language).strip()
        else:
            argv = [info["runtimeCliPath"], f"--sense-voice-model={info['modelPath']}", f"--tokens={info['tokensPath']}", "--sense-voice-use-itn=1", f"--num-threads={max(1, min(4, os.cpu_count() or 2))}", str(tmp_wav)]
            try:
                proc = _subproc_run(argv, timeout=_voice_timeout("HARNESS_LOCAL_STT_TIMEOUT", 45.0), extra_env={"PYTHONUTF8": "1"})
            except subprocess.TimeoutExpired:
                return 504, _make_error("local_stt_timeout", "本机离线语音识别超时。", "Local offline STT timed out.")
            except OSError as exc:
                return 502, _make_error("local_stt_unavailable", f"无法启动本机语音识别程序：{exc}", "Could not launch local STT CLI.")
            out_txt, err_txt = (proc.stdout or b"").decode("utf-8", "replace"), (proc.stderr or b"").decode("utf-8", "replace")
            if proc.returncode != 0:
                return 502, _make_error("local_stt_failed", f"本机离线语音识别失败（exit {proc.returncode}）", f"Local offline STT CLI failed (exit {proc.returncode}).", detail=_redact_secret_text(err_txt or out_txt)[:240])
            text, det_lang = _parse_sherpa_cli_output(out_txt, err_txt), language
    return 200, _make_success(text=text, engine="local_sensevoice", engine_label=f"本机离线模型 ({LOCAL_MODEL_DISPLAY_NAME})", accuracy_tier="high", provider="local_neural", model=LOCAL_MODEL_ID, language=det_lang, elapsed_ms=int((time.monotonic() - started) * 1000), audio_metrics=audio_metrics)

# ── Tier 4: Zero-Download Day-0 OS Native Fallback ──────────────────────────

_WINDOWS_SAPI_PS_SCRIPT = (
    "$ProgressPreference='SilentlyContinue'; [Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)\n"
    "Add-Type -AssemblyName System.Speech; $recs=[System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()\n"
    "if($recs.Count -eq 0){[Console]::Out.WriteLine('{\"ready\":false,\"error\":\"no_sapi_recognizer\"}');[Console]::Out.Flush();exit 0}\n"
    "$sel=$recs[0]; $eng=New-Object System.Speech.Recognition.SpeechRecognitionEngine($sel.Culture); $eng.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))\n"
    "[Console]::Out.WriteLine(('{\"ready\":true,\"culture\":\"'+$sel.Culture.Name+'\"}')); [Console]::Out.Flush()\n"
    "while($true){\n"
    "  $ln=[Console]::In.ReadLine(); if($null -eq $ln){break}; $ln=$ln.Trim(); if($ln -eq ''){continue}\n"
    "  try{\n"
    "    $req=$ln|ConvertFrom-Json; if($req.cmd -eq 'quit'){break}\n"
    "    $eng.SetInputToWaveFile([string]$req.wav); $parts=New-Object System.Collections.Generic.List[string]\n"
    "    while($true){ try{$r=$eng.Recognize()}catch [System.InvalidOperationException]{break}; if($null -eq $r){break}; if($r.Text){$parts.Add($r.Text)} }\n"
    "    try{$eng.SetInputToNull()}catch{}\n"
    "    [Console]::Out.WriteLine((@{ok=$true;text=($parts -join '');culture=$sel.Culture.Name}|ConvertTo-Json -Compress)); [Console]::Out.Flush()\n"
    "  }catch{ try{$eng.SetInputToNull()}catch{}; [Console]::Out.WriteLine((@{ok=$false;error=$_.Exception.Message}|ConvertTo-Json -Compress)); [Console]::Out.Flush() }\n"
    "}\n$eng.Dispose()\n"
)
_OS_NATIVE_PROBE_LOCK = threading.Lock()
_OS_NATIVE_PROBE_CACHE: dict[str, Any] | None = None

def _resolve_macos_speech_helper(data_root: str | Path) -> Path | None:
    env_h = (os.environ.get("HARNESS_MACOS_SPEECH_HELPER") or "").strip()
    if env_h and Path(env_h).is_file():
        return Path(env_h)
    cand = _stt_root_dir(data_root) / "macos-speech-helper"
    return cand if cand.is_file() else None

def _detect_os_native(data_root: str | Path) -> dict[str, Any]:
    if (os.environ.get("HARNESS_STT_OS_NATIVE") or "").strip().lower() in ("0", "false", "off", "no"):
        return {"available": False, "engine": "", "label": "系统原生识别已禁用", "accuracyTier": "none", "platform": sys.platform}
    if sys.platform == "win32":
        global _OS_NATIVE_PROBE_CACHE
        with _OS_NATIVE_PROBE_LOCK:
            if _OS_NATIVE_PROBE_CACHE is not None:
                return dict(_OS_NATIVE_PROBE_CACHE)
        ps_exe, avail, culture = shutil.which("powershell") or shutil.which("powershell.exe"), False, ""
        if ps_exe:
            try:
                proc = _subproc_run([ps_exe, "-NoProfile", "-NonInteractive", "-Command", "$ProgressPreference='SilentlyContinue'; Add-Type -AssemblyName System.Speech; $r=[System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers(); if($r.Count -gt 0){Write-Output $r[0].Culture.Name}"], timeout=8.0)
                culture = (proc.stdout or b"").decode("utf-8", "replace").strip()
                avail = proc.returncode == 0 and bool(culture)
            except Exception:
                avail = False
        result = {"available": avail, "engine": ("os_native_sapi" if avail else ""), "label": (f"Windows 系统原生识别（基础 · {culture}）" if avail else "Windows 系统原生识别不可用"), "accuracyTier": ("basic" if avail else "none"), "platform": "win32", "culture": culture}
        with _OS_NATIVE_PROBE_LOCK:
            _OS_NATIVE_PROBE_CACHE = dict(result)
        return result
    if sys.platform == "darwin":
        avail = _resolve_macos_speech_helper(data_root) is not None
        return {"available": avail, "engine": ("os_native_apple" if avail else ""), "label": ("macOS Apple Speech 原生识别" if avail else "macOS 原生语音助手未安装"), "accuracyTier": ("high" if avail else "none"), "platform": "darwin"}
    return {"available": False, "engine": "", "label": "当前系统无内置离线语音引擎", "accuracyTier": "none", "platform": sys.platform}

def _transcribe_windows_sapi(wav_bytes: bytes, *, language: str, audio_metrics: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    started, ps_exe = time.monotonic(), shutil.which("powershell") or shutil.which("powershell.exe")
    if not ps_exe:
        return 503, _make_error("stt_provider_not_configured", "Windows 系统原生语音引擎不可用。", "Windows SAPI unavailable.", can_download_local=True)
    argv = [ps_exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(_WINDOWS_SAPI_PS_SCRIPT.encode("utf-16le")).decode("ascii")]
    with _temp_audio_file(wav_bytes, "modot-sapi-", ".wav") as tmp_wav:
        try:
            resp = _SAPI_WORKER.request(("win_sapi", ps_exe), argv, {"wav": str(tmp_wav)}, startup_timeout=20.0, call_timeout=30.0)
        except TimeoutError:
            return 504, _make_error("local_stt_timeout", "Windows 系统语音识别超时。", "Windows SAPI timed out.", can_download_local=True)
        except Exception as exc:
            return 502, _make_error("local_stt_unavailable", f"Windows 系统原生语音识别失败：{_redact_secret_text(str(exc))[:200]}", "Windows SAPI failed.", can_download_local=True)
    if not resp.get("ok"):
        return 502, _make_error("local_stt_failed", f"Windows 系统语音识别出错：{_redact_secret_text(str(resp.get('error') or ''))[:200]}", "Windows SAPI error.", can_download_local=True)
    culture = str(resp.get("culture") or language or "zh-CN")
    return 200, _make_success(
        text=str(resp.get("text") or "").strip(), engine="os_native_sapi", engine_label=f"Windows 系统原生识别（基础 · {culture}）",
        accuracy_tier="basic", provider="os_native", model=f"sapi-{culture}", language=culture,
        elapsed_ms=int((time.monotonic() - started) * 1000), audio_metrics=audio_metrics,
        fallback_notice={"code": "os_native_basic_fallback", "message": f"当前使用 Windows 系统基础离线识别，建议一键下载本机高精度离线模型（{LOCAL_MODEL_DISPLAY_NAME} ~{LOCAL_MODEL_ESTIMATED_MB}MB）以获得更高准确率与中英混输。", "canDownloadLocalModel": True},
    )

def _transcribe_macos_native(wav_bytes: bytes, data_root: str | Path, *, language: str, audio_metrics: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    started, helper = time.monotonic(), _resolve_macos_speech_helper(data_root)
    if sys.platform != "darwin" or helper is None:
        return 503, _make_error("stt_provider_not_configured", "macOS 原生语音识别不可用。", "macOS Apple Speech unavailable.", can_download_local=True)
    with _temp_audio_file(wav_bytes, "modot-apple-", ".wav") as tmp_wav:
        try:
            proc = _subproc_run([str(helper), str(tmp_wav)] + (["--language", language] if language else []), timeout=30.0)
        except subprocess.TimeoutExpired:
            return 504, _make_error("local_stt_timeout", "macOS 原生语音识别超时。", "macOS Speech timed out.")
        except OSError as exc:
            return 502, _make_error("local_stt_unavailable", f"macOS 语音助手启动失败：{exc}", "macOS Speech helper unavailable.")
    if proc.returncode != 0:
        return 502, _make_error("local_stt_failed", "macOS 原生语音识别失败。", "macOS Speech helper failed.")
    text, det_lang = _parse_json_transcript((proc.stdout or b"").decode("utf-8", "replace").strip(), language or "zh-CN")
    return 200, _make_success(text=text, engine="os_native_apple", engine_label="macOS Apple Speech 原生识别", accuracy_tier="high", provider="os_native", model="apple-sf-speech", language=det_lang, elapsed_ms=int((time.monotonic() - started) * 1000), audio_metrics=audio_metrics)

def _transcribe_os_native(wav_bytes: bytes, data_root: str | Path, *, language: str, audio_metrics: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not _detect_os_native(data_root).get("available"):
        return 503, _make_error("stt_provider_not_configured", "系统原生离线语音识别不可用，请一键下载本机离线模型或配置 STT 服务。", "OS native offline speech recognition is unavailable.", can_download_local=True)
    return _transcribe_windows_sapi(wav_bytes, language=language, audio_metrics=audio_metrics) if sys.platform == "win32" else _transcribe_macos_native(wav_bytes, data_root, language=language, audio_metrics=audio_metrics)

# ── Public API Surface ──────────────────────────────────────────────────────

def _build_local_model_payload(data_root: str | Path) -> dict[str, Any]:
    inst, dl = _inspect_local_install(data_root), _get_download_state(data_root).snapshot()
    if dl["alive"] or dl["status"] == "downloading":
        status, progress, dl_b, tot_b, stage, mirror, err = "downloading", dl["progress"], dl["downloadedBytes"], dl["totalBytes"], dl["stage"] or "model", dl["activeMirror"], ""
    elif inst["installed"]:
        status, progress, dl_b, tot_b, stage, mirror, err = "installed", 100, inst["diskBytes"], inst["diskBytes"], "ready", dl["activeMirror"], ""
    elif dl["status"] == "error":
        status, progress, dl_b, tot_b, stage, mirror, err = "error", dl["progress"], dl["downloadedBytes"], dl["totalBytes"], "error", dl["activeMirror"], dl["error"]
    else:
        status, progress, dl_b, tot_b, stage, mirror, err = "not_installed", 0, 0, 0, (dl["stage"] if dl["stage"] == "cancelled" else ""), "", ""
    return {"id": LOCAL_MODEL_ID, "name": LOCAL_MODEL_DISPLAY_NAME, "estimatedMb": LOCAL_MODEL_ESTIMATED_MB, "installed": inst["installed"], "runtimeInstalled": inst["runtimeInstalled"], "modelInstalled": inst["modelInstalled"], "status": status, "progress": int(progress), "downloadedBytes": int(dl_b), "totalBytes": int(tot_b), "stage": stage, "activeMirror": mirror, "error": err, "installDir": inst["sttRoot"], "diskBytes": int(inst["diskBytes"])}

def get_voice_status(data_root: str | Path) -> dict[str, Any]:
    """Return full voice STT status without ever leaking raw API keys."""
    t1, t2_all, local_model, os_native = _resolve_tier1(data_root), _discover_tier2_providers(data_root), _build_local_model_payload(data_root), _detect_os_native(data_root)
    t2_usable, mode = [p for p in t2_all if p["supported"] and not p["cachedUnsupported"]], t1["mode"]
    slots = {
        "custom": lambda: ("custom", "custom_stt", f"自定义 STT ({t1['model']})", "high") if (t1["baseUrl"] and not t1["invalidError"]) else (("custom", "local_cmd", "自定义本地命令 STT", "high") if t1["localCmd"] else None),
        "provider": lambda: ("provider", t2_usable[0]["engine"], t2_usable[0]["engineLabel"], "high") if t2_usable else None,
        "local_neural": lambda: ("local_neural", "local_sensevoice", f"本机离线模型 ({LOCAL_MODEL_DISPLAY_NAME})", "high") if local_model["installed"] else None,
        "os_native": lambda: ("os_native", os_native["engine"], os_native["label"], os_native["accuracyTier"]) if os_native["available"] else None,
    }
    order = ("custom", "provider", "local_neural", "os_native") if mode == "auto" else (mode,)
    active_tier, active_engine, active_label, accuracy_tier = next((res for k in order if k in slots and (res := slots[k]()) is not None), ("none", "none", "未配置语音识别引擎", "none"))
    return {
        "ok": True, "mode": mode, "activeTier": active_tier, "activeEngine": active_engine, "activeEngineLabel": active_label,
        "accuracyTier": accuracy_tier, "ready": active_tier != "none", "localModel": local_model,
        "providers": [{k: p[k] for k in ("profileId", "profileName", "providerId", "protocol", "sttModel", "baseUrl", "supported", "cachedUnsupported")} for p in t2_all],
        "osNative": {k: os_native[k] for k in ("available", "engine", "label", "accuracyTier", "platform")},
        "custom": {"configured": bool(t1["configured"]), "source": str(t1["source"]), "baseUrl": str(t1["baseUrl"]), "model": (str(t1["model"]) if t1["configured"] else ""), "hasApiKey": bool(t1["apiKey"]), "apiKeyMasked": _mask_api_key(t1["apiKey"]), "hasLocalCmd": bool(t1["localCmd"]), "mirrorUrl": str(t1["mirrorUrl"])},
        "settings": {"mode": mode, "baseUrl": str(t1["fileBaseUrl"]), "model": str(t1["fileModel"]), "hasApiKey": bool(t1["fileApiKey"]), "apiKeyMasked": _mask_api_key(t1["fileApiKey"]), "mirrorUrl": str(t1["fileMirrorUrl"]), "language": str(t1["language"])},
    }

def save_voice_settings(data_root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically persist voice STT preferences to <data_root>/voice_stt.json."""
    if not isinstance(payload, dict):
        return _make_error("invalid_stt_config", "配置请求必须是合法的 JSON 对象。", "Settings payload must be a JSON object.", http_status=400)
    updated = dict(_read_voice_settings_file(data_root))
    if "mode" in payload:
        raw_mode = str(payload.get("mode") or "").strip().lower()
        if raw_mode not in VOICE_MODES:
            return _make_error("invalid_stt_config", f"不支持的语音模式：{raw_mode}", f"Unsupported voice mode: {raw_mode}", http_status=400)
        updated["mode"] = raw_mode
    for keys, out_key, label in ((("baseUrl", "base_url"), "baseUrl", "STT 服务地址"), (("mirrorUrl", "mirror_url"), "mirrorUrl", "模型镜像地址")):
        for k in keys:
            if k in payload:
                raw_u = str(payload.get(k) or "").strip()
                if raw_u:
                    try:
                        updated[out_key] = _validate_http_url(raw_u)
                    except ValueError as exc:
                        return _make_error("invalid_stt_config", f"{label}无效：{exc}", f"Invalid {out_key}: {exc}", http_status=400)
                else:
                    updated.pop(out_key, None); updated.pop(keys[1], None)
                break
    if payload.get("clearApiKey") is True:
        updated.pop("apiKey", None); updated.pop("api_key", None)
    else:
        for k in ("apiKey", "api_key"):
            if k in payload:
                raw_key = str(payload.get(k) or "").strip()
                if raw_key:
                    if any(ord(c) < 32 for c in raw_key):
                        return _make_error("invalid_stt_config", "API Key 包含无效控制字符。", "API key contains invalid control characters.", http_status=400)
                    updated["apiKey"] = raw_key; updated.pop("api_key", None)
                break
    if "model" in payload:
        raw_model = str(payload.get("model") or "").strip()
        if len(raw_model) > 256 or any(ord(c) < 32 for c in raw_model):
            return _make_error("invalid_stt_config", "模型标识长度超限或包含非法控制字符。", "Invalid STT model identifier.", http_status=400)
        if raw_model:
            updated["model"] = raw_model
        else:
            updated.pop("model", None)
    if "language" in payload:
        if lang := sanitize_voice_language(payload.get("language")):
            updated["language"] = lang
        else:
            updated.pop("language", None)
    for k in ("localCmd", "local_cmd"):
        if k in payload:
            raw_cmd = payload.get(k)
            if raw_cmd in (None, "", []):
                updated.pop("localCmd", None); updated.pop("local_cmd", None)
            else:
                parsed_cmd = _parse_local_cmd(raw_cmd)
                if not parsed_cmd:
                    return _make_error("invalid_stt_config", "本地 STT 命令格式无效。", "Invalid local STT command.", http_status=400)
                updated["localCmd"] = parsed_cmd; updated.pop("local_cmd", None)
            break
    _write_voice_settings_file(data_root, updated)
    return {"ok": True, "status": get_voice_status(data_root)}

def start_local_model_download(data_root: str | Path, mirror_url: str | None = None) -> dict[str, Any]:
    """Start background download & atomic installation of sherpa-onnx + SenseVoiceSmall int8."""
    raw_mirror, clean_mirror = (str(mirror_url or "").strip() or _resolve_tier1(data_root)["mirrorUrl"]), ""
    if raw_mirror:
        try:
            clean_mirror = _validate_http_url(raw_mirror)
        except ValueError as exc:
            return _make_error("invalid_stt_config", f"镜像地址无效：{exc}", f"Invalid mirror URL: {exc}", http_status=400)
    install = _inspect_local_install(data_root)
    if install["installed"]:
        st = get_voice_status(data_root)
        return {"ok": True, "started": False, "alreadyInstalled": True, "alreadyDownloading": False, "localModel": st["localModel"], "status": st}
    state = _get_download_state(data_root)
    with state.lock:
        already = bool(state.thread and state.thread.is_alive())
        if not already:
            state.cancel_event.clear()
            state.status, state.progress, state.downloaded_bytes, state.total_bytes = "downloading", 0, 0, 0
            state.stage, state.active_mirror, state.error = ("runtime" if not install["runtimeInstalled"] else "model"), "", ""
            state.thread = threading.Thread(target=_run_local_model_download, args=(Path(data_root), state, clean_mirror), name="modot-voice-model-dl", daemon=True)
            state.thread.start()
    st = get_voice_status(data_root)
    return {"ok": True, "started": not already, "alreadyInstalled": False, "alreadyDownloading": already, "localModel": st["localModel"], "status": st}

def cancel_local_model_download(data_root: str | Path) -> dict[str, Any]:
    """Cancel an in-progress local model download and clean up partial files."""
    state = _get_download_state(data_root)
    with state.lock:
        was_running, t_ref = bool(state.thread and state.thread.is_alive()), state.thread
        state.cancel_event.set()
        if not was_running and state.status == "downloading":
            state.status, state.stage, state.progress, state.downloaded_bytes = "not_installed", "cancelled", 0, 0
    if was_running and t_ref is not None:
        t_ref.join(timeout=3.0)
    stt_root = _stt_root_dir(data_root)
    if stt_root.is_dir():
        for ch in stt_root.iterdir():
            if ch.name.startswith(".dl-tmp-"):
                shutil.rmtree(ch, ignore_errors=True)
    st = get_voice_status(data_root)
    return {"ok": True, "cancelled": was_running, "localModel": st["localModel"], "status": st}

def delete_local_model(data_root: str | Path) -> dict[str, Any]:
    """Stop warm worker, cancel any download, and remove installed local model & runtime."""
    cancel_local_model_download(data_root)
    _SHERPA_WORKER.shutdown()
    stt_root, deleted = _stt_root_dir(data_root), False
    for sub in (stt_root / "sense-voice-int8", stt_root / "runtime"):
        if sub.exists():
            shutil.rmtree(sub, ignore_errors=True); deleted = True
    if stt_root.is_dir():
        for ch in stt_root.iterdir():
            if ch.name.startswith((".dl-tmp-", ".runtime-old-", ".model-old-")):
                shutil.rmtree(ch, ignore_errors=True)
    _get_download_state(data_root).set(status="not_installed", stage="", progress=0, downloaded_bytes=0, total_bytes=0, active_mirror="", error="")
    st = get_voice_status(data_root)
    return {"ok": True, "deleted": deleted, "localModel": st["localModel"], "status": st}

def _run_tier2_candidates(candidates: list[dict[str, Any]], *, raw_bytes: bytes, wav_bytes: bytes | None, clean_mime: str, ext: str, language: str, prompt: str, audio_metrics: dict[str, Any] | None) -> tuple[int | None, dict[str, Any] | None, bool]:
    last_code, last_payload, recoverable = None, None, False
    for prov in candidates:
        if not prov["supported"] or prov["cachedUnsupported"]:
            continue
        if prov["protocol"] == "gemini_inline":
            if not wav_bytes:
                return 400, _make_error("audio_decode_failed", "无法解码录音数据，请重新录制后再试。", "Failed to decode audio recording."), False
            code, payload, unsup = _transcribe_gemini_inline(wav_bytes, language=language, prompt=prompt, base_url=prov["baseUrl"], api_key=prov["apiKey"], model=prov["sttModel"], engine_label=prov["engineLabel"], audio_metrics=audio_metrics)
            if code == 200:
                return 200, payload, False
            if unsup:
                _mark_endpoint_unsupported(prov["baseUrl"], prov["sttModel"]); recoverable = True; continue
            last_code, last_payload = code, payload
            if payload.get("code") in ("stt_network_error", "stt_timeout", "stt_rate_limited"):
                recoverable = True; continue
            return code, payload, False
        if prov["requiresWav"] and not wav_bytes:
            return 400, _make_error("audio_decode_failed", "无法将录音转换为 WAV 格式以供识别，请重试。", "Failed to decode audio into WAV format."), False
        send_bytes, send_mime, send_ext = (wav_bytes, "audio/wav", ".wav") if (prov["requiresWav"] and wav_bytes) else (raw_bytes, clean_mime, ext)
        models = [prov["sttModel"]] + ([prov["fallbackModel"]] if prov.get("fallbackModel") else [])
        for idx, smodel in enumerate(models):
            code, payload, unsup = _transcribe_openai_compat(send_bytes, mime_type=send_mime, ext=send_ext, language=language, prompt=prompt, base_url=prov["baseUrl"], api_key=prov["apiKey"], model=smodel, engine=prov["engine"], engine_label=prov["engineLabel"], audio_metrics=audio_metrics)
            if code == 200:
                return 200, payload, False
            if unsup or (idx + 1 < len(models) and payload.get("upstreamStatus") == 400):
                if idx + 1 < len(models):
                    continue
                _mark_endpoint_unsupported(prov["baseUrl"], prov["sttModel"]); recoverable = True; break
            last_code, last_payload = code, payload
            if payload.get("code") in ("stt_network_error", "stt_timeout", "stt_rate_limited"):
                recoverable = True; break
            return code, payload, False
    return last_code, last_payload, recoverable

def transcribe_audio(raw_bytes: bytes, mime_type: str, data_root: str | Path, *, language: str = "", prompt: str = "", mode_override: str = "", max_bytes: int = VOICE_AUDIO_MAX_BYTES) -> tuple[int, dict[str, Any]]:
    """Decode, validate, and route voice audio across the 4-tier STT architecture."""
    if not raw_bytes:
        return 400, _make_error("empty_audio", "未收到有效音频数据。", "No audio data received.")
    if len(raw_bytes) > max_bytes:
        return 413, _make_error("audio_too_large", "音频体积超过 16 MiB 上限。", "Audio payload exceeds the 16 MiB limit.")

    clean_mime, ext = voice_mime_to_ext(mime_type)
    t1 = _resolve_tier1(data_root)
    clean_lang, mode = (sanitize_voice_language(language) or t1["language"]), (_normalize_mode(mode_override) if mode_override else t1["mode"])
    if t1["invalidError"] and mode in ("auto", "custom"):
        return 400, _make_error("invalid_stt_config", t1["invalidError"], "Invalid STT provider base URL configuration.")

    wav_bytes, audio_metrics, decode_err = None, None, ""
    try:
        wav_bytes, audio_metrics = decode_audio_to_wav16k(raw_bytes, clean_mime)
    except AudioDecodeError as exc:
        decode_err = str(exc)
    if audio_metrics is not None and (gate := _check_audio_metrics_gate(audio_metrics)) is not None:
        return gate

    t2_usable = [p for p in _discover_tier2_providers(data_root) if p["supported"] and not p["cachedUnsupported"]]
    local_install, dl_snap = _inspect_local_install(data_root), _get_download_state(data_root).snapshot()
    is_downloading = bool(dl_snap["alive"] or dl_snap["status"] == "downloading")
    unconf = lambda zh, en: (503, _make_error("stt_provider_not_configured", zh, en, can_download_local=True))
    dec_fail = lambda: (400, _make_error("audio_decode_failed", f"音频解码失败：{decode_err or '格式损坏'}", "Failed to decode audio recording."))
    dl_busy = lambda: (409, _make_error("local_model_downloading", f"本机离线语音模型正在下载中（{dl_snap['progress']}%），请稍候完成后重试。", f"Local offline speech model is downloading ({dl_snap['progress']}%)."))

    def _run_t1() -> tuple[int, dict[str, Any]] | None:
        if t1["baseUrl"]:
            c, p, _ = _transcribe_openai_compat(raw_bytes, mime_type=clean_mime, ext=ext, language=clean_lang, prompt=prompt, base_url=t1["baseUrl"], api_key=t1["apiKey"], model=t1["model"], engine="custom_stt", engine_label=f"自定义 STT ({t1['model']})", audio_metrics=audio_metrics)
            return c, p
        return _transcribe_local_cmd(raw_bytes, ext=ext, language=clean_lang, cmd_argv=t1["localCmd"], audio_metrics=audio_metrics) if t1["localCmd"] else None

    if mode == "custom":
        return _run_t1() or unconf("尚未配置自定义 STT 接口或本地转写命令。", "Custom STT provider or local command is not configured.")
    if mode == "local_neural":
        if is_downloading:
            return dl_busy()
        if not local_install["installed"]:
            return unconf("本机离线语音模型尚未下载，请点击一键下载 SenseVoiceSmall 模型。", "Local offline speech model is not installed yet.")
        return _transcribe_local_sherpa(wav_bytes, data_root, language=clean_lang, audio_metrics=audio_metrics) if (wav_bytes and audio_metrics) else dec_fail()
    if mode == "provider":
        if not t2_usable:
            return unconf("当前已配置的模型档案中没有支持语音识别的云端服务，请一键下载本机离线模型或配置自定义 STT。", "No configured model profile supports STT.")
        c, p, _ = _run_tier2_candidates(t2_usable, raw_bytes=raw_bytes, wav_bytes=wav_bytes, clean_mime=clean_mime, ext=ext, language=clean_lang, prompt=prompt, audio_metrics=audio_metrics)
        return (c, p) if (c is not None and p is not None) else unconf("已配置的云端模型端点不支持语音转写。", "Configured cloud endpoints do not support STT.")
    if mode == "os_native":
        return _transcribe_os_native(wav_bytes, data_root, language=clean_lang, audio_metrics=audio_metrics) if (wav_bytes and audio_metrics) else dec_fail()

    # mode == "auto": Tier 1 -> Tier 2 -> Tier 3 -> Tier 4
    if (t1_res := _run_t1()) is not None:
        return t1_res
    t2_code, t2_payload, t2_rec = (None, None, False)
    if t2_usable:
        t2_code, t2_payload, t2_rec = _run_tier2_candidates(t2_usable, raw_bytes=raw_bytes, wav_bytes=wav_bytes, clean_mime=clean_mime, ext=ext, language=clean_lang, prompt=prompt, audio_metrics=audio_metrics)
        if t2_code == 200 and t2_payload is not None:
            return 200, t2_payload
        if t2_code is not None and not t2_rec and t2_payload is not None:
            return t2_code, t2_payload
    if not wav_bytes or audio_metrics is None:
        if not local_install["installed"] and len(raw_bytes) < 44:
            return (t2_code, t2_payload) if (t2_code is not None and t2_payload is not None) else unconf("未配置语音识别（STT）服务。可一键下载本机离线模型（SenseVoiceSmall），或配置 HARNESS_STT_BASE_URL / HARNESS_LOCAL_STT_CMD。", "Voice transcription (STT) is not configured.")
        return dec_fail()
    if local_install["installed"]:
        return _transcribe_local_sherpa(wav_bytes, data_root, language=clean_lang, audio_metrics=audio_metrics)
    if t2_code is not None and t2_payload is not None and t2_payload.get("code") in ("stt_network_error", "stt_timeout", "stt_rate_limited"):
        return t2_code, t2_payload
    if _detect_os_native(data_root).get("available"):
        return _transcribe_os_native(wav_bytes, data_root, language=clean_lang, audio_metrics=audio_metrics)
    return dl_busy() if is_downloading else unconf("未配置语音识别（STT）服务。可一键下载本机离线模型（SenseVoiceSmall），或配置兼容 /audio/transcriptions 的接口。", "Voice transcription (STT) is not configured.")
