// 桌面操作逐帧轨迹回放与 bench/cu 评测用例一键导出面板（严格使用设计令牌，零硬编码色值）。
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import {
  exportDesktopTraceBench,
  getDesktopTrace,
  getDesktopTraceFrame,
  type DesktopTraceExportBenchRequest,
  type DesktopTraceExportBenchResponse,
  type DesktopTraceFrameResponse,
  type DesktopTraceResponse,
  type DesktopTraceStep,
} from "./client";
import { traceTranslator } from "./traceUiMessages";
import { Badge, Button, UiIcon, useToast, type SemanticTone } from "./ui";
import { useUiLanguage } from "./UiLanguage";

export type TraceStepStatus = "ok" | "failed" | "effect_unverified";

export function clampTraceIndex(index: number, total: number): number {
  if (!Number.isFinite(total) || total <= 0) return 0;
  if (!Number.isFinite(index)) return 0;
  return Math.max(0, Math.min(total - 1, Math.floor(index)));
}

export function stepTraceIndex(current: number, delta: number, total: number): number {
  return clampTraceIndex(current + delta, total);
}

export function resolveTraceStepStatus(
  step: Pick<DesktopTraceStep, "ok" | "errorCode" | "effectVerified">,
): TraceStepStatus {
  if (!step.ok || Boolean(step.errorCode)) return "failed";
  if (step.effectVerified === false) return "effect_unverified";
  return "ok";
}

export function shortObsHash(obsHash?: string): string {
  const clean = String(obsHash || "").trim();
  return clean ? clean.slice(0, 8) : "--------";
}

