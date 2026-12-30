// 纯数据派生模块：负责将事件流与投影项汇总为时间线分段、token 统计、卡片锚点与活体舞台快照。
import { formatWaitingPrimaryCopy, formatWaitingSlowHint, isSlowWaitingPhase } from "../AgentWaitingPresence";
import { parentEvent, type ConversationItem } from "../conversationProjection";
import type { EventRow, SubtaskOverviewItem } from "../generated";
import type { RunPublishedArtifactHint } from "../MessageArtifact";
import type { LiveAnchorMode, SmoothStageExitSnapshot } from "../ModotLiveCore";
import { extractThoughtHeadline, isProvisionalPreludeMessage } from "../timelineSummaries";
import type { UiTranslator } from "../uiMessages";
import {
  extractCliCrossConversationCards,
  normalizeRunUsage,
  parseCrossConversationCard,
  type CrossConversationCardInfo,
  type RunTokenUsage,
  type StepGroup,
  type TimelineSegment,
} from "./timelineHelpers";

// 活跃轮次内全部中间活动（含查看图片/网页搜索/联网/桌面操作/待审批卡片与过渡说明）均统一收拢在单一容器内，
// 绝不被图片卡或桌面卡劈成上下两段、把前序步骤甩出容器外。
export function isStageWorkingGroup(group: StepGroup): boolean {
  return group.items.every(item => {
    const e = item.event;
    if (item.kind === "error") return false;
    if (item.kind === "message") {
      return e.toolPrelude === true || e.toolPreludeFallback === true;
    }
    return item.kind === "activity";
  });
}

export function isOrphanGeneratedFallback(group: StepGroup): boolean {
  return group.items.every(item => item.kind === "message" && item.event.toolPreludeFallback === true);
}

// `tool_prepare` 已由底部常驻 MOSS 活体锚点实时承载，不在上方轨迹里多塞一条旋即消失的瞬态行导致跳动。
export function isTransientToolPrepareGroup(group: StepGroup): boolean {
  return group.items.every(item => item.kind === "activity" && item.event.act === "tool_prepare");
}

export function isProvisionalStageMessage(group: StepGroup): boolean {
  return group.items.length === 1 && isProvisionalPreludeMessage(group.items[0]);
}

export function isFormalReplyMessage(item: ConversationItem, hasPriorWorkingSteps: boolean): boolean {
  return (
    item.kind === "message" &&
    item.role !== "user" &&
    item.event.toolPrelude !== true &&
    item.event.toolPreludeFallback !== true &&
    item.event.act !== "ask_human" &&
    item.event.act !== "needs_human" &&
    item.event.act !== "video_generation_result" &&
    !(item.streaming && hasPriorWorkingSteps && isProvisionalPreludeMessage(item))
  );
}

export function groupSubtasksByRun(subtasks?: readonly SubtaskOverviewItem[]): Map<string, SubtaskOverviewItem[]> {
  const grouped = new Map<string, SubtaskOverviewItem[]>();
  for (const task of subtasks ?? []) {
    const existing = grouped.get(task.runId);
    if (existing) existing.push(task);
    else grouped.set(task.runId, [task]);
  }
  return grouped;
}

export function extractConversationCardsByRun(events: readonly EventRow[]): Map<string, CrossConversationCardInfo[]> {
  const grouped = new Map<string, CrossConversationCardInfo[]>();
  const upsert = (runKey: string, card: CrossConversationCardInfo) => {
    const list = grouped.get(runKey) ?? [];
    const existingIdx = list.findIndex(item => item.conversationId === card.conversationId);
    if (existingIdx >= 0) {
      const prev = list[existingIdx];
      list[existingIdx] = {
        ...prev,
        ...card,
        projectId: card.projectId ?? prev.projectId,
        projectName: card.projectName ?? prev.projectName,
        crossProject: card.crossProject || prev.crossProject,
        mode: card.mode ?? prev.mode,
        preview: card.preview || prev.preview,
      };
    } else {
      list.push(card);
    }
    grouped.set(runKey, list);
  };
  for (const ev of events) {
    if (!ev.run_id || !parentEvent(ev)) continue;
    if (ev.act === "action") {
      const impact = ev.impact as Record<string, unknown> | undefined;
      const card = parseCrossConversationCard(impact?.conversationCard);
      if (card) upsert(ev.run_id, card);
    } else if (ev.act === "tool") {
      for (const card of extractCliCrossConversationCards(ev)) {
        upsert(ev.run_id, card);
      }
    }
  }
  return grouped;
}

