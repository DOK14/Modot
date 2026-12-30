// 分组、探索轨迹、单轮折叠器与轮次分段渲染器工厂，供 ConversationTimeline 复用。
import { Fragment, type Dispatch, type ReactNode, type SetStateAction } from "react";
import { parentEvent, type ConversationItem } from "../conversationProjection";
import { ConversationSubtasks } from "../ConversationSideTabs";
import { DesktopReceiptCard, hasInteractiveDesktopCard, isPureDesktopBatch } from "../DesktopActivityCards";
import type { Conversation, EventRow, SubtaskOverviewItem } from "../generated";
import type { ReviewLocation } from "../InlineCodeChanges";
import { RunChangeCard } from "../RunChanges";
import {
  isProvisionalPreludeMessage,
  partitionActiveStageTrail,
  partitionExplorationTrail,
} from "../timelineSummaries";
import type { UiTranslator } from "../uiMessages";
import {
  isOrphanGeneratedFallback,
  isProvisionalStageMessage,
  isStageWorkingGroup,
  isTransientToolPrepareGroup,
} from "./timelineDerivations";
import {
  TimelineExplorationTrailCard,
  TimelineProcessFoldoutCard,
  TimelineToolBatchCard,
} from "./TimelineGroupViews";
import {
  completedProcess,
  EXPEL_STEPS_MS,
  processDuration,
  type ActiveInterjectionChoreography,
  type CrossConversationCardInfo,
  type StepGroup,
  type TimelineSegment,
} from "./timelineHelpers";
import { CrossConversationCards, ExpelledStepsSlot } from "./TimelineStatusCards";
import { ReplyFileContext } from "./TimelineStepCards";

export interface SegmentRendererContext {
  t: UiTranslator;
  conversationId?: string;
  scopeVersion?: string;
  active?: boolean;
  runId?: string;
  activeRunId?: string;
  reducedMotion: boolean;
  minimalMode: boolean;
  thinkMode: string;
  outputMode: string;
  importRecovery?: { runId: string; actionId: string; panel: ReactNode };
  outcomes: ReadonlyMap<string, string>;
  starts: ReadonlyMap<string, EventRow>;
  ends: ReadonlyMap<string, EventRow>;
  cards: ReadonlyMap<string, string>;
  waitingRuns: ReadonlySet<string>;
  subtasksByRun: ReadonlyMap<string, SubtaskOverviewItem[]>;
  subtaskAnchors: ReadonlyMap<string, string>;
  conversationCardsByRun: ReadonlyMap<string, CrossConversationCardInfo[]>;
  conversationCardAnchors: ReadonlyMap<string, string>;
  preInterjectionSegmentKeys: ReadonlySet<string>;
  desktopTitlesByTarget: ReadonlyMap<string, string>;
  actionableDesktopPickerGroupId?: string;
  openBatches: ReadonlySet<string>;
  setOpenBatches: Dispatch<SetStateAction<Set<string>>>;
  openExplorations: ReadonlySet<string>;
  setOpenExplorations: Dispatch<SetStateAction<Set<string>>>;
  pinnedTopIds: ReadonlySet<string>;
  setPinnedTopIds: Dispatch<SetStateAction<Set<string>>>;
  disclosureOpen: (id: string, defaultOpen: boolean) => boolean;
  setDisclosure: (id: string, open: boolean, pinTop?: boolean) => void;
  isLive: (item: ConversationItem) => boolean;
  isAlreadyShown: (item: ConversationItem, value: string) => boolean;
  lastActiveRun?: string;
  foldedRuns: ReadonlySet<string>;
  workingEndAt: ReadonlyMap<string, number>;
  interjectionFoldedIds: ReadonlySet<string>;
  choreography: ActiveInterjectionChoreography | null;
  expelledStepAnchors: ReadonlyMap<string, number>;
  conversations?: readonly Conversation[];
  onReview?: (location: ReviewLocation) => void;
  onEvidence: (actionId: string | null, runId?: string) => void;
  onSendReply?: (text: string) => void;
  onSubtask?: (task: SubtaskOverviewItem) => void;
  onOpenConversation?: (id: string) => void;
  renderItem: (
    item: ConversationItem,
    detailsVisible?: boolean,
    itemOptions?: { suppressProgressThought?: boolean; insideDrawer?: boolean },
  ) => ReactNode;
}

