// 将会话事件渲染为正文、工具过程、证据和轮次变更；支持长会话动态高度虚拟化窗口。
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AnswerCitations } from "./AnswerCitation";
import { useApplicationSettings } from "./ApplicationSettings";
import { api, queryString, trackFollowup } from "./client";
import { LocalFileChips, MessageAttachments } from "./ComposerInputs";
import { parentEvent, projectConversation, roleLabel, type ConversationItem } from "./conversationProjection";
import type {
  Conversation,
  ConversationScope,
  EventRow,
  MessageAttachment,
  RelayedFrom,
  SubtaskOverviewItem,
} from "./generated";
import type { ReviewLocation } from "./InlineCodeChanges";
import { MessageArtifacts, RunPublishedArtifacts, type OpenArtifact } from "./MessageArtifact";
import { Message } from "./Panels";
import { usePanelQuery } from "./PanelVisibility";
import { PlanProgressCard } from "./PlanProgressCard";
import { QueuedFollowups, type BlockedFollowupStatus } from "./QueuedFollowups";
import { groupConversationSteps, readableProcess } from "./toolActivityGroups";
import { useUiLanguage } from "./UiLanguage";
import {
  aggregateRunUsage,
  buildTimelineSegments,
  computeTokenAnchorsByRun,
  extractConversationCardsByRun,
  extractDesktopTitlesByTarget,
  extractModelByRun,
  extractPublishedArtifactsByRun,
  findActionableDesktopPickerGroupId,
  groupSubtasksByRun,
  isFormalReplyMessage,
  isOrphanGeneratedFallback,
  isProvisionalStageMessage,
  isStageWorkingGroup,
  isTransientToolPrepareGroup,
} from "./timeline/timelineDerivations";
import {
  activityStep,
  animateInterjectionEmerge,
  animateUserBubbleLiftoff,
  clearTimelineSessionCache,
  EXPEL_TOTAL_MS,
  getTimelineSessionCache,
  itemAlias,
  titleText,
  type PendingUserMessage,
  type StepGroup,
  type TimelineSessionCache,
} from "./timeline/timelineHelpers";
import { createTimelineSegmentRenderers } from "./timeline/TimelineSegmentRenderer";
import {
  TimelineAgentMessageCard,
  TimelineErrorCard,
  TimelineMessageFooter,
  TimelineProgressThoughtDisclosure,
  TimelineUserActions,
  TimelineUserRelayedBanner,
  UserMessageInlineEditor,
} from "./timeline/TimelineStatusCards";
import { TimelineActivityCard, TimelineEventCard } from "./timeline/TimelineStepCards";
import { TimelineTailRail } from "./timeline/TimelineTailRail";
import { useTimelineChoreography, type RecentSubmissionRecord } from "./timeline/useTimelineChoreography";
import { useTimelineLiveAnchor } from "./timeline/useTimelineLiveAnchor";
import { VirtualTimelineList } from "./timeline/VirtualTimelineList";
import "./cross-conversation.css";
import "./conversation-record.css";

export { clearTimelineSessionCache };
export type { PendingUserMessage };

export function PendingMessageBubble({
  message,
  conversationId,
  localPreviews,
  expelAt,
}: {
  message: PendingUserMessage;
  conversationId?: string;
  localPreviews?: Readonly<Record<string, string>>;
  expelAt?: number;
}) {
  const { t } = useUiLanguage();
  const { reducedMotion, preferences } = useApplicationSettings();
  const skipMotion = reducedMotion || preferences.interfaceMode === "minimal";
  const body = useRef<HTMLDivElement>(null);
  useLayoutEffect(
    () =>
      typeof expelAt === "number"
        ? animateInterjectionEmerge(body.current, expelAt, skipMotion)
        : animateUserBubbleLiftoff(body.current, message.submittedAt, skipMotion),
    [message.id, message.submittedAt, expelAt, skipMotion],
  );
  return (
    <article
      className="conversation-item message"
      data-role="user"
      data-pending-message
      data-interjection-emerge={typeof expelAt === "number" ? "true" : undefined}
    >
      <div className="msg user">
        <span className="sr-only">{t("正在发送消息")}</span>
        <div className="body md" ref={body}>
          {conversationId && !!message.attachments?.length && (
            <MessageAttachments
              conversationId={conversationId}
              items={message.attachments}
              localPreviews={localPreviews}
            />
          )}
          {!!message.localFiles?.length && <LocalFileChips files={message.localFiles} />}
          {message.text.trim() && <Message text={message.text} preserveLineBreaks />}
        </div>
      </div>
    </article>
  );
}

/** 正式落盘的用户消息体：若承接自刚发出的暂态气泡或光学眼排出拍且动效仍在途中，按剩余时间无缝续播。 */
function UserMessageBody({
  text,
  conversationId,
  attachments,
  localPreviews,
  handoffSubmittedAt,
  expelAt,
  reducedMotion,
  collapsible,
}: {
  text: string;
  conversationId?: string;
  attachments?: readonly MessageAttachment[];
  localPreviews?: Readonly<Record<string, string>>;
  handoffSubmittedAt?: number;
  expelAt?: number;
  reducedMotion: boolean;
  collapsible?: boolean;
}) {
  const { t } = useUiLanguage();
  const body = useRef<HTMLDivElement>(null);
  const longRelayed = !!collapsible && (text.length > 220 || text.split("\n").length > 4);
  const [expanded, setExpanded] = useState(false);
  useLayoutEffect(
    () =>
      typeof expelAt === "number"
        ? animateInterjectionEmerge(body.current, expelAt, reducedMotion)
        : animateUserBubbleLiftoff(body.current, handoffSubmittedAt, reducedMotion),
    [handoffSubmittedAt, expelAt, reducedMotion],
  );
  return (
    <div className="body md" ref={body}>
      {conversationId && !!attachments?.length && (
        <MessageAttachments conversationId={conversationId} items={attachments} localPreviews={localPreviews} />
      )}
      {text.trim() && (
        <div className={longRelayed && !expanded ? "user-bubble-collapsible is-collapsed" : "user-bubble-collapsible"}>
          <Message text={text} preserveLineBreaks />
        </div>
      )}
      {longRelayed && (
        <button type="button" className="user-bubble-expand-btn" onClick={() => setExpanded(prev => !prev)}>
          {t(expanded ? "收起" : "显示更多")}
        </button>
      )}
    </div>
  );
}

