// Pure helpers for local-first voice dictation:
// transcript cursor merge, Electron detection, granular error classification,
// bilingual actionable notices, audio encoding, and AnalyserNode RMS monitoring.

import { APIError, type VoiceLocalModelStage } from "./client";
import type { Locale } from "./UiLanguage";

export const HOLD_TO_TALK_THRESHOLD_MS = 300;
export const MIN_RECORDING_MS = 250;
export const MAX_RECORDING_SECONDS = 120;
export const FRONTEND_SILENCE_RMS_FLOOR = 0.0005;

export type VoiceDictationState = "idle" | "starting" | "recording" | "transcribing";

export type VoiceNoticeKind =
  | "permission_denied"
  | "no_device"
  | "mic_silent"
  | "recording_too_short"
  | "stt_not_configured"
  | "stt_network_error"
  | "stt_timeout"
  | "stt_auth_failed"
  | "stt_rate_limited"
  | "stt_upstream_error"
  | "local_model_downloading"
  | "audio_decode_failed"
  | "unsupported"
  | "audio_too_large"
  | "empty"
  | "fallback_basic"
  | "local_model_ready"
  | "error";

export type VoiceNoticeTone = "info" | "warning" | "danger" | "success";

export type VoiceNotice = {
  kind: VoiceNoticeKind;
  tone?: VoiceNoticeTone;
  code?: string;
  message: string;
  detail?: string;
  suggestion?: string;
  canUseBrowserFallback?: boolean;
  canDownloadLocalModel?: boolean;
};