export function formatTraceBytes(bytes: number): string {
  const n = Math.max(0, Number(bytes) || 0);
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.max(1, Math.round(n / 1024))} KB`;
  return `${n} B`;
}

export async function triggerBenchJsonExport(
  filename: string,
  benchCase: Record<string, unknown>,
): Promise<"downloaded" | "copied" | "none"> {
  const text = JSON.stringify(benchCase, null, 2) + "\n";
  if (
    typeof document !== "undefined" &&
    typeof Blob !== "undefined" &&
    typeof URL !== "undefined" &&
    typeof URL.createObjectURL === "function"
  ) {
    try {
      const href = URL.createObjectURL(new Blob([text], { type: "application/json;charset=utf-8" }));
      const anchor = document.createElement("a");
      anchor.href = href;
      anchor.download = filename || "desktop-trace.cu-bench.json";
      document.body?.appendChild(anchor);
      anchor.click();
      anchor.parentNode?.removeChild(anchor);
      if (typeof URL.revokeObjectURL === "function") setTimeout(() => URL.revokeObjectURL(href), 1000);
      return "downloaded";
    } catch {
      // Fallback to clipboard below.
    }
  }
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return "copied";
    } catch {
      return "none";
    }
  }
  return "none";
}

const STYLES: Record<string, CSSProperties> = {
  panel: {
    display: "grid",
    gap: "var(--space-2)",
    marginTop: "var(--space-1)",
    padding: "var(--space-2)",
    border: "1px solid var(--border-hairline)",
    borderRadius: "var(--radius-md)",
    background: "var(--bg-sidebar)",
  },
  bar: { display: "flex", alignItems: "center", flexWrap: "wrap", justifyContent: "space-between", gap: "var(--space-2)" },
  title: { display: "flex", alignItems: "center", gap: "var(--space-1_5)", fontSize: "var(--text-xs)", fontWeight: 600, color: "var(--fg-default)" },
  scrubber: { display: "flex", alignItems: "center", gap: "var(--space-2)" },
  stage: {
    display: "grid",
    placeItems: "center",
    minHeight: "140px",
    padding: "var(--space-2)",
    border: "1px solid var(--border-hairline)",
    borderRadius: "var(--radius-sm)",
    background: "var(--bg-surface)",
    overflow: "hidden",
  },
  redacted: {
    display: "grid",
    justifyItems: "center",
    gap: "var(--space-1)",
    padding: "var(--space-3)",
    borderRadius: "var(--radius-sm)",
    border: "1px solid var(--warning-border)",
    background: "var(--warning-subtle)",
    color: "var(--warning-text)",
    fontSize: "var(--text-xs)",
    textAlign: "center",
  },
  meta: { display: "flex", alignItems: "center", flexWrap: "wrap", gap: "var(--space-1_5)", fontSize: "var(--text-xs)", color: "var(--fg-muted)" },
  mono: { fontFamily: "var(--font-mono)", fontSize: "var(--text-2xs)", color: "var(--fg-subtle)" },
};

export interface DesktopTraceReplayProps {
  conversationId: string;
  defaultTitle?: string;
  fetchTrace?: (sessionId: string) => Promise<DesktopTraceResponse>;
  fetchFrame?: (sessionId: string, stepId: string) => Promise<DesktopTraceFrameResponse>;
  exportBench?: (sessionId: string, opts?: DesktopTraceExportBenchRequest) => Promise<DesktopTraceExportBenchResponse>;
  onExportSuccess?: (exported: DesktopTraceExportBenchResponse) => void;
}

export function DesktopTraceReplay({
  conversationId,
  defaultTitle,
  fetchTrace = getDesktopTrace,
  fetchFrame = getDesktopTraceFrame,
  exportBench = exportDesktopTraceBench,
  onExportSuccess,
}: DesktopTraceReplayProps) {
  const { locale } = useUiLanguage();
  const { toast } = useToast();
  const tt = useMemo(() => traceTranslator(locale), [locale]);

  const [trace, setTrace] = useState<DesktopTraceResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [index, setIndex] = useState(0);
  const [exporting, setExporting] = useState(false);
  const [frameUrls, setFrameUrls] = useState<Record<string, string>>({});
  const [frameState, setFrameState] = useState<"idle" | "loading" | "error">("idle");
  const loadedFramesRef = useRef<Set<string>>(new Set());

  const loadTraceData = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      const data = await fetchTrace(conversationId);
      setTrace(data);
      setIndex(prev => clampTraceIndex(prev, data.steps.length));
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [conversationId, fetchTrace]);

  useEffect(() => {
    loadedFramesRef.current.clear();
    setFrameUrls({});
    setIndex(0);
    void loadTraceData();
  }, [loadTraceData]);

  const steps = trace?.steps ?? [];
  const safeIndex = clampTraceIndex(index, steps.length);
  const currentStep = steps[safeIndex] ?? null;
  const isRedactedVisual = Boolean(currentStep && (currentStep.sensitive || (currentStep.redacted && !currentStep.hasThumbnail)));
  const currentFrameUrl = currentStep ? frameUrls[currentStep.stepId] : undefined;

  useEffect(() => {
    if (!currentStep || isRedactedVisual || !currentStep.hasThumbnail) {
      setFrameState("idle");
      return;
    }
    if (loadedFramesRef.current.has(currentStep.stepId)) {
      setFrameState("idle");
      return;
    }
    let cancelled = false;
    setFrameState("loading");
    void fetchFrame(conversationId, currentStep.stepId)
      .then(res => {
        if (cancelled) return;
        if (res?.dataUrl) {
          loadedFramesRef.current.add(currentStep.stepId);
          setFrameUrls(old => ({ ...old, [currentStep.stepId]: res.dataUrl }));
          setFrameState("idle");
        } else {
          setFrameState("error");
        }
      })
      .catch(() => {
        if (!cancelled) setFrameState("error");
      });
    return () => { cancelled = true; };
  }, [conversationId, currentStep, fetchFrame, isRedactedVisual]);

  async function handleExport() {
    if (exporting) return;
    setExporting(true);
    try {
      const res = await exportBench(conversationId, defaultTitle ? { title: defaultTitle } : {});
      onExportSuccess?.(res);
      const delivery = await triggerBenchJsonExport(res.filename, res.benchCase);
      toast({
        id: `trace-export:${conversationId}`,
        title: delivery === "copied" ? tt("已复制评测用例 JSON") : tt("已导出评测用例：{filename}", { filename: res.filename }),
        tone: "success",
        durationMs: 2600,
      });
    } catch (err) {
      toast({
        id: `trace-export-err:${conversationId}`,
        title: tt("导出评测用例失败"),
        description: err instanceof Error ? err.message : String(err),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setExporting(false);
    }
  }

  const status = currentStep ? resolveTraceStepStatus(currentStep) : "ok";
  const statusTone: SemanticTone = status === "failed" ? "danger" : status === "effect_unverified" ? "warning" : "success";
  const statusLabel = status === "failed" ? tt("失败") : status === "effect_unverified" ? tt("效果未核验") : tt("成功");

  return (
    <div className="desktop-trace-replay" data-trace-replay="true" style={STYLES.panel}>
      <div style={STYLES.bar}>
        <div style={STYLES.title}>
          <UiIcon name="video" size="sm" />
          <span>{tt("桌面轨迹回放")}</span>
          {trace && <span style={STYLES.mono}>{trace.totalSteps}/{trace.maxSteps} · {formatTraceBytes(trace.totalBytes)}</span>}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "var(--space-1)" }}>
          <Button variant="ghost" size="sm" onClick={() => void loadTraceData()} disabled={loading}>
            <UiIcon name="reload" size="sm" />
            {tt("刷新")}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-trace-export="true"
            loading={exporting}
            disabled={exporting || loading || steps.length === 0}
            onClick={() => void handleExport()}
          >
            <UiIcon name="save" size="sm" />
            {tt(exporting ? "正在导出…" : "导出评测用例")}
          </Button>
        </div>
      </div>

      {loading && <div style={STYLES.meta}>{tt("正在加载轨迹…")}</div>}
      {!loading && loadError && (
        <div style={{ ...STYLES.meta, color: "var(--danger-text)" }}>
          <UiIcon name="alert" size="sm" />
          <span>{tt("加载轨迹失败")}: {loadError}</span>
        </div>
      )}
      {!loading && !loadError && steps.length === 0 && (
        <div style={STYLES.meta} data-trace-empty="true">{tt("暂无桌面操作轨迹")}</div>
      )}

      {!loading && !loadError && currentStep && (
        <>
          <div style={STYLES.scrubber}>
            <Button
              variant="secondary"
              size="sm"
              data-trace-prev="true"
              disabled={safeIndex <= 0}
              onClick={() => setIndex(i => stepTraceIndex(i, -1, steps.length))}
            >
              <UiIcon name="back" size="sm" />
              {tt("上一帧")}
            </Button>
            <input
              type="range"
              min={0}
              max={Math.max(0, steps.length - 1)}
              value={safeIndex}
              aria-label={tt("轨迹步数滑块")}
              data-trace-scrubber="true"
              onChange={ev => setIndex(clampTraceIndex(Number(ev.target.value), steps.length))}
              style={{ flex: "1 1 auto", minWidth: "60px" }}
            />
            <span style={STYLES.mono} data-trace-counter="true">{safeIndex + 1} / {steps.length}</span>
            <Button
              variant="secondary"
              size="sm"
              data-trace-next="true"
              disabled={safeIndex >= steps.length - 1}
              onClick={() => setIndex(i => stepTraceIndex(i, 1, steps.length))}
            >
              {tt("下一帧")}
              <UiIcon name="forward" size="sm" />
            </Button>
          </div>

          <div style={STYLES.stage}>
            {isRedactedVisual ? (
              <div style={STYLES.redacted} data-trace-redacted="true">
                <UiIcon name="shield" size="md" />
                <strong>{tt("敏感窗口已脱敏")}</strong>
                <span>{tt("为保护隐私，敏感窗口未保存画面缩略图。")}</span>
              </div>
            ) : currentStep.hasThumbnail ? (
              currentFrameUrl ? (
                <img
                  src={currentFrameUrl}
                  alt={tt("第 {current} / {total} 步", { current: safeIndex + 1, total: steps.length })}
                  data-trace-frame-img="true"
                  style={{ maxWidth: "100%", maxHeight: "220px", borderRadius: "var(--radius-sm)", display: "block" }}
                />
              ) : (
                <span style={STYLES.mono} data-trace-frame-status={frameState}>
                  {tt(frameState === "error" ? "画面不可用" : "正在加载画面…")}
                </span>
              )
            ) : (
              <div style={{ ...STYLES.meta, justifyContent: "center" }} data-trace-no-thumb="true">
                <UiIcon name="image" size="sm" />
                <span>{tt("此步骤未保存缩略图")}</span>
              </div>
            )}
          </div>

          <div style={STYLES.meta}>
            <Badge tone="neutral">{tt(currentStep.stepKind === "observe" ? "观测" : "操作")}</Badge>
            <Badge tone="accent">{currentStep.action || currentStep.stepKind}</Badge>
            <Badge tone={statusTone} className={`trace-status-${status}`}>{statusLabel}</Badge>
            {currentStep.redacted && <Badge tone="warning">{tt("已脱敏")}</Badge>}
            <span style={STYLES.mono} data-trace-status={status} data-trace-elapsed="true">{currentStep.elapsedMs} ms</span>
            <span style={STYLES.mono} data-trace-obshash="true" title={tt("观测摘要")}>#{shortObsHash(currentStep.obsHash)}</span>
            {currentStep.targetTitle && (
              <span style={{ color: "var(--fg-default)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                {currentStep.targetTitle}
              </span>
            )}
            {currentStep.errorCode && (
              <span style={{ ...STYLES.mono, color: "var(--danger-text)" }} data-trace-errorcode="true">
                {currentStep.errorCode}
              </span>
            )}
          </div>
        </>
      )}
    </div>
  );
}