export function extractModelByRun(events: readonly EventRow[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const ev of events) {
    if (!ev.run_id || !parentEvent(ev)) continue;
    if (ev.act === "say" && typeof ev.model === "string" && ev.model.trim()) {
      map.set(ev.run_id, ev.model.trim());
    } else if (ev.act === "llm" && typeof ev.model === "string" && ev.model.trim()) {
      map.set(ev.run_id, ev.model.trim());
    } else if (ev.act === "model_request_sent" && typeof ev.modelName === "string" && ev.modelName.trim() && !map.has(ev.run_id)) {
      map.set(ev.run_id, ev.modelName.trim());
    } else if (ev.act === "provider_recovery" && typeof ev.modelName === "string" && ev.modelName.trim() && !map.has(ev.run_id)) {
      map.set(ev.run_id, ev.modelName.trim());
    }
  }
  return map;
}

export function aggregateRunUsage(
  events: readonly EventRow[],
  serverByRun?: Record<string, unknown>,
): Map<string, RunTokenUsage> {
  const map = new Map<string, RunTokenUsage>();
  // 1. 先按当前已加载的 llm 事件实时聚合（兼容旧历史与进行中的轮次）
  for (const ev of events) {
    if (!ev.run_id || !parentEvent(ev) || ev.act !== "llm") continue;
    const pinRaw = ev.prompt_tokens;
    const poutRaw = ev.completion_tokens;
    const hitRaw = ev.prompt_cache_hit_tokens;
    const totRaw = ev.total_tokens;
    const hasAny =
      (pinRaw !== undefined && pinRaw !== null) ||
      (poutRaw !== undefined && poutRaw !== null) ||
      (totRaw !== undefined && totRaw !== null);
    const pi = typeof pinRaw === "number" && Number.isFinite(pinRaw) ? Math.max(0, Math.floor(pinRaw)) : 0;
    const co = typeof poutRaw === "number" && Number.isFinite(poutRaw) ? Math.max(0, Math.floor(poutRaw)) : 0;
    const hit = typeof hitRaw === "number" && Number.isFinite(hitRaw) ? Math.max(0, Math.floor(hitRaw)) : 0;
    const totParsed =
      typeof totRaw === "number" && Number.isFinite(totRaw) ? Math.max(0, Math.floor(totRaw)) : pi + co;
    const tot = Math.max(totParsed, pi + co);
    const reas = Math.max(0, tot - (pi + co));
    const reported = hasAny && !(pi === 0 && co === 0 && tot === 0);
    const slot = map.get(ev.run_id) ?? {
      calls: 0,
      promptTokens: 0,
      completionTokens: 0,
      reasoningTokens: 0,
      cacheHitTokens: 0,
      totalTokens: 0,
      missingUsageCalls: 0,
      subtaskCount: 0,
      subtaskCalls: 0,
      subtaskPromptTokens: 0,
      subtaskCompletionTokens: 0,
      subtaskReasoningTokens: 0,
      subtaskCacheHitTokens: 0,
      subtaskTokens: 0,
      subtaskMissingUsageCalls: 0,
      grandTotalTokens: 0,
    };
    slot.calls += 1;
    if (!reported) {
      slot.missingUsageCalls += 1;
    } else {
      slot.promptTokens += pi;
      slot.completionTokens += co;
      slot.reasoningTokens += reas;
      slot.cacheHitTokens += hit;
      slot.totalTokens += tot;
      slot.grandTotalTokens = slot.totalTokens + slot.subtaskTokens;
    }
    map.set(ev.run_id, slot);
  }
  // 2. 用 end 事件落盘的 runUsage 覆盖（新轮次结束即刻精确到位，含子任务）
  for (const ev of events) {
    if (!ev.run_id || !parentEvent(ev) || ev.act !== "end") continue;
    const persisted = normalizeRunUsage(ev.runUsage);
    if (persisted) map.set(ev.run_id, persisted);
  }
  // 3. 用服务端全量按轮统计补齐早期分页外轮次及异步结束的子任务
  if (serverByRun && typeof serverByRun === "object") {
    for (const [rid, raw] of Object.entries(serverByRun)) {
      const parsed = normalizeRunUsage(raw);
      if (!parsed) continue;
      const prev = map.get(rid);
      if (!prev || parsed.grandTotalTokens >= prev.grandTotalTokens || parsed.subtaskCalls > prev.subtaskCalls) {
        map.set(rid, parsed);
      }
    }
  }
  return map;
}

