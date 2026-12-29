// M7-1 语音听写按钮：按住说话 / 单击切换录音、取消录音、后端 STT 转写、
// 浏览器 SpeechRecognition 回退与权限拒绝优雅降级（永不清空或锁死用户草稿）。

import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { transcribeVoice, type VoiceTranscribeRequest, type VoiceTranscribeResponse } from "./client";
import { useUiLanguage } from "./UiLanguage";
import { UiIcon } from "./UiIcon";
import {
  HOLD_TO_TALK_THRESHOLD_MS,
  MAX_RECORDING_SECONDS,
  blobToBase64,
  classifyVoiceError,
  formatDictationDuration,
  getBrowserSpeechRecognitionCtor,
  mergeDictationTranscript,
  pickSupportedAudioMimeType,
  type BrowserSpeechInstance,
  type VoiceDictationState,
  type VoiceNotice,
  type VoiceNoticeKind,
} from "./voiceDictation";
import "./voice-and-onboarding.css";

export {
  HOLD_TO_TALK_THRESHOLD_MS,
  MAX_RECORDING_SECONDS,
  blobToBase64,
  classifyVoiceError,
  formatDictationDuration,
  getBrowserSpeechRecognitionCtor,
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

export type VoiceDictationButtonProps = {
  disabled?: boolean;
  language?: string;
  onTranscript: (text: string) => void;
  transcribe?: (req: VoiceTranscribeRequest) => Promise<VoiceTranscribeResponse>;
  requestMicPermission?: () => Promise<{ granted: boolean; status: string }>;
};

export function VoiceDictationButton({
  disabled = false,
  language,
  onTranscript,
  transcribe = transcribeVoice,
  requestMicPermission,
}: VoiceDictationButtonProps) {
  const { t, locale } = useUiLanguage();
  const [state, setState] = useState<VoiceDictationState>("idle");
  const [elapsedSec, setElapsedSec] = useState(0);
  const [notice, setNotice] = useState<VoiceNotice | null>(null);
  const [preferBrowserSpeech, setPreferBrowserSpeech] = useState(false);

  const stateRef = useRef<VoiceDictationState>("idle");
  stateRef.current = state;
  const pointerDownAtRef = useRef<number | null>(null);
  const skipNextClickRef = useRef(false);
  const cancelledRef = useRef(false);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const speechRef = useRef<BrowserSpeechInstance | null>(null);
  const speechTextRef = useRef("");
  const timerRef = useRef<number | null>(null);

  const effectiveLang = language || (locale === "en" ? "en" : "zh");

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const releaseTracks = useCallback(() => {
    const stream = mediaStreamRef.current;
    mediaStreamRef.current = null;
    if (!stream) return;
    for (const track of stream.getTracks()) {
      try { track.stop(); } catch {}
    }
  }, []);

  const buildNotice = useCallback((kind: VoiceNoticeKind, rawReason = ""): VoiceNotice => {
    const hasBrowser = getBrowserSpeechRecognitionCtor() !== null;
    if (kind === "permission_denied") {
      return { kind, message: t("麦克风权限被拒绝，请在系统隐私设置中允许 Modot 访问麦克风后重试（草稿已保留）。") };
    }
    if (kind === "no_device") {
      return { kind, message: t("未检测到可用的麦克风设备，请检查录音设备连接（草稿已保留）。") };
    }
    if (kind === "stt_not_configured") {
      return {
        kind,
        message: hasBrowser
          ? t("当前未配置后端 STT 服务，可直接改用浏览器语音识别或配置 STT 服务（草稿已保留）。")
          : t("当前未配置语音识别（STT）服务，请配置兼容的 STT 模型接口或本地 STT 命令；原有草稿已保留。"),
        canUseBrowserFallback: hasBrowser,
      };
    }
    if (kind === "unsupported") return { kind, message: t("当前环境不支持浏览器录音或语音识别（草稿已保留）。") };
    if (kind === "audio_too_large") return { kind, message: t("录音体积超过 16 MiB 上限，请缩短单次录音时长后重试（草稿已保留）。") };
    if (kind === "empty") return { kind, message: t("未识别到有效语音内容。") };
    return { kind: "error", message: t("语音转写失败，原有草稿已保留：{reason}", { reason: rawReason || "unknown" }) };
  }, [t]);

  const stopRecording = useCallback((cancel: boolean) => {
    cancelledRef.current = cancel;
    clearTimer();
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") {
      try { rec.stop(); } catch {}
      if (cancel) {
        recorderRef.current = null;
        chunksRef.current = [];
        releaseTracks();
        setState("idle");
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
        setState("idle");
        setElapsedSec(0);
      }
      return;
    }
    releaseTracks();
    setState("idle");
    setElapsedSec(0);
  }, [clearTimer, releaseTracks]);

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
    const Ctor = getBrowserSpeechRecognitionCtor();
    if (!Ctor) { setNotice(buildNotice("unsupported")); return; }
    cancelledRef.current = false;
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
      if (pieces.length) speechTextRef.current = [speechTextRef.current, pieces.join(" ")].filter(Boolean).join(" ");
    };
    instance.onerror = (event) => {
      clearTimer();
      speechRef.current = null;
      setState("idle");
      setElapsedSec(0);
      if (!cancelledRef.current) setNotice(buildNotice(classifyVoiceError({ name: event.error || "error" }), event.error || ""));
    };
    instance.onend = () => {
      clearTimer();
      speechRef.current = null;
      const captured = speechTextRef.current.trim();
      speechTextRef.current = "";
      setState("idle");
      setElapsedSec(0);
      if (cancelledRef.current) return;
      if (captured) { setNotice(null); onTranscript(captured); }
      else setNotice(buildNotice("empty"));
    };
    speechRef.current = instance;
    setNotice(null);
    setState("recording");
    startTimer();
    try {
      instance.start();
    } catch (err) {
      clearTimer();
      speechRef.current = null;
      setState("idle");
      setNotice(buildNotice(classifyVoiceError(err), err instanceof Error ? err.message : String(err)));
    }
  }, [buildNotice, clearTimer, effectiveLang, onTranscript, startTimer]);

  const startRecording = useCallback(async (forceBrowserSpeech = false) => {
    if (disabled || stateRef.current !== "idle") return;
    setNotice(null);
    cancelledRef.current = false;

    const micCheck = requestMicPermission ?? window.workbench?.requestMicrophoneAccess;
    if (typeof micCheck === "function") {
      try {
        const perm = await micCheck();
        if (perm && perm.granted === false) { setNotice(buildNotice("permission_denied")); return; }
      } catch {}
    }

    if (forceBrowserSpeech || preferBrowserSpeech) { startBrowserSpeech(); return; }

    const mediaDevices = typeof navigator !== "undefined" ? navigator.mediaDevices : undefined;
    if (!mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      if (getBrowserSpeechRecognitionCtor()) { setPreferBrowserSpeech(true); startBrowserSpeech(); }
      else setNotice(buildNotice("unsupported"));
      return;
    }

    try {
      const stream = await mediaDevices.getUserMedia({ audio: true });
      if (cancelledRef.current) {
        for (const track of stream.getTracks()) { try { track.stop(); } catch {} }
        return;
      }
      mediaStreamRef.current = stream;
      chunksRef.current = [];
      const chosenMime = pickSupportedAudioMimeType();
      const recorder = chosenMime ? new MediaRecorder(stream, { mimeType: chosenMime }) : new MediaRecorder(stream);
      recorderRef.current = recorder;

      recorder.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) chunksRef.current.push(ev.data); };
      recorder.onerror = () => {
        clearTimer();
        recorderRef.current = null;
        chunksRef.current = [];
        releaseTracks();
        setState("idle");
        setElapsedSec(0);
        if (!cancelledRef.current) setNotice(buildNotice("error", "MediaRecorder error"));
      };
      recorder.onstop = () => {
        clearTimer();
        const recorded = chunksRef.current;
        chunksRef.current = [];
        recorderRef.current = null;
        const mimeType = recorder.mimeType || chosenMime || "audio/webm";
        releaseTracks();
        setElapsedSec(0);
        if (cancelledRef.current) { setState("idle"); return; }
        const blob = new Blob(recorded, { type: mimeType });
        if (!blob.size) { setState("idle"); setNotice(buildNotice("empty")); return; }
        setState("transcribing");
        void (async () => {
          try {
            const audioBase64 = await blobToBase64(blob);
            const res = await transcribe({ audioBase64, mimeType, language: effectiveLang });
            const text = (res?.text || "").trim();
            if (text) { setNotice(null); onTranscript(text); }
            else setNotice(buildNotice("empty"));
          } catch (err) {
            const kind = classifyVoiceError(err);
            if (kind === "stt_not_configured" && getBrowserSpeechRecognitionCtor()) setPreferBrowserSpeech(true);
            setNotice(buildNotice(kind, err instanceof Error ? err.message : String(err)));
          } finally {
            setState("idle");
          }
        })();
      };

      setState("recording");
      startTimer();
      recorder.start();
    } catch (err) {
      releaseTracks();
      setState("idle");
      setNotice(buildNotice(classifyVoiceError(err), err instanceof Error ? err.message : String(err)));
    }
  }, [buildNotice, clearTimer, disabled, effectiveLang, onTranscript, preferBrowserSpeech, releaseTracks, requestMicPermission, startBrowserSpeech, startTimer, transcribe]);

  useEffect(() => () => {
    cancelledRef.current = true;
    clearTimer();
    try { recorderRef.current?.stop(); } catch {}
    try { speechRef.current?.abort(); } catch {}
    releaseTracks();
  }, [clearTimer, releaseTracks]);

  function handlePointerDown(event: ReactPointerEvent<HTMLButtonElement>) {
    if (disabled || event.button !== 0 || stateRef.current === "transcribing") return;
    if (stateRef.current === "idle") {
      pointerDownAtRef.current = Date.now();
      skipNextClickRef.current = true;
      void startRecording(false);
    }
  }

  function handlePointerUp() {
    const downAt = pointerDownAtRef.current;
    pointerDownAtRef.current = null;
    if (skipNextClickRef.current) {
      window.setTimeout(() => { skipNextClickRef.current = false; }, 0);
    }
    if (downAt !== null && Date.now() - downAt >= HOLD_TO_TALK_THRESHOLD_MS && stateRef.current === "recording") {
      stopRecording(false);
    }
  }

  function handleClick() {
    if (skipNextClickRef.current) { skipNextClickRef.current = false; return; }
    if (disabled || stateRef.current === "transcribing") return;
    if (stateRef.current === "recording") stopRecording(false);
    else void startRecording(false);
  }

  const label = state === "recording"
    ? t("正在录音 {time}", { time: formatDictationDuration(elapsedSec) })
    : state === "transcribing" ? t("正在转写…") : t("语音听写");

  return (
    <div className="voice-dictation-wrap" data-voice-state={state}>
      <button
        type="button"
        className="voice-dictation-trigger"
        data-voice-trigger="true"
        data-state={state}
        disabled={disabled || state === "transcribing"}
        aria-label={label}
        aria-pressed={state === "recording"}
        title={state === "recording" ? t("点击停止并转写") : t("按住说话，或单击开始/结束录音")}
        onPointerDown={handlePointerDown}
        onPointerUp={handlePointerUp}
        onPointerCancel={() => {
          pointerDownAtRef.current = null;
          skipNextClickRef.current = false;
        }}
        onClick={handleClick}
      >
        {state === "recording" ? (
          <><span className="voice-dictation-dot" aria-hidden="true" /><span>{formatDictationDuration(elapsedSec)}</span></>
        ) : state === "transcribing" ? (
          <><span className="voice-dictation-spinner" aria-hidden="true" /><span>{t("正在转写…")}</span></>
        ) : <MicGlyph />}
      </button>
      {state === "recording" && (
        <button type="button" className="voice-dictation-cancel" data-voice-cancel="true" aria-label={t("取消录音")} title={t("取消录音")} onClick={() => stopRecording(true)}>
          {t("取消")}
        </button>
      )}
      {notice && (
        <div
          className="voice-dictation-notice"
          data-voice-notice={notice.kind}
          data-tone={notice.kind === "permission_denied" || notice.kind === "error" ? "danger" : "warning"}
          role="status"
          aria-live="polite"
        >
          <div className="voice-dictation-notice-copy">
            <span>{notice.message}</span>
            {notice.canUseBrowserFallback && (
              <button
                type="button"
                className="voice-dictation-notice-action"
                data-voice-browser-fallback="true"
                onClick={() => { setPreferBrowserSpeech(true); void startRecording(true); }}
              >
                {t("使用浏览器语音识别")}
              </button>
            )}
          </div>
          <button type="button" className="voice-dictation-notice-close" data-voice-notice-dismiss="true" aria-label={t("关闭提示")} title={t("关闭提示")} onClick={() => setNotice(null)}>
            <UiIcon name="close" size="sm" />
          </button>
        </div>
      )}
    </div>
  );
}
