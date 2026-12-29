// Pure helpers for M7-1 voice dictation (transcript cursor merge, error classification, audio encoding).
import { APIError } from "./client";

export const HOLD_TO_TALK_THRESHOLD_MS = 350;
export const MAX_RECORDING_SECONDS = 120;

export type VoiceDictationState = "idle" | "recording" | "transcribing";
export type VoiceNoticeKind =
  | "permission_denied"
  | "no_device"
  | "stt_not_configured"
  | "unsupported"
  | "audio_too_large"
  | "empty"
  | "error";

export type VoiceNotice = {
  kind: VoiceNoticeKind;
  message: string;
  canUseBrowserFallback?: boolean;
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

export function classifyVoiceError(err: unknown): VoiceNoticeKind {
  if (err instanceof APIError) {
    if (err.code === "stt_provider_not_configured" || err.status === 503) return "stt_not_configured";
    if (err.code === "audio_too_large" || err.status === 413) return "audio_too_large";
    return "error";
  }
  const rec = err && typeof err === "object" ? (err as { name?: unknown; code?: unknown }) : null;
  const name = String(rec?.name || rec?.code || "").trim();
  if (["NotAllowedError", "PermissionDeniedError", "SecurityError", "not-allowed", "service-not-allowed"].includes(name)) {
    return "permission_denied";
  }
  if (["NotFoundError", "DevicesNotFoundError", "audio-capture"].includes(name)) return "no_device";
  if (name === "stt_provider_not_configured") return "stt_not_configured";
  if (name === "audio_too_large") return "audio_too_large";
  return "error";
}

export function getBrowserSpeechRecognitionCtor(): BrowserSpeechCtor | null {
  if (typeof window === "undefined") return null;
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