export function extractPublishedArtifactsByRun(events: readonly EventRow[]): Map<string, RunPublishedArtifactHint[]> {
  const metaByAction = new Map<string, { title?: string; format?: string }>();
  const map = new Map<string, RunPublishedArtifactHint[]>();
  const seenByRun = new Map<string, Set<string>>();
  for (const ev of events) {
    if (!ev.run_id || !parentEvent(ev)) continue;
    if (ev.tool !== "publish_artifact") continue;
    const aid = typeof ev.action_id === "string" ? ev.action_id : "";
    if (aid && ev.args && typeof ev.args === "object") {
      const args = ev.args as Record<string, unknown>;
      const title = typeof args.title === "string" && args.title.trim() ? args.title.trim() : undefined;
      const format = typeof args.format === "string" && args.format.trim() ? args.format.trim() : undefined;
      if (title || format) metaByAction.set(aid, { title, format });
    }
    if (ev.act === "action" && ev.state === "completed") {
      const impact = ev.impact && typeof ev.impact === "object" ? (ev.impact as Record<string, unknown>) : undefined;
      const ver =
        impact?.version && typeof impact.version === "object"
          ? (impact.version as Record<string, unknown>)
          : undefined;
      const versionId = typeof ver?.id === "string" ? ver.id.trim() : "";
      if (!versionId) continue;
      let seen = seenByRun.get(ev.run_id);
      if (!seen) {
        seen = new Set();
        seenByRun.set(ev.run_id, seen);
      }
      if (seen.has(versionId)) continue;
      seen.add(versionId);
      const meta = aid ? metaByAction.get(aid) : undefined;
      const list = map.get(ev.run_id) ?? [];
      list.push({ versionId, title: meta?.title, format: meta?.format });
      map.set(ev.run_id, list);
    }
  }
  return map;
}

export function computeTokenAnchorsByRun(
  visible: readonly ConversationItem[],
  active?: boolean,
  runId?: string,
): Map<string, string> {
  const replyAnchor = new Map<string, string>();
  const errorAnchor = new Map<string, string>();
  for (const item of visible) {
    const ev = item.event;
    if (!ev.run_id || !parentEvent(ev)) continue;
    const inAct = !!active && ev.run_id === runId;
    if (
      item.kind === "message" &&
      item.role !== "user" &&
      !(item.streaming && inAct) &&
      ev.toolPrelude !== true &&
      ev.toolPreludeFallback !== true &&
      ev.act !== "video_generation_result"
    ) {
      replyAnchor.set(ev.run_id, item.id);
    } else if (item.kind === "error") {
      errorAnchor.set(ev.run_id, item.id);
    }
  }
  const merged = new Map<string, string>(errorAnchor);
  for (const [rid, id] of replyAnchor) merged.set(rid, id);
  return merged;
}

export function extractDesktopTitlesByTarget(events: readonly EventRow[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const e of events) {
    const meta = e.desktopMeta as
      | { targetId?: string; title?: string; ambiguousTargets?: { targetId?: string; title?: string }[] }
      | undefined;
    if (meta?.targetId && meta.title) map.set(meta.targetId, meta.title);
    for (const target of meta?.ambiguousTargets ?? []) {
      if (target?.targetId && target.title) map.set(target.targetId, target.title);
    }
  }
  return map;
}

// 仅当同名目标列表仍是当前最新未推进的桌面步骤（后面没有新的桌面观测/操作、正式答复或用户新消息）时才允许点选，
// 一旦模型已自行继续或本轮已结束，历史卡片立即收起交互按钮，杜绝误触重发指令。
export function findActionableDesktopPickerGroupId(
  groups: readonly StepGroup[],
  active?: boolean,
  runId?: string,
  awaitingQuestion?: boolean,
  runStatus?: string,
): string | undefined {
  let candidateId: string | undefined;
  for (let i = groups.length - 1; i >= 0; i--) {
    const g = groups[i];
    const hasUserOrFinalReply = g.items.some(
      item =>
        item.role === "user" ||
        (item.kind === "message" &&
          !item.streaming &&
          !item.thoughtOnly &&
          item.event.toolPrelude !== true &&
          item.event.toolPreludeFallback !== true &&
          item.event.act !== "video_generation_result" &&
          item.event.act !== "ask_human" &&
          item.event.act !== "needs_human"),
    );
    if (hasUserOrFinalReply) return undefined;
    const hasFollowupDesktopAction = g.items.some(
      item =>
        item.kind === "activity" &&
        typeof item.event.tool === "string" &&
        item.event.tool.startsWith("desktop_") &&
        item.event.tool !== "desktop_list_targets",
    );
    if (hasFollowupDesktopAction) return undefined;
    const hasAmbiguous = g.items.some(item => {
      const meta = item.event.desktopMeta as { ambiguousTargets?: unknown[] } | undefined;
      return Array.isArray(meta?.ambiguousTargets) && meta.ambiguousTargets.length > 1;
    });
    if (hasAmbiguous) {
      const firstRun = g.items[0]?.event.run_id;
      const isCurrentActiveRun = !!active && firstRun === runId;
      const isWaitingOnHuman =
        !active && (awaitingQuestion || runStatus === "needs_human" || runStatus === "paused");
      if (isCurrentActiveRun || isWaitingOnHuman) {
        candidateId = g.id;
      }
      return candidateId;
    }
  }
  return candidateId;
}

