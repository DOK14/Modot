// 纯辅助函数、类型定义、动效工具与会话级 LRU 缓存，供 ConversationTimeline 及 timeline 子模块复用。
import type { groupConversationSteps } from "../toolActivityGroups";
import type { ConversationItem } from "../conversationProjection";
import type { EventRow, MessageAttachment } from "../generated";
import type { EyeChoreographyPhase } from "../ModotThinkingEye";
import type { RunningSendMode } from "../useComposerRequests";
import type { UiMessage, UiTranslator } from "../uiMessages";

export interface RunTokenUsage {
  calls: number;
  promptTokens: number;
  completionTokens: number;
  reasoningTokens: number;
  cacheHitTokens: number;
  totalTokens: number;
  missingUsageCalls: number;
  subtaskCount: number;
  subtaskCalls: number;
  subtaskPromptTokens: number;
  subtaskCompletionTokens: number;
  subtaskReasoningTokens: number;
  subtaskCacheHitTokens: number;
  subtaskTokens: number;
  subtaskMissingUsageCalls: number;
  grandTotalTokens: number;
}

export type StepGroup = ReturnType<typeof groupConversationSteps>[number];

export type TimelineSegment = {
  scope?: string;
  role?: string;
  groups: StepGroup[];
  key: string;
};

export type ActiveInterjectionChoreography = {
  token: string;
  phase: EyeChoreographyPhase;
  text: string;
  mode: "interrupt_now" | "steer";
  submittedAt: number;
  originRunId?: string;
  preFirstItemId?: string;
  expelledAt?: number;
};

export type PendingUserMessage = {
  id: string;
  text: string;
  submittedAt: number;
  runId?: string;
  mode?: RunningSendMode;
  followupId?: string;
  attachments?: readonly MessageAttachment[];
  localFiles?: readonly { id: string; file: File }[];
};

export type CrossConversationCardInfo = {
  kind: string;
  conversationId: string;
  title: string;
  projectId?: string | null;
  projectName?: string | null;
  mode?: string;
  crossProject?: boolean;
  started?: boolean;
  queued?: boolean;
  rework?: boolean;
  runId?: string | null;
  preview?: string;
};

export type TimelineSessionCache = {
  settledRendered: Map<string, string>;
  foldedRuns: Set<string>;
  workingEndAt: Map<string, number>;
  runWaitAnchors: Map<string, number>;
  interjectionFoldedIds: Set<string>;
  startedChoreographies: Set<string>;
  details: { defaultLook: string; values: Map<string, boolean> };
  openBatches: Set<string>;
  openExplorations: Set<string>;
  lastActiveRun?: string;
};

export const SEND_MOTION_MS = 340;
export const STAGE_ENTRANCE_DELAY_MS = SEND_MOTION_MS + 520;
export const STAGE_EXIT_FALLBACK_MS = 1040;
export const TRANSIENT_BRIDGE_HOLD_MS = 480;
export const TAIL_PROSE_PAUSE_EYE_DELAY_MS = 1800;
export const SEND_MOTION_EASE = "cubic-bezier(0.22, 1, 0.36, 1)";
export const INGEST_BEAT_MS = 760;
export const DIGEST_BEAT_MS = 1240;
export const EXPEL_STEPS_MS = 560;
export const EXPEL_BUBBLE_MS = 560;
export const EXPEL_BUBBLE_DELAY_MS = 0;
export const EXPEL_TOTAL_MS = EXPEL_BUBBLE_MS + EXPEL_BUBBLE_DELAY_MS;

