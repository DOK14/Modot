// Voice Input (STT) Settings card mounted under Settings → General.
// Self-contained ZH/EN bilingual copy (zero edits to uiMessages.ts) and 100% semantic CSS tokens.

import { useCallback, useEffect, useRef, useState } from "react";
import {
  cancelVoiceLocalModelDownload,
  deleteVoiceLocalModel,
  getVoiceStatus,
  saveVoiceSettings,
  startVoiceLocalModelDownload,
  type VoiceActiveTier,
  type VoiceLocalModelCancelResponse,
  type VoiceLocalModelDeleteResponse,
  type VoiceLocalModelDownloadResponse,
  type VoiceSettingsUpdateRequest,
  type VoiceSettingsUpdateResponse,
  type VoiceStatusResponse,
  type VoiceSttMode,
} from "./client";
import { useUiLanguage, type Locale } from "./UiLanguage";
import { Badge, Button, InlineAlert, type SemanticTone } from "./ui";
import { formatLocalModelStage, formatVoiceBytes } from "./voiceDictation";
import "./voice-dictation.css";

export type VoiceSttSettingsProps = {
  loadStatus?: () => Promise<VoiceStatusResponse>;
  saveSettings?: (payload: VoiceSettingsUpdateRequest) => Promise<VoiceSettingsUpdateResponse>;
  startDownload?: (mirrorUrl?: string) => Promise<VoiceLocalModelDownloadResponse>;
  cancelDownload?: () => Promise<VoiceLocalModelCancelResponse>;
  deleteModel?: () => Promise<VoiceLocalModelDeleteResponse>;
  pollIntervalMs?: number;
};

