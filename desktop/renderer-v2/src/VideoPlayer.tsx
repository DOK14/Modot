/**
 * Modot 统一内置流式视频播放器组件：
 * - 基于原生 `<video controls playsInline preload="metadata">`，配合后端 HTTP Range 实现大视频秒开与自由拖动；
 * - 下方独立紧凑控制与元数据增强栏（倍速 0.5×–2×、画中画 PiP、放大灯箱、分辨率/时长/文件大小/格式徽标），不遮挡画面；
 * - 编解码不支持/票据失效时展示清晰中文兜底界面（重新加载 / 本机默认应用打开 / 定位文件 / 另存为），绝不留黑框；
 * - 标签页切换、隐藏或卸载时自动暂停并释放解码资源，杜绝后台继续出声。
 */
import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import {
  formatVideoBytes,
  formatVideoDuration,
  isAllowedVideoSrc,
  videoExtensionBadge,
} from "./mediaStream";
import { PanelVisible } from "./PanelVisibility";
import { UiIcon } from "./UiIcon";
import { useUiLanguage } from "./UiLanguage";
import "./video-player.css";

const PLAYBACK_RATES = [0.5, 0.75, 1, 1.25, 1.5, 2] as const;
const IS_MAC =
  typeof navigator !== "undefined" &&
  /mac/i.test(navigator.platform || navigator.userAgent || "");

export type VideoPlayerProps = {
  src?: string;
  title: string;
  fileName?: string;
  mime?: string;
  sizeBytes?: number;
  loading?: boolean;
  error?: string;
  /** 对话内联 / 卡片内的紧凑形态 */
  compact?: boolean;
  /** 组件是否处于可见标签页；为 false 时自动暂停 */
  visible?: boolean;
  /** 是否允许弹出 `<dialog>` 灯箱大屏观看 */
  allowLightbox?: boolean;
  /** 是否在就绪时尝试自动播放（例如点击对话内联展开后） */
  autoPlay?: boolean;
  /** 附加于控制栏末尾的操作按钮（如下载、成果详情、收起等） */
  extraActions?: ReactNode;
  /** 重签新票据并重新加载 */
  onReload?: () => void;
  /** 兜底：使用本机默认应用 / 选择应用打开 */
  onOpenNative?: (event: MouseEvent<HTMLButtonElement>) => void;
  openNativeLabel?: string;
  /** 兜底：在资源管理器 / 访达中定位 */
  onReveal?: (event: MouseEvent<HTMLButtonElement>) => void;
  /** 兜底 / 灯箱：另存为导出（Artifact 场景） */
  onExport?: () => void;
  exporting?: boolean;
  /** 内联场景：一键转到右侧栏大图观看 */
  onOpenInSidebar?: (event: MouseEvent<HTMLButtonElement>) => void;
  className?: string;
};

type LightboxResume = {
  time: number;
  shouldPlay: boolean;
};

function isPictureInPictureSupported(): boolean {
  return (
    typeof document !== "undefined" &&
    Boolean((document as Document & { pictureInPictureEnabled?: boolean }).pictureInPictureEnabled)
  );
}

function activePipElement(): Element | null {
  if (typeof document === "undefined") return null;
  return (document as Document & { pictureInPictureElement?: Element | null }).pictureInPictureElement ?? null;
}