export type BrowserSpeechInstance = {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((event: { resultIndex?: number; results: ArrayLike<{ isFinal?: boolean; 0?: { transcript?: string } }> }) => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
};

export type BrowserSpeechCtor = new () => BrowserSpeechInstance;

export type MicLevelStats = {
  active: boolean;
  peakRms: number;
  lastRms: number;
  sampleCount: number;
};

export type MicLevelMonitor = {
  getStats: () => MicLevelStats;
  stop: () => void;
};

export const VOICE_COPY: Record<Locale, Record<string, string>> = {
  "zh-CN": {
    starting: "正在启动麦克风…",
    downloadLocalBtn: "一键下载本机离线语音模型 (~220MB)",
    downloadUpgradeBtn: "下载高精度离线模型 (~220MB)",
    cancelDownload: "取消下载",
    retryDownload: "重新下载",
    downloadingProgress: "正在下载本机离线语音模型… {percent}%",
    downloadReady: "本机高精度离线语音模型已就绪，点击麦克风即可完全离线听写。",
    downloadCancelled: "已取消本机离线语音模型下载。",
    downloadFailed: "本机离线语音模型下载失败：{reason}",
    stage_runtime: "下载推理引擎",
    stage_model: "下载 SenseVoiceSmall 模型",
    stage_extracting: "解压安装",
    stage_verifying: "校验文件",
    stage_ready: "已就绪",
    stage_cancelled: "已取消",
    stage_error: "下载异常",
    err_permission_denied: "麦克风权限被拒绝，请在系统隐私设置中允许 Modot 访问麦克风后重试（草稿已保留）。",
    err_no_device: "未检测到可用的麦克风设备，请检查录音设备连接或系统默认输入设备（草稿已保留）。",
    err_mic_silent: "未检测到麦克风声音输入，请检查麦克风是否静音、选错输入设备或被其他应用独占（草稿已保留）。",
    err_recording_too_short: "录音时间过短，请按住说话至少 0.3 秒，或单击开始说话后再单击结束（草稿已保留）。",
    err_stt_network_error: "无法连接语音识别服务（网络不可达），请检查网络或一键下载本机离线语音模型（草稿已保留）。",
    err_stt_timeout: "语音转写服务响应超时，请稍后重试或改用本机离线语音模型（草稿已保留）。",
    err_stt_auth_failed: "语音识别服务鉴权失败（API Key 无效或已过期），请在「设置 → 常规 → 语音输入（STT）」更新配置或改用本机离线模型（草稿已保留）。",
    err_stt_rate_limited: "语音识别服务触发限流，请稍后重试或切换为本机离线语音模型（草稿已保留）。",
    err_stt_upstream_error: "语音识别服务暂时异常（{reason}），可稍后重试或一键下载本机离线语音模型（草稿已保留）。",
    err_local_model_downloading: "本机离线语音模型正在下载中，完成后将自动启用高精度离线识别（草稿已保留）。",
    err_stt_not_configured_electron: "当前尚未安装本机离线语音模型且未配置云端 STT 服务；点击下方按钮一键下载本机离线模型（~220MB，完全离线），或在设置中配置 STT（草稿已保留）。",
    err_stt_not_configured_browser: "当前未配置后端 STT 服务，可直接改用浏览器语音识别、一键下载本机离线语音模型或在设置中配置 STT 服务（草稿已保留）。",
    err_audio_decode_failed: "录音音频解码失败，请检查默认麦克风格式后重试（草稿已保留）。",
    err_audio_too_large: "录音体积超过 16 MiB 上限，请缩短单次录音时长后重试（草稿已保留）。",
    err_unsupported: "当前环境不支持麦克风录音或语音识别（草稿已保留）。",
    err_empty: "已收到麦克风声音，但未识别出清晰文字，请靠近麦克风重试",
    err_fallback_basic: "已通过系统基础语音识别插入文字；下载高精度离线模型（~220MB）可显著提升中英文混说与代码词汇准确率。",
    err_generic: "语音转写失败，原有草稿已保留：{reason}",
  },
  en: {
    starting: "Starting microphone…",
    downloadLocalBtn: "Download offline voice model (~220MB)",
    downloadUpgradeBtn: "Download high-accuracy offline model (~220MB)",
    cancelDownload: "Cancel download",
    retryDownload: "Retry download",
    downloadingProgress: "Downloading local offline voice model… {percent}%",
    downloadReady: "Local high-accuracy offline voice model is ready. Click the mic to dictate offline.",
    downloadCancelled: "Local offline voice model download cancelled.",
    downloadFailed: "Local voice model download failed: {reason}",
    stage_runtime: "Downloading runtime",
    stage_model: "Downloading SenseVoiceSmall model",
    stage_extracting: "Extracting files",
    stage_verifying: "Verifying integrity",
    stage_ready: "Ready",
    stage_cancelled: "Cancelled",
    stage_error: "Error",
    err_permission_denied: "Microphone permission was denied. Allow Modot to access your microphone in system settings and try again (your draft is preserved).",
    err_no_device: "No available microphone was detected. Check your audio input connection and default device (your draft is preserved).",
    err_mic_silent: "No microphone audio signal detected. Check if your mic is muted, the wrong input device is selected, or another app has exclusive access (your draft is preserved).",
    err_recording_too_short: "Recording was too short. Hold for at least 0.3s, or click once to start and click again to stop (your draft is preserved).",
    err_stt_network_error: "Speech recognition service is unreachable (network error). Check your connection or download the local offline voice model (your draft is preserved).",
    err_stt_timeout: "Speech transcription timed out. Please retry or switch to the local offline voice model (your draft is preserved).",
    err_stt_auth_failed: "Speech service authentication failed (invalid or expired API key). Update STT settings or switch to the local offline model (your draft is preserved).",
    err_stt_rate_limited: "Speech service rate limit reached. Retry later or switch to the local offline voice model (your draft is preserved).",
    err_stt_upstream_error: "Speech service error ({reason}). Retry later or download the local offline voice model (your draft is preserved).",
    err_local_model_downloading: "Local offline voice model is currently downloading and will activate automatically once ready (your draft is preserved).",
    err_stt_not_configured_electron: "No local offline voice model or cloud STT service is configured yet. Download the offline model (~220MB, 100% local) below or configure STT in Settings (your draft is preserved).",
    err_stt_not_configured_browser: "Backend STT is not configured. Use browser speech recognition, download the local offline voice model, or configure STT in Settings (your draft is preserved).",
    err_audio_decode_failed: "Could not decode recorded audio. Check your default microphone and retry (your draft is preserved).",
    err_audio_too_large: "Recording exceeded the 16 MiB limit. Try a shorter recording (your draft is preserved).",
    err_unsupported: "Audio recording and speech recognition are unavailable in this environment (your draft is preserved).",
    err_empty: "Microphone audio was received, but no clear speech was recognized. Move closer to the mic and try again.",
    err_fallback_basic: "Inserted text via basic OS speech recognition. Download the high-accuracy offline model (~220MB) for much better bilingual and technical accuracy.",
    err_generic: "Voice transcription failed; your draft is preserved: {reason}",
  },
};

export function voiceCopy(
  locale: Locale | string,
  key: string,
  vars?: Record<string, string | number>,
): string {
  const lang: Locale = locale === "en" ? "en" : "zh-CN";
  const table = VOICE_COPY[lang] ?? VOICE_COPY["zh-CN"];
  const template = table[key] ?? VOICE_COPY["zh-CN"][key] ?? key;
  if (!vars) return template;
  return template.replace(/\{(\w+)\}/g, (_, k: string) =>
    Object.hasOwn(vars, k) ? String(vars[k]) : `{${k}}`,
  );
}

export function formatVoiceBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 MB";
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${Math.round(bytes)} B`;
}

export function formatLocalModelStage(locale: Locale | string, stage: VoiceLocalModelStage | string): string {
  const key = stage ? `stage_${stage}` : "";
  if (key && Object.hasOwn(VOICE_COPY["zh-CN"], key)) {
    return voiceCopy(locale, key);
  }
  return "";
}

export function formatDictationDuration(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(Number.isFinite(totalSeconds) ? totalSeconds : 0));
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${mins}:${secs < 10 ? "0" : ""}${secs}`;
}

