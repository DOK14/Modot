// 挂起在输入框正上方的紧凑后台任务小窗：集中展示进行中的子 Agent、后台命令、联网下载、桌面操作与等待状态。
// 主要引用方包括 `AgentHome.tsx`。
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, queryString } from "./client";
import { parentEvent } from "./conversationProjection";
import type { EventRow, SubtaskOverviewItem } from "./generated";
import { summarizeSubtaskTitle } from "./timelineSummaries";
import { toolTitle } from "./toolActivityGroups";
import { Badge, Button, UiIcon, useToast, type SemanticTone, type UiIconName } from "./ui";
import { useUiLanguage } from "./UiLanguage";
import type { UiMessage } from "./uiMessages";
import "./background-tasks-dock.css";

type DesktopWaitRecord = {
  id: string;
  toolName?: string;
  targetId?: string;
  until?: string;
  watchPath?: string;
  reason?: string;
  resumeHint?: string;
  state?: string;
  createdAt?: number;
  source?: { actionId?: string; runId?: string };
};

type DesktopFocusState = {
  active?: boolean;
  targetId?: string;
  title?: string;
  stage?: string;
  label?: string;
  inputOwner?: string;
  noticeProgress?: number;
  overlayVisibility?: string;
  windowState?: string;
  targetBounds?: number[] | { x?: number; y?: number; w?: number; h?: number } | null;
  elementBounds?: number[] | null;
  pointerXY?: number[] | null;
  viewport?: { width?: number; height?: number; w?: number; h?: number; scrollX?: number; scrollY?: number; zoomFactor?: number } | null;
  hasPreview?: boolean;
  previewVersion?: string;
  updatedAt?: number;
};

type DesktopMetaLike = {
  tool?: string;
  targetId?: string;
  title?: string;
  app?: string;
  executionBackend?: string;
  isolatedInput?: boolean;
  inputOccupied?: boolean;
  status?: string;
  operationId?: string;
  until?: string;
  mode?: string;
  reason?: string;
  resumeHint?: string;
  highlightLabel?: string;
  watchPath?: string;
};

type BackgroundItem = {
  id: string;
  kind: "subagent" | "command" | "network" | "desktop" | "wait";
  icon: UiIconName;
  title: string;
  fullTitle?: string;
  detail?: string;
  statusLabel: UiMessage;
  tone: SemanticTone;
  inputBadge?: { label: UiMessage | "隔离桌面"; tone: SemanticTone; isIsolatedDesktop?: boolean };
  startedAt?: number;
  subtask?: SubtaskOverviewItem;
  actionId?: string;
  runId?: string;
  operationId?: string;
  desktopWait?: { operationId: string; isHumanStep: boolean };
};

const activeSubtaskStates = new Set(["queued", "preparing", "running", "stopping", "unknown"]);
const subtaskStateLabels: Record<string, UiMessage> = {
  queued: "排队中",
  preparing: "准备中",
  running: "进行中",
  stopping: "正在停止",
  unknown: "待核对",
};

