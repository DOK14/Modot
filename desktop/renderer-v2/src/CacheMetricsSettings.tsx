// Prompt Cache Hit-Rate Dashboard & Prefix Stability Checker card (M7-6).
// Self-contained ZH/EN copy (0 edits to uiMessages.ts) and 100% semantic CSS tokens.

import { useCallback, useEffect, useState } from "react";
import * as client from "./client";
import { useUiLanguage, type Locale } from "./UiLanguage";
import { Badge, Button, InlineAlert } from "./ui";

export type CacheMetricsBucket = {
  sessionId?: string;
  turns: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  hitRate: number;
  estimatedSavingsUsd: number;
};

export type PrefixDriftItem = {
  turnIndex: number;
  prevHash: string;
  nextHash: string;
  cause: string;
  hint: string;
  ts?: number;
  sessionId?: string;
};

export type PrefixStabilityReport = {
  stable: boolean;
  consecutiveStableTurns: number;
  driftCount: number;
  lastPrefixHash: string;
  drifts: PrefixDriftItem[];
};

export type CacheTurnMetric = {
  ts: number;
  sessionId: string;
  model: string;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  hitRate: number;
  estimatedSavingsUsd: number;
  prefixHash: string;
  systemHash: string;
  toolsHash: string;
};

export type CacheMetricsSummary = {
  ok: boolean;
  global: CacheMetricsBucket;
  session: CacheMetricsBucket | null;
  prefixStability: PrefixStabilityReport;
  recentTurns: CacheTurnMetric[];
};

export type CacheMetricsSettingsProps = {
  sessionId?: string;
  loadMetrics?: (sessionId?: string) => Promise<CacheMetricsSummary>;
};

export const CACHE_METRICS_I18N: Record<Locale, Record<string, string>> = {
  "zh-CN": {
    title: "缓存命中率",
    subtitle: "监控模型提示词前缀缓存命中率、估算节省费用与会话内前缀稳定性。",
    refresh: "刷新",
    loading: "正在读取缓存指标…",
    retry: "重试",
    loadError: "无法读取缓存指标。",
    stableBadge: "稳定",
    driftBadge: "检测到前缀漂移",
    hitRateLabel: "全局命中率",
    tokensLabel: "缓存命中 / 总输入",
    writeTokensSub: "缓存写入 {count}",
    savingsLabel: "估算节省费用",
    stabilityLabel: "前缀连续稳定",
    turnsUnit: "{count} 轮",
    sparkTitle: "近 10 轮命中率趋势",
    sparkEmpty: "尚无缓存统计数据，完成多轮模型调用后自动展示。",
    turnTooltip: "第 {index} 轮 · 命中率 {rate} · 读取 {read} / 输入 {input}",
    sessionSummary: "当前会话：命中率 {rate}（{turns} 轮，节省 {savings}）",
    stableNote: "前缀哈希一致，已连续稳定 {count} 轮。",
    driftTitle: "检测到 {count} 次前缀漂移（第 {turn} 轮）",
    driftCauseLabel: "原因：{cause}",
    cause_system_prompt_changed: "系统提示词内容变更",
    cause_timestamp_or_nonce_detected: "系统提示词含动态时间戳或随机值",
    cause_tool_order_changed: "工具声明顺序发生变化",
    cause_tool_schema_changed: "工具声明或参数结构变更",
    cause_unknown: "未知前缀变更",
    prefixHashLabel: "最近前缀指纹",
  },
  en: {
    title: "Prompt Cache Metrics",
    subtitle: "Track prompt prefix cache hit rate, estimated USD savings, and mid-session prefix stability.",
    refresh: "Refresh",
    loading: "Loading cache metrics…",
    retry: "Retry",
    loadError: "Unable to load cache metrics.",
    stableBadge: "Stable",
    driftBadge: "Prefix Drift Detected",
    hitRateLabel: "Global Hit Rate",
    tokensLabel: "Cache Read / Input",
    writeTokensSub: "Cache write {count}",
    savingsLabel: "Estimated Savings",
    stabilityLabel: "Prefix Streak",
    turnsUnit: "{count} turns",
    sparkTitle: "Last 10 Turns Hit Rate",
    sparkEmpty: "No cache telemetry yet. Metrics appear automatically after multi-turn model calls.",
    turnTooltip: "Turn {index} · Hit {rate} · Read {read} / Input {input}",
    sessionSummary: "Current session: {rate} hit rate ({turns} turns, saved {savings})",
    stableNote: "Prefix hash matched across {count} consecutive turns.",
    driftTitle: "{count} prefix drift(s) detected (Turn {turn})",
    driftCauseLabel: "Cause: {cause}",
    cause_system_prompt_changed: "System prompt content changed",
    cause_timestamp_or_nonce_detected: "Volatile timestamp or nonce detected",
    cause_tool_order_changed: "Tool declaration order changed",
    cause_tool_schema_changed: "Tool schema definition changed",
    cause_unknown: "Prefix changed",
    prefixHashLabel: "Last prefix hash",
  },
};

