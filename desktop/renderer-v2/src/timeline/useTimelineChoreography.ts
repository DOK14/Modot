// 运行中插话三拍活体编排（吞入 ingesting -> 消化 digesting -> 排出 expelling）与前序步骤收拢追踪。
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { parentEvent, type ConversationItem } from "../conversationProjection";
import type { RunningSendMode } from "../useComposerRequests";
import { isStageWorkingGroup } from "./timelineDerivations";
import {
  DIGEST_BEAT_MS,
  EXPEL_TOTAL_MS,
  INGEST_BEAT_MS,
  type ActiveInterjectionChoreography,
  type PendingUserMessage,
  type StepGroup,
  type TimelineSegment,
  type TimelineSessionCache,
} from "./timelineHelpers";

export interface RecentSubmissionRecord {
  id: string;
  text: string;
  runId?: string;
  mode?: RunningSendMode;
  submittedAt: number;
}

export function useTimelineChoreography({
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
  stageGroups,
  segments,
  lastSegment,
  preInterjectionSegmentKeys,
  visible,
  bridgedStartingRunId,
  recentSubmission,
}: {
  conversationId?: string;
  sessionCache: TimelineSessionCache | null;
  minimalMode: boolean;
  isActiveRun: boolean;
  effectiveRunId?: string;
  activeRunId?: string;
  awaitingApproval?: boolean;
  awaitingQuestion?: boolean;
  isPendingInterjection: boolean;
  pendingMessage?: PendingUserMessage;
  activeExecutorSegment?: TimelineSegment;
  hasFormalTailReply: boolean;
  stageGroups: StepGroup[];
  segments: TimelineSegment[];
  lastSegment?: TimelineSegment;
  preInterjectionSegmentKeys: ReadonlySet<string>;
  visible: ConversationItem[];
  bridgedStartingRunId?: string;
  recentSubmission: RecentSubmissionRecord | null;
}) {
  const interjectionFoldedIds = useRef(sessionCache?.interjectionFoldedIds ?? new Set<string>());
  const seenInterjectionTokens = useRef(new Set<string>());
  const interjectionSeqRef = useRef(0);
  const [choreography, setChoreography] = useState<ActiveInterjectionChoreography | null>(null);
  const startedChoreographies = useRef(sessionCache?.startedChoreographies ?? new Set<string>());
  const choreographyTimers = useRef<number[]>([]);
  const expelledStepAnchors = useRef(new Map<string, number>());
  const expelledBubbleAnchors = useRef(new Map<string, { text: string; submittedAt: number; expelledAt: number }>());

  const clearChoreographyTimers = useCallback(() => {
    for (const id of choreographyTimers.current) window.clearTimeout(id);
    choreographyTimers.current = [];
  }, []);
  useEffect(() => clearChoreographyTimers, [clearChoreographyTimers]);
  useEffect(() => {
    clearChoreographyTimers();
    setChoreography(null);
  }, [conversationId, clearChoreographyTimers]);

  const pendingInterjectsStage = isPendingInterjection && !!activeExecutorSegment && !hasFormalTailReply;
  const pendingInterjectsAfterReply = isPendingInterjection && !!activeExecutorSegment && hasFormalTailReply;

  const isMidRunInterjectionAtTail =
    isActiveRun &&
    !!lastSegment &&
    !lastSegment.role &&
    lastSegment.groups[0]?.items[0]?.role === "user" &&
    parentEvent(lastSegment.groups[0].items[0].event) &&
    lastSegment.groups[0].items[0].event.run_id === effectiveRunId &&
    segments.some(
      seg =>
        seg !== lastSegment &&
        seg.role === "executor" &&
        parentEvent(seg.groups[0].items[0].event) &&
        seg.groups[0].items[0].event.run_id === effectiveRunId,
    );

  const isPostInterjectionNewRunAtTail = (() => {
    if (!isActiveRun || !!activeExecutorSegment || !lastSegment || !!lastSegment.role) return false;
    const userItem = lastSegment.groups[0]?.items[0];
    if (!userItem || userItem.role !== "user" || !parentEvent(userItem.event) || userItem.event.run_id !== effectiveRunId) {
      return false;
    }
    if (!recentSubmission || (recentSubmission.mode !== "interrupt_now" && recentSubmission.mode !== "steer")) {
      return false;
    }
    return (
      recentSubmission.runId === effectiveRunId ||
      (userItem.text === recentSubmission.text &&
        typeof userItem.event.at === "number" &&
        userItem.event.at * 1000 >= recentSubmission.submittedAt - 15_000)
    );
  })();

  const canStartChoreography =
    !minimalMode &&
    isPendingInterjection &&
    !!pendingMessage &&
    isActiveRun &&
    !awaitingApproval &&
    !awaitingQuestion &&
    !startedChoreographies.current.has(pendingMessage.id);

  useLayoutEffect(() => {
    if (!canStartChoreography || !pendingMessage) return;
    const token = pendingMessage.id;
    startedChoreographies.current.add(token);
    const feedEl = typeof document !== "undefined" ? document.getElementById("feed") : null;
    if (feedEl && feedEl.scrollHeight - feedEl.clientHeight - feedEl.scrollTop > 160) return;
    const mode = pendingMessage.mode === "steer" ? "steer" : "interrupt_now";
    const preFirstItemId = !hasFormalTailReply ? activeExecutorSegment?.groups[0]?.items[0]?.id : undefined;
    clearChoreographyTimers();
    setChoreography({
      token,
      phase: "ingesting",
      text: pendingMessage.text,
      mode,
      submittedAt: pendingMessage.submittedAt,
      originRunId: effectiveRunId,
      preFirstItemId,
    });
    const t1 = window.setTimeout(() => {
      setChoreography(curr => (curr?.token === token ? { ...curr, phase: "digesting" } : curr));
    }, INGEST_BEAT_MS);
    const t2 = window.setTimeout(() => {
      const now = Date.now();
      if (preFirstItemId) expelledStepAnchors.current.set(preFirstItemId, now);
      expelledBubbleAnchors.current.set(token, {
        text: pendingMessage.text,
        submittedAt: pendingMessage.submittedAt,
        expelledAt: now,
      });
      setChoreography(curr => (curr?.token === token ? { ...curr, phase: "expelling", expelledAt: now } : curr));
    }, INGEST_BEAT_MS + DIGEST_BEAT_MS);
    const t3 = window.setTimeout(() => {
      setChoreography(curr => (curr?.token === token ? null : curr));
    }, INGEST_BEAT_MS + DIGEST_BEAT_MS + EXPEL_TOTAL_MS);
    choreographyTimers.current = [t1, t2, t3];
  }, [canStartChoreography, pendingMessage, hasFormalTailReply, activeExecutorSegment, effectiveRunId, clearChoreographyTimers]);

  useEffect(() => {
    if (!choreography) return;
    const newRunHasReply = hasFormalTailReply && !!effectiveRunId && effectiveRunId !== choreography.originRunId;
    const hasPublishedChoreoUser = visible.some(
      item =>
        item.role === "user" &&
        parentEvent(item.event) &&
        item.text === choreography.text &&
        typeof item.event.at === "number" &&
        item.event.at * 1000 >= choreography.submittedAt - 1000,
    );
    const pendingStillOwned = pendingMessage?.id === choreography.token;
    if (newRunHasReply || (!pendingStillOwned && !hasPublishedChoreoUser && !bridgedStartingRunId)) {
      clearChoreographyTimers();
      setChoreography(null);
    }
  }, [choreography, hasFormalTailReply, effectiveRunId, visible, pendingMessage?.id, bridgedStartingRunId, clearChoreographyTimers]);

  const choreoPhase = choreography?.phase;
  const isIngesting = choreoPhase === "ingesting";
  const isDigesting = choreoPhase === "digesting";
  const isHoldingInEye = isIngesting || isDigesting || canStartChoreography;
  const isExpelling = choreoPhase === "expelling";
  const isIngestPhase = isIngesting || canStartChoreography;
  const justInterjected =
    !!choreography || isPendingInterjection || isMidRunInterjectionAtTail || isPostInterjectionNewRunAtTail;

  const interjectionToken = (() => {
    if (canStartChoreography) return null;
    if (choreography) return isExpelling ? `expel:${choreography.token}` : null;
    if (isPendingInterjection && pendingMessage) {
      return startedChoreographies.current.has(pendingMessage.id) ? null : `pending:${pendingMessage.id}`;
    }
    if (isMidRunInterjectionAtTail && lastSegment) {
      const userItem = lastSegment.groups[0].items[0];
      if (
        recentSubmission &&
        (seenInterjectionTokens.current.has(`pending:${recentSubmission.id}`) ||
          seenInterjectionTokens.current.has(`expel:${recentSubmission.id}`)) &&
        (recentSubmission.runId === userItem.event.run_id ||
          (userItem.text === recentSubmission.text &&
            typeof userItem.event.at === "number" &&
            userItem.event.at * 1000 >= recentSubmission.submittedAt - 15_000))
      ) {
        return seenInterjectionTokens.current.has(`expel:${recentSubmission.id}`)
          ? `expel:${recentSubmission.id}`
          : `pending:${recentSubmission.id}`;
      }
      return `seg:${userItem.id}`;
    }
    return null;
  })();
  if (interjectionToken && !seenInterjectionTokens.current.has(interjectionToken)) {
    seenInterjectionTokens.current.add(interjectionToken);
    interjectionSeqRef.current += 1;
  }
  const interjectionSeq = interjectionSeqRef.current;

  const foldStageForInterjection =
    !isIngestPhase &&
    (pendingInterjectsStage ||
      ((isDigesting || isExpelling) &&
        !!activeExecutorSegment &&
        activeExecutorSegment.groups[0]?.items[0]?.id === choreography?.preFirstItemId)) &&
    !awaitingApproval &&
    !awaitingQuestion &&
    stageGroups.length > 0;

  const foldedPreInterjectionKey = (() => {
    const ids: string[] = [];
    for (const seg of segments) {
      if (!preInterjectionSegmentKeys.has(seg.key)) continue;
      const first = seg.groups[0]?.items[0];
      if (!first || seg.role !== "executor" || !parentEvent(first.event) || first.event.run_id !== activeRunId) continue;
      if (seg.groups.some(isStageWorkingGroup)) ids.push(first.id);
    }
    if ((foldStageForInterjection || isExpelling) && activeExecutorSegment) {
      const firstId = activeExecutorSegment.groups[0]?.items[0]?.id;
      if (firstId) ids.push(firstId);
    }
    return ids.join("\0");
  })();
  useLayoutEffect(() => {
    if (!foldedPreInterjectionKey) return;
    for (const id of foldedPreInterjectionKey.split("\0")) {
      if (id) interjectionFoldedIds.current.add(id);
    }
  }, [foldedPreInterjectionKey]);

  const digestSnippet = choreography
    ? (
        choreography.text.replace(/\s+/g, " ").trim() ||
        pendingMessage?.attachments?.[0]?.name ||
        pendingMessage?.localFiles?.[0]?.file.name ||
        ""
      ).slice(0, 48)
    : "";

  return {
    choreography,
    choreoPhase,
    isIngesting,
    isDigesting,
    isHoldingInEye,
    isExpelling,
    isIngestPhase,
    justInterjected,
    interjectionSeq,
    pendingInterjectsStage,
    pendingInterjectsAfterReply,
    foldStageForInterjection,
    digestSnippet,
    interjectionFoldedIds,
    expelledStepAnchors,
    expelledBubbleAnchors,
  };
}