function needsSpaceBetween(left: string, right: string): boolean {
  if (!left || !right) return false;
  if (/\s$/.test(left) || /^\s/.test(right)) return false;
  if (/[([{'"“‘《（【：:、，。！？；,.!?;/\\-]$/.test(left)) return false;
  if (/^[)\]}'"”’》）】：:、，。！？；,.!?;]/.test(right)) return false;
  if (/[A-Za-z0-9]$/.test(left) && /^[A-Za-z0-9]/.test(right)) return true;
  if (/[A-Za-z0-9]$/.test(left) && /^[\u4e00-\u9fff]/.test(right)) return true;
  if (/[\u4e00-\u9fff]$/.test(left) && /^[A-Za-z0-9]/.test(right)) return true;
  return false;
}

/** Merge transcribed speech into an existing draft at cursor/end, preserving mixed ZH/EN text & filenames. */
export function mergeDictationTranscript(
  draft: string,
  transcript: string,
  range?: { start: number; end: number } | null,
): { text: string; caret: number } {
  const existing = typeof draft === "string" ? draft : "";
  const cleaned = typeof transcript === "string" ? transcript.trim() : "";
  if (!cleaned) {
    const caret = range && Number.isFinite(range.end)
      ? Math.max(0, Math.min(existing.length, Math.floor(range.end)))
      : existing.length;
    return { text: existing, caret };
  }
  const hasRange = range != null && Number.isFinite(range.start) && Number.isFinite(range.end);
  const start = hasRange ? Math.max(0, Math.min(existing.length, Math.floor(range.start))) : existing.length;
  const end = hasRange ? Math.max(start, Math.min(existing.length, Math.floor(range.end))) : existing.length;
  const before = existing.slice(0, start);
  const after = existing.slice(end);
  const leftPad = needsSpaceBetween(before, cleaned) ? " " : "";
  const rightPad = needsSpaceBetween(cleaned, after) ? " " : "";
  const text = before + leftPad + cleaned + rightPad + after;
  const caret = before.length + leftPad.length + cleaned.length;
  return { text, caret };
}

/**
 * Detect whether we are running inside Electron desktop shell.
 * Electron ships without Google's Speech API key and mainland China cannot reach
 * Google's Web Speech endpoint, so webkitSpeechRecognition must NEVER be offered in Electron.
 */
export function isElectronEnvironment(): boolean {
  if (typeof window === "undefined") return false;
  const ua = typeof navigator !== "undefined" ? String(navigator.userAgent || "") : "";
  if (/\bElectron\//i.test(ua)) return true;
  const w = window as unknown as {
    process?: { versions?: { electron?: string } };
    workbench?: Record<string, unknown>;
    SpeechRecognition?: unknown;
    webkitSpeechRecognition?: unknown;
  };
  if (typeof w.process?.versions?.electron === "string" && w.process.versions.electron.length > 0) {
    return true;
  }
  const wb = w.workbench;
  if (wb && typeof wb === "object") {
    if (
      typeof wb.requestMicrophoneAccess === "function" ||
      typeof wb.chromeTheme === "function" ||
      typeof wb.closeBehavior === "function" ||
      typeof wb.reconnect === "function" ||
      typeof wb.chooseProject === "function" ||
      typeof wb.openOAuth === "function" ||
      typeof wb.edit === "function" ||
      typeof wb.appUpdate === "function"
    ) {
      return true;
    }
    // Chromium Electron exposes vendor-prefixed webkitSpeechRecognition alongside workbench.
    if (!w.SpeechRecognition && Boolean(w.webkitSpeechRecognition)) {
      return true;
    }
  }
  return false;
}

export function classifyVoiceError(err: unknown): VoiceNoticeKind {
  let code = "";
  let status = 0;

  if (err instanceof APIError) {
    status = err.status;
    code = String(err.code || err.body?.errorCode || "").trim();
  } else if (err && typeof err === "object") {
    const rec = err as { code?: unknown; errorCode?: unknown; name?: unknown; status?: unknown };
    code = String(rec.code || rec.errorCode || rec.name || "").trim();
    status = Number(rec.status) || 0;
  } else if (typeof err === "string") {
    code = err.trim();
  }

  const lower = code.toLowerCase();

  if (
    [
      "permission_denied",
      "notallowederror",
      "permissiondeniederror",
      "securityerror",
      "not-allowed",
      "service-not-allowed",
    ].includes(lower)
  ) {
    return "permission_denied";
  }
  if (
    [
      "no_device",
      "notfounderror",
      "devicesnotfounderror",
      "notreadableerror",
      "trackstarterror",
      "audio-capture",
    ].includes(lower)
  ) {
    return "no_device";
  }
  if (lower === "mic_silent") return "mic_silent";
  if (lower === "recording_too_short") return "recording_too_short";
  if (lower === "audio_too_large" || status === 413) return "audio_too_large";
  if (lower === "audio_decode_failed") return "audio_decode_failed";
  if (lower === "local_model_downloading") return "local_model_downloading";
  if (lower === "empty_transcript" || lower === "empty_audio" || lower === "no-speech") return "empty";
  if (lower === "stt_network_error" || lower === "network") return "stt_network_error";
  if (lower === "stt_timeout" || lower === "local_stt_timeout" || lower === "timeouterror" || status === 504) {
    return "stt_timeout";
  }
  if (lower === "stt_auth_failed" || status === 401 || status === 403) return "stt_auth_failed";
  if (lower === "stt_rate_limited" || status === 429) return "stt_rate_limited";
  if (lower === "stt_upstream_error" || lower === "local_stt_failed") return "stt_upstream_error";
  if (
    lower === "stt_provider_not_configured" ||
    lower === "stt_unsupported_endpoint" ||
    lower === "invalid_stt_config" ||
    lower === "local_stt_unavailable" ||
    status === 503
  ) {
    return "stt_not_configured";
  }
  if (status === 502) return "stt_upstream_error";
  return "error";
}

export type BuildVoiceNoticeOptions = {
  locale?: Locale | string;
  rawReason?: string;
  code?: string;
  detail?: string;
  suggestion?: string;
  canDownloadLocalModel?: boolean;
  localModelInstalled?: boolean;
  allowBrowserFallback?: boolean;
};

export function buildVoiceNotice(kind: VoiceNoticeKind, opts: BuildVoiceNoticeOptions = {}): VoiceNotice {
  const locale = opts.locale === "en" ? "en" : "zh-CN";
  const allowBrowser = opts.allowBrowserFallback ?? (getBrowserSpeechRecognitionCtor() !== null);
  const localInstalled = Boolean(opts.localModelInstalled);
  const explicitDownload = opts.canDownloadLocalModel;
  const offerLocal = explicitDownload !== undefined ? explicitDownload : !localInstalled;
  const detail = opts.detail?.trim() || undefined;
  const suggestion = opts.suggestion?.trim() || undefined;

  switch (kind) {
    case "permission_denied":
      return { kind, tone: "danger", code: opts.code, message: voiceCopy(locale, "err_permission_denied"), detail, suggestion };
    case "no_device":
      return { kind, tone: "warning", code: opts.code, message: voiceCopy(locale, "err_no_device"), detail, suggestion };
    case "mic_silent":
      return { kind, tone: "warning", code: opts.code || "mic_silent", message: voiceCopy(locale, "err_mic_silent"), detail, suggestion };
    case "recording_too_short":
      return { kind, tone: "warning", code: opts.code || "recording_too_short", message: voiceCopy(locale, "err_recording_too_short"), detail, suggestion };
    case "stt_network_error":
      return {
        kind,
        tone: "warning",
        code: opts.code || "stt_network_error",
        message: voiceCopy(locale, "err_stt_network_error"),
        detail,
        suggestion,
        canDownloadLocalModel: offerLocal,
      };
    case "stt_timeout":
      return {
        kind,
        tone: "warning",
        code: opts.code || "stt_timeout",
        message: voiceCopy(locale, "err_stt_timeout"),
        detail,
        suggestion,
        canDownloadLocalModel: offerLocal,
      };
    case "stt_auth_failed":
      return {
        kind,
        tone: "danger",
        code: opts.code || "stt_auth_failed",
        message: voiceCopy(locale, "err_stt_auth_failed"),
        detail,
        suggestion,
        canDownloadLocalModel: offerLocal,
      };
    case "stt_rate_limited":
      return {
        kind,
        tone: "warning",
        code: opts.code || "stt_rate_limited",
        message: voiceCopy(locale, "err_stt_rate_limited"),
        detail,
        suggestion,
        canDownloadLocalModel: offerLocal,
      };
    case "stt_upstream_error":
      return {
        kind,
        tone: "danger",
        code: opts.code || "stt_upstream_error",
        message: voiceCopy(locale, "err_stt_upstream_error", { reason: opts.rawReason || "upstream" }),
        detail,
        suggestion,
        canDownloadLocalModel: offerLocal,
      };
    case "local_model_downloading":
      return {
        kind,
        tone: "info",
        code: opts.code || "local_model_downloading",
        message: voiceCopy(locale, "err_local_model_downloading"),
        detail,
        suggestion,
      };
    case "stt_not_configured":
      return {
        kind,
        tone: "warning",
        code: opts.code || "stt_provider_not_configured",
        message: allowBrowser
          ? voiceCopy(locale, "err_stt_not_configured_browser")
          : voiceCopy(locale, "err_stt_not_configured_electron"),
        detail,
        suggestion,
        canUseBrowserFallback: allowBrowser,
        canDownloadLocalModel: offerLocal,
      };
    case "audio_decode_failed":
      return { kind, tone: "danger", code: opts.code || "audio_decode_failed", message: voiceCopy(locale, "err_audio_decode_failed"), detail, suggestion };
    case "audio_too_large":
      return { kind, tone: "warning", code: opts.code || "audio_too_large", message: voiceCopy(locale, "err_audio_too_large"), detail, suggestion };
    case "unsupported":
      return { kind, tone: "warning", code: opts.code, message: voiceCopy(locale, "err_unsupported"), detail, suggestion };
    case "empty":
      return { kind, tone: "warning", code: opts.code || "empty_transcript", message: voiceCopy(locale, "err_empty"), detail, suggestion };
    case "fallback_basic":
      return {
        kind,
        tone: "info",
        code: opts.code || "os_native_basic_fallback",
        message: voiceCopy(locale, "err_fallback_basic"),
        detail,
        suggestion,
        canDownloadLocalModel: offerLocal,
      };
    case "local_model_ready":
      return {
        kind,
        tone: "success",
        code: "local_model_ready",
        message: voiceCopy(locale, "downloadReady"),
      };
    default:
      return {
        kind: "error",
        tone: "danger",
        code: opts.code,
        message: voiceCopy(locale, "err_generic", { reason: opts.rawReason || "unknown" }),
        detail,
        suggestion,
      };
  }
}

export function getBrowserSpeechRecognitionCtor(): BrowserSpeechCtor | null {
  if (typeof window === "undefined") return null;
  if (isElectronEnvironment()) return null;
  const w = window as unknown as {
    SpeechRecognition?: BrowserSpeechCtor;
    webkitSpeechRecognition?: BrowserSpeechCtor;
  };
  return w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null;
}

export function pickSupportedAudioMimeType(): string {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "";
  }
  for (const candidate of ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"]) {
    if (MediaRecorder.isTypeSupported(candidate)) return candidate;
  }
  return "";
}

export function computeRmsFromFloatSamples(samples: ArrayLike<number>): number {
  const len = samples.length || 0;
  if (!len) return 0;
  let sumSq = 0;
  for (let i = 0; i < len; i++) {
    const v = Number(samples[i]) || 0;
    sumSq += v * v;
  }
  return Math.sqrt(sumSq / len);
}

export function computeRmsFromByteSamples(samples: ArrayLike<number>): number {
  const len = samples.length || 0;
  if (!len) return 0;
  let sumSq = 0;
  for (let i = 0; i < len; i++) {
    const centered = ((Number(samples[i]) || 128) - 128) / 128;
    sumSq += centered * centered;
  }
  return Math.sqrt(sumSq / len);
}

export function normalizeMicLevel(rms: number): number {
  if (!Number.isFinite(rms) || rms <= 0) return 0;
  return Math.max(0, Math.min(1, Math.sqrt(rms) * 2.2));
}

type AudioContextLike = {
  createMediaStreamSource: (stream: MediaStream) => { connect: (dest: unknown) => void; disconnect?: () => void };
  createAnalyser: () => {
    fftSize: number;
    frequencyBinCount?: number;
    getFloatTimeDomainData?: (array: Float32Array) => void;
    getByteTimeDomainData?: (array: Uint8Array) => void;
    disconnect?: () => void;
  };
  close?: () => Promise<void> | void;
};

type AudioContextCtor = new () => AudioContextLike;

export function createMicLevelMonitor(
  stream: MediaStream,
  onLevel?: (level: number, rms: number) => void,
  pollIntervalMs = 65,
): MicLevelMonitor | null {
  if (typeof window === "undefined") return null;
  const w = window as unknown as {
    AudioContext?: AudioContextCtor;
    webkitAudioContext?: AudioContextCtor;
  };
  const Ctor = w.AudioContext ?? w.webkitAudioContext;
  if (typeof Ctor !== "function") return null;

  let ctx: AudioContextLike;
  let source: { connect: (dest: unknown) => void; disconnect?: () => void };
  let analyser: ReturnType<AudioContextLike["createAnalyser"]>;
  try {
    ctx = new Ctor();
    source = ctx.createMediaStreamSource(stream);
    analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
  } catch {
    return null;
  }

  const size = analyser.fftSize || 1024;
  const floatBuf = typeof Float32Array !== "undefined" ? new Float32Array(size) : null;
  const byteBuf = new Uint8Array(size);
  let peakRms = 0;
  let lastRms = 0;
  let sampleCount = 0;
  let stopped = false;

  const sampleOnce = () => {
    if (stopped) return;
    try {
      let rms = 0;
      if (floatBuf && typeof analyser.getFloatTimeDomainData === "function") {
        analyser.getFloatTimeDomainData(floatBuf);
        rms = computeRmsFromFloatSamples(floatBuf);
      } else if (typeof analyser.getByteTimeDomainData === "function") {
        analyser.getByteTimeDomainData(byteBuf);
        rms = computeRmsFromByteSamples(byteBuf);
      } else {
        return;
      }
      sampleCount += 1;
      lastRms = rms;
      if (rms > peakRms) peakRms = rms;
      onLevel?.(normalizeMicLevel(rms), rms);
    } catch {}
  };

  sampleOnce();
  const intervalId = window.setInterval(sampleOnce, Math.max(20, pollIntervalMs));

  return {
    getStats: () => ({ active: true, peakRms, lastRms, sampleCount }),
    stop: () => {
      if (stopped) return;
      stopped = true;
      window.clearInterval(intervalId);
      try { source.disconnect?.(); } catch {}
      try { analyser.disconnect?.(); } catch {}
      try { void ctx.close?.(); } catch {}
    },
  };
}

export async function blobToBase64(blob: Blob): Promise<string> {
  if (typeof blob.arrayBuffer === "function") {
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let binary = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  }
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onloadend = () => {
      const raw = typeof reader.result === "string" ? reader.result : "";
      const comma = raw.indexOf(",");
      resolve(comma >= 0 ? raw.slice(comma + 1) : raw);
    };
    reader.onerror = () => reject(reader.error ?? new Error("Failed to read audio blob"));
    reader.readAsDataURL(blob);
  });
}
