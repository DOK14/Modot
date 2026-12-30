// 底部 MOSS 活体锚点推导与 480ms 瞬态防抖保持，供 ConversationTimeline 复用。
import { useEffect, useMemo, useRef, useState } from "react";
import { deriveWaitingState } from "../AgentWaitingPresence";
import { parentEvent, type ConversationItem } from "../conversationProjection";
import type { EventRow } from "../generated";
import type { LiveAnchorMode, SmoothStageExitSnapshot } from "../ModotLiveCore";
import { deriveLiveCoreActivity, extractThoughtHeadline } from "../timelineSummaries";
import { isUiMessage, type UiTranslator } from "../uiMessages";
import { buildFrozenSubstantiveActivity, isTransientBridgeAnchor } from "./timelineDerivations";
import {
  itemAlias,
  TRANSIENT_BRIDGE_HOLD_MS,
  type ActiveInterjectionChoreography,
  type PendingUserMessage,
} from "./timelineHelpers";
import { ThoughtBlock } from "./TimelineStepCards";
import type { RecentSubmissionRecord } from "./useTimelineChoreography";

export function useTimelineLiveAnchor({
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
  settled,
  pendingMessage,
  recentSubmission,
  runWaitAnchors,
  hasPriorWorkingSteps,
  hasFormalTailReply,
  liveThoughtItem,
  thinkMode,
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
  choreography,
  isIngestPhase,
  isDigesting,
  digestSnippet,
  justInterjected,
  pendingInterjectsStage,
  pendingInterjectsAfterReply,
}: {
  t: UiTranslator;
  events: EventRow[];
  items: ConversationItem[];
  visible: ConversationItem[];
  effectiveActive: boolean;
  effectiveRunId?: string;
  bridgedStartingRunId?: string;
  runStatus?: string;
  outcomes: ReadonlyMap<string, string>;
  isActiveRun: boolean;
  suppressPreloadStage: boolean;
  awaitingApproval?: boolean;
  awaitingQuestion?: boolean;
  submitting?: boolean;
  settled: boolean;
  pendingMessage?: PendingUserMessage;
  recentSubmission: RecentSubmissionRecord | null;
  runWaitAnchors: ReadonlyMap<string, number>;
  hasPriorWorkingSteps: boolean;
  hasFormalTailReply: boolean;
  liveThoughtItem?: ConversationItem;
  thinkMode: string;
  reducedMotion: boolean;
  headId?: string;
  barrier: number;
  detailOpen: (item: ConversationItem) => boolean;
  candidate: (item: ConversationItem) => string | undefined;
  isNative: (item: ConversationItem) => boolean;
  isLive: (item: ConversationItem) => boolean;
  isAlreadyShown: (item: ConversationItem, value: string) => boolean;
  finish: () => void;
  rememberRevealed: (id: string, text: string, alias?: string) => void;
  setDisclosure: (id: string, open: boolean, pinTop?: boolean) => void;
  choreography: ActiveInterjectionChoreography | null;
  isIngestPhase: boolean;
  isDigesting: boolean;
  digestSnippet: string;
  justInterjected: boolean;
  pendingInterjectsStage: boolean;
  pendingInterjectsAfterReply: boolean;
}): LiveAnchorMode | null {
  const recentPendingRun = !!submitting && !!recentSubmission?.runId && !outcomes.has(recentSubmission.runId);
  const activeRunItems = useMemo(
    () => (isActiveRun ? visible.filter(item => item.event.run_id === effectiveRunId && parentEvent(item.event)) : []),
    [isActiveRun, effectiveRunId, visible],
  );
  const waitingState = suppressPreloadStage
    ? null
    : deriveWaitingState({
        events,
        items: visible,
        active: effectiveActive,
        runId: effectiveRunId,
        runStatus: bridgedStartingRunId ? "running" : runStatus,
        hasOutcome: !!effectiveRunId && outcomes.has(effectiveRunId),
        awaitingApproval,
        awaitingQuestion,
        pendingSubmittedAt: pendingMessage?.submittedAt ?? (recentPendingRun ? recentSubmission?.submittedAt : undefined),
        pendingActive: (!!pendingMessage && !settled) || recentPendingRun,
        anchorStartedAt:
          (effectiveRunId ? runWaitAnchors.get(effectiveRunId) : undefined) ??
          pendingMessage?.submittedAt ??
          (recentPendingRun ? recentSubmission?.submittedAt : undefined),
      });
  const liveCoreActivity = useMemo(() => {
    if (!isActiveRun || awaitingApproval || awaitingQuestion || waitingState || liveThoughtItem || hasFormalTailReply) {
      return null;
    }
    return deriveLiveCoreActivity(activeRunItems, t, runWaitAnchors.get(effectiveRunId!), {
      holdProvisionalPrelude: hasPriorWorkingSteps,
    });
  }, [
    isActiveRun,
    awaitingApproval,
    awaitingQuestion,
    waitingState,
    liveThoughtItem,
    hasFormalTailReply,
    activeRunItems,
    t,
    effectiveRunId,
    runWaitAnchors,
    hasPriorWorkingSteps,
  ]);

  const thoughtStartAnchorsRef = useRef(new Map<string, number>());
  const bridgeAnchorRef = useRef<{ runKey: string; startedAt: number } | null>(null);
  const lastSubstantiveAnchorRef = useRef<{
    runId: string;
    frozenActivity: { eyeMode: SmoothStageExitSnapshot["eyeMode"]; title: string; ticker?: string; startedAt: number };
    heldAt: number;
  } | null>(null);
  const [, setBridgeTick] = useState(0);

  let isFallbackBridgeAnchor = false;
  const rawLiveAnchor: LiveAnchorMode | null = (() => {
    if (suppressPreloadStage) return null;
    if (isIngestPhase && (choreography || pendingMessage)) {
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title: t("正在接收插话…"),
          startedAt: choreography?.submittedAt ?? pendingMessage?.submittedAt ?? Date.now(),
        },
      };
    }
    if (isDigesting && choreography) {
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title: choreography.mode === "steer" ? t("正在消化插话，本步后调整…") : t("正在消化插话…"),
          ticker: digestSnippet ? `「${digestSnippet}」` : undefined,
          startedAt: choreography.submittedAt,
        },
      };
    }
    if (waitingState && waitingState.phase === "stopping" && (!hasFormalTailReply || pendingInterjectsAfterReply)) {
      return { kind: "waiting", waiting: justInterjected ? { ...waitingState, interjected: true } : waitingState };
    }
    if ((pendingInterjectsStage || pendingInterjectsAfterReply) && !awaitingApproval && !awaitingQuestion) {
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title:
            pendingMessage?.mode === "steer"
              ? t("已收到插话，当前步骤完成后立即调整…")
              : t("已收到插话，正在结合调整…"),
          startedAt: pendingMessage?.submittedAt ?? Date.now(),
        },
      };
    }
    if (liveThoughtItem && !awaitingApproval && !awaitingQuestion && !hasFormalTailReply) {
      const thought = liveThoughtItem;
      const open = detailOpen(thought);
      const legacyRevealing = thought.id === headId;
      const text = candidate(thought);
      const nativeRevealing =
        !reducedMotion && isNative(thought) && isLive(thought) && !!text && !isAlreadyShown(thought, text);
      const revealing = legacyRevealing || nativeRevealing;
      const settle =
        revealing && (!thought.pendingExplanation && !thought.streaming || (legacyRevealing && barrier < items.length - 1));
      const onRevealed = legacyRevealing
        ? finish
        : nativeRevealing && text
          ? () => rememberRevealed(thought.id, text, itemAlias(thought))
          : undefined;
      const baseLabel =
        thought.text === "梳理当前步骤" ? t("思考详情") : isUiMessage(thought.text) ? t(thought.text) : thought.text;
      const titleAttr = extractThoughtHeadline(thought.explanation, { live: true, maxChars: 64 }) || baseLabel;
      let startedAt = thoughtStartAnchorsRef.current.get(thought.id);
      if (startedAt === undefined) {
        startedAt = typeof thought.event.at === "number" ? Math.round(thought.event.at * 1000) : Date.now();
        thoughtStartAnchorsRef.current.set(thought.id, startedAt);
        while (thoughtStartAnchorsRef.current.size > 64) {
          const oldest = thoughtStartAnchorsRef.current.keys().next().value;
          if (oldest !== undefined) thoughtStartAnchorsRef.current.delete(oldest);
          else break;
        }
      }
      return {
        kind: "thought",
        item: thought,
        baseLabel,
        titleAttr,
        open,
        startedAt,
        onToggle: next => {
          if (next === open) return;
          setDisclosure(thought.id, next, true);
          if (thought.explanation) rememberRevealed(thought.id, thought.explanation, itemAlias(thought));
        },
        renderBody: showThought =>
          showThought && thought.explanation && thinkMode !== "hide" ? (
            <ThoughtBlock
              text={thought.explanation}
              revealing={revealing}
              streaming={!!thought.pendingExplanation}
              settle={settle}
              onRevealed={onRevealed}
            />
          ) : null,
      };
    }
    if (waitingState && (!hasFormalTailReply || pendingInterjectsAfterReply)) {
      return { kind: "waiting", waiting: justInterjected ? { ...waitingState, interjected: true } : waitingState };
    }
    if (liveCoreActivity) return { kind: "activity", activity: liveCoreActivity };
    if (isActiveRun && !awaitingApproval && !awaitingQuestion && !hasFormalTailReply) {
      isFallbackBridgeAnchor = true;
      const bridgeKey = `${effectiveRunId || ""}:bridge`;
      if (!bridgeAnchorRef.current || bridgeAnchorRef.current.runKey !== bridgeKey) {
        bridgeAnchorRef.current = { runKey: bridgeKey, startedAt: Date.now() };
      }
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title: justInterjected
            ? t("已收到插话，正在结合调整…")
            : thinkMode === "hide"
              ? t("正在执行本轮任务…")
              : t("正在衔接下一步操作…"),
          startedAt: bridgeAnchorRef.current.startedAt,
        },
      };
    }
    return null;
  })();

  if (!isFallbackBridgeAnchor) bridgeAnchorRef.current = null;
  const isTransientBridge = isTransientBridgeAnchor(rawLiveAnchor, isFallbackBridgeAnchor, t);
  if (rawLiveAnchor && !isTransientBridge) {
    lastSubstantiveAnchorRef.current = {
      runId: effectiveRunId || "",
      frozenActivity: buildFrozenSubstantiveActivity(rawLiveAnchor, t),
      heldAt: Date.now(),
    };
  } else if (!rawLiveAnchor && !isActiveRun) {
    lastSubstantiveAnchorRef.current = null;
  }

  const heldSubstantive =
    isTransientBridge &&
    lastSubstantiveAnchorRef.current &&
    lastSubstantiveAnchorRef.current.runId === (effectiveRunId || "")
      ? lastSubstantiveAnchorRef.current
      : null;
  const bridgeHoldRemainingMs = heldSubstantive
    ? Math.max(0, heldSubstantive.heldAt + TRANSIENT_BRIDGE_HOLD_MS - Date.now())
    : 0;
  const holdingTransientBridge = bridgeHoldRemainingMs > 0;
  useEffect(() => {
    if (!holdingTransientBridge) return;
    const id = window.setTimeout(() => setBridgeTick(n => n + 1), bridgeHoldRemainingMs + 20);
    return () => window.clearTimeout(id);
  }, [holdingTransientBridge, bridgeHoldRemainingMs, heldSubstantive?.heldAt]);

  return holdingTransientBridge && heldSubstantive
    ? { kind: "activity", activity: heldSubstantive.frozenActivity }
    : rawLiveAnchor;
}
