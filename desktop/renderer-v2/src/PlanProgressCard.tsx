// Collapsible visible execution plan / todo checklist card for ConversationTimeline (M7-3).
// Self-contained ZH/EN labels (no uiMessages.ts edits), CSS design tokens only (0 hardcoded hex colors).
import { useEffect, useMemo, useState, type CSSProperties } from "react";
import {
  getConversationPlan,
  type ConversationPlanResponse,
  type PlanTodoItem,
  type PlanTodoStatus,
  type PlanTodoSummary,
} from "./client";
import type { EventRow } from "./generated";
import { UiIcon, type UiIconName } from "./UiIcon";
import { useUiLanguage } from "./UiLanguage";

export type PlanLocale = "zh-CN" | "en";
export type PlanMessageKey =
  | "title" | "collapse" | "expand" | "progress" | "revision"
  | "status.pending" | "status.in_progress" | "status.done" | "status.blocked"
  | "summary.blocked" | "summary.inProgress" | "empty";

export const PLAN_UI_MESSAGES: Record<PlanLocale, Record<PlanMessageKey, string>> = {
  "zh-CN": {
    title: "执行计划", collapse: "收起计划", expand: "展开计划",
    progress: "已完成 {done}/{total}", revision: "修订 r{rev}",
    "status.pending": "待处理", "status.in_progress": "进行中",
    "status.done": "已完成", "status.blocked": "已阻塞",
    "summary.blocked": "{n} 项阻塞", "summary.inProgress": "{n} 项进行中", empty: "暂无计划项",
  },
  en: {
    title: "Execution Plan", collapse: "Collapse plan", expand: "Expand plan",
    progress: "{done}/{total} done", revision: "rev {rev}",
    "status.pending": "Pending", "status.in_progress": "In Progress",
    "status.done": "Done", "status.blocked": "Blocked",
    "summary.blocked": "{n} blocked", "summary.inProgress": "{n} active", empty: "No plan items",
  },
};

export function resolvePlanLocale(lang?: string): PlanLocale {
  return String(lang || "").trim().toLowerCase().startsWith("en") ? "en" : "zh-CN";
}

export function planTranslator(locale: PlanLocale) {
  const table = PLAN_UI_MESSAGES[locale] ?? PLAN_UI_MESSAGES["zh-CN"];
  return (key: PlanMessageKey, vars?: Record<string, string | number>): string => {
    let text = table[key] ?? PLAN_UI_MESSAGES.en[key] ?? key;
    if (vars) {
      for (const [k, v] of Object.entries(vars)) text = text.replaceAll(`{${k}}`, String(v));
    }
    return text;
  };
}

const VALID_STATUSES = new Set<PlanTodoStatus>(["pending", "in_progress", "done", "blocked"]);

function normalizeStatus(raw: unknown): PlanTodoStatus {
  const key = String(raw || "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (VALID_STATUSES.has(key as PlanTodoStatus)) return key as PlanTodoStatus;
  if (key === "completed" || key === "complete") return "done";
  if (key === "doing" || key === "running" || key === "active") return "in_progress";
  return "pending";
}

export function computePlanSummary(items: PlanTodoItem[]): PlanTodoSummary {
  let done = 0, inProgress = 0, pending = 0, blocked = 0;
  for (const item of items) {
    if (item.status === "done") done += 1;
    else if (item.status === "in_progress") inProgress += 1;
    else if (item.status === "blocked") blocked += 1;
    else pending += 1;
  }
  const total = items.length;
  return { total, done, inProgress, pending, blocked, percent: total > 0 ? Math.round((done / total) * 100) : 0 };
}

export function normalizePlan(raw: unknown): ConversationPlanResponse | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (!Array.isArray(obj.items)) return null;
  const items: PlanTodoItem[] = [];
  for (let i = 0; i < obj.items.length && items.length < 50; i++) {
    const entry = obj.items[i];
    if (!entry || typeof entry !== "object") continue;
    const rec = entry as Record<string, unknown>;
    const title = typeof rec.title === "string" ? rec.title.trim() : "";
    if (!title) continue;
    const id = typeof rec.id === "string" && rec.id.trim() ? rec.id.trim() : `step-${i + 1}`;
    const note = typeof rec.note === "string" && rec.note.trim() ? rec.note.trim() : undefined;
    items.push({ id, title, status: normalizeStatus(rec.status), ...(note ? { note } : {}) });
  }
  const revision = typeof obj.revision === "number" && Number.isFinite(obj.revision) && obj.revision >= 0 ? Math.floor(obj.revision) : 0;
  const updatedAt = typeof obj.updatedAt === "number" && Number.isFinite(obj.updatedAt) ? obj.updatedAt : 0;
  return { ok: true, sessionId: typeof obj.sessionId === "string" ? obj.sessionId : "", items, revision, summary: computePlanSummary(items), updatedAt };
}