export function VideoPlayer({
  src,
  title,
  fileName,
  mime,
  sizeBytes,
  loading = false,
  error = "",
  compact = false,
  visible = true,
  allowLightbox = false,
  autoPlay = false,
  extraActions,
  onReload,
  onOpenNative,
  openNativeLabel,
  onReveal,
  onExport,
  exporting = false,
  onOpenInSidebar,
  className,
}: VideoPlayerProps) {
  const { t } = useUiLanguage();
  const panelVisible = useContext(PanelVisible);
  const effectiveVisible = visible && panelVisible;
  const videoRef = useRef<HTMLVideoElement>(null);
  const lightboxVideoRef = useRef<HTMLVideoElement>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const lightboxResumeRef = useRef<LightboxResume>({ time: 0, shouldPlay: false });
  const lastTimeRef = useRef<number>(0);
  const lastShouldPlayRef = useRef<boolean>(false);
  const pendingSeekRef = useRef<{ time: number; shouldPlay: boolean } | null>(null);

  const [playbackRate, setPlaybackRate] = useState<number>(1);
  const [metadataReady, setMetadataReady] = useState(false);
  const [dimensions, setDimensions] = useState<{ width: number; height: number } | null>(null);
  const [duration, setDuration] = useState<number | undefined>(undefined);
  const [mediaError, setMediaError] = useState("");
  const [inPip, setInPip] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const lightboxOpenRef = useRef(lightboxOpen);
  lightboxOpenRef.current = lightboxOpen;
  const [reloadSerial, setReloadSerial] = useState(0);

  const pipSupported = useMemo(() => isPictureInPictureSupported(), []);

  // 严格安全守卫：拒绝任何非回环流 / 非本地 blob 的地址进入 `<video>`
  const srcValidationError = useMemo(() => {
    if (!src) return "";
    return isAllowedVideoSrc(src) ? "" : t("视频流地址未通过本地回环安全校验");
  }, [src, t]);
  const safeSrc = src && !srcValidationError ? src : undefined;
  const effectiveError = error || srcValidationError || mediaError;
  const videoMounted = Boolean(safeSrc && !loading && !effectiveError);

  // 切换到不同视频标题时清空跨重载进度缓存；仅票据重签变更 safeSrc 时保留进度以便续播
  useEffect(() => {
    lastTimeRef.current = 0;
    lastShouldPlayRef.current = false;
    pendingSeekRef.current = null;
  }, [title]);

  // 地址变化时重置元数据与局部播放错误
  useEffect(() => {
    setMetadataReady(false);
    setDimensions(null);
    setDuration(undefined);
    setMediaError("");
    setInPip(false);
  }, [safeSrc, reloadSerial]);

  // 同步倍速到当前活跃的 video 元素
  useEffect(() => {
    if (videoRef.current) videoRef.current.playbackRate = playbackRate;
    if (lightboxVideoRef.current) lightboxVideoRef.current.playbackRate = playbackRate;
  }, [playbackRate, lightboxOpen, safeSrc, videoMounted, reloadSerial]);

  const pauseAll = useCallback(() => {
    try {
      videoRef.current?.pause();
    } catch {
      // 忽略已卸载元素错误
    }
    try {
      lightboxVideoRef.current?.pause();
    } catch {
      // 忽略已卸载元素错误
    }
  }, []);

  const exitOwnPip = useCallback(() => {
    const pipEl = activePipElement();
    const mainEl = videoRef.current;
    const boxEl = lightboxVideoRef.current;
    if ((mainEl && pipEl === mainEl) || (boxEl && pipEl === boxEl)) {
      const exitPip = (document as Document & { exitPictureInPicture?: () => Promise<void> })
        .exitPictureInPicture;
      if (typeof exitPip === "function") {
        void exitPip.call(document).catch(() => {});
      }
      setInPip(false);
    }
  }, []);

  const syncLightboxTimeToInline = useCallback(() => {
    const boxEl = lightboxVideoRef.current;
    const inlineEl = videoRef.current;
    if (!boxEl) return;
    const time = Number.isFinite(boxEl.currentTime) ? boxEl.currentTime : lastTimeRef.current;
    const rate =
      Number.isFinite(boxEl.playbackRate) && boxEl.playbackRate > 0
        ? boxEl.playbackRate
        : playbackRate;
    if (Number.isFinite(time) && time > 0) {
      lastTimeRef.current = time;
    }
    try {
      boxEl.pause();
    } catch {}
    if (inlineEl && Number.isFinite(time)) {
      inlineEl.playbackRate = rate;
      if (inlineEl.readyState >= 1) {
        try {
          if (Math.abs(inlineEl.currentTime - time) > 0.25) {
            inlineEl.currentTime = time;
          }
        } catch {
          if (time > 0) pendingSeekRef.current = { time, shouldPlay: false };
        }
      } else if (time > 0) {
        pendingSeekRef.current = { time, shouldPlay: false };
      }
    } else if (time > 0) {
      pendingSeekRef.current = { time, shouldPlay: false };
    }
  }, [playbackRate]);

  // 标签页切走、主视图切换或组件隐藏时先同步灯箱进度，再暂停、退出画中画并关闭灯箱，避免后台继续出声或进度丢失
  useEffect(() => {
    if (!effectiveVisible) {
      if (lightboxOpenRef.current) {
        syncLightboxTimeToInline();
        lightboxOpenRef.current = false;
        setLightboxOpen(false);
      }
      pauseAll();
      exitOwnPip();
    }
  }, [effectiveVisible, syncLightboxTimeToInline, pauseAll, exitOwnPip]);

  // 应用窗口隐藏时暂停非画中画播放
  useEffect(() => {
    const onVisibilityChange = () => {
      if (!document.hidden) return;
      const pipEl = activePipElement();
      if (videoRef.current && pipEl !== videoRef.current) {
        try {
          videoRef.current.pause();
        } catch {}
      }
      if (lightboxVideoRef.current && pipEl !== lightboxVideoRef.current) {
        try {
          lightboxVideoRef.current.pause();
        } catch {}
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, []);

  // 主播放器卸载或切换 src 时立即暂停、退出本元素持有的画中画并释放解码管线
  useEffect(() => {
    const el = videoRef.current;
    if (!el) return;
    return () => {
      if (activePipElement() === el) {
        const exitPip = (document as Document & { exitPictureInPicture?: () => Promise<void> }).exitPictureInPicture;
        if (typeof exitPip === "function") {
          void exitPip.call(document).catch(() => {});
        }
      }
      try {
        el.pause();
        el.removeAttribute("src");
        el.load();
      } catch {
        // 忽略卸载清理异常
      }
    };
  }, [safeSrc, reloadSerial, videoMounted]);

  // 灯箱播放器关闭或卸载时立即暂停、退出画中画并释放解码管线
  useEffect(() => {
    const el = lightboxVideoRef.current;
    if (!el) return;
    return () => {
      if (activePipElement() === el) {
        const exitPip = (document as Document & { exitPictureInPicture?: () => Promise<void> }).exitPictureInPicture;
        if (typeof exitPip === "function") {
          void exitPip.call(document).catch(() => {});
        }
      }
      try {
        el.pause();
        el.removeAttribute("src");
        el.load();
      } catch {
        // 忽略卸载清理异常
      }
    };
  }, [lightboxOpen, safeSrc, reloadSerial]);

  // 监听主播放器与灯箱播放器的 PiP 进出事件
  useEffect(() => {
    const mainEl = videoRef.current;
    const boxEl = lightboxVideoRef.current;
    const handleEnter = () => setInPip(true);
    const handleLeave = () => {
      const pipEl = activePipElement();
      setInPip(!!pipEl && (pipEl === mainEl || pipEl === boxEl));
    };
    for (const el of [mainEl, boxEl]) {
      if (!el) continue;
      el.addEventListener("enterpictureinpicture", handleEnter);
      el.addEventListener("leavepictureinpicture", handleLeave);
    }
    return () => {
      for (const el of [mainEl, boxEl]) {
        if (!el) continue;
        el.removeEventListener("enterpictureinpicture", handleEnter);
        el.removeEventListener("leavepictureinpicture", handleLeave);
      }
    };
  }, [safeSrc, lightboxOpen, reloadSerial, videoMounted]);

  // 控制原生 `<dialog>` 灯箱开关并在卸载时关闭
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (lightboxOpen) {
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
    return () => {
      if (dlg.open) {
        try {
          dlg.close();
        } catch {}
      }
    };
  }, [lightboxOpen]);

  const applyPlaybackRate = useCallback((rate: number) => {
    setPlaybackRate(rate);
    if (videoRef.current) videoRef.current.playbackRate = rate;
    if (lightboxVideoRef.current) lightboxVideoRef.current.playbackRate = rate;
  }, []);

  const syncMetadata = useCallback((el: HTMLVideoElement) => {
    el.playbackRate = playbackRate;
    setMetadataReady(true);
    if (el.videoWidth > 0 && el.videoHeight > 0) {
      setDimensions({ width: el.videoWidth, height: el.videoHeight });
    }
    if (Number.isFinite(el.duration) && el.duration >= 0) {
      setDuration(el.duration);
    }
  }, [playbackRate]);

  const applyPendingSeek = useCallback(
    (el: HTMLVideoElement) => {
      const pending = pendingSeekRef.current;
      if (!pending) return;
      pendingSeekRef.current = null;
      const targetTime =
        Number.isFinite(el.duration) && el.duration > 0
          ? Math.min(pending.time, Math.max(0, el.duration - 0.1))
          : pending.time;
      if (targetTime > 0) {
        try {
          el.currentTime = targetTime;
          lastTimeRef.current = targetTime;
        } catch {}
      }
      if (pending.shouldPlay && effectiveVisible) {
        void el.play().catch(() => {});
      }
    },
    [effectiveVisible],
  );

  const handleVideoError = useCallback(
    (el: HTMLVideoElement | null) => {
      if (el && Number.isFinite(el.currentTime) && el.currentTime > 0) {
        lastTimeRef.current = el.currentTime;
      }
      const code = el?.error?.code;
      const rawMessage = (el?.error?.message || "").toUpperCase();
      if (code === MediaError.MEDIA_ERR_DECODE) {
        setMediaError(
          t("浏览器不支持此视频编码格式（如 ProRes 或部分 HEVC），请使用本机默认应用打开观看。"),
        );
      } else if (code === MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED) {
        if (/(?:DECODER|DEMUXER|CODEC)/.test(rawMessage)) {
          setMediaError(
            t("浏览器不支持此视频编码格式（如 ProRes 或部分 HEVC），请使用本机默认应用打开观看。"),
          );
        } else {
          setMediaError(
            t("播放会话已失效、文件已变化，或浏览器不支持此视频编码，请先点击「重新加载」重试，或使用本机默认应用打开。"),
          );
        }
      } else if (code === MediaError.MEDIA_ERR_NETWORK) {
        setMediaError(t("视频流连接中断或播放票据已过期，请点击「重新加载」重试。"));
      } else if (code === MediaError.MEDIA_ERR_ABORTED) {
        setMediaError(t("视频已取消加载，可点击「重新加载」重试。"));
      } else {
        setMediaError(t("视频加载失败，请重试或使用本机应用打开。"));
      }
    },
    [t],
  );

  const togglePip = useCallback(async (target: HTMLVideoElement | null) => {
    if (!target || !pipSupported) return;
    const doc = document as Document & {
      pictureInPictureElement?: Element | null;
      exitPictureInPicture?: () => Promise<void>;
    };
    try {
      if (doc.pictureInPictureElement === target) {
        await doc.exitPictureInPicture?.();
      } else {
        if (doc.pictureInPictureElement && doc.exitPictureInPicture) {
          await doc.exitPictureInPicture().catch(() => {});
        }
        const requestPip = (target as HTMLVideoElement & {
          requestPictureInPicture?: () => Promise<unknown>;
        }).requestPictureInPicture;
        if (typeof requestPip === "function") {
          await requestPip.call(target);
        }
      }
    } catch {
      // 用户取消或当前帧尚未解码就绪时静默忽略
    }
  }, [pipSupported]);

  const openLightbox = useCallback(() => {
    if (!allowLightbox || !safeSrc) return;
    const inlineEl = videoRef.current;
    const currentTime =
      inlineEl && Number.isFinite(inlineEl.currentTime) && inlineEl.currentTime > 0
        ? inlineEl.currentTime
        : lastTimeRef.current;
    lightboxResumeRef.current = {
      time: currentTime,
      shouldPlay: inlineEl ? !inlineEl.paused : lastShouldPlayRef.current,
    };
    try {
      inlineEl?.pause();
    } catch {}
    lightboxOpenRef.current = true;
    setLightboxOpen(true);
  }, [allowLightbox, safeSrc]);

  const closeLightbox = useCallback(() => {
    lightboxOpenRef.current = false;
    syncLightboxTimeToInline();
    setLightboxOpen(false);
  }, [syncLightboxTimeToInline]);

  const handleReload = useCallback(() => {
    const activeEl = lightboxOpenRef.current ? lightboxVideoRef.current : videoRef.current;
    const resumeTime =
      activeEl && Number.isFinite(activeEl.currentTime) && activeEl.currentTime > 0
        ? activeEl.currentTime
        : lastTimeRef.current;
    const shouldPlay = activeEl ? !activeEl.paused : lastShouldPlayRef.current;
    if (resumeTime > 0) {
      pendingSeekRef.current = { time: resumeTime, shouldPlay };
    }
    setMediaError("");
    setMetadataReady(false);
    setReloadSerial(v => v + 1);
    onReload?.();
  }, [onReload]);

  const badgeText = videoExtensionBadge(fileName || title, mime);
  const resolutionText = dimensions ? `${dimensions.width} × ${dimensions.height}` : "";
  const durationText = formatVideoDuration(duration);
  const sizeText = formatVideoBytes(sizeBytes);
  const revealLabel = t(IS_MAC ? "在访达中显示" : "在资源管理器中定位");
  const nativeLabel = openNativeLabel || t("使用默认应用打开");

  const metaItems = [
    resolutionText ? { key: "res", text: resolutionText, title: t("视频分辨率") } : null,
    durationText ? { key: "dur", text: durationText, title: t("视频时长") } : null,
    sizeText ? { key: "size", text: sizeText, title: t("文件大小") } : null,
  ].filter((item): item is { key: string; text: string; title: string } => item !== null);

  const presetRate = PLAYBACK_RATES.some(r => Math.abs(r - playbackRate) < 0.01)
    ? String(PLAYBACK_RATES.find(r => Math.abs(r - playbackRate) < 0.01))
    : "1";

  const rootClass = className ? `vp-root ${className}` : "vp-root";

  const lightboxNode =
    allowLightbox && typeof document !== "undefined"
      ? createPortal(
          <dialog
            ref={dialogRef}
            className="vp-lightbox"
            aria-label={title}
            onCancel={event => {
              event.preventDefault();
              closeLightbox();
            }}
            onClose={() => {
              if (lightboxOpenRef.current) closeLightbox();
            }}
            onClick={event => {
              if (event.target === dialogRef.current) closeLightbox();
            }}
          >
            {lightboxOpen && safeSrc && (
              <div className="vp-lightbox-body">
                <video
                  key={`${safeSrc}:${reloadSerial}`}
                  ref={lightboxVideoRef}
                  className="vp-lightbox-player"
                  aria-label={title}
                  src={safeSrc}
                  controls
                  playsInline
                  preload="metadata"
                  onLoadedMetadata={event => {
                    const el = event.currentTarget;
                    syncMetadata(el);
                    const pending = pendingSeekRef.current;
                    pendingSeekRef.current = null;
                    const { time, shouldPlay } = pending ?? lightboxResumeRef.current;
                    if (time > 0) {
                      const targetTime =
                        Number.isFinite(el.duration) && el.duration > 0
                          ? Math.min(time, Math.max(0, el.duration - 0.1))
                          : time;
                      if (targetTime > 0) {
                        try {
                          el.currentTime = targetTime;
                          lastTimeRef.current = targetTime;
                        } catch {}
                      }
                    }
                    if (shouldPlay && effectiveVisible) {
                      void el.play().catch(() => {});
                    }
                  }}
                  onTimeUpdate={event => {
                    const current = event.currentTarget.currentTime;
                    if (Number.isFinite(current) && current > 0) lastTimeRef.current = current;
                  }}
                  onPlay={event => {
                    event.currentTarget.playbackRate = playbackRate;
                    lastShouldPlayRef.current = true;
                  }}
                  onPause={() => {
                    lastShouldPlayRef.current = false;
                  }}
                  onEnded={() => {
                    lastShouldPlayRef.current = false;
                  }}
                  onRateChange={event => {
                    const next = event.currentTarget.playbackRate;
                    if (Number.isFinite(next) && next > 0) setPlaybackRate(next);
                  }}
                  onError={event => {
                    const el = event.currentTarget;
                    if (Number.isFinite(el.currentTime) && el.currentTime > 0) {
                      lastTimeRef.current = el.currentTime;
                    }
                    closeLightbox();
                    handleVideoError(el);
                  }}
                />
                <div className="vp-lightbox-dock">
                  <span className="vp-badge">{badgeText}</span>
                  <span className="vp-lightbox-name" title={fileName || title}>
                    {title}
                  </span>
                  {metaItems.length > 0 && (
                    <span className="vp-lightbox-meta">
                      {metaItems.map((item, idx) => (
                        <span key={item.key}>
                          {idx > 0 && " · "}
                          {item.text}
                        </span>
                      ))}
                    </span>
                  )}
                  <div className="vp-lightbox-actions">
                    <select
                      className="vp-rate-select"
                      aria-label={t("播放倍速")}
                      value={presetRate}
                      onChange={event => {
                        const next = Number(event.target.value);
                        if (Number.isFinite(next) && next > 0) applyPlaybackRate(next);
                      }}
                    >
                      {PLAYBACK_RATES.map(rate => (
                        <option key={rate} value={String(rate)}>
                          {rate}×
                        </option>
                      ))}
                    </select>
                    {pipSupported && (
                      <button
                        type="button"
                        className="vp-btn"
                        data-active={inPip || undefined}
                        title={t(inPip ? "退出画中画" : "画中画")}
                        aria-label={t(inPip ? "退出画中画" : "画中画")}
                        onClick={() => void togglePip(lightboxVideoRef.current)}
                      >
                        <UiIcon name="pip" size="sm" />
                      </button>
                    )}
                    {onOpenInSidebar && (
                      <button
                        type="button"
                        className="vp-btn"
                        onClick={event => {
                          closeLightbox();
                          pauseAll();
                          onOpenInSidebar(event);
                        }}
                      >
                        <UiIcon name="right-sidebar" size="sm" />
                        <span>{t("在右侧栏打开")}</span>
                      </button>
                    )}
                    {onExport && (
                      <button
                        type="button"
                        className="vp-btn"
                        disabled={exporting}
                        onClick={onExport}
                      >
                        <UiIcon name="save" size="sm" />
                        <span>{t("下载")}</span>
                      </button>
                    )}
                    {onOpenNative && (
                      <button
                        type="button"
                        className="vp-btn"
                        onClick={event => {
                          closeLightbox();
                          onOpenNative(event);
                        }}
                      >
                        <UiIcon name="open" size="sm" />
                        <span>{nativeLabel}</span>
                      </button>
                    )}
                    <button
                      type="button"
                      className="vp-lightbox-close"
                      aria-label={t("关闭视频预览")}
                      title={t("关闭视频预览")}
                      onClick={closeLightbox}
                    >
                      <UiIcon name="close" size="sm" />
                    </button>
                  </div>
                </div>
              </div>
            )}
          </dialog>,
          document.body,
        )
      : null;

  return (
    <span className={rootClass} data-compact={compact || undefined}>
      {effectiveError ? (
        <span className="vp-error-stage" role="alert">
          <span className="vp-error-icon">
            <UiIcon name="alert" size="lg" />
          </span>
          <span className="vp-error-title">{effectiveError}</span>
          {fileName && <span className="vp-error-detail">{fileName}</span>}
          <span className="vp-error-actions">
            {onReload && (
              <button
                type="button"
                className="vp-btn vp-btn-primary"
                onClick={handleReload}
              >
                <UiIcon name="reload" size="sm" />
                <span>{t("重新加载")}</span>
              </button>
            )}
            {onOpenNative && (
              <button type="button" className="vp-btn" onClick={onOpenNative}>
                <UiIcon name="open" size="sm" />
                <span>{nativeLabel}</span>
              </button>
            )}
            {onReveal && (
              <button type="button" className="vp-btn" onClick={onReveal}>
                <UiIcon name="folder" size="sm" />
                <span>{revealLabel}</span>
              </button>
            )}
            {onExport && (
              <button
                type="button"
                className="vp-btn"
                disabled={exporting}
                onClick={onExport}
              >
                <UiIcon name="save" size="sm" />
                <span>{t("另存为")}</span>
              </button>
            )}
          </span>
        </span>
      ) : loading || !safeSrc ? (
        <span className="vp-loading-stage" role="status">
          <span className="vp-loading-text">{t("正在加载视频…")}</span>
        </span>
      ) : (
        <span className="vp-stage">
          <video
            key={`${safeSrc}:${reloadSerial}`}
            ref={videoRef}
            className="vp-video"
            aria-label={title}
            src={safeSrc}
            controls
            playsInline
            autoPlay={autoPlay && effectiveVisible}
            preload="metadata"
            onLoadedMetadata={event => {
              const el = event.currentTarget;
              syncMetadata(el);
              applyPendingSeek(el);
            }}
            onTimeUpdate={event => {
              const current = event.currentTarget.currentTime;
              if (Number.isFinite(current) && current > 0) lastTimeRef.current = current;
            }}
            onDurationChange={event => {
              const d = event.currentTarget.duration;
              if (Number.isFinite(d) && d >= 0) setDuration(d);
            }}
            onResize={event => {
              const el = event.currentTarget;
              if (el.videoWidth > 0 && el.videoHeight > 0) {
                setDimensions({ width: el.videoWidth, height: el.videoHeight });
              }
            }}
            onPlay={event => {
              event.currentTarget.playbackRate = playbackRate;
              lastShouldPlayRef.current = true;
            }}
            onPause={() => {
              lastShouldPlayRef.current = false;
            }}
            onEnded={() => {
              lastShouldPlayRef.current = false;
            }}
            onRateChange={event => {
              const next = event.currentTarget.playbackRate;
              if (Number.isFinite(next) && next > 0) setPlaybackRate(next);
            }}
            onError={event => handleVideoError(event.currentTarget)}
          />
        </span>
      )}

      <span className="vp-bar">
        <span className="vp-meta">
          <span className="vp-badge">{badgeText}</span>
          {metaItems.map(item => (
            <span key={item.key} className="vp-meta-item" title={item.title}>
              <span className="vp-meta-sep" aria-hidden="true">· </span>
              {item.text}
            </span>
          ))}
        </span>

        <span className="vp-controls">
          {safeSrc && !effectiveError && (
            <span className="vp-rate-wrap" title={t("播放倍速")}>
              <select
                className="vp-rate-select"
                aria-label={t("播放倍速")}
                value={presetRate}
                onChange={event => {
                  const next = Number(event.target.value);
                  if (Number.isFinite(next) && next > 0) applyPlaybackRate(next);
                }}
              >
                {PLAYBACK_RATES.map(rate => (
                  <option key={rate} value={String(rate)}>
                    {rate}×
                  </option>
                ))}
              </select>
            </span>
          )}
          {pipSupported && safeSrc && !effectiveError && (
            <button
              type="button"
              className="vp-btn"
              data-active={inPip || undefined}
              disabled={!metadataReady}
              title={t(inPip ? "退出画中画" : "画中画")}
              aria-label={t(inPip ? "退出画中画" : "画中画")}
              aria-pressed={inPip}
              onClick={() => void togglePip(videoRef.current)}
            >
              <UiIcon name="pip" size="sm" />
              {!compact && <span>{t("画中画")}</span>}
            </button>
          )}
          {allowLightbox && safeSrc && !effectiveError && (
            <button
              type="button"
              className="vp-btn"
              title={t("放大查看")}
              aria-label={t("放大查看")}
              onClick={openLightbox}
            >
              <UiIcon name="expand" size="sm" />
              {!compact && <span>{t("放大查看")}</span>}
            </button>
          )}
          {onOpenInSidebar && (
            <button
              type="button"
              className="vp-btn"
              title={t("在右侧栏打开")}
              onClick={event => {
                pauseAll();
                onOpenInSidebar(event);
              }}
            >
              <UiIcon name="right-sidebar" size="sm" />
              <span>{t("在右侧栏打开")}</span>
            </button>
          )}
          {extraActions}
        </span>
      </span>

      {lightboxNode}
    </span>
  );
}