type TimelineProps = {
  events: EventRow[];
  nativeRuns: ReadonlySet<string>;
  importRecovery?: { runId: string; actionId: string; panel: ReactNode };
  onEvidence: (actionId: string | null, runId?: string) => void;
  onDiscuss: (text: string) => void;
  onSendReply?: (text: string) => void;
  onForkAt?: (offset: number) => void;
  forkBusy?: boolean;
  active?: boolean;
  runId?: string;
  activeRunId?: string;
  runStatus?: string;
  historyLoading?: boolean;
  awaitingApproval?: boolean;
  awaitingQuestion?: boolean;
  submitting?: boolean;
  conversationId?: string;
  onReview?: (location: ReviewLocation) => void;
  onSummary?: (role: string | undefined, runId?: string) => void;
  onSources?: (run: string) => void;
  onArtifact?: OpenArtifact;
  pendingMessage?: PendingUserMessage;
  localPreviews?: Readonly<Record<string, string>>;
  showFollowups?: boolean;
  onMessageSettled?: (owner: string, messageId: string, runId?: string, followupId?: string) => void;
  onRestoreFollowup?: (followupId: string, text: string) => void;
  onRewindQueued?: (followupId: string, text: string) => Promise<void> | void;
  onRewindLastTurn?: (meta?: { expectedRunId?: string; fallbackText?: string }) => Promise<void> | void;
  onEditResendLastTurn?: (
    text: string,
    meta?: { expectedRunId?: string; fallbackText?: string },
  ) => Promise<{ ok: boolean; error?: string }>;
  rewinding?: boolean;
  onFailedFollowupsChange?: (owner: string, failed: BlockedFollowupStatus[]) => void;
  subtasks?: readonly SubtaskOverviewItem[];
  onSubtask?: (task: SubtaskOverviewItem) => void;
  conversations?: readonly Conversation[];
  onOpenConversation?: (id: string) => void;
  virtualizeThreshold?: number;
  scrollContainerRef?: RefObject<HTMLElement | null>;
};

// 输入草稿时宿主会重建操作回调。保持按钮引用稳定，点击时仍读本次提交的会话和草稿。
function useAction<A extends unknown[], R>(action: (...args: A) => R): (...args: A) => R;
function useAction<A extends unknown[], R>(action?: (...args: A) => R): ((...args: A) => R) | undefined;
function useAction<A extends unknown[], R>(action?: (...args: A) => R) {
  const latest = useRef(action);
  useLayoutEffect(() => {
    latest.current = action;
  }, [action]);
  const invoke = useCallback((...args: A) => latest.current!(...args), []);
  return action && invoke;
}

export function ConversationTimeline(props: TimelineProps) {
  return (
    <TimelineBody
      {...props}
      onEvidence={useAction(props.onEvidence)}
      onDiscuss={useAction(props.onDiscuss)}
      onSendReply={useAction(props.onSendReply)}
      onForkAt={useAction(props.onForkAt)}
      onReview={useAction(props.onReview)}
      onSources={useAction(props.onSources)}
      onArtifact={useAction(props.onArtifact)}
      onSubtask={useAction(props.onSubtask)}
      onOpenConversation={useAction(props.onOpenConversation)}
      onRestoreFollowup={useAction(props.onRestoreFollowup)}
      onRewindQueued={useAction(props.onRewindQueued)}
      onRewindLastTurn={useAction(props.onRewindLastTurn)}
      onEditResendLastTurn={useAction(props.onEditResendLastTurn)}
      onFailedFollowupsChange={useAction(props.onFailedFollowupsChange)}
    />
  );
}