export function extractLatestPlanFromEvents(events?: EventRow[]): ConversationPlanResponse | null {
  if (!Array.isArray(events) || events.length === 0) return null;
  let best: ConversationPlanResponse | null = null;
  for (const ev of events) {
    if (!ev || ev.act !== "plan_updated") continue;
    const cand = normalizePlan(ev);
    if (cand && (!best || cand.revision >= best.revision)) best = cand;
  }
  return best;
}

const STATUS_STYLE: Record<PlanTodoStatus, { icon: UiIconName; fg: string; bg: string; border: string }> = {
  done: { icon: "check-circle", fg: "var(--success-text)", bg: "var(--success-subtle)", border: "var(--success-border)" },
  in_progress: { icon: "activity", fg: "var(--accent-text)", bg: "var(--accent-subtle)", border: "var(--accent-border)" },
  blocked: { icon: "alert", fg: "var(--danger-text)", bg: "var(--danger-subtle)", border: "var(--danger-border)" },
  pending: { icon: "info", fg: "var(--fg-muted)", bg: "var(--bg-surface)", border: "var(--border-hairline)" },
};

const STYLES: Record<string, CSSProperties> = {
  card: {
    display: "grid", gap: "var(--space-2)", margin: "var(--space-2) 0", padding: "var(--space-2) var(--space-3)",
    border: "1px solid var(--border-hairline)", borderRadius: "var(--radius-lg)", background: "var(--bg-surface)",
  },
  headerBtn: {
    display: "flex", alignItems: "center", justifyContent: "space-between", gap: "var(--space-2)",
    width: "100%", padding: "0", border: "0", background: "transparent", color: "var(--fg-default)", textAlign: "left", cursor: "pointer",
  },
  headerLeft: { display: "flex", alignItems: "center", gap: "var(--space-1_5)", minWidth: 0, flexWrap: "wrap" },
  title: { fontSize: "var(--text-xs)", fontWeight: 600, color: "var(--fg-default)" },
  meta: { fontSize: "var(--text-2xs)", color: "var(--fg-muted)", fontFamily: "var(--font-mono)" },
  headerRight: { display: "flex", alignItems: "center", gap: "var(--space-1_5)", flexShrink: 0 },
  pctBadge: {
    padding: "1px 7px", borderRadius: "var(--radius-sm)", border: "1px solid var(--border-hairline)",
    background: "var(--bg-sidebar)", fontSize: "var(--text-2xs)", fontWeight: 600, color: "var(--fg-default)", fontFamily: "var(--font-mono)",
  },
  track: { width: "100%", height: "5px", borderRadius: "var(--radius-sm)", background: "var(--bg-hover)", overflow: "hidden" },
  list: { listStyle: "none", margin: "0", padding: "0", display: "grid", gap: "var(--space-1)" },
  row: {
    display: "grid", gridTemplateColumns: "auto minmax(0, 1fr) auto", alignItems: "start",
    gap: "var(--space-2)", padding: "4px 6px", borderRadius: "var(--radius-sm)", background: "var(--bg-sidebar)",
  },
  itemTitle: { fontSize: "var(--text-xs)", color: "var(--fg-default)", lineHeight: 1.45, overflowWrap: "anywhere" },
  itemTitleDone: { fontSize: "var(--text-xs)", color: "var(--fg-muted)", textDecoration: "line-through", lineHeight: 1.45, overflowWrap: "anywhere" },
  itemNote: { fontSize: "var(--text-2xs)", color: "var(--fg-muted)", marginTop: "2px", overflowWrap: "anywhere" },
  statusPill: { padding: "1px 6px", borderRadius: "var(--radius-sm)", fontSize: "var(--text-2xs)", fontWeight: 500, whiteSpace: "nowrap" },
};

export interface PlanProgressCardProps {
  conversationId?: string;
  events?: EventRow[];
  plan?: ConversationPlanResponse | null;
  lang?: string;
  defaultCollapsed?: boolean;
  loadPlan?: (sessionId: string) => Promise<ConversationPlanResponse | null>;
}