export function formatCompactTokens(tokens: number): string {
  if (tokens >= 1_000_000) {
    return `${(tokens / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
  }
  if (tokens >= 1_000) {
    return `${(tokens / 1_000).toFixed(1).replace(/\.0$/, "")}k`;
  }
  return tokens.toLocaleString();
}

export function normalizeRunUsage(raw: unknown): RunTokenUsage | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const num = (k: string) =>
    typeof r[k] === "number" && Number.isFinite(r[k]) ? Math.max(0, Math.floor(r[k] as number)) : 0;
  const totalTokens = num("totalTokens");
  const subtaskTokens = num("subtaskTokens");
  const calls = num("calls");
  const subtaskCalls = num("subtaskCalls");
  if (calls === 0 && subtaskCalls === 0 && totalTokens === 0 && subtaskTokens === 0) return null;
  return {
    calls,
    promptTokens: num("promptTokens"),
    completionTokens: num("completionTokens"),
    reasoningTokens: num("reasoningTokens"),
    cacheHitTokens: num("cacheHitTokens"),
    totalTokens,
    missingUsageCalls: num("missingUsageCalls"),
    subtaskCount: num("subtaskCount"),
    subtaskCalls,
    subtaskPromptTokens: num("subtaskPromptTokens"),
    subtaskCompletionTokens: num("subtaskCompletionTokens"),
    subtaskReasoningTokens: num("subtaskReasoningTokens"),
    subtaskCacheHitTokens: num("subtaskCacheHitTokens"),
    subtaskTokens,
    subtaskMissingUsageCalls: num("subtaskMissingUsageCalls"),
    grandTotalTokens: Math.max(num("grandTotalTokens"), totalTokens + subtaskTokens),
  };
}

export function formatRunUsageTooltip(u: RunTokenUsage): string {
  const lines: string[] = [];
  if (u.subtaskTokens > 0) {
    lines.push(
      `本轮共消耗 ${u.grandTotalTokens.toLocaleString()} tokens（主对话 ${u.totalTokens.toLocaleString()} + ${Math.max(1, u.subtaskCount)} 个子任务 ${u.subtaskTokens.toLocaleString()}）`,
    );
  } else {
    lines.push(`本轮共消耗 ${u.grandTotalTokens.toLocaleString()} tokens（${u.calls} 次模型调用）`);
  }
  const mainParts = [
    `输入 ${u.promptTokens.toLocaleString()}`,
    `输出 ${u.completionTokens.toLocaleString()}`,
  ];
  if (u.reasoningTokens > 0) mainParts.push(`思考 ${u.reasoningTokens.toLocaleString()}`);
  if (u.cacheHitTokens > 0) mainParts.push(`缓存命中 ${u.cacheHitTokens.toLocaleString()}`);
  lines.push(u.subtaskTokens > 0 ? `主对话（${u.calls} 次调用）：${mainParts.join(" · ")}` : mainParts.join(" · "));
  if (u.subtaskTokens > 0) {
    const subParts = [
      `输入 ${u.subtaskPromptTokens.toLocaleString()}`,
      `输出 ${u.subtaskCompletionTokens.toLocaleString()}`,
    ];
    if (u.subtaskReasoningTokens > 0) subParts.push(`思考 ${u.subtaskReasoningTokens.toLocaleString()}`);
    if (u.subtaskCacheHitTokens > 0) subParts.push(`缓存命中 ${u.subtaskCacheHitTokens.toLocaleString()}`);
    lines.push(`子任务（${u.subtaskCalls} 次调用）：${subParts.join(" · ")}`);
  }
  const missing = u.missingUsageCalls + u.subtaskMissingUsageCalls;
  if (missing > 0) {
    lines.push(`另有 ${missing} 次模型调用未返回 usage，未按 0 计入`);
  }
  return lines.join("\n");
}

export const activityStep = ({ event, role }: ConversationItem) =>
  JSON.stringify([event.run_id, role, event.childId || event.agent_id, event.turn]);

export const titleText = (text: string) => text.trim().replace(/[。.!！]$/, "");

export function itemAlias(item: ConversationItem): string | undefined {
  const run = item.event.run_id;
  const offset = item.event.sourceOffset;
  if (!run || offset === undefined) return undefined;
  return `${run}:${item.kind}:${item.role}:${offset}`;
}

// The final message can own Markdown split by a later thought in the source
// events. Extract that thought as well, without crossing another visible row.
export function completedProcess(groups: StepGroup[], ready: (item: ConversationItem) => boolean) {
  let reply = groups.length - 1;
  while (reply >= 0 && !groups[reply].items[0].roleSummary) reply--;
  if (reply < 0 || !ready(groups[reply].items[0])) return;
  let start = reply;
  while (start > 0) {
    const item = groups[start - 1].items[0];
    if (item.kind === "error" || item.event.act === "ask_human" || item.event.act === "needs_human") break;
    start--;
  }
  let end = reply + 1;
  while (groups[end]?.items[0].thoughtOnly) end++;
  if (
    end > reply + 1 ||
    groups.slice(start, reply).some(group =>
      group.items.some(
        item => item.kind === "activity" || item.event.toolPrelude === true || item.event.toolPreludeFallback === true,
      ),
    )
  ) {
    return { start, reply, end };
  }
}

export function classifyTimelineError(
  event: EventRow,
  text: string,
): {
  title: UiMessage;
  hint: UiMessage;
  tone: "danger" | "warning";
} {
  if (event.act === "context_blocked") {
    return {
      title: "上下文容量超出上限",
      hint: "原始记录已保留，本次请求未发送；可先精简范围或开启新会话。",
      tone: "warning",
    };
  }
  const combined = `${text} ${typeof event.detail === "string" ? event.detail : ""}`;
  if (
    /insufficient_user_quota|insufficient_quota|not enough quota|credit balance is too low|exceeded your current quota|余额不足|配额不足/i.test(
      combined,
    )
  ) {
    return {
      title: "模型余额或配额不足",
      hint: "请检查当前模型接口的余额或配额，也可直接切换其他模型继续。",
      tone: "danger",
    };
  }
  if (/HTTP\s*429|rate[_ -]?limit|RESOURCE_EXHAUSTED|too many requests|限流/i.test(combined)) {
    return {
      title: "模型触发限流或配额上限",
      hint: "任务进度已保留，可稍后继续或切换其他模型。",
      tone: "warning",
    };
  }
  if (/HTTP\s*40[13]|invalid[_ -]?api[_ -]?key|unauthorized|authentication|permission[_ -]?denied|鉴权/i.test(combined)) {
    return {
      title: "模型接口鉴权或权限被拒",
      hint: "请核对模型设置中的 API 密钥与接口权限，或切换可用模型。",
      tone: "danger",
    };
  }
  if (/^ProviderError:|模型接口\s*HTTP|连接中断|超时|timeout/i.test(combined)) {
    return {
      title: "模型请求异常",
      hint: "任务进度已保留，可查看下方详情后重试或切换模型。",
      tone: "danger",
    };
  }
  return {
    title: "这一步遇到问题",
    hint: "这一步遇到问题，后续结果请继续核对。",
    tone: "danger",
  };
}

export function formatDurationSeconds(startAt: unknown, endAt: unknown, t: UiTranslator) {
  if (typeof startAt !== "number" || typeof endAt !== "number") return;
  const raw = endAt - startAt;
  if (!Number.isFinite(raw) || raw < 0.4) return;
  const seconds = Math.max(1, Math.round(raw));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const rem = seconds % 60;
  return [
    hours && t("{n} 小时", { n: hours }),
    minutes && t("{n} 分", { n: minutes }),
    (rem || (!hours && !minutes)) && t("{n} 秒", { n: rem }),
  ]
    .filter(Boolean)
    .join(" ");
}

export function processDuration(
  start: EventRow | undefined,
  end: EventRow | undefined,
  t: UiTranslator,
  fallbackEndAt?: number,
) {
  const endAt = typeof fallbackEndAt === "number" ? fallbackEndAt : typeof end?.at === "number" ? end.at : undefined;
  return formatDurationSeconds(start?.at, endAt, t);
}

/** 让刚发出的用户气泡从输入区顺滑浮入正文流；若在途中从暂态切到正式事件，按已过时间无缝接续不卡顿。 */
export function animateUserBubbleLiftoff(
  node: HTMLElement | null,
  submittedAt: number | undefined,
  reducedMotion: boolean,
) {
  if (reducedMotion || !node || typeof submittedAt !== "number" || typeof node.animate !== "function") return;
  const elapsed = Math.max(0, Date.now() - submittedAt);
  if (elapsed >= SEND_MOTION_MS) return;
  const animation = node.animate(
    [
      { transform: "translate3d(0, 28px, 0) scale(0.98)", opacity: 0 },
      { transform: "translate3d(0, 0, 0) scale(1)", opacity: 1 },
    ],
    { duration: SEND_MOTION_MS, easing: SEND_MOTION_EASE },
  );
  animation.currentTime = elapsed;
  return () => animation.cancel();
}

/** 排出拍：用户插话气泡从光学眼上方柔和浮出定锚，跨暂态→正式落盘按已过时间无缝续播。 */
export function animateInterjectionEmerge(
  node: HTMLElement | null,
  expelledAt: number | undefined,
  reducedMotion: boolean,
) {
  if (reducedMotion || !node || typeof expelledAt !== "number" || typeof node.animate !== "function") return;
  const elapsed = Math.max(0, Date.now() - expelledAt);
  if (elapsed >= EXPEL_TOTAL_MS) return;
  const animation = node.animate(
    [
      { transform: "translate3d(0, 20px, 0) scale(0.93)", opacity: 0 },
      { transform: "translate3d(0, 0, 0) scale(1)", opacity: 1 },
    ],
    { duration: EXPEL_BUBBLE_MS, delay: EXPEL_BUBBLE_DELAY_MS, easing: SEND_MOTION_EASE, fill: "backwards" },
  );
  animation.currentTime = elapsed;
  return () => animation.cancel();
}

export function parseCrossConversationCard(raw: unknown): CrossConversationCardInfo | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  if (
    typeof r.conversationId !== "string" ||
    !r.conversationId.trim() ||
    typeof r.title !== "string" ||
    !r.title.trim()
  ) {
    return null;
  }
  return {
    kind: typeof r.kind === "string" ? r.kind : "create",
    conversationId: r.conversationId,
    title: r.title,
    projectId: typeof r.projectId === "string" ? r.projectId : null,
    projectName: typeof r.projectName === "string" ? r.projectName : null,
    mode: typeof r.mode === "string" ? r.mode : undefined,
    crossProject: r.crossProject === true,
    started: r.started === true,
    queued: r.queued === true,
    rework: r.rework === true,
    runId: typeof r.runId === "string" ? r.runId : null,
    preview: typeof r.preview === "string" ? r.preview : "",
  };
}

export function compactCardPreview(raw: unknown, maxLen = 180): string {
  if (typeof raw !== "string") return "";
  const cleaned = raw.replace(/\s+/g, " ").trim();
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen - 1)}…` : cleaned;
}

/** 从外部 CLI 的 Modot MCP 工具回执中解析独立子会话卡片，清晰区分父会话正文与子会话派单/回执。 */
export function extractCliCrossConversationCards(ev: EventRow): CrossConversationCardInfo[] {
  if (ev.act !== "tool" || ev.ok === false || typeof ev.out !== "string" || !ev.out.trim().startsWith("{")) {
    return [];
  }
  const rawArgs = (ev.args && typeof ev.args === "object" ? ev.args : {}) as Record<string, unknown>;
  let toolName = String(ev.tool || "").trim().toLowerCase();
  let innerArgs = rawArgs;
  if (toolName === "call_mcp_tool") {
    const tn = String(rawArgs.ToolName || rawArgs.tool_name || "").trim().toLowerCase();
    if (tn) toolName = tn;
    if (rawArgs.Arguments && typeof rawArgs.Arguments === "object") {
      innerArgs = rawArgs.Arguments as Record<string, unknown>;
    }
  }
  const supported = new Set([
    "modot_fork_conversation",
    "modot_send_to_conversation",
    "modot_wait_for_conversations",
    "modot_read_conversation",
    "modot_inspect_conversation_diff",
  ]);
  if (!supported.has(toolName)) return [];

  let out: Record<string, unknown>;
  try {
    const parsed = JSON.parse(ev.out);
    if (!parsed || typeof parsed !== "object") return [];
    out = parsed as Record<string, unknown>;
  } catch {
    return [];
  }
  if (out.ok === false) return [];

  if (toolName === "modot_fork_conversation" || toolName === "modot_send_to_conversation") {
    const cid = typeof out.conversationId === "string" ? out.conversationId : "";
    const title = typeof out.title === "string" ? out.title : "";
    if (!cid || !title) return [];
    const isRework = innerArgs.rework === true || out.rework === true;
    const preview = compactCardPreview(out.preview ?? innerArgs.task ?? innerArgs.message ?? "");
    return [
      {
        kind: toolName === "modot_send_to_conversation" ? "relay" : "create",
        conversationId: cid,
        title,
        projectId: typeof out.projectId === "string" ? out.projectId : null,
        projectName: typeof out.projectName === "string" ? out.projectName : null,
        mode: typeof out.mode === "string" ? out.mode : undefined,
        crossProject: out.crossProject === true,
        started: out.started === true,
        queued: out.queued === true,
        rework: isRework,
        runId: typeof out.runId === "string" ? out.runId : null,
        preview,
      },
    ];
  }

  if (toolName === "modot_wait_for_conversations" && Array.isArray(out.statuses)) {
    const cards: CrossConversationCardInfo[] = [];
    for (const item of out.statuses) {
      if (!item || typeof item !== "object") continue;
      const r = item as Record<string, unknown>;
      const cid = typeof r.conversationId === "string" ? r.conversationId : "";
      const title = typeof r.title === "string" ? r.title : "";
      if (!cid || !title) continue;
      const preview = compactCardPreview(r.latestReplyPreview ?? r.summary ?? r.error ?? "");
      cards.push({
        kind: "receipt",
        conversationId: cid,
        title,
        projectId: typeof r.projectId === "string" ? r.projectId : null,
        projectName: typeof r.projectName === "string" ? r.projectName : null,
        started: true,
        preview,
      });
    }
    return cards;
  }

  if (toolName === "modot_read_conversation") {
    const src = (out.source && typeof out.source === "object" ? out.source : {}) as Record<string, unknown>;
    const cid =
      typeof src.id === "string"
        ? src.id
        : typeof innerArgs.conversation_id === "string"
          ? innerArgs.conversation_id
          : "";
    const title = typeof src.title === "string" ? src.title : "";
    if (!cid || !title) return [];
    let latestText = "";
    if (Array.isArray(out.messages)) {
      for (let i = out.messages.length - 1; i >= 0; i--) {
        const m = out.messages[i] as Record<string, unknown> | undefined;
        if (m && m.role !== "user" && typeof m.text === "string" && m.text.trim()) {
          latestText = m.text;
          break;
        }
      }
    }
    if (!latestText && out.progress && typeof out.progress === "object") {
      latestText = String((out.progress as Record<string, unknown>).latestReplyPreview || "");
    }
    return [
      {
        kind: "receipt",
        conversationId: cid,
        title,
        projectId: typeof src.projectId === "string" ? src.projectId : null,
        projectName: typeof src.projectName === "string" ? src.projectName : null,
        started: true,
        preview: compactCardPreview(latestText),
      },
    ];
  }

  if (toolName === "modot_inspect_conversation_diff") {
    const cid =
      typeof out.conversationId === "string"
        ? out.conversationId
        : typeof innerArgs.conversation_id === "string"
          ? innerArgs.conversation_id
          : "";
    const title = typeof out.title === "string" ? out.title : cid;
    if (!cid || !title) return [];
    const diffObj = (out.diff && typeof out.diff === "object" ? out.diff : out) as Record<string, unknown>;
    const filesChanged = Number(diffObj.filesChanged || 0);
    const added = Number(diffObj.added || 0);
    const removed = Number(diffObj.removed || 0);
    const preview =
      filesChanged > 0 || added > 0 || removed > 0
        ? `只读验货：改动 ${filesChanged} 个文件（+${added} -${removed}）`
        : "只读验货：工作区当前无未提交代码改动";
    return [
      {
        kind: "diff",
        conversationId: cid,
        title,
        projectId: typeof out.projectId === "string" ? out.projectId : null,
        projectName: typeof out.projectName === "string" ? out.projectName : null,
        started: true,
        preview,
      },
    ];
  }

  return [];
}

// 切换会话后再切回时，保留最近 16 条会话的已呈现记录、折叠状态与运行计时锚点，
// 避免光学眼重置、计时归零或已输出正文重播打字机动画。
const timelineSessionCache = new Map<string, TimelineSessionCache>();

export function clearTimelineSessionCache(conversationId: string) {
  if (!conversationId) return;
  timelineSessionCache.delete(conversationId);
}

export function getTimelineSessionCache(
  conversationId: string | undefined,
  defaultLook: string,
): TimelineSessionCache | null {
  if (!conversationId) return null;
  const existing = timelineSessionCache.get(conversationId);
  if (existing) {
    timelineSessionCache.delete(conversationId);
    timelineSessionCache.set(conversationId, existing);
    return existing;
  }
  const fresh: TimelineSessionCache = {
    settledRendered: new Map(),
    foldedRuns: new Set(),
    workingEndAt: new Map(),
    runWaitAnchors: new Map(),
    interjectionFoldedIds: new Set(),
    startedChoreographies: new Set(),
    details: { defaultLook, values: new Map() },
    openBatches: new Set(),
    openExplorations: new Set(),
  };
  timelineSessionCache.set(conversationId, fresh);
  while (timelineSessionCache.size > 16) {
    const oldest = timelineSessionCache.keys().next().value;
    if (oldest !== undefined) timelineSessionCache.delete(oldest);
    else break;
  }
  return fresh;
}