const VOICE_SETTINGS_COPY: Record<Locale, Record<string, string>> = {
  "zh-CN": {
    title: "语音输入（STT）",
    subtitle: "支持本机离线高精度模型（SenseVoiceSmall int8）、自动复用已配置云端模型、自定义 OpenAI 兼容 STT 接口与系统原生识别。",
    refresh: "刷新",
    loading: "正在读取语音识别状态…",
    retry: "重试",
    loadError: "无法读取语音识别状态。",
    activeEnginePrefix: "当前生效引擎：",
    tier_local_neural: "本机 SenseVoiceSmall 已就绪",
    tier_custom: "自定义 STT 接口",
    tier_provider: "云端已配置模型",
    tier_os_native_high: "系统原生语音识别",
    tier_os_native_basic: "系统原生（基础精度）",
    tier_none: "未安装 / 未配置",
    localCardTitle: "FunAudioLLM / SenseVoiceSmall (int8)",
    localCardMeta: "约 {mb} MB · 国内直连镜像 · 100% 本机离线运行（无需 API Key，支持中英文混说与标点）",
    installedBadge: "已安装",
    downloadingBadge: "下载中 {percent}%",
    notInstalledBadge: "未安装",
    downloadBtn: "一键下载本机离线模型 (~{mb} MB)",
    cancelDownloadBtn: "取消下载",
    deleteModelBtn: "删除本机模型",
    diskSizeLabel: "占用空间：{size}",
    mirrorSourceLabel: "镜像源：{mirror}",
    modeLabel: "识别引擎策略",
    modeDesc: "控制点击麦克风时优先使用的语音转写通道。",
    mode_auto: "自动优选（推荐）",
    mode_local_neural: "仅本机离线模型",
    mode_provider: "云端已配置模型",
    mode_custom: "自定义 STT 接口",
    mode_os_native: "系统原生",
    providersDetected: "可复用云端模型：",
    providersNone: "未检测到支持语音转写的已保存模型连接",
    osNativeLabel: "系统原生回退：",
    osNativeUnavailable: "当前平台不可用",
    customHeading: "自定义 OpenAI 兼容 STT 与下载镜像",
    baseUrlLabel: "STT 接口地址（Base URL）",
    baseUrlPlaceholder: "例如 https://api.siliconflow.cn/v1",
    apiKeyLabel: "API Key",
    apiKeyPlaceholder: "输入新的 API Key",
    apiKeySavedPlaceholder: "已保存（{masked}），留空保持不变",
    clearApiKey: "清除已保存 Key",
    undoClearApiKey: "撤销清除",
    modelLabel: "STT 模型名称",
    modelPlaceholder: "例如 FunAudioLLM/SenseVoiceSmall 或 whisper-1",
    mirrorUrlLabel: "离线模型镜像地址（可选）",
    mirrorUrlPlaceholder: "留空使用内置国内直连镜像",
    saveBtn: "保存语音设置",
    savingBtn: "正在保存…",
    savedNotice: "语音输入设置已保存。",
    deletedNotice: "已删除本机离线语音模型。",
    cancelledNotice: "已取消离线模型下载。",
  },
  en: {
    title: "Voice Dictation (STT)",
    subtitle: "Supports local offline SenseVoiceSmall int8, auto-reuse of configured cloud models, custom OpenAI-compatible STT endpoints, and OS native speech recognition.",
    refresh: "Refresh",
    loading: "Loading voice dictation status…",
    retry: "Retry",
    loadError: "Unable to load voice dictation status.",
    activeEnginePrefix: "Active engine: ",
    tier_local_neural: "Local SenseVoiceSmall Ready",
    tier_custom: "Custom STT",
    tier_provider: "Cloud Provider Auto",
    tier_os_native_high: "OS Native Speech",
    tier_os_native_basic: "OS Native Basic",
    tier_none: "Not Installed",
    localCardTitle: "FunAudioLLM / SenseVoiceSmall (int8)",
    localCardMeta: "~{mb} MB · Direct mirror download · 100% offline (no API key required, bilingual + punctuation)",
    installedBadge: "Installed",
    downloadingBadge: "Downloading {percent}%",
    notInstalledBadge: "Not Installed",
    downloadBtn: "Download offline model (~{mb} MB)",
    cancelDownloadBtn: "Cancel download",
    deleteModelBtn: "Delete local model",
    diskSizeLabel: "Disk usage: {size}",
    mirrorSourceLabel: "Mirror: {mirror}",
    modeLabel: "Engine preference",
    modeDesc: "Choose which transcription backend to prioritize when dictating.",
    mode_auto: "Auto (Recommended)",
    mode_local_neural: "Local offline model only",
    mode_provider: "Configured cloud providers",
    mode_custom: "Custom STT endpoint",
    mode_os_native: "OS native speech",
    providersDetected: "Reusable cloud providers: ",
    providersNone: "No saved model profiles with STT support detected",
    osNativeLabel: "OS native fallback: ",
    osNativeUnavailable: "Unavailable on this platform",
    customHeading: "Custom OpenAI-Compatible STT & Mirror Override",
    baseUrlLabel: "STT Base URL",
    baseUrlPlaceholder: "e.g. https://api.siliconflow.cn/v1",
    apiKeyLabel: "API Key",
    apiKeyPlaceholder: "Enter API key",
    apiKeySavedPlaceholder: "Saved ({masked}); leave blank to keep",
    clearApiKey: "Clear saved key",
    undoClearApiKey: "Keep saved key",
    modelLabel: "STT Model",
    modelPlaceholder: "e.g. FunAudioLLM/SenseVoiceSmall or whisper-1",
    mirrorUrlLabel: "Model Mirror URL (optional)",
    mirrorUrlPlaceholder: "Leave blank to use built-in mirrors",
    saveBtn: "Save voice settings",
    savingBtn: "Saving…",
    savedNotice: "Voice dictation settings saved.",
    deletedNotice: "Local offline voice model deleted.",
    cancelledNotice: "Local offline model download cancelled.",
  },
};

function sttCopy(locale: Locale, key: string, vars?: Record<string, string | number>): string {
  const table = VOICE_SETTINGS_COPY[locale] ?? VOICE_SETTINGS_COPY["zh-CN"];
  const template = table[key] ?? VOICE_SETTINGS_COPY["zh-CN"][key] ?? key;
  if (!vars) return template;
  return template.replace(/\{(\w+)\}/g, (_, k: string) =>
    Object.hasOwn(vars, k) ? String(vars[k]) : `{${k}}`,
  );
}

function activeTierBadge(
  locale: Locale,
  tier: VoiceActiveTier,
  accuracyTier: string,
): { label: string; tone: SemanticTone } {
  if (tier === "local_neural") return { label: sttCopy(locale, "tier_local_neural"), tone: "success" };
  if (tier === "custom") return { label: sttCopy(locale, "tier_custom"), tone: "accent" };
  if (tier === "provider") return { label: sttCopy(locale, "tier_provider"), tone: "info" };
  if (tier === "os_native") {
    return accuracyTier === "high"
      ? { label: sttCopy(locale, "tier_os_native_high"), tone: "success" }
      : { label: sttCopy(locale, "tier_os_native_basic"), tone: "warning" };
  }
  return { label: sttCopy(locale, "tier_none"), tone: "neutral" };
}