export function buildTimelineSegments(params: {
  groups: StepGroup[];
  events: readonly EventRow[];
  nativeRuns: ReadonlySet<string>;
  active?: boolean;
  runId?: string;
  activeRunId?: string;
  runStatus?: string;
  subtasksByRun: ReadonlyMap<string, SubtaskOverviewItem[]>;
  conversationCardsByRun: ReadonlyMap<string, CrossConversationCardInfo[]>;
}) {
  const {
    groups,
    events,
    nativeRuns,
    active,
    runId,
    activeRunId,
    runStatus,
    subtasksByRun,
    conversationCardsByRun,
  } = params;
  const outcomes = new Map<string, string>();
  const starts = new Map<string, EventRow>();
  const ends = new Map<string, EventRow>();
  for (const event of events) {
    if (!event.run_id || !parentEvent(event)) continue;
    if ((event.act === "run_config" || event.act === "execution_config" || event.act === "user") && !starts.has(event.run_id)) {
      starts.set(event.run_id, event);
    }
    if (
      event.act === "end" &&
      (!event.role || event.role === "executor") &&
      (nativeRuns.has(event.run_id) || !(active && event.run_id === runId))
    ) {
      outcomes.set(event.run_id, String(event.status || "completed"));
      ends.set(event.run_id, event);
    }
  }
  if (
    !active &&
    runId &&
    runStatus &&
    (["failed", "interrupted"].includes(runStatus) || (runStatus === "completed" && !outcomes.has(runId)))
  ) {
    outcomes.set(runId, runStatus);
  }
  const cardAnchors = new Map<string, { fallback: string; summary?: string }>();
  for (const group of groups) {
    const item = group.items.at(-1)!;
    const run = item.event.run_id;
    if (!run || !outcomes.has(run) || item.event.act === "video_generation_result") continue;
    const previous = cardAnchors.get(run);
    cardAnchors.set(run, {
      fallback: group.items[0].id,
      summary: item.role === "executor" && item.roleSummary ? group.items[0].id : previous?.summary,
    });
  }
  const cards = new Map([...cardAnchors].map(([run, anchor]) => [anchor.summary || anchor.fallback, run]));
  const segments: TimelineSegment[] = [];
  for (const group of groups) {
    const first = group.items[0];
    const event = first.event;
    // The projection also supplies the role for older executor records.
    const role =
      event.act !== "video_generation_result" && ["planner", "executor", "reviewer"].includes(first.role)
        ? first.role
        : undefined;
    const scope = role ? JSON.stringify([event.run_id ?? null, role, event.childId || event.agent_id]) : undefined;
    const previous = segments.at(-1);
    if (scope && previous?.scope === scope) previous.groups.push(group);
    else segments.push({ scope, role: scope ? role : undefined, groups: [group], key: scope ?? first.id });
  }
  // Prepending a page can change the first event of a run. Keep its rail and
  // disclosure mounted. A following boundary distinguishes earlier segments
  // when a user message or a different role interrupts the same run.
  const laterScopes = new Set<string>();
  const subtaskAnchors = new Map<string, string>();
  const conversationCardAnchors = new Map<string, string>();
  const preInterjectionSegmentKeys = new Set<string>();
  let seenLaterUserMessage = false;
  for (let i = segments.length - 1; i >= 0; i--) {
    const segment = segments[i];
    const firstItem = segment.groups[0].items[0];
    const event = firstItem.event;
    if (!segment.scope) {
      if (firstItem.role === "user" && parentEvent(event)) seenLaterUserMessage = true;
      continue;
    }
    if (laterScopes.has(segment.scope)) segment.key += ":" + segments[i + 1].groups[0].items[0].id;
    laterScopes.add(segment.scope);
    const run = event.run_id;
    if (run && segment.role === "executor" && parentEvent(event)) {
      if (seenLaterUserMessage && run === activeRunId) preInterjectionSegmentKeys.add(segment.key);
      if (subtasksByRun.has(run) && !subtaskAnchors.has(run)) subtaskAnchors.set(run, segment.key);
      if (conversationCardsByRun.has(run) && !conversationCardAnchors.has(run)) {
        conversationCardAnchors.set(run, segment.key);
      }
    }
  }
  return {
    outcomes,
    starts,
    ends,
    cards,
    segments,
    subtaskAnchors,
    conversationCardAnchors,
    preInterjectionSegmentKeys,
  };
}