function formatElapsed(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}m ${String(rem).padStart(2, "0")}s`;
}

function summarizeCommand(event: EventRow): string {
  const raw =
    (typeof event.command === "string" && event.command) ||
    (typeof event.text === "string" && event.text) ||
    "";
  const single = raw.replace(/\s+/g, " ").trim();
  return single ? (single.length > 72 ? single.slice(0, 71) + "…" : single) : "后台命令";
}

function extractNetworkInfo(event: EventRow) {
  const nested = event.observedNetwork as { kind?: string; host?: string; state?: string; bytes?: number } | undefined;
  if (nested && typeof nested === "object") return nested;
  if (typeof event.networkHost === "string" || event.act === "network_activity") {
    return {
      kind: typeof event.networkKind === "string" ? event.networkKind : undefined,
      host: typeof event.networkHost === "string" ? event.networkHost : undefined,
      state: typeof event.networkState === "string" ? event.networkState : undefined,
      bytes: typeof event.bytesReceived === "number" ? event.bytesReceived : undefined,
    };
  }
  return undefined;
}

export function isIsolatedDesktopTarget(targetId?: string, meta?: DesktopMetaLike): boolean {
  return Boolean(
    (typeof targetId === "string" && targetId.startsWith("iso:")) ||
    meta?.executionBackend === "isolated_desktop",
  );
}

function desktopInputBadge(
  meta: DesktopMetaLike | undefined,
  targetId?: string,
): { label: UiMessage | "隔离桌面"; tone: SemanticTone; isIsolatedDesktop?: boolean } {
  if (meta?.inputOccupied) {
    return { label: "真实键鼠 · 动鼠/Esc收回", tone: "warning" };
  }
  if (isIsolatedDesktopTarget(targetId, meta)) {
    return { label: "隔离桌面", tone: "success", isIsolatedDesktop: true };
  }
  if (meta?.isolatedInput || (targetId && targetId.startsWith("tab:"))) {
    return { label: "独立键鼠 · 0干扰", tone: "success" };
  }
  return { label: "未占用键鼠", tone: "neutral" };
}

function desktopFocusStageMeta(stage: string | undefined): { label: UiMessage; tone: SemanticTone } {
  switch (stage) {
    case "observing":
      return { label: "正在查看", tone: "neutral" };
    case "preparing":
      return { label: "准备操作", tone: "accent" };
    case "notice":
      return { label: "即将接管键鼠", tone: "warning" };
    case "borrowing":
      return { label: "Modot 正在使用键鼠", tone: "warning" };
    case "yielding":
      return { label: "键鼠已还给你", tone: "success" };
    case "released":
      return { label: "已归还键鼠", tone: "success" };
    case "acted":
    case "executed":
      return { label: "已执行", tone: "accent" };
    case "verified":
      return { label: "已确认结果", tone: "success" };
    default:
      return { label: "模拟焦点", tone: "neutral" };
  }
}

function desktopInputOwnershipPill(focus: DesktopFocusState | null): { label: UiMessage; tone: SemanticTone } | undefined {
  if (!focus) return undefined;
  switch (focus.stage) {
    case "notice":
      return { label: "即将接管键鼠", tone: "warning" };
    case "borrowing":
      return { label: "Modot 正在使用键鼠", tone: "warning" };
    case "yielding":
      return { label: "键鼠已还给你", tone: "success" };
    case "released":
      return { label: "已归还键鼠", tone: "success" };
    default:
      return undefined;
  }
}

function desktopFocusVisibilityMeta(vis: string | undefined, liveFrame = false): { label: UiMessage; tone: SemanticTone } | undefined {
  switch (vis) {
    case "minimized":
      return { label: "窗口已最小化", tone: "warning" };
    case "occluded":
      return { label: liveFrame ? "窗口在后台 · 实时画面" : "窗口在后台 · 上次画面", tone: liveFrame ? "accent" : "warning" };
    case "background_tab":
      return { label: "后台标签页 · 上次画面", tone: "warning" };
    case "visible":
      return { label: liveFrame ? "实时画面" : "模拟焦点已标注", tone: "success" };
    default:
      return undefined;
  }
}

function clampPct(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, value));
}

function computePreviewOverlay(focus: DesktopFocusState): {
  box?: { left: string; top: string; width: string; height: string };
  pointer?: { left: string; top: string };
} {
  // 没有真实坐标时绝不捏造假落点（特别是 window 级 observing）
  const isTab = typeof focus.targetId === "string" && focus.targetId.startsWith("tab:");
  let originX = 0;
  let originY = 0;
  let refW = 0;
  let refH = 0;
  const vpW = Number(focus.viewport?.width ?? focus.viewport?.w ?? 0);
  const vpH = Number(focus.viewport?.height ?? focus.viewport?.h ?? 0);
  if (isTab && vpW > 0 && vpH > 0) {
    refW = vpW;
    refH = vpH;
  } else if (Array.isArray(focus.targetBounds) && focus.targetBounds.length === 4) {
    originX = Number(focus.targetBounds[0]) || 0;
    originY = Number(focus.targetBounds[1]) || 0;
    refW = Number(focus.targetBounds[2]) || 0;
    refH = Number(focus.targetBounds[3]) || 0;
  } else if (focus.targetBounds && typeof focus.targetBounds === "object" && !Array.isArray(focus.targetBounds)) {
    originX = Number(focus.targetBounds.x) || 0;
    originY = Number(focus.targetBounds.y) || 0;
    refW = Number(focus.targetBounds.w) || 0;
    refH = Number(focus.targetBounds.h) || 0;
  }
  if (refW <= 0 || refH <= 0) return {};

  let box: { left: string; top: string; width: string; height: string } | undefined;
  if (Array.isArray(focus.elementBounds) && focus.elementBounds.length === 4) {
    const [rawX, rawY, rawW, rawH] = focus.elementBounds.map(Number);
    if (rawW > 0 && rawH > 0) {
      const relX = isTab ? rawX : rawX >= originX && rawX <= originX + refW ? rawX - originX : rawX;
      const relY = isTab ? rawY : rawY >= originY && rawY <= originY + refH ? rawY - originY : rawY;
      const leftPct = clampPct((relX / refW) * 100);
      const topPct = clampPct((relY / refH) * 100);
      const wPct = Math.max(1.5, Math.min(100 - leftPct, (rawW / refW) * 100));
      const hPct = Math.max(2, Math.min(100 - topPct, (rawH / refH) * 100));
      box = { left: `${leftPct}%`, top: `${topPct}%`, width: `${wPct}%`, height: `${hPct}%` };
    }
  }

  let pointer: { left: string; top: string } | undefined;
  if (Array.isArray(focus.pointerXY) && focus.pointerXY.length === 2) {
    const [rawX, rawY] = focus.pointerXY.map(Number);
    const relX = isTab ? rawX : rawX >= originX && rawX <= originX + refW ? rawX - originX : rawX;
    const relY = isTab ? rawY : rawY >= originY && rawY <= originY + refH ? rawY - originY : rawY;
    pointer = { left: `${clampPct((relX / refW) * 100)}%`, top: `${clampPct((relY / refH) * 100)}%` };
  } else if (box && focus.stage !== "observing") {
    const cx = parseFloat(box.left) + parseFloat(box.width) / 2;
    const cy = parseFloat(box.top) + parseFloat(box.height) / 2;
    pointer = { left: `${clampPct(cx)}%`, top: `${clampPct(cy)}%` };
  }

  return { box, pointer };
}

function summarizeDesktopWaitDetail(wait: DesktopWaitRecord): string | undefined {
  if (wait.until === "user_resumed") {
    return wait.reason || wait.resumeHint || "请完成当前窗口步骤，完成后点右侧按钮继续";
  }
  if (wait.until === "file_ready" && wait.watchPath) {
    return `等待文件就绪 · ${wait.watchPath}`;
  }
  if (wait.until === "dialog_closed") return "等待目标弹窗关闭";
  if (wait.until === "control_changed") return "等待窗口控件状态变化";
  return wait.reason || wait.targetId;
}

function collectBackgroundTasks(
  events: readonly EventRow[],
  subtasks: readonly SubtaskOverviewItem[] | undefined,
  desktopWaits: readonly DesktopWaitRecord[] | undefined,
  runId: string | undefined,
  active: boolean,
): BackgroundItem[] {
  const items: BackgroundItem[] = [];

  // 1. Active subagents (can run independently across parent turns)
  for (const task of subtasks ?? []) {
    if (!activeSubtaskStates.has(task.state)) continue;
    const tone: SemanticTone =
      task.state === "running" || task.state === "preparing"
        ? "accent"
        : task.state === "stopping" || task.state === "queued"
          ? "warning"
          : "neutral";
    const shortGoal = summarizeSubtaskTitle(task.title, 20);
    items.push({
      id: "subtask:" + task.id,
      kind: "subagent",
      icon: "agents",
      title: shortGoal ? `${task.nickname} · ${shortGoal}` : task.nickname,
      fullTitle: `${task.nickname} · ${task.title}`,
      detail: task.summary ? summarizeSubtaskTitle(task.summary, 36) : undefined,
      statusLabel: subtaskStateLabels[task.state] ?? "待核对",
      tone,
      subtask: task,
      runId: task.runId,
    });
  }

  // 2. Active desktop waits from authoritative backend state (/api/v2/desktop/waits)
  const seenDesktopOps = new Set<string>();
  const desktopTitlesByTarget = new Map<string, string>();
  for (const e of events) {
    if (!parentEvent(e)) continue;
    const meta = e.desktopMeta as DesktopMetaLike | undefined;
    if (meta?.targetId && meta.title) desktopTitlesByTarget.set(meta.targetId, meta.title);
  }
  for (const wait of desktopWaits ?? []) {
    if (wait.state !== "running" || !wait.id) continue;
    seenDesktopOps.add(wait.id);
    const isHuman = wait.until === "user_resumed";
    const isIsoWait = isIsolatedDesktopTarget(wait.targetId);
    const label = (wait.targetId && desktopTitlesByTarget.get(wait.targetId)) || wait.targetId || "桌面目标";
    items.push({
      id: "desktop-wait:" + wait.id,
      kind: "desktop",
      icon: isHuman ? "hand" : isIsoWait ? "pip" : wait.targetId?.startsWith("tab:") ? "browser" : "activity",
      title: isHuman ? `等待你接手 · ${label}` : `桌面等待 · ${label}`,
      detail: summarizeDesktopWaitDetail(wait),
      statusLabel: isHuman ? "等待你操作" : "等待桌面条件",
      tone: isHuman ? "warning" : "accent",
      inputBadge: isIsoWait
        ? { label: "隔离桌面", tone: "success", isIsolatedDesktop: true }
        : isHuman
          ? { label: "未占用键鼠", tone: "neutral" }
          : desktopInputBadge(undefined, wait.targetId),
      startedAt: typeof wait.createdAt === "number" ? wait.createdAt : undefined,
      actionId: wait.source?.actionId,
      runId: wait.source?.runId || runId,
      desktopWait: { operationId: wait.id, isHumanStep: isHuman },
    });
  }

  // 3. Active background shell commands, live desktop tools & downloads from event log
  const commandsByOp = new Map<string, { event: EventRow; startedAt?: number }>();
  const networksByAction = new Map<string, { event: EventRow; startedAt?: number }>();
  const desktopsByAction = new Map<string, { event: EventRow; startedAt?: number }>();
  let waitingBackground: { at?: number; runId?: string } | undefined;

  for (const e of events) {
    if (!parentEvent(e)) continue;
    if (e.tool === "run_project_shell" && typeof e.operationId === "string") {
      const prev = commandsByOp.get(e.operationId);
      const published = e.backgroundProcess === true && e.backgroundPending !== true;
      // A final receipt must still win if history replays a launch acknowledgement later.
      const lateLaunch = prev?.event.backgroundProcess === true;
      if (published || (e.backgroundPending === true && !lateLaunch)) {
        const startedAt = prev?.startedAt ?? (typeof e.at === "number" ? e.at : undefined);
        commandsByOp.set(e.operationId, { event: e, startedAt });
      }
    }
    if (active && runId && e.run_id === runId) {
      if (e.act === "background_wait") {
        waitingBackground = e.state === "waiting" ? { at: typeof e.at === "number" ? e.at : undefined, runId: e.run_id } : undefined;
      } else if (e.act === "end" || e.act === "say") {
        waitingBackground = undefined;
      }
      const actionKey = typeof e.action_id === "string" && e.action_id ? e.action_id : undefined;
      if (actionKey && typeof e.tool === "string" && e.tool.startsWith("desktop_")) {
        const prev = desktopsByAction.get(actionKey);
        const startedAt = prev?.startedAt ?? (typeof e.startedAt === "number" ? e.startedAt : typeof e.at === "number" ? e.at : undefined);
        desktopsByAction.set(actionKey, { event: { ...prev?.event, ...e }, startedAt });
      }
      const net = extractNetworkInfo(e);
      if (actionKey && (e.tool === "download_project_file" || net)) {
        const prev = networksByAction.get(actionKey);
        const startedAt = prev?.startedAt ?? (typeof e.at === "number" ? e.at : undefined);
        networksByAction.set(actionKey, { event: e, startedAt });
      }
    }
  }

  for (const [actionId, { event, startedAt }] of desktopsByAction) {
    const isRunning = event.state === "running" || event.state === "waiting_approval";
    if (!isRunning) continue;
    const meta = (event.desktopMeta || {}) as DesktopMetaLike;
    const args = (event.args || {}) as Record<string, unknown>;
    const opId = typeof event.operationId === "string" ? event.operationId : meta.operationId;
    if (opId && seenDesktopOps.has(opId)) continue;
    const targetId = meta.targetId || (typeof args.target_id === "string" ? args.target_id : undefined);
    const targetLabel = meta.title || (targetId && desktopTitlesByTarget.get(targetId)) || targetId || "桌面";
    const isHumanWait = event.tool === "desktop_request_input" && (meta.mode === "human_step" || args.mode === "human_step");
    const stepHint = meta.highlightLabel || (typeof args.highlight_label === "string" ? args.highlight_label : undefined)
      || meta.reason || (typeof event.summary === "string" ? event.summary : undefined);
    items.push({
      id: "desktop:" + actionId,
      kind: "desktop",
      icon: isHumanWait
        ? "hand"
        : isIsolatedDesktopTarget(targetId, meta)
          ? "pip"
          : targetId?.startsWith("tab:")
            ? "browser"
            : "activity",
      title: `${toolTitle(String(event.tool || ""))} · ${targetLabel}`,
      detail: stepHint,
      statusLabel: event.state === "waiting_approval" ? "等待批准" : isHumanWait ? "等待你操作" : "进行中",
      tone: event.state === "waiting_approval" || isHumanWait || meta.inputOccupied ? "warning" : "accent",
      inputBadge: desktopInputBadge(meta, targetId),
      startedAt,
      actionId,
      runId: event.run_id ?? undefined,
      desktopWait: opId ? { operationId: opId, isHumanStep: isHumanWait || meta.until === "user_resumed" } : undefined,
    });
  }

  for (const [opId, { event, startedAt }] of commandsByOp) {
    if (event.state !== "running") continue;
    items.push({
      id: "cmd:" + opId,
      kind: "command",
      icon: "terminal",
      title: summarizeCommand(event),
      statusLabel: "进行中",
      tone: "accent",
      startedAt,
      operationId: opId,
      actionId: typeof event.action_id === "string" ? event.action_id : undefined,
      runId: event.run_id ?? undefined,
    });
  }

  for (const [actionId, { event, startedAt }] of networksByAction) {
    const net = extractNetworkInfo(event);
    const isRunning =
      event.state === "running" ||
      event.state === "waiting_approval" ||
      net?.state === "connecting" ||
      net?.state === "response";
    if (!isRunning) continue;
    const isDownload = net?.kind === "download" || event.tool === "download_project_file";
    items.push({
      id: "net:" + actionId,
      kind: "network",
      icon: "browser",
      title: net?.host ? `${isDownload ? "下载" : "联网"} · ${net.host}` : toolTitle(String(event.tool || "")),
      detail: typeof net?.bytes === "number" && net.bytes > 0 ? `${net.bytes.toLocaleString()} B` : undefined,
      statusLabel: event.state === "waiting_approval" ? "等待批准" : isDownload ? "联网下载" : "进行中",
      tone: event.state === "waiting_approval" ? "warning" : "accent",
      startedAt,
      actionId,
      runId: event.run_id ?? undefined,
    });
  }

  if (waitingBackground && items.length === 0) {
    items.push({
      id: "wait:" + (waitingBackground.runId || "active"),
      kind: "wait",
      icon: "activity",
      title: "等待后台结果",
      statusLabel: "进行中",
      tone: "warning",
      startedAt: waitingBackground.at,
      runId: waitingBackground.runId,
    });
  }

  return items;
}

export function BackgroundTasksDock({
  conversationId,
  events,
  subtasks,
  runId,
  active,
  onOpenSubtask,
  onInspectEvidence,
}: {
  conversationId: string;
  events: readonly EventRow[];
  subtasks?: readonly SubtaskOverviewItem[];
  runId?: string;
  active: boolean;
  onOpenSubtask?: (task: SubtaskOverviewItem) => void;
  onInspectEvidence?: (actionId: string | null, runId?: string) => void;
}) {
  const { t, locale } = useUiLanguage();
  const isolatedDesktopBadgeLabel = locale === "en" ? "Isolated desktop" : "隔离桌面";
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const syncedWaitIds = useRef(new Set<string>());
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null);
  const [monitorVisible, setMonitorVisible] = useState(false);
  const [stoppingOps, setStoppingOps] = useState<Record<string, boolean>>({});
  const [resumingOps, setResumingOps] = useState<Record<string, boolean>>({});
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);

  const hasDesktopActivity = useMemo(
    () => events.some(e => typeof e.tool === "string" && e.tool.startsWith("desktop_")),
    [events],
  );
  const desktopWaitsQuery = useQuery<{ ok: boolean; waits: DesktopWaitRecord[]; focus?: DesktopFocusState | null }>({
    queryKey: ["desktop-waits", conversationId],
    queryFn: () => api(`/api/v2/desktop/waits?conversationId=${queryString(conversationId)}`),
    enabled: !!conversationId && (active || hasDesktopActivity),
    refetchInterval: query => {
      if (!active) return false;
      return hasDesktopActivity || query.state.data?.focus?.active ? 450 : 1200;
    },
  });

  const tasks = useMemo(
    () => collectBackgroundTasks(events, subtasks, desktopWaitsQuery.data?.waits, runId, active),
    [events, subtasks, desktopWaitsQuery.data?.waits, runId, active],
  );

  const rawFocus = desktopWaitsQuery.data?.focus;
  const runningDesktopWaits = (desktopWaitsQuery.data?.waits ?? []).filter(w => w.state === "running" && !!w.id);
  const hasRunningDesktopWait = runningDesktopWaits.length > 0;

  // 消除悬浮卡与聊天时间线之间的接手提示时序差（尤其在窗口后台/最小化 document.hidden 时）：
  // 一旦 /desktop/waits 发现新的运行中等待而时间线 events 尚未追到该 operationId，立刻刷新 history 追齐！
  useEffect(() => {
    if (!conversationId || !runningDesktopWaits.length) return;
    const knownInTimeline = new Set<string>();
    for (const ev of events) {
      if (typeof ev.operationId === "string" && ev.operationId) knownInTimeline.add(ev.operationId);
      const dm = ev.desktopMeta as DesktopMetaLike | undefined;
      if (dm?.operationId) knownInTimeline.add(dm.operationId);
    }
    const missing = runningDesktopWaits.filter(
      w => !knownInTimeline.has(w.id) && !syncedWaitIds.current.has(w.id),
    );
    if (!missing.length) return;
    for (const w of missing) syncedWaitIds.current.add(w.id);
    void queryClient.invalidateQueries({ queryKey: ["history", "/api/v2/conversations", conversationId] });
  }, [conversationId, events, queryClient, runningDesktopWaits]);
  const liveFocus =
    rawFocus && rawFocus.active && rawFocus.stage !== "cleared" && (active || hasRunningDesktopWait)
      ? rawFocus
      : null;
  const isIsolatedFocus = Boolean(liveFocus?.targetId && liveFocus.targetId.startsWith("iso:"));
  const isExternalWindowFocus = Boolean(
    liveFocus?.targetId &&
      (liveFocus.targetId.startsWith("win:") ||
        liveFocus.targetId.startsWith("mac:") ||
        liveFocus.targetId.startsWith("iso:")),
  );

  // 将外部 Windows 桌面操控态同步到独立置顶悬浮监看小窗（「小窗视奸」），不再把残缺快照硬顶在输入框上方
  useEffect(() => {
    const bridge = typeof window !== "undefined" ? window.workbench?.desktopMonitor : undefined;
    if (!bridge) return;
    let cancelled = false;
    void bridge({
      operation: "sync",
      conversationId,
      runId: runId || "",
      focus: isExternalWindowFocus ? liveFocus : null,
      active: Boolean(isExternalWindowFocus && (active || hasRunningDesktopWait)),
    })
      .then(st => {
        if (!cancelled) setMonitorVisible(Boolean(st?.visible));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [
    active,
    conversationId,
    hasRunningDesktopWait,
    isExternalWindowFocus,
    liveFocus?.active,
    liveFocus?.label,
    liveFocus?.overlayVisibility,
    liveFocus?.previewVersion,
    liveFocus?.stage,
    liveFocus?.targetId,
    liveFocus?.title,
    liveFocus?.updatedAt,
    liveFocus?.windowState,
    runId,
  ]);

  useEffect(() => () => {
    if (typeof window !== "undefined") {
      void window.workbench?.desktopMonitor?.({ operation: "stop" }).catch(() => {});
    }
  }, []);

  // 普通 desktop_observe / 模拟焦点保持单行安静胶囊，绝不突然自动弹开顶起界面；
  // 仅在真正需要人工接手或等待权限批准时才自动展开。
  const needsImmediatePanel =
    tasks.some(item => !!item.desktopWait?.isHumanStep || item.statusLabel === "等待批准");
  const expanded = userExpanded ?? needsImmediatePanel;

  // 当用户展开抽屉、且独立悬浮小窗未打开时：外部桌面窗口直接拉实时画面流，内置标签页保留上次画面兜底
  const wantsFocusPreview =
    !!liveFocus &&
    !monitorVisible &&
    (isExternalWindowFocus
      ? liveFocus.overlayVisibility !== "minimized"
      : !!liveFocus.hasPreview && liveFocus.overlayVisibility !== "visible");

  const focusPreviewQuery = useQuery<{ ok: boolean; live?: boolean; dataUrl?: string; version?: string; windowBounds?: DesktopFocusState["targetBounds"] }>({
    queryKey: isExternalWindowFocus
      ? ["desktop-focus-live-preview", conversationId, liveFocus?.targetId || ""]
      : ["desktop-focus-preview", conversationId, liveFocus?.previewVersion || ""],
    queryFn: () =>
      isExternalWindowFocus
        ? api(`/api/v2/desktop/monitor-frame?conversationId=${queryString(conversationId)}&live=1`)
        : api(
            `/api/v2/desktop/preview?conversationId=${queryString(conversationId)}&v=${queryString(liveFocus?.previewVersion || "")}`,
          ),
    enabled: !!conversationId && expanded && wantsFocusPreview,
    refetchInterval: isExternalWindowFocus && expanded && wantsFocusPreview ? 400 : false,
    placeholderData: previous => previous,
    staleTime: isExternalWindowFocus ? 0 : 10000,
    retry: false,
  });

  useEffect(() => {
    if (!tasks.length && !liveFocus) {
      setUserExpanded(null);
      return;
    }
    setNowSec(Date.now() / 1000);
    const id = window.setInterval(() => setNowSec(Date.now() / 1000), 1000);
    return () => window.clearInterval(id);
  }, [tasks.length, liveFocus]);

  if (!tasks.length && !liveFocus) return null;

  async function toggleDesktopMonitor() {
    if (!liveFocus || !isExternalWindowFocus || typeof window === "undefined") return;
    const bridge = window.workbench?.desktopMonitor;
    if (!bridge) return;
    try {
      const st = await bridge({
        operation: "toggle",
        conversationId,
        runId: runId || "",
        focus: liveFocus,
        active: true,
      });
      setMonitorVisible(Boolean(st?.visible));
    } catch {}
  }

  async function resumeDesktopWait(opId: string) {
    if (resumingOps[opId]) return;
    setResumingOps(old => ({ ...old, [opId]: true }));
    try {
      await api("/api/v2/desktop/resume", { conversationId, operationId: opId });
      toast({ id: `resume-desktop:${opId}`, title: t("已交回控制权，Modot 正在继续任务"), tone: "success", durationMs: 2400 });
      void desktopWaitsQuery.refetch();
    } catch (failure) {
      toast({
        id: `resume-desktop-err:${opId}`,
        title: t("继续桌面任务失败"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setResumingOps(old => ({ ...old, [opId]: false }));
    }
  }

  async function stopDesktopWait(opId: string) {
    if (stoppingOps[opId]) return;
    setStoppingOps(old => ({ ...old, [opId]: true }));
    try {
      await api("/api/v2/desktop/stop", { conversationId, operationId: opId });
      toast({ id: `stop-desktop:${opId}`, title: t("已请求停止桌面任务"), tone: "info", durationMs: 2400 });
      void desktopWaitsQuery.refetch();
    } catch (failure) {
      toast({
        id: `stop-desktop-err:${opId}`,
        title: t("停止桌面任务失败"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setStoppingOps(old => ({ ...old, [opId]: false }));
    }
  }

  async function stopCommand(opId: string) {
    if (stoppingOps[opId]) return;
    setStoppingOps(old => ({ ...old, [opId]: true }));
    try {
      await api(
        `/api/v2/conversations/threads/${queryString(conversationId)}/project-processes/${queryString(opId)}/stop`,
        {},
      );
      toast({ id: `stop-bg:${opId}`, title: t("已请求停止后台命令"), tone: "info", durationMs: 2400 });
    } catch (failure) {
      toast({
        id: `stop-bg-err:${opId}`,
        title: t("停止后台命令失败"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setStoppingOps(old => ({ ...old, [opId]: false }));
    }
  }

  async function cancelSubtask(task: SubtaskOverviewItem) {
    const opKey = "subtask:" + task.id;
    if (stoppingOps[opKey]) return;
    setStoppingOps(old => ({ ...old, [opKey]: true }));
    try {
      await api(
        `/api/v2/conversations/threads/${queryString(conversationId)}/subtasks/${queryString(task.id)}/cancel`,
        {},
      );
      toast({
        id: `cancel-subtask:${task.id}`,
        title: t(task.state === "unknown" ? "已结束待核对子任务" : "已请求停止子任务"),
        tone: "info",
        durationMs: 2400,
      });
      void Promise.all([
        queryClient.invalidateQueries({ queryKey: ["agents", conversationId] }),
        queryClient.invalidateQueries({ queryKey: ["subtasks", conversationId] }),
        queryClient.invalidateQueries({ queryKey: ["conversations"] }),
      ]);
    } catch (failure) {
      toast({
        id: `cancel-subtask-err:${task.id}`,
        title: t("停止子任务失败"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setStoppingOps(old => ({ ...old, [opKey]: false }));
    }
  }

  const primary = tasks[0];
  const unknownCount = tasks.filter(item => item.subtask?.state === "unknown").length;
  const runningCount = tasks.length - unknownCount;
  const headerBadgeTone: SemanticTone = runningCount > 0 ? "accent" : unknownCount > 0 ? "warning" : "accent";
  const headerBadgeLabel =
    runningCount > 0 && unknownCount > 0
      ? t("{running} 项运行中 · {unknown} 项待核对", { running: runningCount, unknown: unknownCount })
      : runningCount > 0
        ? t("{n} 项运行中", { n: runningCount })
        : unknownCount > 0
          ? t("{n} 项待核对", { n: unknownCount })
          : t("模拟焦点");
  const focusStage = liveFocus ? desktopFocusStageMeta(liveFocus.stage) : undefined;
  const ownershipPill = desktopInputOwnershipPill(liveFocus);
  const focusLiveFrame = Boolean(isExternalWindowFocus && focusPreviewQuery.data?.ok && focusPreviewQuery.data.live);
  const focusVis = liveFocus ? desktopFocusVisibilityMeta(liveFocus.overlayVisibility, focusLiveFrame) : undefined;
  const focusOverlay = liveFocus
    ? computePreviewOverlay(
        focusPreviewQuery.data?.windowBounds
          ? { ...liveFocus, targetBounds: focusPreviewQuery.data.windowBounds }
          : liveFocus,
      )
    : {};
  const allSubagents = tasks.length > 1 && tasks.every(item => item.kind === "subagent" && item.subtask);
  const previewTitle = ownershipPill && liveFocus?.label
    ? liveFocus.label
    : tasks.length
      ? allSubagents
        ? tasks.map(item => item.subtask!.nickname).join("、")
        : tasks.map(item => item.title).join(" · ")
      : liveFocus?.title || liveFocus?.targetId || t("模拟焦点");
  const previewTooltip = ownershipPill && liveFocus?.label
    ? liveFocus.label
    : tasks.length
      ? tasks.map(item => item.fullTitle || item.title).join(" · ")
      : liveFocus?.title || liveFocus?.targetId || t("模拟焦点");

  return (
    <section
      className="bg-tasks-dock"
      aria-label={t("后台任务")}
      data-expanded={expanded || undefined}
    >
      <div className="bg-tasks-dock-bar">
        <button
          type="button"
          className="bg-tasks-dock-header"
          aria-expanded={expanded}
          onClick={() => setUserExpanded(!expanded)}
        >
          <span className="bg-tasks-dock-pulse" data-idle={runningCount === 0 && !liveFocus ? "true" : undefined} aria-hidden="true" />
          <strong className="bg-tasks-dock-title">{t("后台任务")}</strong>
          {isIsolatedFocus && (
            <Badge tone="success" className="bg-tasks-isolated-badge">{isolatedDesktopBadgeLabel}</Badge>
          )}
          <Badge tone={ownershipPill ? ownershipPill.tone : headerBadgeTone}>
            {ownershipPill ? t(ownershipPill.label) : headerBadgeLabel}
          </Badge>
          {!expanded && (
            <span className="bg-tasks-dock-preview" title={previewTooltip}>
              {previewTitle}
              {primary?.startedAt ? ` · ${formatElapsed(nowSec - primary.startedAt)}` : ""}
            </span>
          )}
          <span className="bg-tasks-dock-toggle" aria-hidden="true">
            <UiIcon name={expanded ? "chevron-down" : "chevron-up"} size="sm" />
          </span>
        </button>
        {isExternalWindowFocus && (
          <button
            type="button"
            className="bg-tasks-monitor-btn"
            data-active={monitorVisible ? "true" : undefined}
            aria-pressed={monitorVisible}
            onClick={() => void toggleDesktopMonitor()}
          >
            {t(monitorVisible ? "隐藏小窗" : "小窗监看")}
          </button>
        )}
      </div>
      {expanded && liveFocus && (
        <div
          className="bg-tasks-focus-card"
          data-visibility={liveFocus.overlayVisibility || "visible"}
          aria-label={t("模拟焦点")}
        >
          <div className="bg-tasks-focus-head">
            <span className="bg-tasks-dock-icon" aria-hidden="true">
              <UiIcon name={isIsolatedFocus ? "pip" : liveFocus.targetId?.startsWith("tab:") ? "browser" : "activity"} size="sm" />
            </span>
            <span className="bg-tasks-focus-target" title={liveFocus.title || liveFocus.targetId}>
              {liveFocus.title || liveFocus.targetId || t("桌面目标")}
            </span>
            {isIsolatedFocus && (
              <Badge tone="success" className="bg-tasks-isolated-badge">{isolatedDesktopBadgeLabel}</Badge>
            )}
            {focusStage && <Badge tone={focusStage.tone}>{t(focusStage.label)}</Badge>}
            {focusVis && <Badge tone={focusVis.tone}>{t(focusVis.label)}</Badge>}
          </div>
          {liveFocus.label && (
            <div className="bg-tasks-focus-label" title={liveFocus.label}>
              {liveFocus.label}
            </div>
          )}
          {wantsFocusPreview && focusPreviewQuery.data?.ok && focusPreviewQuery.data.dataUrl && (
            <div className="bg-tasks-focus-preview">
              <div className="bg-tasks-focus-stage">
                <img
                  className="bg-tasks-focus-img"
                  src={focusPreviewQuery.data.dataUrl}
                  alt={liveFocus.title || t("模拟焦点")}
                />
                {(focusOverlay.box || focusOverlay.pointer) && (
                  <div className="bg-tasks-focus-overlay" aria-hidden="true">
                    {focusOverlay.box && (
                      <span
                        className="bg-tasks-focus-box"
                        style={{
                          left: focusOverlay.box.left,
                          top: focusOverlay.box.top,
                          width: focusOverlay.box.width,
                          height: focusOverlay.box.height,
                        }}
                      />
                    )}
                    {focusOverlay.pointer && (
                      <span
                        className="bg-tasks-focus-pointer"
                        style={{
                          left: focusOverlay.pointer.left,
                          top: focusOverlay.pointer.top,
                        }}
                      />
                    )}
                  </div>
                )}
              </div>
            </div>
          )}
          {liveFocus.overlayVisibility === "minimized" && !focusPreviewQuery.data?.dataUrl && (
            <div className="bg-tasks-focus-stale-note">{t("窗口已最小化 · 暂无实时画面")}</div>
          )}
        </div>
      )}
      {expanded && tasks.length > 0 && (
        <ul className="bg-tasks-dock-list">
          {tasks.map(item => (
            <li key={item.id} className="bg-tasks-dock-row" data-kind={item.kind}>
              <span className="bg-tasks-dock-icon" aria-hidden="true">
                <UiIcon name={item.icon} size="sm" />
              </span>
              <div className="bg-tasks-dock-info">
                <span className="bg-tasks-dock-name" title={item.fullTitle || item.title}>{item.title}</span>
                {item.detail && <small className="bg-tasks-dock-detail">{item.detail}</small>}
              </div>
              {item.startedAt !== undefined && (
                <span className="bg-tasks-dock-elapsed">{formatElapsed(nowSec - item.startedAt)}</span>
              )}
              {item.inputBadge && (
                <Badge
                  tone={item.inputBadge.tone}
                  className={item.inputBadge.isIsolatedDesktop ? "bg-tasks-isolated-badge" : undefined}
                >
                  {item.inputBadge.isIsolatedDesktop
                    ? isolatedDesktopBadgeLabel
                    : t(item.inputBadge.label as UiMessage)}
                </Badge>
              )}
              <Badge tone={item.tone}>{t(item.statusLabel)}</Badge>
              <div className="bg-tasks-dock-actions">
                {item.desktopWait?.isHumanStep && (
                  <Button
                    variant="primary"
                    size="sm"
                    disabled={!!resumingOps[item.desktopWait.operationId]}
                    loading={!!resumingOps[item.desktopWait.operationId]}
                    onClick={() => void resumeDesktopWait(item.desktopWait!.operationId)}
                  >
                    {t(resumingOps[item.desktopWait.operationId] ? "正在继续…" : "我操作完了，继续")}
                  </Button>
                )}
                {item.subtask && onOpenSubtask && (
                  <Button variant="ghost" size="sm" onClick={() => onOpenSubtask(item.subtask!)}>
                    {t("查看")}
                  </Button>
                )}
                {item.subtask && (
                  <Button
                    variant={item.subtask.state === "unknown" ? "ghost" : "danger"}
                    size="sm"
                    disabled={!!stoppingOps["subtask:" + item.subtask.id]}
                    loading={!!stoppingOps["subtask:" + item.subtask.id]}
                    onClick={() => void cancelSubtask(item.subtask!)}
                  >
                    {t(item.subtask.state === "unknown" ? "结束待核对" : "停止")}
                  </Button>
                )}
                {item.actionId && onInspectEvidence && (
                  <Button variant="ghost" size="sm" onClick={() => onInspectEvidence(item.actionId!, item.runId)}>
                    {t("查看")}
                  </Button>
                )}
                {item.desktopWait && (
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={!!stoppingOps[item.desktopWait.operationId]}
                    loading={!!stoppingOps[item.desktopWait.operationId]}
                    onClick={() => void stopDesktopWait(item.desktopWait!.operationId)}
                  >
                    {t("停止")}
                  </Button>
                )}
                {item.operationId && (
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={!!stoppingOps[item.operationId]}
                    loading={!!stoppingOps[item.operationId]}
                    onClick={() => void stopCommand(item.operationId!)}
                  >
                    {t("停止")}
                  </Button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
