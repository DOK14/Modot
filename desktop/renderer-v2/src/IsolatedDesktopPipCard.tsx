// 右侧栏隔离桌面画中画（PiP）实时监看与一键启动卡片（严格使用 Modot 设计令牌，零硬编码色值）。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  APIError,
  controlIsolatedDesktopSession,
  getIsolatedDesktopFrame,
  getIsolatedDesktopStatus,
  startIsolatedDesktopSession,
  stopIsolatedDesktopSession,
  type ControlIsolatedDesktopSessionResponse,
  type IsolatedDesktopControlAction,
  type IsolatedDesktopFrameResponse,
  type IsolatedDesktopProviderInfo,
  type IsolatedDesktopSession,
  type IsolatedDesktopStatusResponse,
  type StartIsolatedDesktopSessionRequest,
  type StartIsolatedDesktopSessionResponse,
  type StopIsolatedDesktopSessionResponse,
} from "./client";
import { Badge, Button, Input, UiIcon } from "./ui";
import { useUiLanguage } from "./UiLanguage";
import "./isolated-desktop-pip.css";

const DEFAULT_RESOLUTION = "1280x800";
const RESOLUTION_CHOICES = ["1280x800", "1440x900", "1920x1080"] as const;
const SHIELD_TEXT_ZH = "当前位于敏感窗口，画中画预览已自动遮蔽";
const SHIELD_TEXT_EN = "Sensitive window active — PiP preview shielded automatically";

const PROVIDER_LABELS_ZH: Record<string, string> = {
  win_hidden_desktop: "Windows 隐藏桌面",
  wsl_xvfb: "WSL2 虚拟屏",
  vm_rpc: "本地 VM / 子会话",
  macos_vm: "macOS 虚拟机",
  virtual_canvas: "虚拟画布",
};
const PROVIDER_LABELS_EN: Record<string, string> = {
  win_hidden_desktop: "Windows Hidden Desktop",
  wsl_xvfb: "WSL2 Virtual Display",
  vm_rpc: "Local VM / Sub-session",
  macos_vm: "macOS VM",
  virtual_canvas: "Virtual Canvas",
};

export function formatIsolatedProviderLabel(provider: string, providerLabel?: string, locale?: string): string {
  const key = String(provider || "").trim();
  if (locale === "en") return PROVIDER_LABELS_EN[key] || providerLabel || key || "Isolated Desktop";
  return PROVIDER_LABELS_ZH[key] || providerLabel || key || "隔离桌面";
}

export function formatIsolatedResolution(resolution?: string, width?: number, height?: number): string {
  if (typeof width === "number" && width > 0 && typeof height === "number" && height > 0) {
    return `${Math.round(width)}×${Math.round(height)}`;
  }
  const clean = String(resolution || "").trim();
  return clean ? clean.replace(/\s*[xX×]\s*/g, "×") : "";
}

export function resolveIsolatedFrameDataUrl(
  frame: Pick<IsolatedDesktopFrameResponse, "ok" | "sensitive" | "code" | "dataUrl" | "imageBase64" | "mime"> | null | undefined,
): string | null {
  if (!frame || frame.sensitive === true || frame.code === "sensitive_frame_shielded" || frame.ok === false) return null;
  if (typeof frame.dataUrl === "string" && frame.dataUrl.startsWith("data:image/")) return frame.dataUrl;
  if (typeof frame.imageBase64 === "string" && frame.imageBase64.trim().length > 0) {
    const mime = typeof frame.mime === "string" && frame.mime.startsWith("image/") ? frame.mime : "image/jpeg";
    return `data:${mime};base64,${frame.imageBase64.trim()}`;
  }
  return null;
}

export function isSensitiveFrameError(err: unknown): boolean {
  if (err instanceof APIError) {
    return (
      err.status === 403 ||
      err.code === "sensitive_frame_shielded" ||
      err.body?.code === "sensitive_frame_shielded" ||
      err.body?.sensitive === true
    );
  }
  if (err && typeof err === "object") {
    const rec = err as Record<string, unknown>;
    const body = rec.body && typeof rec.body === "object" ? (rec.body as Record<string, unknown>) : undefined;
    return (
      rec.status === 403 ||
      rec.code === "sensitive_frame_shielded" ||
      rec.sensitive === true ||
      body?.code === "sensitive_frame_shielded" ||
      body?.sensitive === true
    );
  }
  return false;
}