export function isTransientBridgeAnchor(
  rawLiveAnchor: LiveAnchorMode | null,
  isFallbackBridgeAnchor: boolean,
  t: UiTranslator,
): boolean {
  if (!rawLiveAnchor) return false;
  const toolPreparePrefix = t("正在准备工具 · {tool}", { tool: "" });
  return (
    isFallbackBridgeAnchor ||
    (rawLiveAnchor.kind === "waiting" && rawLiveAnchor.waiting.phase === "continuing") ||
    (rawLiveAnchor.kind === "activity" &&
      (rawLiveAnchor.activity.title === t("正在衔接下一步操作…") ||
        rawLiveAnchor.activity.title === t("正在准备工具参数…") ||
        rawLiveAnchor.activity.title.startsWith(toolPreparePrefix)))
  );
}

export function buildFrozenSubstantiveActivity(
  rawLiveAnchor: LiveAnchorMode,
  t: UiTranslator,
): { eyeMode: SmoothStageExitSnapshot["eyeMode"]; title: string; ticker?: string; startedAt: number } {
  if (rawLiveAnchor.kind === "thought") {
    return {
      eyeMode: "thinking",
      title: t("正在思考"),
      ticker:
        extractThoughtHeadline(rawLiveAnchor.item.explanation, { live: true, maxChars: 72 }) ||
        rawLiveAnchor.titleAttr ||
        t("正在整理思路…"),
      startedAt: rawLiveAnchor.startedAt,
    };
  }
  if (rawLiveAnchor.kind === "waiting") {
    return {
      eyeMode: rawLiveAnchor.waiting.phase === "stopping" ? "recovery" : "waiting",
      title: formatWaitingPrimaryCopy(rawLiveAnchor.waiting, t),
      ticker:
        isSlowWaitingPhase(rawLiveAnchor.waiting.phase) &&
        Math.max(0, Math.floor((Date.now() - rawLiveAnchor.waiting.startedAt) / 1000)) >= 6
          ? formatWaitingSlowHint(rawLiveAnchor.waiting.phase, t)
          : t("正在等待模型返回下一步…"),
      startedAt: rawLiveAnchor.waiting.startedAt,
    };
  }
  return {
    eyeMode: rawLiveAnchor.activity.eyeMode,
    title: rawLiveAnchor.activity.title,
    ticker: rawLiveAnchor.activity.ticker,
    startedAt: rawLiveAnchor.activity.startedAt,
  };
}

export function buildStageExitSnapshot(
  liveAnchor: LiveAnchorMode | null,
  t: UiTranslator,
): SmoothStageExitSnapshot | undefined {
  if (!liveAnchor) return undefined;
  if (liveAnchor.kind === "thought") {
    return {
      eyeMode: "thinking",
      title: t("正在思考"),
      detail:
        extractThoughtHeadline(liveAnchor.item.explanation, { live: true, maxChars: 72 }) ||
        liveAnchor.titleAttr ||
        t("正在整理思路…"),
      showDetail: !liveAnchor.open,
    };
  }
  if (liveAnchor.kind === "waiting") {
    return {
      eyeMode: liveAnchor.waiting.phase === "stopping" ? "recovery" : "waiting",
      title: formatWaitingPrimaryCopy(liveAnchor.waiting, t),
      detail:
        isSlowWaitingPhase(liveAnchor.waiting.phase) &&
        Math.max(0, Math.floor((Date.now() - liveAnchor.waiting.startedAt) / 1000)) >= 6
          ? formatWaitingSlowHint(liveAnchor.waiting.phase, t)
          : t("正在等待模型返回下一步…"),
      showDetail: true,
    };
  }
  return {
    eyeMode: liveAnchor.activity.eyeMode,
    title: liveAnchor.activity.title,
    detail: liveAnchor.activity.ticker || t("正在执行当前步骤并等待返回…"),
    showDetail: true,
  };
}