export function VoiceSttSettings({
  loadStatus = getVoiceStatus,
  saveSettings = saveVoiceSettings,
  startDownload = startVoiceLocalModelDownload,
  cancelDownload = cancelVoiceLocalModelDownload,
  deleteModel = deleteVoiceLocalModel,
  pollIntervalMs = 900,
}: VoiceSttSettingsProps) {
  const { locale } = useUiLanguage();
  const tr = useCallback((key: string, vars?: Record<string, string | number>) => sttCopy(locale, key, vars), [locale]);

  const [status, setStatus] = useState<VoiceStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [saving, setSaving] = useState(false);
  const [modelBusy, setModelBusy] = useState(false);

  const [mode, setMode] = useState<VoiceSttMode>("auto");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [clearApiKey, setClearApiKey] = useState(false);
  const [model, setModel] = useState("");
  const [mirrorUrl, setMirrorUrl] = useState("");

  const pollTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const formHydratedRef = useRef(false);

  const clearPoll = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const syncFromStatus = useCallback((next: VoiceStatusResponse, hydrateForm: boolean) => {
    setStatus(next);
    if (hydrateForm && next.settings) {
      setMode(next.settings.mode || next.mode || "auto");
      setBaseUrl(next.settings.baseUrl || "");
      setModel(next.settings.model || "");
      setMirrorUrl(next.settings.mirrorUrl || "");
      setApiKey("");
      setClearApiKey(false);
      formHydratedRef.current = true;
    }
  }, []);

  const fetchStatus = useCallback(async (hydrateForm = false) => {
    if (hydrateForm) setLoading(true);
    setError("");
    try {
      const res = await loadStatus();
      if (!mountedRef.current) return;
      syncFromStatus(res, hydrateForm || !formHydratedRef.current);
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : tr("loadError"));
    } finally {
      if (mountedRef.current && hydrateForm) setLoading(false);
    }
  }, [loadStatus, syncFromStatus, tr]);

  useEffect(() => {
    mountedRef.current = true;
    void fetchStatus(true);
    return () => {
      mountedRef.current = false;
      clearPoll();
    };
  }, [clearPoll, fetchStatus]);

  const isDownloading = status?.localModel?.status === "downloading";

  useEffect(() => {
    if (!isDownloading) {
      clearPoll();
      return;
    }
    clearPoll();
    pollTimerRef.current = window.setInterval(() => {
      void fetchStatus(false);
    }, Math.max(100, pollIntervalMs));
    return () => clearPoll();
  }, [clearPoll, fetchStatus, isDownloading, pollIntervalMs]);

  async function handleDownload() {
    if (modelBusy) return;
    setModelBusy(true);
    setError("");
    setFeedback("");
    try {
      const res = await startDownload(mirrorUrl.trim() || undefined);
      if (!mountedRef.current) return;
      if (res?.status) syncFromStatus(res.status, false);
      else await fetchStatus(false);
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setModelBusy(false);
    }
  }

  async function handleCancelDownload() {
    if (modelBusy) return;
    setModelBusy(true);
    setError("");
    clearPoll();
    try {
      const res = await cancelDownload();
      if (!mountedRef.current) return;
      if (res?.status) syncFromStatus(res.status, false);
      else await fetchStatus(false);
      setFeedback(tr("cancelledNotice"));
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setModelBusy(false);
    }
  }

  async function handleDeleteModel() {
    if (modelBusy) return;
    setModelBusy(true);
    setError("");
    setFeedback("");
    try {
      const res = await deleteModel();
      if (!mountedRef.current) return;
      if (res?.status) syncFromStatus(res.status, false);
      else await fetchStatus(false);
      setFeedback(tr("deletedNotice"));
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setModelBusy(false);
    }
  }

  async function handleSave() {
    if (saving) return;
    setSaving(true);
    setError("");
    setFeedback("");
    try {
      const payload: VoiceSettingsUpdateRequest = {
        mode,
        baseUrl: baseUrl.trim(),
        model: model.trim(),
        mirrorUrl: mirrorUrl.trim(),
      };
      if (clearApiKey) payload.clearApiKey = true;
      else if (apiKey.trim()) payload.apiKey = apiKey.trim();
      const res = await saveSettings(payload);
      if (!mountedRef.current) return;
      if (res?.status) syncFromStatus(res.status, true);
      else await fetchStatus(true);
      setFeedback(tr("savedNotice"));
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }

  const lm = status?.localModel;
  const estimatedMb = lm?.estimatedMb || 220;
  const progress = Math.max(0, Math.min(100, Math.round(Number(lm?.progress) || 0)));
  const badgeInfo = status ? activeTierBadge(locale, status.activeTier, status.accuracyTier) : null;
  const supportedProviders = (status?.providers ?? []).filter(p => p.supported && !p.cachedUnsupported);
  const hasSavedKey = Boolean(status?.settings?.hasApiKey || status?.custom?.hasApiKey);
  const maskedKey = status?.settings?.apiKeyMasked || status?.custom?.apiKeyMasked || "••••";

  return (
    <div className="voice-stt-settings" data-voice-stt-settings="true">
      <div className="settings-card-header">
        <div className="settings-card-title-group">
          <h3>{tr("title")}</h3>
          {status && badgeInfo && (
            <span data-voice-active-tier={status.activeTier}>
              <Badge tone={badgeInfo.tone}>{badgeInfo.label}</Badge>
            </span>
          )}
        </div>
        <Button
          variant="ghost"
          size="sm"
          icon="reload"
          disabled={loading}
          data-voice-status-refresh="true"
          onClick={() => void fetchStatus(true)}
        >
          {tr("refresh")}
        </Button>
      </div>

      <p className="voice-stt-subtitle">
        {tr("subtitle")}
        {status?.activeEngineLabel ? ` ${tr("activeEnginePrefix")}${status.activeEngineLabel}` : ""}
      </p>

      {error && (
        <InlineAlert
          tone="danger"
          title={tr("loadError")}
          description={error}
          action={<Button variant="secondary" size="sm" onClick={() => void fetchStatus(true)}>{tr("retry")}</Button>}
        />
      )}

      {!error && loading && !status && (
        <p className="voice-stt-subtitle" role="status">{tr("loading")}</p>
      )}

      {status && lm && (
        <>
          <div className="voice-stt-model-card" data-voice-local-model-card="true" data-local-status={lm.status}>
            <div className="voice-stt-model-head">
              <div className="voice-stt-model-info">
                <div className="voice-stt-model-title">
                  <span>{tr("localCardTitle")}</span>
                  {lm.installed || lm.status === "installed" ? (
                    <Badge tone="success">{tr("installedBadge")}</Badge>
                  ) : lm.status === "downloading" ? (
                    <Badge tone="info">{tr("downloadingBadge", { percent: progress })}</Badge>
                  ) : (
                    <Badge tone="neutral">{tr("notInstalledBadge")}</Badge>
                  )}
                </div>
                <span className="voice-stt-model-meta">{tr("localCardMeta", { mb: estimatedMb })}</span>
                {(lm.installed || lm.status === "installed") && lm.diskBytes > 0 && (
                  <span className="voice-download-meta">{tr("diskSizeLabel", { size: formatVoiceBytes(lm.diskBytes) })}</span>
                )}
              </div>
              <div className="voice-stt-model-actions">
                {lm.status === "downloading" ? (
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={modelBusy}
                    data-voice-settings-cancel="true"
                    onClick={() => void handleCancelDownload()}
                  >
                    {tr("cancelDownloadBtn")}
                  </Button>
                ) : lm.installed || lm.status === "installed" ? (
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={modelBusy}
                    data-voice-settings-delete="true"
                    onClick={() => void handleDeleteModel()}
                  >
                    {tr("deleteModelBtn")}
                  </Button>
                ) : (
                  <Button
                    variant="primary"
                    size="sm"
                    disabled={modelBusy}
                    data-voice-settings-download="true"
                    onClick={() => void handleDownload()}
                  >
                    {tr("downloadBtn", { mb: estimatedMb })}
                  </Button>
                )}
              </div>
            </div>

            {lm.status === "downloading" && (
              <div className="voice-download-box" data-voice-settings-progress="true" data-progress={progress}>
                <div className="voice-download-row">
                  <span>{formatLocalModelStage(locale, lm.stage) || tr("downloadingBadge", { percent: progress })}</span>
                  <span className="voice-download-meta">
                    {progress}%
                    {lm.totalBytes > 0 ? ` · ${formatVoiceBytes(lm.downloadedBytes)} / ${formatVoiceBytes(lm.totalBytes)}` : ""}
                  </span>
                </div>
                <div className="voice-progress-track" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={progress}>
                  <div className="voice-progress-fill" style={{ width: `${progress}%` }} />
                </div>
                {lm.activeMirror && (
                  <span className="voice-download-meta">{tr("mirrorSourceLabel", { mirror: lm.activeMirror })}</span>
                )}
              </div>
            )}

            {lm.status === "error" && lm.error && (
              <InlineAlert tone="danger" title={lm.error} />
            )}
          </div>

          <label className="settings-line">
            <span className="settings-line-copy">
              <strong>{tr("modeLabel")}</strong>
              <small>{tr("modeDesc")}</small>
            </span>
            <select
              aria-label={tr("modeLabel")}
              data-voice-mode-select="true"
              value={mode}
              onChange={e => setMode(e.currentTarget.value as VoiceSttMode)}
            >
              <option value="auto">{tr("mode_auto")}</option>
              <option value="local_neural">{tr("mode_local_neural")}</option>
              <option value="provider">{tr("mode_provider")}</option>
              <option value="custom">{tr("mode_custom")}</option>
              <option value="os_native">{tr("mode_os_native")}</option>
            </select>
          </label>

          <div className="voice-stt-providers-summary">
            <span>{tr("providersDetected")}</span>
            {supportedProviders.length > 0 ? (
              supportedProviders.map(p => (
                <Badge key={p.profileId} tone="info">
                  {p.profileName || p.providerId} · {p.sttModel}
                </Badge>
              ))
            ) : (
              <span>{tr("providersNone")}</span>
            )}
            <span>· {tr("osNativeLabel")}{status.osNative?.available ? status.osNative.label : tr("osNativeUnavailable")}</span>
          </div>

          <div className="voice-stt-form" aria-label={tr("customHeading")}>
            <label className="voice-stt-field">
              <span>{tr("baseUrlLabel")}</span>
              <input
                type="text"
                autoComplete="off"
                data-voice-base-url="true"
                placeholder={tr("baseUrlPlaceholder")}
                value={baseUrl}
                onChange={e => setBaseUrl(e.currentTarget.value)}
              />
            </label>

            <label className="voice-stt-field">
              <div className="voice-stt-key-row">
                <span>{tr("apiKeyLabel")}</span>
                {hasSavedKey && (
                  <button
                    type="button"
                    className="voice-stt-clear-key"
                    data-voice-clear-key="true"
                    onClick={() => { setClearApiKey(prev => !prev); setApiKey(""); }}
                  >
                    {clearApiKey ? tr("undoClearApiKey") : tr("clearApiKey")}
                  </button>
                )}
              </div>
              <input
                type="password"
                autoComplete="off"
                data-voice-api-key="true"
                disabled={clearApiKey}
                placeholder={hasSavedKey && !clearApiKey ? tr("apiKeySavedPlaceholder", { masked: maskedKey }) : tr("apiKeyPlaceholder")}
                value={apiKey}
                onChange={e => { setApiKey(e.currentTarget.value); setClearApiKey(false); }}
              />
            </label>

            <label className="voice-stt-field">
              <span>{tr("modelLabel")}</span>
              <input
                type="text"
                autoComplete="off"
                data-voice-model="true"
                placeholder={tr("modelPlaceholder")}
                value={model}
                onChange={e => setModel(e.currentTarget.value)}
              />
            </label>

            <label className="voice-stt-field">
              <span>{tr("mirrorUrlLabel")}</span>
              <input
                type="text"
                autoComplete="off"
                data-voice-mirror-url="true"
                placeholder={tr("mirrorUrlPlaceholder")}
                value={mirrorUrl}
                onChange={e => setMirrorUrl(e.currentTarget.value)}
              />
            </label>
          </div>

          <div className="voice-stt-footer">
            <div>{feedback && <InlineAlert tone="success" title={feedback} />}</div>
            <Button
              variant="primary"
              size="sm"
              disabled={saving}
              data-voice-save="true"
              onClick={() => void handleSave()}
            >
              {saving ? tr("savingBtn") : tr("saveBtn")}
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