export function PlanProgressCard({
  conversationId, events, plan, lang, defaultCollapsed = false, loadPlan = getConversationPlan,
}: PlanProgressCardProps) {
  let contextLocale: string | undefined;
  try { contextLocale = useUiLanguage().locale; } catch { contextLocale = undefined; }
  const pt = useMemo(() => planTranslator(resolvePlanLocale(lang ?? contextLocale)), [lang, contextLocale]);

  const [collapsed, setCollapsed] = useState(Boolean(defaultCollapsed));
  const [fetchedPlan, setFetchedPlan] = useState<ConversationPlanResponse | null>(null);
  const eventPlan = useMemo(() => extractLatestPlanFromEvents(events), [events]);
  const propPlan = useMemo(() => normalizePlan(plan), [plan]);

  useEffect(() => {
    if (!conversationId || propPlan) { setFetchedPlan(null); return; }
    let cancelled = false;
    void Promise.resolve(loadPlan(conversationId))
      .then(res => {
        if (cancelled) return;
        const norm = normalizePlan(res);
        setFetchedPlan(norm && norm.items.length > 0 ? norm : null);
      })
      .catch(() => { if (!cancelled) setFetchedPlan(null); });
    return () => { cancelled = true; };
  }, [conversationId, propPlan, loadPlan]);

  const activePlan = useMemo(() => {
    const cands = [propPlan, eventPlan, fetchedPlan].filter((p): p is ConversationPlanResponse => Boolean(p && p.items.length > 0));
    return cands.length ? cands.reduce((best, cur) => (cur.revision >= best.revision ? cur : best)) : null;
  }, [propPlan, eventPlan, fetchedPlan]);

  if (!activePlan || activePlan.items.length === 0) return null;

  const { summary, items, revision } = activePlan;
  const fillColor = summary.blocked > 0 ? "var(--danger-text)" : summary.percent >= 100 ? "var(--success-text)" : "var(--accent)";

  return (
    <section
      className="plan-progress-card"
      data-plan-progress-card="true"
      data-plan-revision={revision}
      data-plan-percent={summary.percent}
      aria-label={pt("title")}
      style={STYLES.card}
    >
      <button
        type="button"
        className="plan-progress-toggle"
        data-plan-toggle="true"
        aria-expanded={!collapsed}
        aria-label={collapsed ? pt("expand") : pt("collapse")}
        onClick={() => setCollapsed(prev => !prev)}
        style={STYLES.headerBtn}
      >
        <span style={STYLES.headerLeft}>
          <UiIcon name="list" size="sm" />
          <span style={STYLES.title}>{pt("title")}</span>
          <span style={STYLES.meta}>{pt("progress", { done: summary.done, total: summary.total })}</span>
          {revision > 0 && <span style={STYLES.meta}>· {pt("revision", { rev: revision })}</span>}
          {summary.blocked > 0 && <span style={{ ...STYLES.meta, color: "var(--danger-text)" }}>· {pt("summary.blocked", { n: summary.blocked })}</span>}
          {summary.blocked === 0 && summary.inProgress > 0 && <span style={{ ...STYLES.meta, color: "var(--accent-text)" }}>· {pt("summary.inProgress", { n: summary.inProgress })}</span>}
        </span>
        <span style={STYLES.headerRight}>
          <span className="plan-progress-percent" data-plan-percent-label="true" style={STYLES.pctBadge}>{summary.percent}%</span>
          <UiIcon name={collapsed ? "chevron-right" : "chevron-down"} size="sm" />
        </span>
      </button>

      <div className="plan-progress-bar" role="progressbar" aria-valuenow={summary.percent} aria-valuemin={0} aria-valuemax={100} style={STYLES.track}>
        <div
          data-plan-progress-fill="true"
          style={{ width: `${summary.percent}%`, height: "100%", background: fillColor, transition: "width var(--dur-fast) var(--ease-standard)" }}
        />
      </div>

      {!collapsed && (
        <ul className="plan-progress-list" data-plan-items="true" style={STYLES.list}>
          {items.map(item => {
            const visual = STATUS_STYLE[item.status] ?? STATUS_STYLE.pending;
            const statusKey = `status.${item.status}` as PlanMessageKey;
            return (
              <li key={item.id} className="plan-progress-item" data-plan-item-id={item.id} data-plan-status={item.status} style={STYLES.row}>
                <span style={{ color: visual.fg, display: "inline-flex", marginTop: "2px" }}>
                  <UiIcon name={visual.icon} size="sm" />
                </span>
                <div style={{ minWidth: 0 }}>
                  <div style={item.status === "done" ? STYLES.itemTitleDone : STYLES.itemTitle}>{item.title}</div>
                  {item.note && <div className="plan-progress-note" data-plan-item-note="true" style={STYLES.itemNote}>{item.note}</div>}
                </div>
                <span
                  className="plan-progress-status-badge"
                  data-plan-status-badge={item.status}
                  style={{ ...STYLES.statusPill, color: visual.fg, background: visual.bg, border: `1px solid ${visual.border}` }}
                >
                  {pt(statusKey)}
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