export function selectActiveIsolatedSession(status: IsolatedDesktopStatusResponse | null): IsolatedDesktopSession | null {
  const sessions = status?.sessions ?? [];
  if (!sessions.length) return null;
  if (status?.activeSessionId) {
    const matched = sessions.find(s => (s.sessionId || s.id) === status.activeSessionId && s.status !== "stopped");
    if (matched) return matched;
  }
  return sessions.find(s => s.status !== "stopped") ?? null;
}

function PauseBarsIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <rect x="6" y="4" width="4" height="16" />
      <rect x="14" y="4" width="4" height="16" />
    </svg>
  );
}

export interface IsolatedDesktopPipCardProps {
  conversationId?: string;
  visible?: boolean;
  pollIntervalMs?: number;
  statusPollIntervalMs?: number;
  fetchStatus?: () => Promise<IsolatedDesktopStatusResponse>;
  startSession?: (req?: StartIsolatedDesktopSessionRequest) => Promise<StartIsolatedDesktopSessionResponse>;
  stopSession?: (sessionId: string) => Promise<StopIsolatedDesktopSessionResponse>;
  controlSession?: (sessionId: string, action: IsolatedDesktopControlAction) => Promise<ControlIsolatedDesktopSessionResponse>;
  fetchFrame?: (sessionId: string) => Promise<IsolatedDesktopFrameResponse>;
}