const TimelineBody = memo(function TimelineBody({
  events,
  nativeRuns,
  importRecovery,
  onEvidence,
  onDiscuss,
  onSendReply,
  onForkAt,
  forkBusy,
  active,
  runId,
  activeRunId,
  runStatus,
  historyLoading,
  awaitingApproval,
  awaitingQuestion,
  submitting,
  conversationId,
  onReview,
  onSummary,
  onSources,
  onArtifact,
  pendingMessage,
  localPreviews,
  onMessageSettled,
  onRestoreFollowup,
  onRewindQueued,
  onRewindLastTurn,
  onEditResendLastTurn,
  rewinding,
  onFailedFollowupsChange,
  showFollowups,
  subtasks,
  onSubtask,
  conversations,
  onOpenConversation,
  virtualizeThreshold,
  scrollContainerRef,
}: TimelineProps) {
  const { t } = useUiLanguage();
  const scope = usePanelQuery<ConversationScope>({
    queryKey: ["scope", conversationId],
    enabled: !!conversationId,
    queryFn: () => api(`/api/v2/conversations/threads/${queryString(conversationId!)}/scope`),
    staleTime: 2500,
    gcTime: 5 * 60_000,
    refetchInterval: 3000,
    refetchIntervalInBackground: true,
  });
  const scopeVersion = scope.error ? undefined : scope.data?.revision;
  const { display: look, reducedMotion, preferences } = useApplicationSettings();
  const minimalMode = reducedMotion || preferences.interfaceMode === "minimal";
  const sessionCacheRef = useRef<TimelineSessionCache | null>(null);
  if (sessionCacheRef.current === null && conversationId) {
    sessionCacheRef.current = getTimelineSessionCache(conversationId, look.think);
  }
  const sessionCache = sessionCacheRef.current;
  const openedAt = useRef(Date.now());
  const mountedRunId = useRef<string | undefined>(
    active && runId && events.length > 0 && !pendingMessage ? runId : undefined,
  );
  const [revealed, setRevealed] = useState<Map<string, string>>(() => new Map());
  const [details, setDetails] = useState<{ defaultLook: string; values: Map<string, boolean> }>(() =>
    sessionCache
      ? { defaultLook: sessionCache.details.defaultLook, values: new Map(sessionCache.details.values) }
      : { defaultLook: look.think, values: new Map() },
  );
  const [openBatches, setOpenBatches] = useState(() => new Set<string>(sessionCache?.openBatches));
  const [openExplorations, setOpenExplorations] = useState(() => new Set<string>(sessionCache?.openExplorations));
  const [pinnedTopIds, setPinnedTopIds] = useState(() => new Set<string>());
  const [editingState, setEditingState] = useState<{ itemId: string; busy: boolean; error: string } | null>(null);
  const restoreEditFocusRef = useRef<{ itemId: string; mode: "cancel" | "submit" } | null>(null);
  useEffect(() => {
    restoreEditFocusRef.current = null;
    setEditingState(null);
  }, [conversationId]);
  useEffect(() => {
    if (editingState !== null || !restoreEditFocusRef.current) return;
    const { itemId, mode } = restoreEditFocusRef.current;
    restoreEditFocusRef.current = null;
    requestAnimationFrame(() => {
      if (mode === "cancel") {
        const trigger = document.querySelector<HTMLButtonElement>(
          `button[data-edit-resend-trigger="${CSS.escape(itemId)}"]`,
        );
        if (trigger && trigger.getClientRects().length) {
          trigger.focus({ preventScroll: true });
          return;
        }
      }
      if (!document.activeElement || document.activeElement === document.body) {
        const composer = document.querySelector<HTMLTextAreaElement>("#agent-composer");
        if (composer && !composer.disabled && composer.getClientRects().length) {
          composer.focus({ preventScroll: true });
        }
      }
    });
  }, [editingState]);

  const shown = useRef(new Set<string>());
  const folded = useRef(new Map<string, string>());
  const settledRendered = useRef(sessionCache?.settledRendered ?? new Map<string, string>());
  useEffect(() => {
    if (!sessionCache) return;
    sessionCache.details = { defaultLook: details.defaultLook, values: new Map(details.values) };
  }, [sessionCache, details]);
  useEffect(() => {
    if (!sessionCache) return;
    sessionCache.openBatches = new Set(openBatches);
  }, [sessionCache, openBatches]);
  useEffect(() => {
    if (!sessionCache) return;
    sessionCache.openExplorations = new Set(openExplorations);
  }, [sessionCache, openExplorations]);

  const wasOffTail = useRef(false);
  const items = useMemo(() => projectConversation(events), [events]);
  const lastUserItemId = useMemo(() => {
    for (let i = items.length - 1; i >= 0; i--) {
      const item = items[i];
      if (item.kind === "message" && item.role === "user" && parentEvent(item.event)) return item.id;
    }
    return undefined;
  }, [items]);
  const queryClient = useQueryClient();
  const newestVideo = useMemo(() => {
    for (let i = items.length - 1; i >= 0; i--) {
      if (items[i].event.act === "video_generation_result") return items[i].id;
    }
  }, [items]);
  useEffect(() => {
    if (conversationId && newestVideo) {
      void queryClient.invalidateQueries({ queryKey: ["artifacts", conversationId] });
    }
  }, [conversationId, newestVideo, queryClient]);

  const subtasksByRun = useMemo(() => groupSubtasksByRun(subtasks), [subtasks]);
  const conversationCardsByRun = useMemo(() => extractConversationCardsByRun(events), [events]);
  const modelByRun = useMemo(() => extractModelByRun(events), [events]);
  const publishedArtifactsByRun = useMemo(() => extractPublishedArtifactsByRun(events), [events]);
  const desktopTitlesByTarget = useMemo(() => extractDesktopTitlesByTarget(events), [events]);
  const completedEndSeq = useMemo(() => {
    let latest = 0;
    for (const ev of events) {
      if (ev.act === "end" && parentEvent(ev) && typeof ev.seq === "number" && ev.seq > latest) latest = ev.seq;
    }
    return latest;
  }, [events]);
  const runUsageQuery = useQuery<{ byRun?: Record<string, unknown> }>({
    queryKey: ["session-usage-breakdown", conversationId, completedEndSeq],
    enabled: !!conversationId,
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    placeholderData: (previous, query) => (query?.queryKey[1] === conversationId ? previous : undefined),
    queryFn: () =>
      api<{ byRun?: Record<string, unknown> }>(`/api/v2/conversations/threads/${queryString(conversationId!)}/usage`),
  });
  const usageByRun = useMemo(() => aggregateRunUsage(events, runUsageQuery.data?.byRun), [events, runUsageQuery.data]);
  const historicalCrews = useMemo(
    () => new Set(events.filter(e => parentEvent(e) && (e.role === "planner" || e.role === "reviewer")).map(e => e.run_id)),
    [events],
  );

  const isLive = (item: ConversationItem) =>
    !!runId &&
    item.event.run_id === runId &&
    parentEvent(item.event) &&
    typeof item.event.at === "number" &&
    item.event.at * 1000 >= openedAt.current;
  const isNative = (item: ConversationItem) =>
    parentEvent(item.event) &&
    !!item.event.run_id &&
    nativeRuns.has(item.event.run_id) &&
    ["user", "executor"].includes(item.role);
  const disclosureOpen = (id: string, defaultOpen: boolean) =>
    (details.defaultLook === look.think ? details.values.get(id) : undefined) ?? defaultOpen;
  const setDisclosure = (id: string, open: boolean, pinTop = false) => {
    setDetails(old => ({
      defaultLook: look.think,
      values: new Map(old.defaultLook === look.think ? old.values : []).set(id, open),
    }));
    if (pinTop || !open) {
      setPinnedTopIds(old => {
        const has = old.has(id);
        if (open && pinTop && !has) return new Set(old).add(id);
        if (!open && has) {
          const next = new Set(old);
          next.delete(id);
          return next;
        }
        return old;
      });
    }
  };
  const detailOpen = (item: ConversationItem) => disclosureOpen(item.id, !!item.thoughtOnly && look.think === "expand");
  const candidate = (item: ConversationItem) =>
    item.event.act === "video_generation_result"
      ? undefined
      : item.kind === "activity"
        ? look.think !== "hide" && detailOpen(item)
          ? item.explanation
          : undefined
        : item.kind === "message" && item.role !== "user" && look.output === "type"
          ? item.text
          : undefined;
  const markSettled = (item: ConversationItem, value: string) => {
    settledRendered.current.set(item.id, value);
    const alias = itemAlias(item);
    if (alias) settledRendered.current.set(alias, value);
    while (settledRendered.current.size > 600) {
      const oldest = settledRendered.current.keys().next().value;
      if (oldest !== undefined) settledRendered.current.delete(oldest);
      else break;
    }
  };

  if (runId && wasOffTail.current) {
    for (const item of items) {
      if (item.event.run_id !== runId || !parentEvent(item.event)) continue;
      if (item.kind === "message" && !item.streaming && item.text) markSettled(item, item.text);
      if (item.explanation && !item.pendingExplanation) {
        markSettled(item, item.explanation);
        if (look.think !== "expand") folded.current.set(item.id, item.explanation);
      }
    }
  }
  wasOffTail.current = !runId && !!activeRunId;
  const isAlreadyShown = (item: ConversationItem, value: string) => {
    if (
      revealed.get(item.id) === value ||
      folded.current.get(item.id) === value ||
      settledRendered.current.get(item.id) === value
    ) {
      return true;
    }
    const alias = itemAlias(item);
    return !!alias && settledRendered.current.get(alias) === value;
  };

  const barrier = reducedMotion
    ? -1
    : items.findIndex(item => {
        const text = candidate(item);
        return !isNative(item) && isLive(item) && !!text && !isAlreadyShown(item, text);
      });
  const head = items[barrier];
  const headId = head?.id;
  const headText = head && candidate(head);
  const rememberRevealed = useCallback((id: string, text: string, alias?: string) => {
    settledRendered.current.set(id, text);
    if (alias) settledRendered.current.set(alias, text);
    setRevealed(old => (old.get(id) === text ? old : new Map(old).set(id, text)));
  }, []);
  const finish = useCallback(() => {
    if (headId && headText !== undefined) rememberRevealed(headId, headText, head ? itemAlias(head) : undefined);
  }, [head, headId, headText, rememberRevealed]);
  const visibleThrough = items.reduce(
    (last, item, index) => (shown.current.has(item.id) && !isNative(item) ? Math.max(last, index) : last),
    barrier,
  );
  const unfinishedThoughts = new Set<string>();
  if (!reducedMotion) {
    for (const item of items) {
      if (item.thoughtOnly && isNative(item) && isLive(item) && candidate(item) && !isAlreadyShown(item, item.explanation!)) {
        unfinishedThoughts.add(item.id);
      }
    }
  }
  const waitingRuns = new Set<string>();
  const bodyLimits = new Map<string, number>();
  if (unfinishedThoughts.size) {
    for (const item of items) {
      const run = item.event.run_id;
      if (!run || !isNative(item) || !isLive(item)) continue;
      if (unfinishedThoughts.has(item.id)) waitingRuns.add(run);
      if (
        item.kind !== "message" ||
        item.role === "user" ||
        item.event.act === "video_generation_result" ||
        item.event.act === "ask_human" ||
        item.event.act === "needs_human"
      ) {
        continue;
      }
      const boundary = item.thoughtBoundaries?.find(part => unfinishedThoughts.has(part.thoughtId));
      if (waitingRuns.has(run)) bodyLimits.set(item.id, 0);
      else if (boundary && boundary.offset < item.text.length) bodyLimits.set(item.id, boundary.offset);
    }
  }
  const visible = items.filter(
    (item, index) =>
      bodyLimits.get(item.id) !== 0 &&
      (barrier < 0 || item.event.act === "video_generation_result" || isNative(item) || index <= visibleThrough),
  );
  const tokenAnchorByRun = useMemo(() => computeTokenAnchorsByRun(visible, active, runId), [visible, active, runId]);

  const lastActiveRun = useRef<string | undefined>(sessionCache?.lastActiveRun);
  const foldedRuns = useRef(sessionCache?.foldedRuns ?? new Set<string>());
  const workingEndAt = useRef(sessionCache?.workingEndAt ?? new Map<string, number>());
  const recentSubmission = useRef<RecentSubmissionRecord | null>(null);
  const runWaitAnchors = useRef(sessionCache?.runWaitAnchors ?? new Map<string, number>());
  if (pendingMessage) {
    recentSubmission.current = {
      id: pendingMessage.id,
      text: pendingMessage.text,
      runId: pendingMessage.runId,
      mode: pendingMessage.mode,
      submittedAt: pendingMessage.submittedAt,
    };
    if (pendingMessage.runId && !runWaitAnchors.current.has(pendingMessage.runId)) {
      runWaitAnchors.current.set(pendingMessage.runId, pendingMessage.submittedAt);
    }
  }
  if (runId && recentSubmission.current) {
    const isInterjectionSub =
      recentSubmission.current.mode === "interrupt_now" || recentSubmission.current.mode === "steer";
    if (
      recentSubmission.current.runId === runId ||
      (!recentSubmission.current.runId &&
        Date.now() - recentSubmission.current.submittedAt < (isInterjectionSub ? 45_000 : 10_000))
    ) {
      if (!runWaitAnchors.current.has(runId)) runWaitAnchors.current.set(runId, recentSubmission.current.submittedAt);
    }
  }
  useLayoutEffect(() => {
    if (active && runId) {
      lastActiveRun.current = runId;
      if (sessionCache) sessionCache.lastActiveRun = runId;
    }
  }, [active, runId, sessionCache]);

  const publishedUserItem = pendingMessage
    ? visible.find(
        item =>
          item.role === "user" &&
          parentEvent(item.event) &&
          (pendingMessage.runId
            ? item.event.run_id === pendingMessage.runId
            : typeof item.event.at === "number" &&
              item.event.at * 1000 >= pendingMessage.submittedAt &&
              item.text === pendingMessage.text),
      )
    : undefined;
  const published = !!publishedUserItem;
  if (publishedUserItem?.event.run_id && recentSubmission.current && !recentSubmission.current.runId) {
    recentSubmission.current.runId = publishedUserItem.event.run_id;
    if (!runWaitAnchors.current.has(publishedUserItem.event.run_id)) {
      runWaitAnchors.current.set(publishedUserItem.event.run_id, recentSubmission.current.submittedAt);
    }
  }
  const settled =
    pendingMessage?.runId &&
    pendingMessage.runId === runId &&
    !active &&
    ["failed", "interrupted", "cancelled", "stopped", "error", "stuck", "paused", "unknown", "completed", "success"].includes(
      runStatus ?? "",
    );
  const hasPendingBubble = !!pendingMessage && !published && !settled;
  const isPendingInterjection =
    hasPendingBubble && (pendingMessage.mode === "interrupt_now" || pendingMessage.mode === "steer");
  useLayoutEffect(() => {
    if (pendingMessage && conversationId && (settled || ((pendingMessage.runId || pendingMessage.followupId) && published))) {
      if (pendingMessage.followupId && published) trackFollowup(conversationId, pendingMessage.followupId, false);
      onMessageSettled?.(conversationId, pendingMessage.id);
    }
  }, [pendingMessage, conversationId, published, settled, onMessageSettled]);
  const handleFollowupRunId = useCallback(
    (followupId: string, nextRunId: string) => {
      if (conversationId && pendingMessage && pendingMessage.followupId === followupId && pendingMessage.runId !== nextRunId) {
        onMessageSettled?.(conversationId, pendingMessage.id, nextRunId, followupId);
      }
    },
    [conversationId, pendingMessage, onMessageSettled],
  );
  const handleReleasePendingFollowup = useCallback(
    (followupId: string) => {
      if (conversationId && pendingMessage && pendingMessage.followupId === followupId) {
        onMessageSettled?.(conversationId, pendingMessage.id);
      }
    },
    [conversationId, pendingMessage, onMessageSettled],
  );
  const handoff =
    head &&
    (head.roleSummary ||
      items
        .slice(barrier + 1)
        .some(
          item =>
            item.role !== "user" && !isNative(item) && (item.role !== head.role || item.event.run_id !== head.event.run_id),
        ))
      ? head
      : undefined;
  useLayoutEffect(() => {
    onSummary?.(handoff?.role, handoff?.event.run_id ?? undefined);
  }, [onSummary, handoff?.role, handoff?.event.run_id]);
  useLayoutEffect(() => {
    const liveVisible = visible.filter(isLive);
    shown.current = new Set(liveVisible.filter(item => !isNative(item)).map(item => item.id));
    for (const item of visible) {
      if (item.explanation && (look.think === "hide" || !detailOpen(item))) folded.current.set(item.id, item.explanation);
      if (!isLive(item)) {
        if (item.kind === "message" && !item.streaming && item.text) markSettled(item, item.text);
        if (item.explanation && !item.pendingExplanation) markSettled(item, item.explanation);
      }
    }
  }, [items, barrier, look.think, details, nativeRuns, runId]);

  let latestThought: string | undefined;
  if (active && runId) {
    for (let i = items.length - 1; i >= 0; i--) {
      const item = items[i];
      if (item.event.run_id !== runId || !parentEvent(item.event)) continue;
      if (item.thoughtOnly && item.pendingExplanation) latestThought = item.id;
      break;
    }
  }
  const progressTitles = new Map(
    visible
      .filter(
        item =>
          item.event.toolPrelude === true &&
          item.event.toolPreludeFallback !== true &&
          typeof item.event.turn === "number",
      )
      .map(item => [activityStep(item), titleText(item.text)]),
  );

  const groups = groupConversationSteps(
    readableProcess(visible).filter(item => !item.thoughtOnly || look.think !== "hide"),
    item => look.think !== "expand" && isNative(item),
  );
  const {
    outcomes,
    starts,
    ends,
    cards,
    segments,
    subtaskAnchors,
    conversationCardAnchors,
    preInterjectionSegmentKeys,
  } = buildTimelineSegments({
    groups,
    events,
    nativeRuns,
    active,
    runId,
    activeRunId,
    runStatus,
    subtasksByRun,
    conversationCardsByRun,
  });
  const actionableDesktopPickerGroupId = useMemo(
    () => findActionableDesktopPickerGroupId(groups, active, runId, awaitingQuestion, runStatus),
    [groups, active, runId, awaitingQuestion, runStatus],
  );

  const [bridgeExpiryTick, setBridgeExpiryTick] = useState(0);
  void bridgeExpiryTick;
  const recentPublishedRunId = recentSubmission.current?.runId;
  const recentSubmittedAt = recentSubmission.current?.submittedAt;
  const bridgedStartingRunId =
    !(!!active && !!runId && !outcomes.has(runId)) &&
    !!recentPublishedRunId &&
    !outcomes.has(recentPublishedRunId) &&
    Date.now() - (recentSubmittedAt ?? 0) < 45_000 &&
    visible.some(item => item.event.run_id === recentPublishedRunId && parentEvent(item.event))
      ? recentPublishedRunId
      : undefined;
  useEffect(() => {
    if (!bridgedStartingRunId || recentSubmittedAt === undefined) return;
    const remaining = 45_000 - (Date.now() - recentSubmittedAt);
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => setBridgeExpiryTick(n => n + 1), remaining + 50);
    return () => window.clearTimeout(timer);
  }, [bridgedStartingRunId, recentSubmittedAt]);

  const effectiveActive = !!active || !!bridgedStartingRunId;
  const effectiveRunId = !!active && !!runId && !outcomes.has(runId) ? runId : bridgedStartingRunId ?? runId;
  const isActiveRun = effectiveActive && !!effectiveRunId && !outcomes.has(effectiveRunId);
  const suppressPreloadStage = !!historyLoading && !pendingMessage && !submitting;
  if (isActiveRun && effectiveRunId && !runWaitAnchors.current.has(effectiveRunId)) {
    const startedAtSec = starts.get(effectiveRunId)?.at;
    if (typeof startedAtSec === "number" && Number.isFinite(startedAtSec)) {
      runWaitAnchors.current.set(effectiveRunId, Math.round(startedAtSec * 1000));
    }
  }

  const lastSegment = segments.at(-1);
  const lastSegmentRun = lastSegment?.groups[0]?.items[0]?.event.run_id;
  const activeExecutorSegment =
    isActiveRun &&
    lastSegment &&
    lastSegment.role === "executor" &&
    parentEvent(lastSegment.groups[0].items[0].event) &&
    lastSegment.groups[0].items[0].event.run_id === effectiveRunId
      ? lastSegment
      : undefined;

  let beforeStageGroups: StepGroup[] = [];
  let rawStageGroups: StepGroup[] = [];
  let afterStageGroups: StepGroup[] = [];
  let hasPriorWorkingSteps = false;
  if (activeExecutorSegment) {
    const segGroups = activeExecutorSegment.groups;
    hasPriorWorkingSteps = segGroups.some(isStageWorkingGroup);
    const belongsInStage = (group: StepGroup) =>
      isStageWorkingGroup(group) || (hasPriorWorkingSteps && isProvisionalStageMessage(group));
    let tailStart = segGroups.length;
    while (tailStart > 0 && !belongsInStage(segGroups[tailStart - 1])) tailStart--;
    let stageStart = tailStart;
    while (stageStart > 0 && belongsInStage(segGroups[stageStart - 1])) stageStart--;
    beforeStageGroups = segGroups.slice(0, stageStart);
    rawStageGroups = segGroups.slice(stageStart, tailStart);
    afterStageGroups = segGroups.slice(tailStart);
  }

  const isFormalReply = (item: ConversationItem) => isFormalReplyMessage(item, hasPriorWorkingSteps);
  const hasFormalTailReply = afterStageGroups.some(group => group.items.some(isFormalReply));
  const preliminaryStageGroups = rawStageGroups.filter(
    group => !isOrphanGeneratedFallback(group) && !isTransientToolPrepareGroup(group),
  );

  const choreo = useTimelineChoreography({
    conversationId,
    sessionCache,
    minimalMode,
    isActiveRun,
    effectiveRunId,
    activeRunId,
    awaitingApproval,
    awaitingQuestion,
    isPendingInterjection,
    pendingMessage,
    activeExecutorSegment,
    hasFormalTailReply,
    stageGroups: preliminaryStageGroups,
    segments,
    lastSegment,
    preInterjectionSegmentKeys,
    visible,
    bridgedStartingRunId,
    recentSubmission: recentSubmission.current,
  });

  let liveThoughtItem: ConversationItem | undefined;
  let stageGroups: StepGroup[] = rawStageGroups;
  if (
    activeExecutorSegment &&
    look.think !== "hide" &&
    latestThought &&
    rawStageGroups.length > 0 &&
    !isPendingInterjection &&
    !choreo.choreography
  ) {
    const lastGroup = rawStageGroups[rawStageGroups.length - 1];
    if (lastGroup.items.length === 1 && lastGroup.items[0].thoughtOnly && lastGroup.items[0].id === latestThought) {
      liveThoughtItem = lastGroup.items[0];
      stageGroups = rawStageGroups.slice(0, -1);
    }
  }
  stageGroups = stageGroups.filter(group => !isOrphanGeneratedFallback(group) && !isTransientToolPrepareGroup(group));

  const foldStageIntoProcess =
    !!activeExecutorSegment && hasFormalTailReply && !awaitingApproval && !awaitingQuestion && stageGroups.length > 0;
  if (foldStageIntoProcess && runId && !workingEndAt.current.has(runId)) {
    const firstReplyAt = afterStageGroups[0]?.items[0]?.event.at;
    workingEndAt.current.set(
      runId,
      typeof firstReplyAt === "number" && Number.isFinite(firstReplyAt) ? firstReplyAt : Date.now() / 1000,
    );
  }
  useLayoutEffect(() => {
    if (!isActiveRun || !runId) return;
    if (foldStageIntoProcess) foldedRuns.current.add(runId);
    else if (!hasFormalTailReply) {
      foldedRuns.current.delete(runId);
      workingEndAt.current.delete(runId);
    }
  }, [isActiveRun, runId, foldStageIntoProcess, hasFormalTailReply]);

  const liveAnchor = useTimelineLiveAnchor({
    t,
    events,
    items,
    visible,
    effectiveActive,
    effectiveRunId,
    bridgedStartingRunId,
    runStatus,
    outcomes,
    isActiveRun,
    suppressPreloadStage,
    awaitingApproval,
    awaitingQuestion,
    submitting,
    settled: !!settled,
    pendingMessage,
    recentSubmission: recentSubmission.current,
    runWaitAnchors: runWaitAnchors.current,
    hasPriorWorkingSteps,
    hasFormalTailReply,
    liveThoughtItem,
    thinkMode: look.think,
    reducedMotion,
    headId,
    barrier,
    detailOpen,
    candidate,
    isNative,
    isLive,
    isAlreadyShown,
    finish,
    rememberRevealed,
    setDisclosure,
    choreography: choreo.choreography,
    isIngestPhase: choreo.isIngestPhase,
    isDigesting: choreo.isDigesting,
    digestSnippet: choreo.digestSnippet,
    justInterjected: choreo.justInterjected,
    pendingInterjectsStage: choreo.pendingInterjectsStage,
    pendingInterjectsAfterReply: choreo.pendingInterjectsAfterReply,
  });

  function renderItem(
    item: ConversationItem,
    detailsVisible = true,
    itemOptions?: { suppressProgressThought?: boolean; insideDrawer?: boolean },
  ) {
    const e = item.event;
    if (item.thoughtOnly && look.think === "hide") return null;
    const inActiveRun = !!active && !!runId && e.run_id === runId;
    const streaming = !!item.streaming && inActiveRun;
    const action = typeof e.action_id === "string" ? e.action_id : null;
    const role = roleLabel(item.role);
    const label =
      parentEvent(e) && item.role === "executor" && !historicalCrews.has(e.run_id)
        ? ""
        : item.role === "user"
          ? t("你")
          : role === "执行者" || role === "规划者" || role === "测试者"
            ? t(role)
            : role;
    const open = detailOpen(item);
    const legacyRevealing = item.id === headId;
    const text = candidate(item);
    const interruptedDraft =
      item.kind === "message" &&
      ((!item.streaming &&
        (e.act === "agent_message_chunk" ||
          (!active && e.run_id === runId && ["paused", "failed", "interrupted", "cancelled", "stopped"].includes(runStatus ?? "")))) ||
        (isPendingInterjection && inActiveRun));
    const nativeRevealing =
      !reducedMotion && !interruptedDraft && isNative(item) && isLive(item) && !!text && !isAlreadyShown(item, text);
    const revealing = detailsVisible && (legacyRevealing || nativeRevealing);
    const settle =
      revealing && (!item.pendingExplanation && !item.streaming || (legacyRevealing && barrier < items.length - 1));
    const onRevealed = legacyRevealing
      ? finish
      : nativeRevealing && text
        ? () => rememberRevealed(item.id, text, itemAlias(item))
        : undefined;
    const command =
      e.tool === "run_project_shell" &&
      e.backgroundPending === true &&
      e.state === "running" &&
      typeof e.operationId === "string"
        ? e.operationId
        : undefined;
    const running =
      !!command ||
      (inActiveRun &&
        item.kind === "activity" &&
        (item.thoughtOnly
          ? item.id === latestThought
          : e.state === "running" ||
            (e.act === "context_compaction" && e.state === "preparing") ||
            (e.act === "background_wait" && e.state === "waiting") ||
            (e.act === "provider_recovery" && e.state === "waiting")));

    if (e.eventCard) {
      return (
        <TimelineEventCard
          key={item.id}
          item={item}
          label={label}
          action={action}
          running={running}
          open={open}
          detailsVisible={detailsVisible}
          revealing={revealing}
          settle={settle}
          thinkMode={look.think}
          conversationId={conversationId}
          scopeVersion={scopeVersion}
          onToggleDisclosure={next => {
            setDisclosure(item.id, next);
            if (item.explanation) rememberRevealed(item.id, item.explanation, itemAlias(item));
          }}
          onRevealed={onRevealed}
          onEvidence={onEvidence}
          onSources={onSources}
          onArtifact={onArtifact}
        />
      );
    }

    const isLiveMessage = item.kind === "message" && !!item.streaming && inActiveRun;
    const isToolPrelude = e.toolPrelude === true || e.toolPreludeFallback === true;
    const canStartChat = item.kind === "message" && item.role !== "user" && !isLiveMessage && !isToolPrelude;
    const canForkHere = canStartChat && !!onForkAt && typeof e.sourceOffset === "number";
    const showMessageMeta =
      !isToolPrelude &&
      !isLiveMessage &&
      !revealing &&
      ((item.role !== "user" && typeof e.t === "string") || canStartChat || action);

    return (
      <article
        key={item.id}
        data-conversation-item-id={item.id}
        data-role={item.role}
        data-history-run={e.run_id}
        data-history-offset={e.sourceOffset}
        data-tool-prelude={e.toolPrelude === true || undefined}
        data-generated-tool-prelude={e.toolPreludeFallback === true || undefined}
        data-activity-kind={
          e.tool === "download_project_file" ? "download" : e.tool === "run_project_shell" ? "command" : undefined
        }
        data-live-step={isLive(item) || undefined}
        data-live-thought-core={(running && !!item.thoughtOnly) || undefined}
        data-role-summary={item.roleSummary || undefined}
        aria-label={streaming ? t("正在生成") : undefined}
        className={`conversation-item ${item.kind}`}
      >
        {item.kind === "activity" ? (
          <TimelineActivityCard
            item={item}
            label={label}
            action={action}
            command={command}
            running={running}
            inActiveRun={inActiveRun}
            active={active}
            open={open}
            detailsVisible={detailsVisible}
            revealing={revealing}
            settle={settle}
            thinkMode={look.think}
            minimalMode={minimalMode}
            conversationId={conversationId}
            scopeVersion={scopeVersion}
            progressTitles={progressTitles}
            onToggle={next => {
              if (next === open) return;
              setDisclosure(item.id, next, !itemOptions?.insideDrawer);
              if (item.explanation) rememberRevealed(item.id, item.explanation, itemAlias(item));
            }}
            onRevealed={onRevealed}
            onEvidence={onEvidence}
            onReview={onReview}
          />
        ) : (
          <>
            {item.role === "user" ? (
              (() => {
                const isLastUserTurn = !hasPendingBubble && item.id === lastUserItemId && parentEvent(e);
                const canRewindHere = isLastUserTurn && !!onRewindLastTurn;
                const canEditResendHere = isLastUserTurn && !!onEditResendLastTurn;
                const isEditingThis = canEditResendHere && editingState?.itemId === item.id;
                const hasUserAttachments = !!e.attachments?.length;
                const userExpelAt = (() => {
                  if (!parentEvent(e) || typeof e.at !== "number") return undefined;
                  if (
                    choreo.choreography?.phase === "expelling" &&
                    typeof choreo.choreography.expelledAt === "number" &&
                    item.text === choreo.choreography.text &&
                    e.at * 1000 >= choreo.choreography.submittedAt - 1000
                  ) {
                    return choreo.choreography.expelledAt;
                  }
                  for (const rec of choreo.expelledBubbleAnchors.current.values()) {
                    if (
                      item.text === rec.text &&
                      e.at * 1000 >= rec.submittedAt - 1000 &&
                      Date.now() - rec.expelledAt < EXPEL_TOTAL_MS
                    ) {
                      return rec.expelledAt;
                    }
                  }
                  return undefined;
                })();
                const handoffSubmittedAt =
                  recentSubmission.current &&
                  parentEvent(e) &&
                  (recentSubmission.current.runId
                    ? e.run_id === recentSubmission.current.runId
                    : item.text === recentSubmission.current.text &&
                      typeof e.at === "number" &&
                      e.at * 1000 >= recentSubmission.current.submittedAt - 5000)
                    ? recentSubmission.current.submittedAt
                    : undefined;
                return (
                  <div className="msg user" data-editing={isEditingThis ? "true" : undefined}>
                    <span className="sr-only">{label}</span>
                    <TimelineUserRelayedBanner
                      relayed={e.relayedFrom as RelayedFrom | undefined}
                      onOpenConversation={onOpenConversation}
                    />
                    {isEditingThis ? (
                      <>
                        {conversationId && hasUserAttachments && (
                          <MessageAttachments
                            conversationId={conversationId}
                            items={e.attachments!}
                            localPreviews={localPreviews}
                          />
                        )}
                        <UserMessageInlineEditor
                          initialText={item.text}
                          running={!!active}
                          busy={!!editingState.busy || !!rewinding}
                          error={editingState.error}
                          hasAttachments={hasUserAttachments}
                          onCancel={() => {
                            restoreEditFocusRef.current = { itemId: item.id, mode: "cancel" };
                            setEditingState(null);
                          }}
                          onSubmit={async nextText => {
                            setEditingState({ itemId: item.id, busy: true, error: "" });
                            try {
                              const res = await onEditResendLastTurn!(nextText, {
                                expectedRunId: e.run_id ?? undefined,
                                fallbackText: item.text,
                              });
                              if (res?.ok) {
                                restoreEditFocusRef.current = { itemId: item.id, mode: "submit" };
                                setEditingState(null);
                              } else {
                                setEditingState({ itemId: item.id, busy: false, error: res?.error || t("撤回失败") });
                              }
                            } catch (err) {
                              setEditingState({
                                itemId: item.id,
                                busy: false,
                                error: err instanceof Error ? err.message : String(err),
                              });
                            }
                          }}
                        />
                      </>
                    ) : (
                      <>
                        <UserMessageBody
                          text={item.text}
                          conversationId={conversationId}
                          attachments={e.attachments}
                          localPreviews={localPreviews}
                          collapsible={!!(e.relayedFrom as RelayedFrom | undefined)?.conversationId}
                          reducedMotion={minimalMode}
                          expelAt={userExpelAt}
                          handoffSubmittedAt={handoffSubmittedAt}
                        />
                        <TimelineUserActions
                          itemId={item.id}
                          text={item.text}
                          runId={e.run_id ?? undefined}
                          active={active}
                          rewinding={rewinding}
                          canEditResend={canEditResendHere}
                          canRewind={canRewindHere}
                          onStartEdit={() => setEditingState({ itemId: item.id, busy: false, error: "" })}
                          onRewindLastTurn={onRewindLastTurn}
                        />
                      </>
                    )}
                  </div>
                );
              })()
            ) : item.kind === "error" ? (
              <TimelineErrorCard
                item={item}
                modelByRun={modelByRun}
                tokenAnchorByRun={tokenAnchorByRun}
                usageByRun={usageByRun}
              />
            ) : (
              <TimelineAgentMessageCard
                item={item}
                label={label}
                streaming={streaming}
                revealing={revealing}
                settle={settle}
                visibleUntil={bodyLimits.get(item.id)}
                onRevealed={onRevealed}
                onEvidence={onEvidence}
              />
            )}
            {item.streaming &&
              !active &&
              e.run_id === runId &&
              ["failed", "interrupted", "cancelled", "stopped"].includes(runStatus ?? "") && (
                <small>{t("执行已停止，保留已收到的内容。")}</small>
              )}
            {e.act === "say" && e.truncated === true && <small>{t("原记录只保留了部分正文。")}</small>}
            {item.kind !== "error" && item.role !== "user" && e.run_id && tokenAnchorByRun.get(e.run_id) === item.id && (
              <RunPublishedArtifacts
                runId={e.run_id}
                items={publishedArtifactsByRun.get(e.run_id) ?? []}
                replyText={item.text}
              />
            )}
            {item.kind !== "error" && showMessageMeta && (
              <TimelineMessageFooter
                item={item}
                action={action}
                canStartChat={canStartChat}
                canForkHere={canForkHere}
                forkBusy={forkBusy}
                modelByRun={modelByRun}
                tokenAnchorByRun={tokenAnchorByRun}
                usageByRun={usageByRun}
                onForkAt={onForkAt}
                onDiscuss={onDiscuss}
                onEvidence={onEvidence}
              />
            )}
            {!itemOptions?.suppressProgressThought && look.think !== "hide" && item.progressThought?.explanation && (
              <TimelineProgressThoughtDisclosure
                explanation={item.progressThought.explanation}
                open={disclosureOpen(item.progressThought.id, look.think === "expand")}
                onOpenChange={value => setDisclosure(item.progressThought!.id, value, !itemOptions?.insideDrawer)}
              />
            )}
          </>
        )}
      </article>
    );
  }

  const { ownsImportRecovery, renderGroup, renderGroupList, renderProcessRows, renderSegment } =
    createTimelineSegmentRenderers({
      t,
      conversationId,
      scopeVersion,
      active,
      runId,
      activeRunId,
      reducedMotion,
      minimalMode,
      thinkMode: look.think,
      outputMode: look.output,
      importRecovery,
      outcomes,
      starts,
      ends,
      cards,
      waitingRuns,
      subtasksByRun,
      subtaskAnchors,
      conversationCardsByRun,
      conversationCardAnchors,
      preInterjectionSegmentKeys,
      desktopTitlesByTarget,
      actionableDesktopPickerGroupId,
      openBatches,
      setOpenBatches,
      openExplorations,
      setOpenExplorations,
      pinnedTopIds,
      setPinnedTopIds,
      disclosureOpen,
      setDisclosure,
      isLive,
      isAlreadyShown,
      lastActiveRun: lastActiveRun.current,
      foldedRuns: foldedRuns.current,
      workingEndAt: workingEndAt.current,
      interjectionFoldedIds: choreo.interjectionFoldedIds.current,
      choreography: choreo.choreography,
      expelledStepAnchors: choreo.expelledStepAnchors.current,
      conversations,
      onReview,
      onEvidence,
      onSendReply,
      onSubtask,
      onOpenConversation,
      renderItem,
    });

  const tailExecutorSegment =
    !choreo.pendingInterjectsAfterReply &&
    lastSegment &&
    lastSegment.role === "executor" &&
    parentEvent(lastSegment.groups[0].items[0].event) &&
    !!lastSegmentRun &&
    (lastSegment === activeExecutorSegment ||
      (!hasPendingBubble && lastSegmentRun === runId && lastActiveRun.current === lastSegmentRun))
      ? lastSegment
      : undefined;

  const rawLeadingSegments = tailExecutorSegment ? segments.slice(0, -1) : segments;
  const leadingSegments =
    choreo.isHoldingInEye && choreo.choreography
      ? rawLeadingSegments.filter(seg => {
          const first = seg.groups[0]?.items[0];
          if (!first) return true;
          if (
            !seg.role &&
            first.role === "user" &&
            parentEvent(first.event) &&
            first.text === choreo.choreography!.text &&
            typeof first.event.at === "number" &&
            first.event.at * 1000 >= choreo.choreography!.submittedAt - 1000
          ) {
            return false;
          }
          return true;
        })
      : rawLeadingSegments;

  return (
    <AnswerCitations conversationId={conversationId} accessVersion={scopeVersion}>
      <MessageArtifacts conversationId={conversationId} open={onArtifact}>
        <div className="conversation-timeline" data-select-scope="content" tabIndex={-1}>
          <VirtualTimelineList
            items={leadingSegments}
            getItemKey={seg => seg.key}
            renderItem={seg => renderSegment(seg)}
            conversationId={conversationId}
            virtualizeThreshold={virtualizeThreshold}
            stickyToBottom={true}
            streaming={isActiveRun}
            scrollContainerRef={scrollContainerRef}
          />
          <PlanProgressCard conversationId={conversationId} events={events} />
          <TimelineTailRail
            t={t}
            conversationId={conversationId}
            scopeVersion={scopeVersion}
            runId={runId}
            activeRunId={activeRunId}
            effectiveRunId={effectiveRunId}
            lastSegmentRun={lastSegmentRun ?? undefined}
            isActiveRun={isActiveRun}
            isResumedRun={!!mountedRunId.current && effectiveRunId === mountedRunId.current}
            minimalMode={minimalMode}
            reducedMotion={reducedMotion}
            outputMode={look.output}
            awaitingApproval={awaitingApproval}
            awaitingQuestion={awaitingQuestion}
            suppressPreloadStage={suppressPreloadStage}
            pendingMessage={pendingMessage}
            recentSubmission={recentSubmission.current}
            hasPendingBubble={hasPendingBubble}
            isPendingInterjection={isPendingInterjection}
            pendingInterjectsStage={choreo.pendingInterjectsStage}
            pendingInterjectsAfterReply={choreo.pendingInterjectsAfterReply}
            foldStageIntoProcess={foldStageIntoProcess}
            foldStageForInterjection={choreo.foldStageForInterjection}
            hasFormalTailReply={hasFormalTailReply}
            choreography={choreo.choreography}
            choreoPhase={choreo.choreoPhase}
            isIngesting={choreo.isIngesting}
            isDigesting={choreo.isDigesting}
            isHoldingInEye={choreo.isHoldingInEye}
            isExpelling={choreo.isExpelling}
            isIngestPhase={choreo.isIngestPhase}
            justInterjected={choreo.justInterjected}
            interjectionSeq={choreo.interjectionSeq}
            liveAnchor={liveAnchor}
            activeExecutorSegment={activeExecutorSegment}
            tailExecutorSegment={tailExecutorSegment}
            beforeStageGroups={beforeStageGroups}
            stageGroups={stageGroups}
            afterStageGroups={afterStageGroups}
            outcomes={outcomes}
            starts={starts}
            ends={ends}
            waitingRuns={waitingRuns}
            foldedRuns={foldedRuns.current}
            workingEndAt={workingEndAt.current}
            interjectionFoldedIds={choreo.interjectionFoldedIds.current}
            usageByRun={usageByRun}
            subtasksByRun={subtasksByRun}
            subtaskAnchors={subtaskAnchors}
            conversationCardsByRun={conversationCardsByRun}
            conversationCardAnchors={conversationCardAnchors}
            importRecovery={importRecovery}
            conversations={conversations}
            onSubtask={onSubtask}
            onOpenConversation={onOpenConversation}
            isLive={isLive}
            isAlreadyShown={isAlreadyShown}
            isFormalReply={isFormalReply}
            ownsImportRecovery={ownsImportRecovery}
            renderGroup={renderGroup}
            renderGroupList={renderGroupList}
            renderProcessRows={renderProcessRows}
            renderPendingAboveStage={expelAt =>
              pendingMessage ? (
                <PendingMessageBubble
                  key={pendingMessage.id}
                  message={pendingMessage}
                  conversationId={conversationId}
                  localPreviews={localPreviews}
                  expelAt={expelAt}
                />
              ) : null
            }
          />
          {!choreo.isHoldingInEye && hasPendingBubble && !!tailExecutorSegment && !choreo.pendingInterjectsStage && (
            <PendingMessageBubble
              key={pendingMessage.id}
              message={pendingMessage}
              conversationId={conversationId}
              localPreviews={localPreviews}
            />
          )}
          {showFollowups && conversationId && (
            <QueuedFollowups
              key={conversationId}
              owner={conversationId}
              items={visible}
              ownedFollowupId={hasPendingBubble ? pendingMessage?.followupId : undefined}
              ownedFollowupText={hasPendingBubble ? pendingMessage?.text : undefined}
              onFollowupRunId={handleFollowupRunId}
              onReleasePending={handleReleasePendingFollowup}
              onRestoreToDraft={onRestoreFollowup}
              onRewindQueued={onRewindQueued}
              onFailedFollowupsChange={onFailedFollowupsChange}
            />
          )}
        </div>
      </MessageArtifacts>
    </AnswerCitations>
  );
});