export function createTimelineSegmentRenderers(ctx: SegmentRendererContext) {
  const {
    t,
    conversationId,
    scopeVersion,
    active,
    runId,
    activeRunId,
    reducedMotion,
    minimalMode,
    thinkMode,
    outputMode,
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
    lastActiveRun,
    foldedRuns,
    workingEndAt,
    interjectionFoldedIds,
    choreography,
    expelledStepAnchors,
    conversations,
    onReview,
    onEvidence,
    onSendReply,
    onSubtask,
    onOpenConversation,
    renderItem,
  } = ctx;

  function ownsImportRecovery(group: StepGroup) {
    return (
      importRecovery &&
      group.items.some(
        ({ event }) =>
          event.run_id === importRecovery.runId &&
          event.action_id === importRecovery.actionId &&
          event.tool === "import_private_repository" &&
          event.state === "failed" &&
          parentEvent(event),
      )
    );
  }

  function renderCard(group: StepGroup) {
    const run = cards.get(group.items[0].id);
    return run && conversationId && onReview ? (
      <RunChangeCard
        key={run}
        conversationId={conversationId}
        runId={run}
        status={outcomes.get(run)!}
        accessVersion={scopeVersion}
        onReview={onReview}
      />
    ) : null;
  }

  function renderGroup(
    group: StepGroup,
    detailsVisible = true,
    withCard = true,
    groupOptions?: { foldedProgressThoughtOwners?: ReadonlySet<string>; insideDrawer?: boolean },
  ) {
    const first = group.items[0];
    const card = withCard ? renderCard(group) : null;
    const itemOpts = (item: ConversationItem) => ({
      suppressProgressThought: !!groupOptions?.foldedProgressThoughtOwners?.has(item.id),
      insideDrawer: groupOptions?.insideDrawer,
    });
    if (isPureDesktopBatch(group.items)) {
      return (
        <Fragment key={group.id}>
          <DesktopReceiptCard
            items={group.items}
            conversationId={conversationId}
            active={!!active && first.event.run_id === runId}
            pickerActionable={!groupOptions?.insideDrawer && group.id === actionableDesktopPickerGroupId}
            targetTitles={desktopTitlesByTarget}
            renderThought={item => renderItem(item, detailsVisible, itemOpts(item))}
            onEvidence={onEvidence}
            onSendReply={onSendReply}
          />
          {card}
        </Fragment>
      );
    }
    if (!group.batch) {
      return (
        <Fragment key={first.id}>
          {renderItem(first, detailsVisible, itemOpts(first))}
          {card}
        </Fragment>
      );
    }
    const calls = group.items.filter(item => item.kind === "activity");
    if (calls.length <= 1) {
      const only = calls[0] ?? first;
      return (
        <Fragment key={group.id}>
          {renderItem(only, detailsVisible, itemOpts(only))}
          {card}
        </Fragment>
      );
    }
    return (
      <TimelineToolBatchCard
        key={group.id}
        group={group}
        calls={calls}
        open={openBatches.has(group.id)}
        live={isLive(first)}
        activeInRun={!!active && first.event.run_id === runId}
        detailsVisible={detailsVisible}
        insideDrawer={groupOptions?.insideDrawer}
        card={card}
        onOpenChange={expanded => {
          setOpenBatches(old => {
            const next = new Set(old);
            if (expanded) next.add(group.id);
            else next.delete(group.id);
            return next;
          });
          if (!groupOptions?.insideDrawer || !expanded) {
            setPinnedTopIds(old => {
              const has = old.has(group.id);
              if (expanded && !groupOptions?.insideDrawer && !has) return new Set(old).add(group.id);
              if (!expanded && has) {
                const next = new Set(old);
                next.delete(group.id);
                return next;
              }
              return old;
            });
          }
        }}
        renderCallItem={(item, visibleNow, opts) => renderItem(item, visibleNow, opts)}
      />
    );
  }

  function renderGroupList(
    groupList: StepGroup[],
    detailsVisible = true,
    withCard = true,
    options?: { compactActive?: boolean },
  ) {
    const activeStagePartition = options?.compactActive
      ? partitionActiveStageTrail(groupList, {
          maxVisibleActions: 2,
          expandAllThoughts: thinkMode === "expand",
          keepOpenIds: pinnedTopIds,
          actionablePickerGroupId: actionableDesktopPickerGroupId,
        })
      : null;
    const entries = activeStagePartition
      ? activeStagePartition.entries
      : partitionExplorationTrail(groupList, {
          allowThoughtFold: thinkMode !== "expand",
          keepRecent: 3,
          minFoldCount: 2,
        });
    const foldedProgressThoughtOwners = activeStagePartition?.foldedProgressThoughtOwners;
    return entries.map(entry => {
      if (entry.kind === "group") {
        return renderGroup(entry.group, detailsVisible, withCard, { foldedProgressThoughtOwners });
      }
      const readingInner = entry.groups.some(
        group => openBatches.has(group.id) || group.items.some(item => disclosureOpen(item.id, false)),
      );
      return (
        <TimelineExplorationTrailCard
          key={entry.id}
          entryId={entry.id}
          groups={entry.groups}
          open={openExplorations.has(entry.id) || readingInner}
          detailsVisible={detailsVisible}
          compactActive={options?.compactActive}
          withCard={withCard}
          onOpenChange={expanded => {
            setOpenExplorations(old => {
              const next = new Set(old);
              if (expanded) next.add(entry.id);
              else next.delete(entry.id);
              return next;
            });
          }}
          renderGroupItem={(group, visibleNow) => renderGroup(group, visibleNow, false, { insideDrawer: true })}
          renderCard={renderCard}
        />
      );
    });
  }

  function renderProcess(
    steps: StepGroup[],
    id: string,
    run: string | null | undefined,
    duration?: string,
    shouldFoldOnMount = false,
    customHeading?: string,
  ) {
    const cleanSteps = steps.filter(group => !isTransientToolPrepareGroup(group));
    if (!cleanSteps.length) return null;
    const readingStep = cleanSteps.some(
      group => openBatches.has(group.id) || group.items.some(item => disclosureOpen(item.id, false)),
    );
    const open = disclosureOpen(id, thinkMode === "expand" || readingStep);
    return (
      <TimelineProcessFoldoutCard
        key={id}
        id={id}
        cleanSteps={cleanSteps}
        run={run}
        duration={duration}
        open={open}
        shouldFoldOnMount={shouldFoldOnMount}
        customHeading={customHeading}
        onOpenChange={value => setDisclosure(id, value)}
        renderSteps={s => renderGroupList(s, true, false)}
        renderCard={renderCard}
      />
    );
  }

  function renderProcessRows(
    stepGroups: StepGroup[],
    options: { processKey: string; run?: string | null; duration?: string; foldOnMount: boolean; heading?: string },
  ) {
    const blocks: { steps: StepGroup[]; following?: StepGroup }[] = [];
    let steps: StepGroup[] = [];
    for (const group of stepGroups) {
      const canFold =
        !hasInteractiveDesktopCard(group.items) &&
        group.items.every(
          item =>
            (item.kind === "activity" || item.event.toolPrelude === true || item.event.toolPreludeFallback === true) &&
            item.event.state !== "waiting_approval" &&
            !(item.event.tool === "run_project_shell" && item.event.backgroundPending === true && item.event.state === "running"),
        );
      if (canFold) steps.push(group);
      else {
        blocks.push({ steps, following: group });
        steps = [];
      }
    }
    if (steps.length) blocks.push({ steps });
    const foldedBlocks = blocks.filter(block => block.steps.length);
    const lastSteps = foldedBlocks.at(-1);
    const duration = foldedBlocks.length === 1 ? options.duration : undefined;
    const rows: ReactNode[] = [];
    for (const block of blocks) {
      if (block.steps.length) {
        const id = block === lastSteps ? options.processKey : options.processKey + ":" + block.following!.id;
        rows.push(renderProcess(block.steps, id, options.run, duration, options.foldOnMount, options.heading));
      }
      if (block.following) rows.push(renderGroup(block.following));
    }
    return rows;
  }

  function renderSegment(segment: TimelineSegment) {
    const first = segment.groups[0].items[0];
    if (!segment.role) return renderGroup(segment.groups[0]);
    const run = first.event.run_id;
    const success = !!run && ["success", "completed"].includes(outcomes.get(run) ?? "");
    const process =
      success &&
      !waitingRuns.has(run!) &&
      !(active && run === runId) &&
      run !== activeRunId &&
      first.role === "executor" &&
      parentEvent(first.event)
        ? completedProcess(
            segment.groups,
            item => !item.streaming && (outputMode !== "type" || reducedMotion || !isLive(item) || isAlreadyShown(item, item.text)),
          )
        : undefined;
    const processKey = segment.key + ":process";
    const foldOnComplete = !!run && run === runId && lastActiveRun === run && !foldedRuns.has(run);
    let rows: ReactNode[];
    if (process) {
      const { start, reply, end } = process;
      const steps = [...segment.groups.slice(start, reply), ...segment.groups.slice(reply + 1, end)];
      const replyAt = segment.groups[reply]?.items[0]?.event.at;
      const duration = run
        ? processDuration(
            starts.get(run),
            ends.get(run),
            t,
            workingEndAt.get(run) ?? (typeof replyAt === "number" ? replyAt : undefined),
          )
        : undefined;
      rows = [
        ...segment.groups.slice(0, start).map(group => renderGroup(group)),
        ...renderProcessRows(steps, { processKey, run, duration, foldOnMount: foldOnComplete }),
        renderGroup(segment.groups[reply]),
        ...segment.groups.slice(end).map(group => renderGroup(group)),
      ];
    } else if (
      run &&
      segment.role === "executor" &&
      parentEvent(first.event) &&
      !(active && (!runId || run === runId)) &&
      run !== activeRunId &&
      !waitingRuns.has(run)
    ) {
      const wasInterjectionFolded = interjectionFoldedIds.has(first.id);
      rows = renderProcessRows(segment.groups, {
        processKey: wasInterjectionFolded ? first.id + ":interjection-process" : processKey,
        run,
        duration: undefined,
        foldOnMount: wasInterjectionFolded ? false : foldOnComplete,
        heading: wasInterjectionFolded ? t("插话前步骤") : undefined,
      });
    } else if (run && segment.role === "executor" && parentEvent(first.event) && run === activeRunId) {
      const segGroups = segment.groups;
      const hasWorking = segGroups.some(isStageWorkingGroup);
      const belongs = (group: StepGroup) => isStageWorkingGroup(group) || (hasWorking && isProvisionalStageMessage(group));
      let tailStart = segGroups.length;
      while (tailStart > 0 && !belongs(segGroups[tailStart - 1])) tailStart--;
      let stageStart = tailStart;
      while (stageStart > 0 && belongs(segGroups[stageStart - 1])) stageStart--;
      const before = segGroups.slice(0, stageStart);
      const inStage = segGroups
        .slice(stageStart, tailStart)
        .filter(group => !isOrphanGeneratedFallback(group) && !isTransientToolPrepareGroup(group));
      const after = segGroups.slice(tailStart);
      const sliceHasFormalReply = after.some(group =>
        group.items.some(
          item =>
            item.kind === "message" &&
            item.event.toolPrelude !== true &&
            !(hasWorking && isProvisionalPreludeMessage(item)),
        ),
      );
      const isPreInterjectionSlice = preInterjectionSegmentKeys.has(segment.key);
      rows = [
        ...renderGroupList(before),
        ...(inStage.length > 0
          ? sliceHasFormalReply
            ? renderProcessRows(inStage, { processKey, run, duration: undefined, foldOnMount: false })
            : isPreInterjectionSlice
              ? renderProcessRows(inStage, {
                  processKey: first.id + ":interjection-process",
                  run,
                  duration: undefined,
                  foldOnMount: !interjectionFoldedIds.has(first.id),
                  heading: t("插话前步骤"),
                })
              : [
                  <section
                    key={segment.key + ":active-slice-stage"}
                    className="modot-run-stage"
                    data-modot-run-stage
                    data-has-trail
                  >
                    <div className="modot-run-stage-trail">
                      {renderGroupList(inStage, true, true, { compactActive: true })}
                    </div>
                  </section>,
                ]
          : []),
        ...renderGroupList(after),
      ];
    } else {
      rows = renderGroupList(segment.groups);
    }

    const delegated = run && subtaskAnchors.get(run) === segment.key ? subtasksByRun.get(run) : undefined;
    const crossCards = run && conversationCardAnchors.get(run) === segment.key ? conversationCardsByRun.get(run) : undefined;
    const expelledAtForSeg =
      segment.role === "executor" && parentEvent(first.event)
        ? choreography?.phase === "expelling" && choreography.preFirstItemId === first.id
          ? choreography.expelledAt
          : expelledStepAnchors.get(first.id)
        : undefined;
    const activeExpelledAt =
      typeof expelledAtForSeg === "number" && Date.now() - expelledAtForSeg < EXPEL_STEPS_MS
        ? expelledAtForSeg
        : undefined;
    return (
      <ExpelledStepsSlot
        key={segment.key}
        className="role-rail"
        railRole={segment.role}
        expelledAt={activeExpelledAt}
        reducedMotion={minimalMode}
      >
        {segment.role === "executor" && parentEvent(first.event) && conversationId ? (
          <ReplyFileContext conversationId={conversationId} run={run || ""} revision={scopeVersion}>
            {rows}
          </ReplyFileContext>
        ) : (
          rows
        )}
        {importRecovery && segment.groups.some(ownsImportRecovery) && importRecovery.panel}
        {delegated && onSubtask && <ConversationSubtasks tasks={delegated} onOpen={onSubtask} />}
        {crossCards && onOpenConversation && (
          <CrossConversationCards cards={crossCards} conversations={conversations} onOpen={onOpenConversation} />
        )}
      </ExpelledStepsSlot>
    );
  }

  return { ownsImportRecovery, renderCard, renderGroup, renderGroupList, renderProcess, renderProcessRows, renderSegment };
}