export function IsolatedDesktopPipCard({
  conversationId,
  visible = true,
  pollIntervalMs = 1000,
  statusPollIntervalMs = 5000,
  fetchStatus = getIsolatedDesktopStatus,
  startSession = startIsolatedDesktopSession,
  stopSession = stopIsolatedDesktopSession,
  controlSession = controlIsolatedDesktopSession,
  fetchFrame = getIsolatedDesktopFrame,
}: IsolatedDesktopPipCardProps) {
  const { locale } = useUiLanguage();
  const isEn = locale === "en";
  const txt = useCallback((zh: string, en: string) => (isEn ? en : zh), [isEn]);

  const [status, setStatus] = useState<IsolatedDesktopStatusResponse | null>(null);
  const [statusLoading, setStatusLoading] = useState(false);
  const [actionError, setActionError] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [tall, setTall] = useState(false);

  const [selectedProvider, setSelectedProvider] = useState("");
  const [resolution, setResolution] = useState<string>(DEFAULT_RESOLUTION);
  const [bridgeUrl, setBridgeUrl] = useState("");
  const [bridgeToken, setBridgeToken] = useState("");
  const [starting, setStarting] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [controlling, setControlling] = useState(false);

  const [frameDataUrl, setFrameDataUrl] = useState<string | null>(null);
  const [frameMeta, setFrameMeta] = useState<{ title?: string; lastActionLabel?: string; resolution?: string; width?: number; height?: number } | null>(null);
  const [shielded, setShielded] = useState(false);
  const [shieldDetail, setShieldDetail] = useState("");
  const [frameError, setFrameError] = useState("");
  const [frameLoading, setFrameLoading] = useState(false);
  const [documentVisible, setDocumentVisible] = useState(() =>
    typeof document === "undefined" ? true : document.visibilityState !== "hidden",
  );
  const mountedRef = useRef(true);
  const frameReqSeqRef = useRef(0);
  const prevActiveIdRef = useRef<string | null>(null);

  const resetFrame = useCallback((nextShield = false) => {
    setFrameDataUrl(null);
    setFrameMeta(null);
    setShielded(nextShield);
    setShieldDetail("");
    setFrameError("");
  }, []);

  const applyShield = useCallback((detail = "") => {
    setFrameDataUrl(null);
    setShielded(true);
    setShieldDetail(detail);
    setFrameError("");
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; frameReqSeqRef.current += 1; };
  }, []);

  useEffect(() => {
    if (typeof document === "undefined") return;
    const onVisibility = () => setDocumentVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  const activeSession = useMemo(() => selectActiveIsolatedSession(status), [status]);
  const activeSessionId = activeSession ? (activeSession.sessionId || activeSession.id || "") : "";
  const isPaused = Boolean(activeSession && (activeSession.paused || activeSession.status === "paused"));
  const providers: IsolatedDesktopProviderInfo[] = status?.providers ?? [];

  useEffect(() => {
    if (!providers.length || providers.some(p => p.id === selectedProvider && p.available)) return;
    const preferred = providers.find(p => p.id === status?.defaultProvider && p.available) || providers.find(p => p.available);
    if (preferred) setSelectedProvider(preferred.id);
  }, [providers, selectedProvider, status?.defaultProvider]);

  useEffect(() => {
    const prev = prevActiveIdRef.current;
    prevActiveIdRef.current = activeSessionId || null;
    if (activeSessionId && activeSessionId !== prev) {
      setExpanded(true);
      resetFrame(Boolean(activeSession?.sensitive));
    } else if (!activeSessionId && prev) {
      frameReqSeqRef.current += 1;
      resetFrame(false);
    }
  }, [activeSession?.sensitive, activeSessionId, resetFrame]);

  useEffect(() => {
    if (activeSession?.sensitive) applyShield("");
  }, [activeSession?.sensitive, applyShield]);

  const refreshStatus = useCallback(async (quiet = false) => {
    if (!quiet) setStatusLoading(true);
    try {
      const next = await fetchStatus();
      if (!mountedRef.current) return;
      setStatus(next);
      if (!quiet) setActionError("");
    } catch (err) {
      if (mountedRef.current && !quiet) setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current && !quiet) setStatusLoading(false);
    }
  }, [fetchStatus]);

  useEffect(() => {
    if (!visible || !documentVisible) return;
    void refreshStatus(true);
    if (!Number.isFinite(statusPollIntervalMs) || statusPollIntervalMs <= 0) return;
    const timer = window.setInterval(() => void refreshStatus(true), statusPollIntervalMs);
    return () => window.clearInterval(timer);
  }, [documentVisible, refreshStatus, statusPollIntervalMs, visible]);

  const pullFrame = useCallback(async (sessionId: string) => {
    if (!sessionId) return;
    const reqId = ++frameReqSeqRef.current;
    setFrameLoading(true);
    try {
      const res = await fetchFrame(sessionId);
      if (!mountedRef.current || reqId !== frameReqSeqRef.current) return;
      if (res.sensitive === true || res.code === "sensitive_frame_shielded") {
        applyShield(res.error || "");
        return;
      }
      const nextUrl = resolveIsolatedFrameDataUrl(res);
      if (!nextUrl) { setFrameError(res.error || txt("画面暂不可用", "Frame unavailable")); return; }
      setShielded(false);
      setShieldDetail("");
      setFrameError("");
      setFrameDataUrl(nextUrl);
      setFrameMeta({ title: res.title, lastActionLabel: res.lastActionLabel, resolution: res.resolution, width: res.width, height: res.height });
    } catch (err) {
      if (!mountedRef.current || reqId !== frameReqSeqRef.current) return;
      if (isSensitiveFrameError(err)) { applyShield(err instanceof Error ? err.message : ""); return; }
      const statusNum = err instanceof APIError ? err.status : (err as { status?: number } | null)?.status;
      if (statusNum === 404) { resetFrame(false); void refreshStatus(true); return; }
      setFrameError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current && reqId === frameReqSeqRef.current) setFrameLoading(false);
    }
  }, [applyShield, fetchFrame, refreshStatus, resetFrame, txt]);

  // Only poll frames while visible, expanded, active, unpaused, and document visible.
  const shouldPollFrames = Boolean(visible && expanded && activeSessionId && !isPaused && documentVisible);

  useEffect(() => {
    if (!shouldPollFrames) return;
    void pullFrame(activeSessionId);
    if (!Number.isFinite(pollIntervalMs) || pollIntervalMs <= 0) return;
    const timer = window.setInterval(() => void pullFrame(activeSessionId), pollIntervalMs);
    return () => window.clearInterval(timer);
  }, [activeSessionId, pollIntervalMs, pullFrame, shouldPollFrames]);

  async function handleStartSession() {
    if (starting) return;
    setStarting(true);
    setActionError("");
    try {
      const req: StartIsolatedDesktopSessionRequest = {
        provider: selectedProvider || "auto",
        resolution: resolution || DEFAULT_RESOLUTION,
        conversationId: conversationId || undefined,
      };
      if (selectedProvider === "vm_rpc") {
        if (bridgeUrl.trim()) req.bridgeUrl = bridgeUrl.trim();
        if (bridgeToken.trim()) req.bridgeToken = bridgeToken.trim();
      }
      const res = await startSession(req);
      if (!mountedRef.current) return;
      setBridgeToken("");
      setStatus(prev => {
        const rest = (prev?.sessions ?? []).filter(s => (s.sessionId || s.id) !== res.sessionId);
        return {
          ok: true,
          providers: prev?.providers ?? [],
          defaultProvider: prev?.defaultProvider,
          platform: prev?.platform,
          backend: res.executionBackend || prev?.backend || "isolated_desktop",
          isolatedInput: true,
          inputOccupied: false,
          focusStolen: false,
          activeSessionId: res.sessionId,
          activeCount: rest.length + 1,
          sessions: res.session ? [res.session, ...rest] : rest,
        };
      });
      setExpanded(true);
      setShielded(Boolean(res.session?.sensitive));
      setFrameError("");
    } catch (err) {
      if (mountedRef.current) setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setStarting(false);
    }
  }

  async function handleTogglePause() {
    if (!activeSessionId || controlling) return;
    const action: IsolatedDesktopControlAction = isPaused ? "resume" : "pause";
    setControlling(true);
    setActionError("");
    if (action === "pause") frameReqSeqRef.current += 1;
    try {
      const res = await controlSession(activeSessionId, action);
      if (!mountedRef.current) return;
      setStatus(prev => {
        if (!prev) return prev;
        return {
          ...prev,
          sessions: prev.sessions.map(item => {
            if ((item.sessionId || item.id) !== activeSessionId) return item;
            return res.session
              ? { ...item, ...res.session }
              : { ...item, paused: Boolean(res.paused), status: res.status || (res.paused ? "paused" : "running") };
          }),
        };
      });
    } catch (err) {
      if (mountedRef.current) setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setControlling(false);
    }
  }

  async function handleStopSession() {
    if (!activeSessionId || stopping) return;
    setStopping(true);
    setActionError("");
    frameReqSeqRef.current += 1;
    try {
      await stopSession(activeSessionId);
      if (!mountedRef.current) return;
      resetFrame(false);
      setStatus(prev => {
        if (!prev) return prev;
        const remaining = prev.sessions.filter(s => (s.sessionId || s.id) !== activeSessionId);
        return { ...prev, sessions: remaining, activeSessionId: remaining[0]?.sessionId ?? null, activeCount: remaining.length };
      });
      void refreshStatus(true);
    } catch (err) {
      if (mountedRef.current) setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setStopping(false);
    }
  }

  const providerLabel = activeSession
    ? formatIsolatedProviderLabel(activeSession.provider, activeSession.providerLabel, locale)
    : "";
  const resolutionLabel = activeSession
    ? formatIsolatedResolution(
        frameMeta?.resolution || activeSession.resolution,
        frameMeta?.width ?? activeSession.width,
        frameMeta?.height ?? activeSession.height,
      )
    : "";
  const activeTitle = frameMeta?.title || activeSession?.activeTitle || activeSession?.activeTargetId || "";
  const lastActionLabel = frameMeta?.lastActionLabel || activeSession?.lastActionLabel || "";
  const showShield = Boolean(activeSession && (shielded || activeSession.sensitive));
  const shieldHeading = txt(SHIELD_TEXT_ZH, SHIELD_TEXT_EN);
  const inputNotOccupied = activeSession ? activeSession.inputOccupied !== true : true;
  const hasAvailableProvider = providers.some(p => p.available);

  return (
    <section
      className="isolated-pip-card"
      aria-label={txt("隔离桌面画中画监看", "Isolated Desktop PiP Monitor")}
      data-isolated-pip="true"
      data-active={activeSession ? "true" : "false"}
      data-expanded={expanded ? "true" : "false"}
      data-paused={isPaused ? "true" : "false"}
      data-shielded={showShield ? "true" : "false"}
    >
      <div className="isolated-pip-header">
        <button
          type="button"
          className="isolated-pip-header-toggle"
          aria-expanded={expanded}
          data-pip-header-toggle="true"
          onClick={() => {
            const next = !expanded;
            setExpanded(next);
            if (next && !status) void refreshStatus(false);
          }}
        >
          <span className="isolated-pip-header-icon" aria-hidden="true">
            <UiIcon name="pip" size="sm" />
          </span>
          {activeSession ? (
            <div className="isolated-pip-badges">
              <Badge tone={inputNotOccupied ? "success" : "warning"} live={inputNotOccupied && !isPaused} className="isolated-pip-input-badge">
                {inputNotOccupied ? txt("隔离桌面 · 不占主键鼠", "Isolated Desktop · Input Free") : txt("隔离桌面 · 键鼠占用", "Isolated Desktop · Input Busy")}
              </Badge>
              {providerLabel && <Badge tone="neutral" className="isolated-pip-provider-badge">{providerLabel}</Badge>}
              {resolutionLabel && <Badge tone="neutral" className="isolated-pip-resolution-badge isolated-pip-mono">{resolutionLabel}</Badge>}
              {isPaused && <Badge tone="warning" className="isolated-pip-paused-badge">{txt("已暂停", "Paused")}</Badge>}
            </div>
          ) : (
            <span className="isolated-pip-header-title" data-pip-idle-title="true">
              {txt("隔离桌面监看（未启动）", "Isolated Desktop Monitor (Idle)")}
            </span>
          )}
          <span className="isolated-pip-chevron" aria-hidden="true">
            <UiIcon name={expanded ? "chevron-up" : "chevron-down"} size="sm" />
          </span>
        </button>
      </div>

      {expanded && activeSession && (
        <div className="isolated-pip-body" data-pip-active-body="true">
          <div className="isolated-pip-stage" data-pip-stage="true" data-pip-height={tall ? "expanded" : "compact"}>
            {showShield ? (
              <div className="isolated-pip-shield" role="status" data-pip-shield="true">
                <UiIcon name="shield" size="lg" />
                <strong>{shieldHeading}</strong>
                {shieldDetail && shieldDetail !== shieldHeading && <small>{shieldDetail}</small>}
                <small>{txt("离开敏感窗口后将自动恢复画中画实时预览", "Preview resumes automatically after leaving the sensitive window")}</small>
              </div>
            ) : frameDataUrl ? (
              <img
                className="isolated-pip-img"
                src={frameDataUrl}
                alt={activeTitle || txt("隔离桌面实时画面", "Isolated desktop live frame")}
                data-pip-frame-img="true"
              />
            ) : (
              <div className="isolated-pip-placeholder" data-pip-placeholder="true">
                <UiIcon name={frameError ? "alert" : "pip"} size="md" />
                <span>
                  {frameError || (isPaused ? txt("隔离桌面已暂停，点击继续恢复实时画面", "Session paused — click Resume to continue") : txt("正在连接隔离桌面画面…", "Connecting to isolated desktop…"))}
                </span>
              </div>
            )}
          </div>

          {(activeTitle || lastActionLabel) && (
            <div className="isolated-pip-meta">
              {activeTitle && <div className="isolated-pip-window-title" title={activeTitle} data-pip-window-title="true">{activeTitle}</div>}
              {lastActionLabel && <div className="isolated-pip-last-action" title={lastActionLabel} data-pip-last-action="true">{lastActionLabel}</div>}
            </div>
          )}

          {actionError && (
            <div className="isolated-pip-error" role="alert" data-pip-error="true">
              <UiIcon name="alert" size="sm" />
              <span>{actionError}</span>
            </div>
          )}

          <div className="isolated-pip-controls">
            <Button variant="secondary" size="sm" loading={controlling} disabled={controlling || stopping} data-pip-pause-resume="true" onClick={() => void handleTogglePause()}>
              {isPaused ? <UiIcon name="play" size="sm" /> : <PauseBarsIcon />}
              {isPaused ? txt("继续", "Resume") : txt("暂停", "Pause")}
            </Button>
            <Button variant="ghost" size="sm" data-pip-size-toggle="true" aria-pressed={tall} onClick={() => setTall(v => !v)}>
              <UiIcon name={tall ? "collapse" : "expand"} size="sm" />
              {tall ? txt("紧凑", "Compact") : txt("放大", "Expand")}
            </Button>
            <Button variant="ghost" size="sm" disabled={frameLoading || stopping} data-pip-refresh="true" onClick={() => void pullFrame(activeSessionId)}>
              <UiIcon name="reload" size="sm" />
              {txt("刷新", "Refresh")}
            </Button>
            <div className="isolated-pip-controls-end">
              <Button variant="danger" size="sm" loading={stopping} disabled={stopping} data-pip-stop="true" onClick={() => void handleStopSession()}>
                <UiIcon name="stop" size="sm" />
                {txt("停止", "Stop")}
              </Button>
            </div>
          </div>
        </div>
      )}

      {expanded && !activeSession && (
        <div className="isolated-pip-body" data-pip-launch-body="true">
          <div className="isolated-pip-launch-row">
            <span className="isolated-pip-provider-hint">
              {txt("选择可用的隔离桌面后端一键启动，不占用主桌面键鼠：", "Pick an available isolated desktop provider (zero host input conflict):")}
            </span>
            <Button variant="ghost" size="sm" loading={statusLoading} disabled={statusLoading || starting} data-pip-status-refresh="true" onClick={() => void refreshStatus(false)}>
              <UiIcon name="reload" size="sm" />
              {txt("刷新探测", "Re-scan")}
            </Button>
          </div>

          <div className="isolated-pip-providers" role="radiogroup" aria-label={txt("隔离桌面后端", "Isolated desktop providers")}>
            {providers.map(provider => {
              const label = formatIsolatedProviderLabel(provider.id, provider.label, locale);
              const selected = selectedProvider === provider.id;
              return (
                <button
                  key={provider.id}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  disabled={!provider.available || starting}
                  className="isolated-pip-provider-row"
                  data-provider-id={provider.id}
                  data-available={provider.available ? "true" : "false"}
                  data-selected={selected ? "true" : "false"}
                  onClick={() => { if (provider.available) setSelectedProvider(provider.id); }}
                >
                  <div className="isolated-pip-provider-top">
                    <span>{label}</span>
                    <Badge tone={provider.available ? "success" : "neutral"}>{provider.available ? txt("可用", "Ready") : txt("不可用", "Unavailable")}</Badge>
                  </div>
                  {(provider.reason || provider.setupHint) && (
                    <span className="isolated-pip-provider-hint">
                      {[provider.reason, !provider.available ? provider.setupHint : ""].filter(Boolean).join(" · ")}
                    </span>
                  )}
                </button>
              );
            })}
            {!providers.length && (
              <div className="isolated-pip-placeholder" data-pip-no-providers="true">
                <span>{statusLoading ? txt("正在探测本机隔离桌面后端…", "Scanning providers…") : txt("暂无可用探测结果", "No providers detected yet")}</span>
              </div>
            )}
          </div>

          {selectedProvider === "vm_rpc" && (
            <div className="isolated-pip-bridge-form" data-pip-bridge-form="true">
              <label className="isolated-pip-field">
                <span>{txt("本机回环桥接地址（可选，仅限 127.0.0.1 / localhost）", "Loopback Bridge URL (optional, 127.0.0.1 / localhost only)")}</span>
                <Input size="sm" value={bridgeUrl} placeholder="http://127.0.0.1:18999" data-pip-bridge-url="true" onChange={ev => setBridgeUrl(ev.target.value)} />
              </label>
              <label className="isolated-pip-field">
                <span>{txt("桥接访问令牌（Bearer Token）", "Bridge Bearer Token")}</span>
                <Input size="sm" type="password" value={bridgeToken} placeholder={txt("自动发现或手动粘贴回环 Token", "Auto-discovered or paste loopback token")} data-pip-bridge-token="true" onChange={ev => setBridgeToken(ev.target.value)} />
              </label>
            </div>
          )}

          {actionError && (
            <div className="isolated-pip-error" role="alert" data-pip-error="true">
              <UiIcon name="alert" size="sm" />
              <span>{actionError}</span>
            </div>
          )}

          <div className="isolated-pip-launch-row">
            <select className="isolated-pip-select isolated-pip-mono" aria-label={txt("分辨率", "Resolution")} value={resolution} disabled={starting} data-pip-resolution-select="true" onChange={ev => setResolution(ev.target.value)}>
              {RESOLUTION_CHOICES.map(choice => <option key={choice} value={choice}>{formatIsolatedResolution(choice)}</option>)}
            </select>
            <Button variant="primary" size="sm" loading={starting} disabled={starting || (providers.length > 0 && !hasAvailableProvider)} data-pip-start="true" onClick={() => void handleStartSession()}>
              <UiIcon name="play" size="sm" />
              {starting ? txt("正在启动…", "Starting…") : txt("启动隔离桌面", "Start Isolated Desktop")}
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}
