// Local-first voice dictation button:
// click-to-toggle (<300ms) + press-and-hold (>=300ms) with starting lock & pointer capture,
// AnalyserNode live mic level & silence detection, zero broken Electron Web Speech,
// granular error notices, and inline 1-click CN-mirror local model download progress.

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import {
  APIError,
  cancelVoiceLocalModelDownload,
  getVoiceStatus,
  startVoiceLocalModelDownload,
  transcribeVoice,
  type VoiceLocalModelCancelResponse,
  type VoiceLocalModelDownloadResponse,
  type VoiceLocalModelInfo,
  type VoiceStatusResponse,
  type VoiceTranscribeRequest,
  type VoiceTranscribeResponse,
} from "./client";
import { useUiLanguage } from "./UiLanguage";
import { UiIcon } from "./UiIcon";
import {
  FRONTEND_SILENCE_RMS_FLOOR,
  HOLD_TO_TALK_THRESHOLD_MS,
  MAX_RECORDING_SECONDS,
  MIN_RECORDING_MS,
  blobToBase64,
  buildVoiceNotice,
  classifyVoiceError,
  createMicLevelMonitor,
  formatDictationDuration,
  formatLocalModelStage,
  formatVoiceBytes,
  getBrowserSpeechRecognitionCtor,
  isElectronEnvironment,
  mergeDictationTranscript,
  pickSupportedAudioMimeType,
  voiceCopy,
  type BrowserSpeechInstance,
  type MicLevelMonitor,
  type VoiceDictationState,
  type VoiceNotice,
  type VoiceNoticeKind,
} from "./voiceDictation";
import "./voice-and-onboarding.css";
import "./voice-dictation.css";

export {
  HOLD_TO_TALK_THRESHOLD_MS,
  MAX_RECORDING_SECONDS,
  blobToBase64,
  buildVoiceNotice,
  classifyVoiceError,
  formatDictationDuration,
  getBrowserSpeechRecognitionCtor,
  isElectronEnvironment,
  mergeDictationTranscript,
  type VoiceDictationState,
  type VoiceNotice,
  type VoiceNoticeKind,
};

function MicGlyph() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
      <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
      <line x1="12" x2="12" y1="19" y2="22" />
    </svg>
  );
}

function MicLevelBars({ level }: { level: number }) {
  const safe = Math.max(0, Math.min(1, Number.isFinite(level) ? level : 0));
  const bars = [
    Math.max(0.22, Math.min(1, 0.22 + safe * 0.65)),
    Math.max(0.28, Math.min(1, 0.28 + safe * 0.95)),
    Math.max(0.22, Math.min(1, 0.22 + safe * 0.72)),
  ];
  return (
    <span className="voice-level-meter" data-voice-level-meter="true" data-level={Math.round(safe * 100)} aria-hidden="true">
      {bars.map((scale, idx) => (
        <span key={idx} className="voice-level-bar" style={{ transform: `scaleY(${scale.toFixed(2)})` }} />
      ))}
    </span>
  );
}

export type VoiceDictationButtonProps = {
  disabled?: boolean;
  language?: string;
  onTranscript: (text: string) => void;
  transcribe?: (req: VoiceTranscribeRequest) => Promise<VoiceTranscribeResponse>;
  requestMicPermission?: () => Promise<{ granted: boolean; status: string }>;
  getStatus?: () => Promise<VoiceStatusResponse>;
  startLocalModelDownload?: () => Promise<VoiceLocalModelDownloadResponse>;
  cancelLocalModelDownload?: () => Promise<VoiceLocalModelCancelResponse>;
  downloadPollIntervalMs?: number;
};