export function cacheMetricsText(locale: Locale, key: string, vars?: Record<string, string | number>): string {
  const table = CACHE_METRICS_I18N[locale] ?? CACHE_METRICS_I18N.en;
  const template = table[key] ?? CACHE_METRICS_I18N.en[key] ?? key;
  return vars ? template.replace(/\{(\w+)\}/g, (_, k: string) => (Object.hasOwn(vars, k) ? String(vars[k]) : `{${k}}`)) : template;
}

export function formatHitRate(rate: number): string {
  const safe = Number.isFinite(rate) ? Math.max(0, Math.min(1, rate)) : 0;
  return `${(safe * 100).toFixed(1)}%`;
}

export function formatTokenCount(count: number): string {
  const n = Number.isFinite(count) ? Math.max(0, Math.round(count)) : 0;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

export function formatSavingsUsd(usd: number): string {
  const v = Number.isFinite(usd) && usd > 0 ? usd : 0;
  return v >= 1 ? `$${v.toFixed(2)}` : v >= 0.01 ? `$${v.toFixed(3)}` : `$${v.toFixed(4)}`;
}

export function shortPrefixHash(hash: string): string {
  const clean = String(hash || "").trim();
  return clean ? clean.slice(0, 10) : "—";
}

function normalizeBucket(raw: unknown): CacheMetricsBucket {
  const d = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  return {
    sessionId: typeof d.sessionId === "string" ? d.sessionId : undefined,
    turns: Number(d.turns) || 0,
    inputTokens: Number(d.inputTokens) || 0,
    cacheReadTokens: Number(d.cacheReadTokens) || 0,
    cacheWriteTokens: Number(d.cacheWriteTokens) || 0,
    hitRate: Number(d.hitRate) || 0,
    estimatedSavingsUsd: Number(d.estimatedSavingsUsd) || 0,
  };
}

function normalizeSummary(raw: unknown): CacheMetricsSummary {
  const d = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const ps = (d.prefixStability && typeof d.prefixStability === "object" ? d.prefixStability : {}) as Record<string, unknown>;
  const drifts = Array.isArray(ps.drifts) ? (ps.drifts as PrefixDriftItem[]) : [];
  const driftCount = Number(ps.driftCount) || drifts.length;
  return {
    ok: d.ok !== false,
    global: normalizeBucket(d.global),
    session: d.session && typeof d.session === "object" ? normalizeBucket(d.session) : null,
    prefixStability: {
      stable: typeof ps.stable === "boolean" ? ps.stable : driftCount === 0,
      consecutiveStableTurns: Number(ps.consecutiveStableTurns) || 0,
      driftCount,
      lastPrefixHash: typeof ps.lastPrefixHash === "string" ? ps.lastPrefixHash : "",
      drifts,
    },
    recentTurns: Array.isArray(d.recentTurns) ? (d.recentTurns as CacheTurnMetric[]) : [],
  };
}

async function defaultLoadCacheMetrics(sessionId?: string): Promise<CacheMetricsSummary> {
  const mod = client as unknown as { getCacheMetrics?: (sid?: string) => Promise<unknown>; api: typeof client.api };
  const raw = typeof mod.getCacheMetrics === "function"
    ? await mod.getCacheMetrics(sessionId)
    : await mod.api<unknown>(sessionId ? `/api/v2/metrics/cache?sessionId=${encodeURIComponent(sessionId)}` : "/api/v2/metrics/cache");
  return normalizeSummary(raw);
}

const barColorToken = (hitRate: number) => (hitRate >= 0.7 ? "var(--success)" : hitRate >= 0.3 ? "var(--accent)" : "var(--border-control)");
const tileStyle = { padding: "var(--space-2) var(--space-3)", borderRadius: "var(--radius-md)", border: "1px solid var(--border-hairline)", background: "var(--bg-sidebar)" } as const;
const subStyle = { fontSize: "var(--text-2xs)", color: "var(--fg-subtle)" } as const;

export function CacheMetricsSettings({ sessionId, loadMetrics }: CacheMetricsSettingsProps) {
  const { locale } = useUiLanguage();
  const tr = useCallback((key: string, vars?: Record<string, string | number>) => cacheMetricsText(locale, key, vars), [locale]);
  const [data, setData] = useState<CacheMetricsSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchMetrics = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      setData(loadMetrics ? normalizeSummary(await loadMetrics(sessionId)) : await defaultLoadCacheMetrics(sessionId));
    } catch (err) {
      setError(err instanceof Error ? err.message : tr("loadError"));
    } finally {
      setLoading(false);
    }
  }, [loadMetrics, sessionId, tr]);

  useEffect(() => { void fetchMetrics(); }, [fetchMetrics]);

  const g = data?.global;
  const stability = data?.prefixStability;
  const isStable = stability ? stability.stable : true;
  const sparkTurns = (data?.recentTurns ?? []).slice(-10);
  const latestDrift = stability?.drifts.length ? stability.drifts[stability.drifts.length - 1] : null;
  const causeKey = latestDrift ? `cause_${latestDrift.cause}` : "cause_unknown";
  const causeLabel = tr(Object.hasOwn(CACHE_METRICS_I18N.en, causeKey) ? causeKey : "cause_unknown");

  return (
    <div className="settings-line-block" data-cache-metrics-panel="true">
      <div className="settings-card-header" style={{ marginBottom: "var(--space-2)" }}>
        <div className="settings-card-title-group">
          <h3>{tr("title")}</h3>
          {stability && (
            <span data-prefix-stability={isStable ? "stable" : "drift"}>
              <Badge tone={isStable ? "success" : "warning"}>{isStable ? tr("stableBadge") : tr("driftBadge")}</Badge>
            </span>
          )}
        </div>
        <Button variant="ghost" size="sm" icon="reload" disabled={loading} onClick={() => void fetchMetrics()}>{tr("refresh")}</Button>
      </div>
      <p style={{ margin: "0 0 var(--space-3)", fontSize: "var(--text-xs)", color: "var(--fg-secondary)" }}>{tr("subtitle")}</p>

      {error && (
        <InlineAlert
          tone="danger"
          title={tr("loadError")}
          description={error}
          action={<Button variant="secondary" size="sm" onClick={() => void fetchMetrics()}>{tr("retry")}</Button>}
        />
      )}
      {!error && loading && !data && <p style={{ margin: 0, fontSize: "var(--text-xs)", color: "var(--fg-subtle)" }} role="status">{tr("loading")}</p>}

      {data && g && stability && (
        <>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(136px, 1fr))", gap: "var(--space-2)", marginBottom: "var(--space-3)" }}>
            <div style={tileStyle}>
              <div style={subStyle}>{tr("hitRateLabel")}</div>
              <strong data-cache-hit-rate="true" style={{ fontSize: "var(--text-lg)", color: "var(--fg-default)" }}>{formatHitRate(g.hitRate)}</strong>
            </div>
            <div style={tileStyle}>
              <div style={subStyle}>{tr("tokensLabel")}</div>
              <strong data-cache-tokens="true" style={{ fontSize: "var(--text-sm)", color: "var(--fg-default)" }}>
                {formatTokenCount(g.cacheReadTokens)} / {formatTokenCount(g.inputTokens)}
              </strong>
              <div style={subStyle}>{tr("writeTokensSub", { count: formatTokenCount(g.cacheWriteTokens) })}</div>
            </div>
            <div style={tileStyle}>
              <div style={subStyle}>{tr("savingsLabel")}</div>
              <strong data-cache-savings="true" style={{ fontSize: "var(--text-lg)", color: "var(--success-text)" }}>{formatSavingsUsd(g.estimatedSavingsUsd)}</strong>
            </div>
            <div style={tileStyle}>
              <div style={subStyle}>{tr("stabilityLabel")}</div>
              <strong data-cache-stable-turns="true" style={{ fontSize: "var(--text-sm)", color: "var(--fg-default)" }}>
                {tr("turnsUnit", { count: stability.consecutiveStableTurns })}
              </strong>
              <div data-cache-prefix-hash="true" style={{ ...subStyle, fontFamily: "var(--font-mono)" }}>
                {tr("prefixHashLabel")}: {shortPrefixHash(stability.lastPrefixHash)}
              </div>
            </div>
          </div>

          {data.session && data.session.turns > 0 && (
            <p data-cache-session-summary="true" style={{ margin: "0 0 var(--space-2)", fontSize: "var(--text-xs)", color: "var(--fg-secondary)" }}>
              {tr("sessionSummary", { rate: formatHitRate(data.session.hitRate), turns: data.session.turns, savings: formatSavingsUsd(data.session.estimatedSavingsUsd) })}
            </p>
          )}

          <div style={{ padding: "var(--space-2) var(--space-3)", borderRadius: "var(--radius-md)", border: "1px solid var(--border-hairline)", background: "var(--bg-surface)", marginBottom: "var(--space-2)" }}>
            <div style={{ ...subStyle, marginBottom: "var(--space-2)" }}>{tr("sparkTitle")}</div>
            {sparkTurns.length === 0 ? (
              <p data-cache-empty="true" style={{ margin: 0, fontSize: "var(--text-xs)", color: "var(--fg-subtle)" }}>{tr("sparkEmpty")}</p>
            ) : (
              <div data-cache-spark="true" style={{ display: "flex", alignItems: "flex-end", gap: "var(--space-1_5)", height: 48 }}>
                {sparkTurns.map((turn, idx) => {
                  const pct = Math.max(8, Math.round(Math.max(0, Math.min(1, turn.hitRate)) * 100));
                  const label = tr("turnTooltip", { index: idx + 1, rate: formatHitRate(turn.hitRate), read: formatTokenCount(turn.cacheReadTokens), input: formatTokenCount(turn.inputTokens) });
                  return (
                    <div key={`${turn.ts}-${idx}`} data-cache-bar-idx={idx} title={label} aria-label={label}
                      style={{ flex: 1, minWidth: 10, height: "100%", display: "flex", flexDirection: "column", justifyContent: "flex-end" }}>
                      <div style={{ height: `${pct}%`, borderRadius: "var(--radius-sm)", background: barColorToken(turn.hitRate) }} />
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {!isStable && latestDrift ? (
            <div data-cache-drift-alert="true" data-cache-drift-cause={latestDrift.cause}>
              <InlineAlert
                tone="warning"
                title={tr("driftTitle", { count: stability.driftCount, turn: latestDrift.turnIndex })}
                description={`${tr("driftCauseLabel", { cause: causeLabel })} — ${latestDrift.hint}`}
              />
            </div>
          ) : g.turns > 0 ? (
            <p data-cache-stable-note="true" style={{ margin: 0, fontSize: "var(--text-xs)", color: "var(--success-text)" }}>
              {tr("stableNote", { count: stability.consecutiveStableTurns })}
            </p>
          ) : null}
        </>
      )}
    </div>
  );
}
