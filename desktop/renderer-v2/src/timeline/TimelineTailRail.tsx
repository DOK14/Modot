// 末尾活体执行轨：封装 SmoothRunStage 进退场门禁、尾段停顿光学眼、插话前排出槽与末尾总结回复槽。
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { ConversationItem } from "../conversationProjection";
import { ConversationSubtasks } from "../ConversationSideTabs";
import type { Conversation, EventRow, SubtaskOverviewItem } from "../generated";
import { ModotLiveAnchor, SmoothRunStage, type LiveAnchorMode } from "../ModotLiveCore";
import type { EyeChoreographyPhase } from "../ModotThinkingEye";
import type { UiTranslator } from "../uiMessages";
import { buildStageExitSnapshot } from "./timelineDerivations";
import {
  completedProcess,
  formatDurationSeconds,
  processDuration,
  STAGE_ENTRANCE_DELAY_MS,
  STAGE_EXIT_FALLBACK_MS,
  TAIL_PROSE_PAUSE_EYE_DELAY_MS,
  type ActiveInterjectionChoreography,
  type CrossConversationCardInfo,
  type PendingUserMessage,
  type RunTokenUsage,
  type StepGroup,
  type TimelineSegment,
} from "./timelineHelpers";
import { CrossConversationCards, ExpelledStepsSlot, TimelineLiveUsageBadge } from "./TimelineStatusCards";
import { ReplyFileContext } from "./TimelineStepCards";
import type { RecentSubmissionRecord } from "./useTimelineChoreography";

export interface TimelineTailRailProps {
  t: UiTranslator;
  conversationId?: string;
  scopeVersion?: string;
  runId?: string;
  activeRunId?: string;
  effectiveRunId?: string;
  lastSegmentRun?: string;
  isActiveRun: boolean;
  isResumedRun: boolean;
  minimalMode: boolean;
  reducedMotion: boolean;
  outputMode: string;
  awaitingApproval?: boolean;
  awaitingQuestion?: boolean;
  suppressPreloadStage: boolean;
  pendingMessage?: PendingUserMessage;
  recentSubmission: RecentSubmissionRecord | null;
  hasPendingBubble: boolean;
  isPendingInterjection: boolean;
  pendingInterjectsStage: boolean;
  pendingInterjectsAfterReply: boolean;
  foldStageIntoProcess: boolean;
  foldStageForInterjection: boolean;
  hasFormalTailReply: boolean;
  choreography: ActiveInterjectionChoreography | null;
  choreoPhase?: EyeChoreographyPhase;
  isIngesting: boolean;
  isDigesting: boolean;
  isHoldingInEye: boolean;
  isExpelling: boolean;
  isIngestPhase: boolean;
  justInterjected: boolean;
  interjectionSeq: number;
  liveAnchor: LiveAnchorMode | null;
  activeExecutorSegment?: TimelineSegment;
  tailExecutorSegment?: TimelineSegment;
  beforeStageGroups: StepGroup[];
  stageGroups: StepGroup[];
  afterStageGroups: StepGroup[];
  outcomes: ReadonlyMap<string, string>;
  starts: ReadonlyMap<string, EventRow>;
  ends: ReadonlyMap<string, EventRow>;
  waitingRuns: ReadonlySet<string>;
  foldedRuns: ReadonlySet<string>;
  workingEndAt: ReadonlyMap<string, number>;
  interjectionFoldedIds: ReadonlySet<string>;
  usageByRun: ReadonlyMap<string, RunTokenUsage>;
  subtasksByRun: ReadonlyMap<string, SubtaskOverviewItem[]>;
  subtaskAnchors: ReadonlyMap<string, string>;
  conversationCardsByRun: ReadonlyMap<string, CrossConversationCardInfo[]>;
  conversationCardAnchors: ReadonlyMap<string, string>;
  importRecovery?: { runId: string; actionId: string; panel: ReactNode };
  conversations?: readonly Conversation[];
  onSubtask?: (task: SubtaskOverviewItem) => void;
  onOpenConversation?: (id: string) => void;
  isLive: (item: ConversationItem) => boolean;
  isAlreadyShown: (item: ConversationItem, value: string) => boolean;
  isFormalReply: (item: ConversationItem) => boolean;
  ownsImportRecovery: (group: StepGroup) => boolean | undefined;
  renderGroup: (group: StepGroup) => ReactNode;
  renderGroupList: (
    groupList: StepGroup[],
    detailsVisible?: boolean,
    withCard?: boolean,
    options?: { compactActive?: boolean },
  ) => ReactNode[];
  renderProcessRows: (
    stepGroups: StepGroup[],
    options: { processKey: string; run?: string | null; duration?: string; foldOnMount: boolean; heading?: string },
  ) => ReactNode[];
  renderPendingAboveStage: (expelAt?: number) => ReactNode;
}