export function VoiceDictationButton({
  disabled = false,
  language,
  onTranscript,
  transcribe = transcribeVoice,
  requestMicPermission,
  getStatus = getVoiceStatus,
  startLocalModelDownload = () => startVoiceLocalModelDownload(),
  cancelLocalModelDownload = cancelVoiceLocalModelDownload,
  downloadPollIntervalMs = 800,
}: VoiceDictationButtonProps) {
  const { t, locale } = useUiLanguage();
  const [state, setState] = useState<VoiceDictationState>("idle");
  const [elapsedSec, setElapsedSec] = useState(0);
  const [micLevel, setMicLevel] = useState(0);
  const [notice, setNotice] = useState<VoiceNotice | null>(null);
  const [preferBrowserSpeech, setPreferBrowserSpeech] = useState(false);
  const [downloadModel, setDownloadModel] = useState<VoiceLocalModelInfo | null>(null);
  const [downloadActionBusy, setDownloadActionBusy] = useState(false);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const stateRef = useRef<VoiceDictationState>("idle");
  const pointerDownAtRef = useRef<number | null>(null);
  const activePointerIdRef = useRef<number | null>(null);
  const windowPointerUpRef = useRef<((ev: PointerEvent) => void) | null>(null);
  const windowPointerCancelRef = useRef<((ev: PointerEvent) => void) | null>(null);
  const releasedWhileStartingRef = useRef(false);
  const skipNextClickRef = useRef(false);
  const cancelledRef = useRef(false);
  const hadSpeechErrorRef = useRef(false);
  const localModelInstalledRef = useRef(false);
  const recordingStartedAtRef = useRef(0);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const meterRef = useRef<MicLevelMonitor | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const speechRef = useRef<BrowserSpeechInstance | null>(null);
  const speechTextRef = useRef("");
  const timerRef = useRef<number | null>(null);
  const downloadPollRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

  const effectiveLang = language || (locale === "en" ? "en" : "zh");

  const setStateSafe = useCallback((next: VoiceDictationState) => {
    stateRef.current = next;
    setState(next);
  }, []);

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const clearDownloadPoll = useCallback(() => {
    if (downloadPollRef.current !== null) {
      window.clearInterval(downloadPollRef.current);
      downloadPollRef.current = null;
    }
  }, []);

  const stopMeter = useCallback(() => {
    const meter = meterRef.current;
    meterRef.current = null;
    if (meter) {
      try { meter.stop(); } catch {}
    }
    setMicLevel(0);
  }, []);

  const releaseTracks = useCallback(() => {
    stopMeter();
    const stream = mediaStreamRef.current;
    mediaStreamRef.current = null;
    if (!stream) return;
    for (const track of stream.getTracks()) {
      try { track.stop(); } catch {}
    }
  }, [stopMeter]);

  const clearWindowPointerListeners = useCallback(() => {
    if (windowPointerUpRef.current) {
      window.removeEventListener("pointerup", windowPointerUpRef.current);
      windowPointerUpRef.current = null;
    }
    if (windowPointerCancelRef.current) {
      window.removeEventListener("pointercancel", windowPointerCancelRef.current);
      windowPointerCancelRef.current = null;
    }
  }, []);

  const makeNotice = useCallback((kind: VoiceNoticeKind, extra?: {
    rawReason?: string;
    code?: string;
    detail?: string;
    suggestion?: string;
    canDownloadLocalModel?: boolean;
  }): VoiceNotice => {
    return buildVoiceNotice(kind, {
      locale,
      rawReason: extra?.rawReason,
      code: extra?.code,
      detail: extra?.detail,
      suggestion: extra?.suggestion,
      canDownloadLocalModel: extra?.canDownloadLocalModel,
      localModelInstalled: localModelInstalledRef.current,
    });
  }, [locale]);

  const pollLocalModelStatus = useCallback(() => {
    clearDownloadPoll();
    const tick = async () => {
      try {
        const res = await getStatus();
        if (!mountedRef.current || !res?.localModel) return;
        const lm = res.localModel;
        setDownloadModel(lm);
        if (lm.installed || lm.status === "installed") {
          localModelInstalledRef.current = true;
          clearDownloadPoll();
          setNotice(makeNotice("local_model_ready"));
        } else if (lm.status !== "downloading") {
          clearDownloadPoll();
          if (lm.status === "error") {
            setNotice({
              kind: "error",
              tone: "danger",
              message: voiceCopy(locale, "downloadFailed", { reason: lm.error || "unknown" }),
              canDownloadLocalModel: true,
            });
          }
        }
      } catch {}
    };
    void tick();
    downloadPollRef.current = window.setInterval(() => { void tick(); }, Math.max(100, downloadPollIntervalMs));
  }, [clearDownloadPoll, downloadPollIntervalMs, getStatus, locale, makeNotice]);

  const handleStartLocalDownload = useCallback(async () => {
    if (downloadActionBusy) return;
    setDownloadActionBusy(true);
    try {
      const res = await startLocalModelDownload();
      if (!mountedRef.current) return;
      const lm = res?.localModel ?? res?.status?.localModel ?? null;
      if (lm) setDownloadModel(lm);
      if (res?.alreadyInstalled || lm?.installed || lm?.status === "installed") {
        localModelInstalledRef.current = true;
        clearDownloadPoll();
        setNotice(makeNotice("local_model_ready"));
      } else {
        setNotice(makeNotice("local_model_downloading"));
        pollLocalModelStatus();
      }
    } catch (err) {
      if (!mountedRef.current) return;
      const reason = err instanceof Error ? err.message : String(err);
      setNotice({
        kind: "error",
        tone: "danger",
        message: voiceCopy(locale, "downloadFailed", { reason }),
        canDownloadLocalModel: true,
      });
    } finally {
      if (mountedRef.current) setDownloadActionBusy(false);
    }
  }, [clearDownloadPoll, downloadActionBusy, locale, makeNotice, pollLocalModelStatus, startLocalModelDownload]);

  const handleCancelLocalDownload = useCallback(async () => {
    if (downloadActionBusy) return;
    setDownloadActionBusy(true);
    clearDownloadPoll();
    try {
      const res = await cancelLocalModelDownload();
      if (!mountedRef.current) return;
      setDownloadModel(res?.localModel ?? null);
      setNotice({
        kind: "stt_not_configured",
        tone: "info",
        message: voiceCopy(locale, "downloadCancelled"),
        canDownloadLocalModel: true,
      });
    } catch {} finally {
      if (mountedRef.current) setDownloadActionBusy(false);
    }
  }, [cancelLocalModelDownload, clearDownloadPoll, downloadActionBusy, locale]);

  const stopRecording = useCallback((cancel: boolean) => {
    cancelledRef.current = cancel;
    clearTimer();
    if (stateRef.current === "starting") {
      if (cancel) releasedWhileStartingRef.current = false;
      else releasedWhileStartingRef.current = true;
      if (cancel) {
        releaseTracks();
        setStateSafe("idle");
        setElapsedSec(0);
      }
      return;
    }
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") {
      try { rec.stop(); } catch {}
      if (cancel) {
        recorderRef.current = null;
        chunksRef.current = [];
        releaseTracks();
        setStateSafe("idle");
        setElapsedSec(0);
      }
      return;
    }
    const speech = speechRef.current;
    if (speech) {
      speechRef.current = null;
      try { cancel ? speech.abort() : speech.stop(); } catch {}
      if (cancel) {
        speechTextRef.current = "";
        setStateSafe("idle");
        setElapsedSec(0);
      }
      return;
    }
    releaseTracks();
    setStateSafe("idle");
    setElapsedSec(0);
  }, [clearTimer, releaseTracks, setStateSafe]);

  const startTimer = useCallback(() => {
    clearTimer();
    setElapsedSec(0);
    timerRef.current = window.setInterval(() => {
      setElapsedSec(prev => {
        const next = prev + 1;
        if (next >= MAX_RECORDING_SECONDS) stopRecording(false);
        return next;
      });
    }, 1000);
  }, [clearTimer, stopRecording]);

  const startBrowserSpeech = useCallback(() => {
    // Strictly forbidden in Electron; getBrowserSpeechRecognitionCtor() returns null in Electron.
    const Ctor = getBrowserSpeechRecognitionCtor();
    if (!Ctor) {
      setStateSafe("idle");
      setNotice(makeNotice("unsupported"));
      return;
    }
    cancelledRef.current = false;
    hadSpeechErrorRef.current = false;
    speechTextRef.current = "";
    const instance = new Ctor();
    instance.lang = effectiveLang === "en" ? "en-US" : "zh-CN";
    instance.continuous = true;
    instance.interimResults = false;
    instance.onresult = (event) => {
      const pieces: string[] = [];
      for (let i = event.resultIndex ?? 0; i < event.results.length; i++) {
        const piece = event.results[i]?.[0]?.transcript?.trim();
        if (piece) pieces.push(piece);
      }
      if (pieces.length) {
        speechTextRef.current = [speechTextRef.current, pieces.join(" ")].filter(Boolean).join(" ");
      }
    };
    instance.onerror = (event) => {
      hadSpeechErrorRef.current = true;
      clearTimer();
      speechRef.current = null;
      setStateSafe("idle");
      setElapsedSec(0);
      if (!cancelledRef.current) {
        const rawErr = event.error || "error";
        const kind = classifyVoiceError({ code: rawErr, name: rawErr });
        setNotice(makeNotice(kind, { rawReason: rawErr, code: rawErr }));
      }
    };
    instance.onend = () => {
      clearTimer();
      speechRef.current = null;
      const captured = speechTextRef.current.trim();
      speechTextRef.current = "";
      setStateSafe("idle");
      setElapsedSec(0);
      // Guard: Chromium always fires onend right after onerror; never overwrite onerror!
      if (cancelledRef.current || hadSpeechErrorRef.current) return;
      if (captured) {
        setNotice(null);
        onTranscript(captured);
      } else {
        setNotice(makeNotice("empty"));
      }
    };
    speechRef.current = instance;
    setNotice(null);
    setStateSafe("recording");
    startTimer();
    try {
      instance.start();
    } catch (err) {
      hadSpeechErrorRef.current = true;
      clearTimer();
      speechRef.current = null;
      setStateSafe("idle");
      setNotice(makeNotice(classifyVoiceError(err), { rawReason: err instanceof Error ? err.message : String(err) }));
    }
  }, [clearTimer, effectiveLang, makeNotice, onTranscript, setStateSafe, startTimer]);

  const startRecording = useCallback(async (forceBrowserSpeech = false) => {
    if (disabled || stateRef.current !== "idle") return;
    setStateSafe("starting");
    setNotice(null);
    cancelledRef.current = false;

    const micCheck = requestMicPermission ?? window.workbench?.requestMicrophoneAccess;
    if (typeof micCheck === "function") {
      try {
        const perm = await micCheck();
        if (cancelledRef.current) { setStateSafe("idle"); return; }
        if (releasedWhileStartingRef.current) {
          releasedWhileStartingRef.current = false;
          setStateSafe("idle");
          setNotice(makeNotice("recording_too_short"));
          return;
        }
        if (perm && perm.granted === false) {
          setStateSafe("idle");
          setNotice(makeNotice("permission_denied"));
          return;
        }
      } catch {}
    }

    const browserAllowed = !isElectronEnvironment() && getBrowserSpeechRecognitionCtor() !== null;
    if (browserAllowed && (forceBrowserSpeech || preferBrowserSpeech)) {
      startBrowserSpeech();
      return;
    }

    const mediaDevices = typeof navigator !== "undefined" ? navigator.mediaDevices : undefined;
    if (!mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      if (browserAllowed) {
        setPreferBrowserSpeech(true);
        startBrowserSpeech();
      } else {
        setStateSafe("idle");
        setNotice(makeNotice("unsupported"));
      }
      return;
    }

    try {
      const stream = await mediaDevices.getUserMedia({ audio: true });
      if (cancelledRef.current || releasedWhileStartingRef.current) {
        const wasReleased = releasedWhileStartingRef.current && !cancelledRef.current;
        releasedWhileStartingRef.current = false;
        for (const track of stream.getTracks()) { try { track.stop(); } catch {} }
        setStateSafe("idle");
        if (wasReleased) setNotice(makeNotice("recording_too_short"));
        return;
      }

      mediaStreamRef.current = stream;
      chunksRef.current = [];
      recordingStartedAtRef.current = Date.now();
      meterRef.current = createMicLevelMonitor(stream, level => {
        if (mountedRef.current) setMicLevel(level);
      });

      const chosenMime = pickSupportedAudioMimeType();
      const recorder = chosenMime ? new MediaRecorder(stream, { mimeType: chosenMime }) : new MediaRecorder(stream);
      recorderRef.current = recorder;

      recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) chunksRef.current.push(ev.data);
      };
      recorder.onerror = () => {
        clearTimer();
        recorderRef.current = null;
        chunksRef.current = [];
        releaseTracks();
        setStateSafe("idle");
        setElapsedSec(0);
        if (!cancelledRef.current) setNotice(makeNotice("error", { rawReason: "MediaRecorder error" }));
      };
      recorder.onstop = () => {
        clearTimer();
        const meterStats = meterRef.current?.getStats() ?? null;
        const recordedMs = recordingStartedAtRef.current ? Date.now() - recordingStartedAtRef.current : 0;
        const recorded = chunksRef.current;
        chunksRef.current = [];
        recorderRef.current = null;
        const mimeType = recorder.mimeType || chosenMime || "audio/webm";
        releaseTracks();
        setElapsedSec(0);
        if (cancelledRef.current) {
          setStateSafe("idle");
          return;
        }
        const blob = new Blob(recorded, { type: mimeType });
        if (!blob.size) {
          setStateSafe("idle");
          setNotice(makeNotice(recordedMs > 0 && recordedMs < MIN_RECORDING_MS ? "recording_too_short" : "empty"));
          return;
        }
        // Frontend AnalyserNode silence gate (only when AnalyserNode actually ran and sampled >= 3 frames).
        if (meterStats && meterStats.active && meterStats.sampleCount >= 3 && meterStats.peakRms < FRONTEND_SILENCE_RMS_FLOOR) {
          setStateSafe("idle");
          setNotice(makeNotice("mic_silent", { code: "mic_silent" }));
          return;
        }
        setStateSafe("transcribing");
        void (async () => {
          try {
            const audioBase64 = await blobToBase64(blob);
            const res = await transcribe({ audioBase64, mimeType, language: effectiveLang });
            if (!mountedRef.current) return;
            const text = (res?.text || "").trim();
            if (text) {
              onTranscript(text);
              const isBasicFallback =
                res.accuracyTier === "basic" ||
                res.fallbackNotice?.code === "os_native_basic_fallback";
              if (isBasicFallback && !localModelInstalledRef.current && downloadModel?.status !== "downloading") {
                setNotice(
                  makeNotice("fallback_basic", {
                    code: res.fallbackNotice?.code || "os_native_basic_fallback",
                    canDownloadLocalModel: res.fallbackNotice?.canDownloadLocalModel !== false,
                  }),
                );
              } else {
                setNotice(null);
              }
            } else {
              setNotice(makeNotice("empty", { code: "empty_transcript" }));
            }
          } catch (err) {
            if (!mountedRef.current) return;
            const kind = classifyVoiceError(err);
            const body = err instanceof APIError ? err.body : undefined;
            const detail = typeof body?.detail === "string" ? body.detail : undefined;
            const suggestion = typeof body?.suggestion === "string" ? body.suggestion : undefined;
            const canDownload = typeof body?.canDownloadLocalModel === "boolean" ? body.canDownloadLocalModel : undefined;
            const code = err instanceof APIError ? err.code : undefined;
            if (kind === "stt_not_configured" && !isElectronEnvironment() && getBrowserSpeechRecognitionCtor()) {
              setPreferBrowserSpeech(true);
            }
            setNotice(
              makeNotice(kind, {
                rawReason: err instanceof Error ? err.message : String(err),
                code,
                detail,
                suggestion,
                canDownloadLocalModel: canDownload,
              }),
            );
            if (kind === "local_model_downloading") {
              pollLocalModelStatus();
            }
          } finally {
            if (mountedRef.current) setStateSafe("idle");
          }
        })();
      };

      setStateSafe("recording");
      startTimer();
      recorder.start();
    } catch (err) {
      releasedWhileStartingRef.current = false;
      releaseTracks();
      setStateSafe("idle");
      setNotice(makeNotice(classifyVoiceError(err), { rawReason: err instanceof Error ? err.message : String(err) }));
    }
  }, [
    clearTimer,
    disabled,
    downloadModel?.status,
    effectiveLang,
    makeNotice,
    onTranscript,
    pollLocalModelStatus,
    preferBrowserSpeech,
    releaseTracks,
    requestMicPermission,
    setStateSafe,
    startBrowserSpeech,
    startTimer,
    transcribe,
  ]);

  const finishPointerGesture = useCallback((pointerId: number | undefined, isCancel: boolean) => {
    const downAt = pointerDownAtRef.current;
    if (downAt === null) return;
    if (pointerId !== undefined && activePointerIdRef.current !== null && pointerId !== activePointerIdRef.current) {
      return;
    }
    const pid = activePointerIdRef.current;
    pointerDownAtRef.current = null;
    activePointerIdRef.current = null;
    clearWindowPointerListeners();
    if (pid !== null) {
      try {
        const el = triggerRef.current;
        if (el && typeof el.hasPointerCapture === "function" && el.hasPointerCapture(pid)) {
          el.releasePointerCapture?.(pid);
        }
      } catch {}
    }
    if (skipNextClickRef.current) {
      window.setTimeout(() => { skipNextClickRef.current = false; }, 0);
    }
    const heldMs = Date.now() - downAt;
    if (isCancel) {
      if (stateRef.current === "starting") releasedWhileStartingRef.current = true;
      else if (stateRef.current === "recording" && heldMs >= HOLD_TO_TALK_THRESHOLD_MS) stopRecording(false);
      return;
    }
    if (heldMs >= HOLD_TO_TALK_THRESHOLD_MS) {
      if (stateRef.current === "starting") releasedWhileStartingRef.current = true;
      else if (stateRef.current === "recording") stopRecording(false);
    }
  }, [clearWindowPointerListeners, stopRecording]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      cancelledRef.current = true;
      clearTimer();
      clearDownloadPoll();
      clearWindowPointerListeners();
      try { recorderRef.current?.stop(); } catch {}
      try { speechRef.current?.abort(); } catch {}
      releaseTracks();
    };
  }, [clearDownloadPoll, clearTimer, clearWindowPointerListeners, releaseTracks]);

  function handleMouseDown(event: ReactMouseEvent<HTMLButtonElement>) {
    // Preserve composer focus and cursor selection when clicking or holding the mic button.
    event.preventDefault();
  }

  function handlePointerDown(event: ReactPointerEvent<HTMLButtonElement>) {
    if (disabled || event.button !== 0 || stateRef.current === "transcribing" || stateRef.current === "starting") return;
    if (stateRef.current === "idle") {
      pointerDownAtRef.current = Date.now();
      activePointerIdRef.current = event.pointerId ?? null;
      releasedWhileStartingRef.current = false;
      skipNextClickRef.current = true;
      try { event.currentTarget.setPointerCapture?.(event.pointerId); } catch {}
      clearWindowPointerListeners();
      const onWinUp = (ev: PointerEvent) => finishPointerGesture(ev.pointerId, false);
      const onWinCancel = (ev: PointerEvent) => finishPointerGesture(ev.pointerId, true);
      windowPointerUpRef.current = onWinUp;
      windowPointerCancelRef.current = onWinCancel;
      window.addEventListener("pointerup", onWinUp);
      window.addEventListener("pointercancel", onWinCancel);
      void startRecording(false);
    }
  }

  function handlePointerUp(event: ReactPointerEvent<HTMLButtonElement>) {
    finishPointerGesture(event.pointerId, false);
  }

  function handlePointerCancel(event: ReactPointerEvent<HTMLButtonElement>) {
    finishPointerGesture(event.pointerId, true);
  }

  function handleClick() {
    if (skipNextClickRef.current) { skipNextClickRef.current = false; return; }
    if (disabled || stateRef.current === "transcribing" || stateRef.current === "starting") return;
    if (stateRef.current === "recording") stopRecording(false);
    else void startRecording(false);
  }

  const label = state === "recording"
    ? t("正在录音 {time}", { time: formatDictationDuration(elapsedSec) })
    : state === "transcribing"
      ? t("正在转写…")
      : state === "starting"
        ? voiceCopy(locale, "starting")
        : t("语音听写");

  const isDownloading = downloadModel?.status === "downloading";
  const downloadPct = Math.max(0, Math.min(100, Math.round(Number(downloadModel?.progress) || 0)));
  const downloadStageLabel = downloadModel ? formatLocalModelStage(locale, downloadModel.stage) : "";
  const noticeTone = notice?.tone ?? (notice?.kind === "permission_denied" || notice?.kind === "error" ? "danger" : "warning");
  const showDownloadBtn = Boolean(notice?.canDownloadLocalModel && !isDownloading && !localModelInstalledRef.current);

  return (
    <div className="voice-dictation-wrap" data-voice-state={state}>
      <button
        ref={triggerRef}
        type="button"
        className="voice-dictation-trigger"
        data-voice-trigger="true"
        data-state={state}
        disabled={disabled || state === "transcribing"}
        aria-label={label}
        aria-pressed={state === "recording"}
        title={state === "recording" ? t("点击停止并转写") : t("按住说话，或单击开始/结束录音")}
        onMouseDown={handleMouseDown}
        onPointerDown={handlePointerDown}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerCancel}
        onClick={handleClick}
      >
        {state === "recording" ? (
          <>
            <span className="voice-dictation-dot" aria-hidden="true" />
            <MicLevelBars level={micLevel} />
            <span>{formatDictationDuration(elapsedSec)}</span>
          </>
        ) : state === "transcribing" ? (
          <>
            <span className="voice-dictation-spinner" aria-hidden="true" />
            <span>{t("正在转写…")}</span>
          </>
        ) : state === "starting" ? (
          <span className="voice-dictation-spinner" aria-hidden="true" />
        ) : <MicGlyph />}
      </button>
      {state === "recording" && (
        <button
          type="button"
          className="voice-dictation-cancel"
          data-voice-cancel="true"
          aria-label={t("取消录音")}
          title={t("取消录音")}
          onMouseDown={handleMouseDown}
          onClick={() => stopRecording(true)}
        >
          {t("取消")}
        </button>
      )}
      {(notice || isDownloading) && (
        <div
          className="voice-dictation-notice"
          data-voice-notice={notice?.kind ?? "local_model_downloading"}
          data-tone={isDownloading ? "info" : noticeTone}
          role="status"
          aria-live="polite"
        >
          <div className="voice-dictation-notice-copy">
            {notice && <span>{notice.message}</span>}
            {notice?.detail && <span className="voice-dictation-notice-detail">{notice.detail}</span>}

            {isDownloading && downloadModel && (
              <div className="voice-download-box" data-voice-download-progress="true" data-progress={downloadPct}>
                <div className="voice-download-row">
                  <span>{downloadStageLabel || voiceCopy(locale, "downloadingProgress", { percent: downloadPct })}</span>
                  <span className="voice-download-meta">
                    {downloadPct}%
                    {downloadModel.totalBytes > 0
                      ? ` · ${formatVoiceBytes(downloadModel.downloadedBytes)} / ${formatVoiceBytes(downloadModel.totalBytes)}`
                      : ""}
                  </span>
                </div>
                <div className="voice-progress-track" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={downloadPct}>
                  <div className="voice-progress-fill" style={{ width: `${downloadPct}%` }} />
                </div>
                <div className="voice-dictation-notice-actions">
                  <button
                    type="button"
                    className="voice-dictation-notice-action"
                    data-variant="secondary"
                    data-voice-download-cancel="true"
                    disabled={downloadActionBusy}
                    onClick={() => void handleCancelLocalDownload()}
                  >
                    {voiceCopy(locale, "cancelDownload")}
                  </button>
                </div>
              </div>
            )}

            {(showDownloadBtn || notice?.canUseBrowserFallback) && (
              <div className="voice-dictation-notice-actions">
                {showDownloadBtn && (
                  <button
                    type="button"
                    className="voice-dictation-notice-action"
                    data-voice-download-model="true"
                    disabled={downloadActionBusy}
                    onClick={() => void handleStartLocalDownload()}
                  >
                    {notice?.kind === "fallback_basic"
                      ? voiceCopy(locale, "downloadUpgradeBtn")
                      : voiceCopy(locale, "downloadLocalBtn")}
                  </button>
                )}
                {notice?.canUseBrowserFallback && (
                  <button
                    type="button"
                    className="voice-dictation-notice-action"
                    data-variant="secondary"
                    data-voice-browser-fallback="true"
                    onClick={() => { setPreferBrowserSpeech(true); void startRecording(true); }}
                  >
                    {t("使用浏览器语音识别")}
                  </button>
                )}
              </div>
            )}
          </div>
          <button
            type="button"
            className="voice-dictation-notice-close"
            data-voice-notice-dismiss="true"
            aria-label={t("关闭提示")}
            title={t("关闭提示")}
            onClick={() => { setNotice(null); if (!isDownloading) setDownloadModel(null); }}
          >
            <UiIcon name="close" size="sm" />
          </button>
        </div>
      )}
    </div>
  );
}
