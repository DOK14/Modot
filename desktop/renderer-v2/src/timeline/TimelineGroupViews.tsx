// 工具批次折叠、探索轨迹归并与单轮总折叠器视图组件，供 ConversationTimeline 复用。
import { Fragment, type ReactNode } from "react";
import type { ConversationItem } from "../conversationProjection";
import { StepDisclosure } from "../StepDisclosure";
import { summarizeExplorationCluster, summarizeToolBatch } from "../timelineSummaries";
import { batchSummary } from "../toolActivityGroups";
import { UiIcon } from "../UiIcon";
import { useUiLanguage } from "../UiLanguage";
import type { StepGroup } from "./timelineHelpers";

export function TimelineToolBatchCard({
  group,
  calls,
  open,
  live,
  activeInRun,
  detailsVisible,
  insideDrawer,
  card,
  onOpenChange,
  renderCallItem,
}: {
  group: StepGroup;
  calls: ConversationItem[];
  open: boolean;
  live: boolean;
  activeInRun: boolean;
  detailsVisible: boolean;
  insideDrawer?: boolean;
  card: ReactNode;
  onOpenChange: (expanded: boolean) => void;
  renderCallItem: (item: ConversationItem, visible: boolean, opts: { insideDrawer?: boolean }) => ReactNode;
}) {
  const { t } = useUiLanguage();
  const first = group.items[0];
  const summary = batchSummary(calls, activeInRun, t);
  const batchInfo = summarizeToolBatch(calls, t);
  const count = t("{n} 步", { n: calls.length });

  return (
    <Fragment>
      <StepDisclosure
        className="tool-activity-group tool-step-batch"
        open={open}
        live={live}
        onOpen={onOpenChange}
        summary={
          <summary
            aria-expanded={open}
            data-tool-category={batchInfo.category}
            data-conversation-item-id={group.id + ":summary"}
            data-history-run={first.event.run_id}
            data-history-offset={first.event.sourceOffset}
          >
            <span>
              <UiIcon name={batchInfo.icon} size="sm" />
              <span className="conversation-step-label" data-running={(!!summary.running && !open) || undefined}>
                {batchInfo.title}
              </span>
              {batchInfo.targetPreview && <span className="step-target-preview">{batchInfo.targetPreview}</span>}
              {count && (
                <span className="tool-batch-status">
                  {" · "}
                  {count}
                </span>
              )}
              {summary.statuses.map(status => (
                <span key={status.label} className="tool-batch-status" data-tone={status.tone}>
                  {" · "}
                  {status.label}
                </span>
              ))}
            </span>
          </summary>
        }
      >
        {present => (
          <ol>
            {calls.map(item => (
              <li key={item.id}>{renderCallItem(item, detailsVisible && present, { insideDrawer })}</li>
            ))}
          </ol>
        )}
      </StepDisclosure>
      {card}
    </Fragment>
  );
}

export function TimelineExplorationTrailCard({
  entryId,
  groups,
  open,
  detailsVisible,
  compactActive,
  withCard,
  onOpenChange,
  renderGroupItem,
  renderCard,
}: {
  entryId: string;
  groups: StepGroup[];
  open: boolean;
  detailsVisible: boolean;
  compactActive?: boolean;
  withCard: boolean;
  onOpenChange: (expanded: boolean) => void;
  renderGroupItem: (group: StepGroup, visible: boolean) => ReactNode;
  renderCard: (group: StepGroup) => ReactNode;
}) {
  const { t } = useUiLanguage();
  const cluster = summarizeExplorationCluster(groups, t, {
    showStepCountTitle: compactActive === true,
  });
  const first = groups[0].items[0];
  return (
    <Fragment>
      <StepDisclosure
        className="exploration-trail-group"
        open={open}
        onOpen={onOpenChange}
        summary={
          <summary
            aria-expanded={open}
            data-exploration-trail
            data-conversation-item-id={entryId}
            data-history-run={first.event.run_id}
            data-history-offset={first.event.sourceOffset}
          >
            <span>
              <UiIcon name="overview" size="sm" />
              <span>{cluster.title}</span>
              {cluster.targetPreview && <span className="step-target-preview">{cluster.targetPreview}</span>}
              {cluster.meta && (
                <span className="tool-batch-status">
                  {" · "}
                  {cluster.meta}
                </span>
              )}
            </span>
          </summary>
        }
      >
        {present => (
          <div className="exploration-trail-body">
            {present
              ? groups.map(group => renderGroupItem(group, detailsVisible && present))
              : groups.flatMap(group =>
                  group.items
                    .filter(item => item.kind === "activity")
                    .map(item => (
                      <span
                        hidden
                        key={item.id}
                        data-conversation-item-id={item.id}
                        data-event-card={item.event.eventCard || undefined}
                      />
                    )),
                )}
          </div>
        )}
      </StepDisclosure>
      {withCard && groups.map(renderCard)}
    </Fragment>
  );
}

// 单轮任务总折叠器（风格 A：`已执行 26 秒 >` / `执行过程 >` / `插话前步骤 >`），以一轮任务为单位收拢该轮思考、工具与过渡说明。
export function TimelineProcessFoldoutCard({
  id,
  cleanSteps,
  run,
  duration,
  open,
  shouldFoldOnMount,
  customHeading,
  onOpenChange,
  renderSteps,
  renderCard,
}: {
  id: string;
  cleanSteps: StepGroup[];
  run: string | null | undefined;
  duration?: string;
  open: boolean;
  shouldFoldOnMount: boolean;
  customHeading?: string;
  onOpenChange: (value: boolean) => void;
  renderSteps: (steps: StepGroup[]) => ReactNode;
  renderCard: (group: StepGroup) => ReactNode;
}) {
  const { t } = useUiLanguage();
  const actionItems = cleanSteps
    .flatMap(group => group.items)
    .filter(item => item.kind === "activity" && item.event.act === "action");
  const succeeded = actionItems.filter(
    item => item.event.state === "completed" || item.event.state === "done" || item.event.state === "success",
  ).length;
  const failed = actionItems.filter(
    item => item.event.state === "failed" && item.event.checkState !== "cancelled",
  ).length;
  const heading = customHeading ?? (duration ? t("已执行 {duration}", { duration }) : t("执行过程"));
  return (
    <Fragment>
      <StepDisclosure
        className="conversation-process"
        open={open}
        foldOnMount={shouldFoldOnMount}
        onOpen={onOpenChange}
        summary={
          <summary
            aria-expanded={open}
            data-conversation-item-id={id}
            data-history-run={run ?? undefined}
            data-history-offset={cleanSteps[0].items[0].event.sourceOffset}
          >
            <span className="conversation-process-heading">{heading}</span>
            {succeeded > 0 && (
              <span className="tool-batch-status" data-tone="completed">
                · {t("{n} 步成功", { n: succeeded })}
              </span>
            )}
            {failed > 0 && (
              <span className="tool-batch-status" data-tone="failed">
                · {t("{n} 步失败", { n: failed })}
              </span>
            )}
            <UiIcon name="chevron-right" size="sm" className="conversation-process-chevron" />
          </summary>
        }
      >
        {present => (
          <div className="conversation-process-steps">
            {present
              ? renderSteps(cleanSteps)
              : cleanSteps.flatMap(group =>
                  group.items
                    .filter(item => item.kind === "activity")
                    .map(item => (
                      <span
                        hidden
                        key={item.id}
                        data-conversation-item-id={item.id}
                        data-event-card={item.event.eventCard || undefined}
                      />
                    )),
                )}
          </div>
        )}
      </StepDisclosure>
      {cleanSteps.map(renderCard)}
    </Fragment>
  );
}