export function TimelineTailRail(props: TimelineTailRailProps) {
  const {
    t,
    conversationId,
    scopeVersion,
    runId,
    activeRunId,
    effectiveRunId,
    lastSegmentRun,
    isActiveRun,
    isResumedRun,
    minimalMode,
    reducedMotion,
    outputMode,
    awaitingApproval,
    awaitingQuestion,
    suppressPreloadStage,
    pendingMessage,
    recentSubmission,
    hasPendingBubble,
    isPendingInterjection,
    pendingInterjectsStage,
    pendingInterjectsAfterReply,
    foldStageIntoProcess,
    foldStageForInterjection,
    hasFormalTailReply,
    choreography,
    choreoPhase,
    isIngesting,
    isDigesting,
    isHoldingInEye,
    isExpelling,
    isIngestPhase,
    justInterjected,
    interjectionSeq,
    liveAnchor,
    activeExecutorSegment,
    tailExecutorSegment,
    beforeStageGroups,
    stageGroups,
    afterStageGroups,
    outcomes,
    starts,
    ends,
    waitingRuns,
    foldedRuns,
    workingEndAt,
    interjectionFoldedIds,
    usageByRun,
    subtasksByRun,
    subtaskAnchors,
    conversationCardsByRun,
    conversationCardAnchors,
    importRecovery,
    conversations,
    onSubtask,
    onOpenConversation,
    isLive,
    isAlreadyShown,
    isFormalReply,
    ownsImportRecovery,
    renderGroup,
    renderGroupList,
    renderProcessRows,
    renderPendingAboveStage,
  } = props;

  const wrapActiveReplyFiles = (content: ReactNode) =>
    conversationId && runId ? (
      <ReplyFileContext conversationId={conversationId} run={runId} revision={scopeVersion}>
        {content}
      </ReplyFileContext>
    ) : (
      content
    );

  const activeDelegated =
    activeExecutorSegment && runId && subtaskAnchors.get(runId) === activeExecutorSegment.key
      ? subtasksByRun.get(runId)
      : undefined;
  const activeCrossCards =
    activeExecutorSegment && runId && conversationCardAnchors.get(runId) === activeExecutorSegment.key
      ? conversationCardsByRun.get(runId)
      : undefined;
  const activeImportRecovery =
    activeExecutorSegment && importRecovery && activeExecutorSegment.groups.some(ownsImportRecovery)
      ? importRecovery.panel
      : null;

  const hasStageTrail =
    !isDigesting &&
    !foldStageIntoProcess &&
    !foldStageForInterjection &&
    !pendingInterjectsAfterReply &&
    stageGroups.length > 0;

  const freshTurnSubmittedAt =
    !minimalMode &&
    !reducedMotion &&
    !choreography &&
    !isPendingInterjection &&
    !hasStageTrail &&
    !isResumedRun
      ? pendingMessage?.submittedAt ??
        (recentSubmission &&
        recentSubmission.mode !== "interrupt_now" &&
        recentSubmission.mode !== "steer" &&
        Date.now() - recentSubmission.submittedAt < 1200
          ? recentSubmission.submittedAt
          : undefined)
      : undefined;
  const [, setEntranceTick] = useState(0);
  const stageEntranceRemainingMs =
    typeof freshTurnSubmittedAt === "number"
      ? Math.max(0, freshTurnSubmittedAt + STAGE_ENTRANCE_DELAY_MS - Date.now())
      : 0;
  const stageEntranceHeld = stageEntranceRemainingMs > 0;
  useEffect(() => {
    if (!stageEntranceHeld) return;
    const id = window.setTimeout(() => setEntranceTick(n => n + 1), stageEntranceRemainingMs + 16);
    return () => window.clearTimeout(id);
  }, [stageEntranceHeld, stageEntranceRemainingMs, freshTurnSubmittedAt]);

  const showActiveStage = !stageEntranceHeld && (hasStageTrail || liveAnchor !== null);
  const activeProcessDuration =
    foldStageIntoProcess && runId ? formatDurationSeconds(starts.get(runId)?.at, workingEndAt.get(runId), t) : undefined;

  const stageLifecycleKey = effectiveRunId || lastSegmentRun || "";
  const lastShownStageKeyRef = useRef<string>("");
  const stageExitDoneKeyRef = useRef<string>("");
  const [, setStageExitEpoch] = useState(0);
  if (showActiveStage && stageLifecycleKey) {
    lastShownStageKeyRef.current = stageLifecycleKey;
    if (stageExitDoneKeyRef.current === stageLifecycleKey) stageExitDoneKeyRef.current = "";
  }
  const stageHoldingReply =
    !minimalMode &&
    !reducedMotion &&
    !showActiveStage &&
    !stageEntranceHeld &&
    !!stageLifecycleKey &&
    lastShownStageKeyRef.current === stageLifecycleKey &&
    stageExitDoneKeyRef.current !== stageLifecycleKey;
  const handleStageExitComplete = useCallback(() => {
    const key = lastShownStageKeyRef.current;
    if (!key || stageExitDoneKeyRef.current === key) return;
    stageExitDoneKeyRef.current = key;
    setStageExitEpoch(n => n + 1);
  }, []);
  useEffect(() => {
    if (!stageHoldingReply) return;
    const id = window.setTimeout(handleStageExitComplete, STAGE_EXIT_FALLBACK_MS);
    return () => window.clearTimeout(id);
  }, [stageHoldingReply, handleStageExitComplete]);

  let tailReplyTextLen = 0;
  let tailReplyStreaming = false;
  if (isActiveRun && hasFormalTailReply) {
    for (const group of afterStageGroups) {
      for (const item of group.items) {
        if (isFormalReply(item)) {
          tailReplyTextLen += item.text?.length ?? 0;
          if (item.streaming) tailReplyStreaming = true;
        }
      }
    }
  }
  const canShowTailPausedEye =
    isActiveRun &&
    hasFormalTailReply &&
    !showActiveStage &&
    !stageHoldingReply &&
    !awaitingApproval &&
    !awaitingQuestion &&
    !pendingInterjectsAfterReply &&
    !choreography &&
    !suppressPreloadStage;
  const tailProseActivityRef = useRef<{ runId: string; len: number; at: number } | null>(null);
  const [, setTailPauseTick] = useState(0);
  if (canShowTailPausedEye) {
    const runKey = effectiveRunId || "";
    const prev = tailProseActivityRef.current;
    if (!prev || prev.runId !== runKey || prev.len !== tailReplyTextLen) {
      tailProseActivityRef.current = { runId: runKey, len: tailReplyTextLen, at: Date.now() };
    }
  } else {
    tailProseActivityRef.current = null;
  }
  const tailProsePauseRemainingMs =
    canShowTailPausedEye && tailProseActivityRef.current
      ? Math.max(0, tailProseActivityRef.current.at + TAIL_PROSE_PAUSE_EYE_DELAY_MS - Date.now())
      : 0;
  useEffect(() => {
    if (!canShowTailPausedEye || tailProsePauseRemainingMs <= 0) return;
    const id = window.setTimeout(() => setTailPauseTick(n => n + 1), tailProsePauseRemainingMs + 24);
    return () => window.clearTimeout(id);
  }, [canShowTailPausedEye, tailProsePauseRemainingMs, tailReplyTextLen, effectiveRunId]);
  const showTailPausedEye = canShowTailPausedEye && tailProsePauseRemainingMs === 0;
  const tailPausedAnchor: LiveAnchorMode | null = showTailPausedEye
    ? {
        kind: "activity",
        activity: {
          eyeMode: tailReplyStreaming ? "thinking" : "waiting",
          title: tailReplyStreaming ? t("正在构思下一步操作…") : t("正在同步并收尾本轮结果…"),
          ticker: tailReplyStreaming
            ? t("正在等待模型继续输出或发起工具调用…")
            : t("正在整理工作区变更与轮次记录…"),
          startedAt: tailProseActivityRef.current?.at ?? Date.now(),
        },
      }
    : null;

  const lastLiveUsageRef = useRef<{ convId: string; usage: RunTokenUsage } | null>(null);
  if (!showActiveStage && !stageHoldingReply && !showTailPausedEye) {
    lastLiveUsageRef.current = null;
  } else if (lastLiveUsageRef.current && lastLiveUsageRef.current.convId !== (conversationId || "")) {
    lastLiveUsageRef.current = null;
  }
  const currentRunUsage =
    effectiveRunId || activeRunId ? usageByRun.get((effectiveRunId || activeRunId)!) : undefined;
  if ((showActiveStage || showTailPausedEye) && currentRunUsage && currentRunUsage.grandTotalTokens > 0) {
    lastLiveUsageRef.current = { convId: conversationId || "", usage: currentRunUsage };
  }
  const displayedLiveUsage =
    currentRunUsage && currentRunUsage.grandTotalTokens > 0
      ? currentRunUsage
      : justInterjected && lastLiveUsageRef.current?.convId === (conversationId || "")
        ? lastLiveUsageRef.current.usage
        : undefined;

  let tailHeadRows: ReactNode[] = [];
  let tailReplyRows: ReactNode[] = [];
  let tailImportRecovery: ReactNode = null;
  let tailDelegated: SubtaskOverviewItem[] | undefined;
  let tailCrossCards: CrossConversationCardInfo[] | undefined;

  if (tailExecutorSegment) {
    if (tailExecutorSegment === activeExecutorSegment) {
      if (beforeStageGroups.length > 0) tailHeadRows.push(...renderGroupList(beforeStageGroups));
      if (foldStageIntoProcess) {
        tailHeadRows.push(
          ...renderProcessRows(stageGroups, {
            processKey: tailExecutorSegment.key + ":process",
            run: runId,
            duration: activeProcessDuration,
            foldOnMount: false,
          }),
        );
      } else if (foldStageForInterjection) {
        const activeFirstId = tailExecutorSegment.groups[0].items[0].id;
        const alreadyFoldedByChoreo = isExpelling || interjectionFoldedIds.has(activeFirstId);
        tailHeadRows.push(
          ...renderProcessRows(stageGroups, {
            processKey: activeFirstId + ":interjection-process",
            run: runId,
            duration: undefined,
            foldOnMount: !alreadyFoldedByChoreo,
            heading: t("插话前步骤"),
          }),
        );
      }
      if (afterStageGroups.length > 0) tailReplyRows.push(...renderGroupList(afterStageGroups));
      tailImportRecovery = activeImportRecovery;
      tailDelegated = activeDelegated;
      tailCrossCards = activeCrossCards;
    } else {
      const seg = tailExecutorSegment;
      const run = lastSegmentRun!;
      const processKey = seg.key + ":process";
      const success = ["success", "completed"].includes(outcomes.get(run) ?? "");
      const processReady =
        success && !waitingRuns.has(run) && run !== activeRunId
          ? completedProcess(
              seg.groups,
              item =>
                !item.streaming &&
                (outputMode !== "type" || reducedMotion || !isLive(item) || isAlreadyShown(item, item.text)),
            )
          : undefined;
      const processAny = !waitingRuns.has(run) && run !== activeRunId ? completedProcess(seg.groups, () => true) : undefined;
      const foldNow = processReady ?? (foldedRuns.has(run) ? processAny : undefined);
      let trailingFormalIdx = -1;
      for (let gi = seg.groups.length - 1; gi >= 0; gi--) {
        if (seg.groups[gi].items.some(isFormalReply)) {
          trailingFormalIdx = gi;
          break;
        }
      }
      if (foldNow) {
        const { start, reply, end } = foldNow;
        const steps = [...seg.groups.slice(start, reply), ...seg.groups.slice(reply + 1, end)];
        const replyAt = seg.groups[reply]?.items[0]?.event.at;
        const duration = processDuration(
          starts.get(run),
          ends.get(run),
          t,
          workingEndAt.get(run) ?? (typeof replyAt === "number" ? replyAt : undefined),
        );
        tailHeadRows = [
          ...seg.groups.slice(0, start).map(group => renderGroup(group)),
          ...renderProcessRows(steps, { processKey, run, duration, foldOnMount: false }),
        ];
        tailReplyRows = [renderGroup(seg.groups[reply]), ...seg.groups.slice(end).map(group => renderGroup(group))];
      } else if (processAny) {
        const { reply, end } = processAny;
        tailHeadRows = renderGroupList(seg.groups.slice(0, reply));
        tailReplyRows = [renderGroup(seg.groups[reply]), ...seg.groups.slice(end).map(group => renderGroup(group))];
      } else if (trailingFormalIdx >= 0) {
        if (trailingFormalIdx > 0) {
          tailHeadRows =
            run !== activeRunId && !waitingRuns.has(run)
              ? renderProcessRows(seg.groups.slice(0, trailingFormalIdx), {
                  processKey,
                  run,
                  duration: undefined,
                  foldOnMount: false,
                })
              : renderGroupList(seg.groups.slice(0, trailingFormalIdx));
        }
        tailReplyRows = seg.groups.slice(trailingFormalIdx).map(group => renderGroup(group));
      } else if (run !== activeRunId && !waitingRuns.has(run)) {
        tailHeadRows = renderProcessRows(seg.groups, { processKey, run, duration: undefined, foldOnMount: false });
      } else {
        tailReplyRows = renderGroupList(seg.groups);
      }
      tailImportRecovery = importRecovery && seg.groups.some(ownsImportRecovery) ? importRecovery.panel : null;
      tailDelegated = subtaskAnchors.get(run) === seg.key ? subtasksByRun.get(run) : undefined;
      tailCrossCards = conversationCardAnchors.get(run) === seg.key ? conversationCardsByRun.get(run) : undefined;
    }
  }

  const stageExitSnapshot = buildStageExitSnapshot(liveAnchor, t);
  const preInterjectionExpelledAt =
    isExpelling && typeof choreography?.expelledAt === "number" ? choreography.expelledAt : undefined;
  const showPreInterjectionRail =
    !isIngestPhase &&
    (pendingInterjectsStage || foldStageForInterjection) &&
    !!tailExecutorSegment &&
    tailHeadRows.length > 0;
  const showPendingAboveStage = !isHoldingInEye && hasPendingBubble && (!tailExecutorSegment || pendingInterjectsStage);
  const holdTailHeadForExit = stageHoldingReply && beforeStageGroups.length === 0;
  const liveUsageBadge = <TimelineLiveUsageBadge usage={displayedLiveUsage} />;

  return (
    <>
      {showPreInterjectionRail && (
        <ExpelledStepsSlot
          className="role-rail"
          railRole="executor"
          preInterjection={true}
          expelledAt={preInterjectionExpelledAt}
          reducedMotion={minimalMode}
        >
          <div className="modot-tail-head" data-tail-head="true">
            {wrapActiveReplyFiles(tailHeadRows)}
          </div>
        </ExpelledStepsSlot>
      )}
      {showPendingAboveStage &&
        renderPendingAboveStage(
          isExpelling && choreography && choreography.token === pendingMessage?.id ? choreography.expelledAt : undefined,
        )}
      <div
        className="role-rail"
        data-rail-role="executor"
        data-live-turn-rail="true"
        data-history-run={activeRunId || lastSegmentRun || undefined}
      >
        {!showPreInterjectionRail && !isIngestPhase && !holdTailHeadForExit && tailExecutorSegment && tailHeadRows.length > 0 && (
          <div className="modot-tail-head" data-tail-head="true">
            {wrapActiveReplyFiles(tailHeadRows)}
          </div>
        )}
        <SmoothRunStage
          visible={showActiveStage}
          hasTrail={hasStageTrail}
          hasAnchor={liveAnchor !== null}
          minimal={minimalMode}
          glideSeq={interjectionSeq}
          interjectionAck={justInterjected}
          interjectionPhase={choreoPhase}
          freshEnter={
            typeof freshTurnSubmittedAt === "number" &&
            Date.now() - freshTurnSubmittedAt < STAGE_ENTRANCE_DELAY_MS + 680
          }
          resumedMount={isResumedRun}
          exitSnapshot={stageExitSnapshot}
          onExitComplete={handleStageExitComplete}
        >
          {hasStageTrail && (
            <div className="modot-run-stage-trail" data-stage-trail-phase={isIngesting ? "ingesting" : undefined}>
              {wrapActiveReplyFiles(renderGroupList(stageGroups, true, true, { compactActive: true }))}
            </div>
          )}
          {liveAnchor && (
            <ModotLiveAnchor
              mode={liveAnchor}
              minimal={minimalMode}
              pulseKey={interjectionSeq}
              choreographyPhase={choreoPhase}
            />
          )}
        </SmoothRunStage>
        {showActiveStage && liveUsageBadge}
        {isIngesting && choreography && (
          <div className="modot-ingest-portal" aria-hidden="true">
            <div className="modot-ingest-bubble" data-interjection-ingest="true">
              {choreography.text}
            </div>
          </div>
        )}
        {!stageHoldingReply &&
          tailExecutorSegment &&
          (tailReplyRows.length > 0 ||
            !!tailImportRecovery ||
            !!(tailDelegated && onSubtask) ||
            !!(tailCrossCards && onOpenConversation)) && (
            <div className="modot-tail-reply" data-tail-reply="true">
              {wrapActiveReplyFiles(tailReplyRows)}
              {tailImportRecovery}
              {tailDelegated && onSubtask && <ConversationSubtasks tasks={tailDelegated} onOpen={onSubtask} />}
              {tailCrossCards && onOpenConversation && (
                <CrossConversationCards
                  cards={tailCrossCards}
                  conversations={conversations}
                  onOpen={onOpenConversation}
                />
              )}
            </div>
          )}
        {tailPausedAnchor && (
          <section className="modot-run-stage" data-modot-run-stage="" data-has-anchor="true">
            <div className="modot-run-stage-inner">
              <ModotLiveAnchor
                mode={tailPausedAnchor}
                minimal={minimalMode}
                pulseKey={interjectionSeq}
                choreographyPhase={choreoPhase}
              />
            </div>
          </section>
        )}
        {tailPausedAnchor && liveUsageBadge}
      </div>
    </>
  );
}
