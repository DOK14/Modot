// AgentHome 顶栏组件：会话标题与工作位置入口、右上工具栏、轮次进度面板。
import type { ReactNode, RefObject } from "react";
import { permissionOptions } from "../ComposerPermissions";
import { SideToolbar, type SideState, type SideTab } from "../ConversationSideTabs";
import type { EventRow } from "../domain";
import type { ReviewLocation } from "../InlineCodeChanges";
import { ProjectActivity } from "../ProjectActivity";
import { ProjectWork } from "../ProjectWork";
import { nextRunLabel } from "../ScheduledTasks";
import { StageProgress } from "../StageProgress";
import { TurnProgressNav } from "../TurnProgressNav";
import { UiIcon } from "../UiIcon";
import { useUiLanguage } from "../UiLanguage";
import type { EvidenceGap } from "../checkEvidence";
import type { useConversationScheduling } from "../useConversationScheduling";
import type { useAgentHomeData } from "./useAgentHomeData";

type ScheduledPlan = ReturnType<typeof useConversationScheduling>["scheduledPlan"];

export function AgentHomeCaption({
  selected,
  data,
  readerHeading,
  captionProjectName,
  visibleTab,
  scheduledPlan,
  dockedProjectPanel,
  onOpenSideTab,
  onOpenScheduledPage,
  onDockedProjectPanelChange,
  onSelectProjectActivity,
  onOpenArtifact,
}: {
  selected: string;
  data: ReturnType<typeof useAgentHomeData>;
  readerHeading: RefObject<HTMLHeadingElement | null>;
  captionProjectName: string;
  visibleTab?: SideTab;
  scheduledPlan?: ScheduledPlan;
  dockedProjectPanel: "" | "activity" | "work";
  onOpenSideTab: (tab: SideTab, handoffPreview?: boolean) => void;
  onOpenScheduledPage: (planId?: string) => void;
  onDockedProjectPanelChange: (panel: "" | "activity" | "work") => void;
  onSelectProjectActivity: (owner: string, runId: string) => void;
  onOpenArtifact: (id: string, version: string, label: string, isImage: boolean) => void;
}) {
  const { t, locale } = useUiLanguage();
  if (!selected) return null;
  const { thread, canSwitchWorkspace, primaryCheckout, availableScope, currentScope, runIdForOverview } = data;
  const captionProjectId = thread?.projectId;
  const hasCodeResource = Boolean(currentScope.data?.resources.some(resource => resource.kind === "code"));

  return (
    <>
      <h1 ref={readerHeading} tabIndex={-1}>{thread?.title || t("会话")}</h1>
      {captionProjectId && (canSwitchWorkspace && primaryCheckout ? (
        <button
          type="button"
          className="conversation-checkout-trigger"
          aria-label={t("工作位置")}
          aria-expanded={visibleTab === "handoff"}
          title={`${t("工作位置")} · ${captionProjectName}\n${primaryCheckout.path}`}
          onClick={() => onOpenSideTab("handoff", false)}
        >
          <UiIcon name={primaryCheckout.worktreeOf ? "branch" : "folder"} size="sm" />
          <span className="conversation-project-label">
            {captionProjectName}{primaryCheckout.worktreeOf && " · " + primaryCheckout.name}
          </span>
          <UiIcon name="chevron-down" size="sm" />
        </button>
      ) : (
        <small className="conversation-project-label" title={t("项目会话")}>{captionProjectName}</small>
      ))}
      {thread?.scheduledPlanId && (
        <div className="conversation-schedule">
          <span className="conversation-schedule-label" title={t("定时任务")}>
            <UiIcon name="calendar" />
            <span>{t("定时任务")}</span>
          </span>
          {scheduledPlan?.authority?.mode && (() => {
            const modeEntry = permissionOptions.find(([id]) => id === scheduledPlan.authority.mode);
            const modeLabel = modeEntry ? t(modeEntry[1]) : scheduledPlan.authority.mode;
            return (
              <span
                className="conversation-schedule-authority"
                data-mode={scheduledPlan.authority.mode}
                title={t("当前生效权限上限：{mode}", { mode: modeLabel })}
              >
                {modeLabel}
              </span>
            );
          })()}
          {scheduledPlan && (
            <small className="conversation-schedule-next">
              {scheduledPlan.nextRunAt !== null
                ? t("下次运行 {time}", { time: nextRunLabel(scheduledPlan, locale) })
                : nextRunLabel(scheduledPlan, locale)}
            </small>
          )}
          <button type="button" onClick={() => onOpenScheduledPage(thread.scheduledPlanId)}>
            {t("计划设置")}
          </button>
        </div>
      )}
      {thread?.projectId && !thread.readonlyEvidence && (
        <ProjectActivity
          conversationId={selected}
          open={dockedProjectPanel === "activity"}
          onOpenChange={next => onDockedProjectPanelChange(next ? "activity" : "")}
          onSelect={onSelectProjectActivity}
        />
      )}
      {thread && !thread.readonlyEvidence && (
        <ProjectWork
          conversationId={selected}
          hasProject={Boolean(thread.projectId || hasCodeResource)}
          scopeRevision={availableScope?.revision}
          runId={runIdForOverview}
          active={!!thread.runtime?.active}
          open={dockedProjectPanel === "work"}
          onOpenChange={next => onDockedProjectPanelChange(next ? "work" : "")}
          onOpenArtifact={onOpenArtifact}
        />
      )}
    </>
  );
}

export function AgentHomeToolbar({
  selected,
  data,
  modelsHasError,
  exportMenu,
  side,
  newTabButton,
  webCount,
  onOpenSettings,
  onOpenSideTab,
  onToggleSide,
  onOpenAgent,
  onAddSource,
  onOpenCodeReview,
}: {
  selected: string;
  data: ReturnType<typeof useAgentHomeData>;
  modelsHasError: boolean;
  exportMenu: ReactNode;
  side: SideState;
  newTabButton: RefObject<HTMLButtonElement | null>;
  webCount: number;
  onOpenSettings: () => void;
  onOpenSideTab: (tab: SideTab) => void;
  onToggleSide: () => void;
  onOpenAgent: (id?: string, run?: string) => void;
  onAddSource: () => void;
  onOpenCodeReview: (initial?: ReviewLocation) => void;
}) {
  const { t } = useUiLanguage();
  const {
    thread, codeResources, availableScope, changeSummary, runIdForOverview,
    agents, related, seen, resources, search, canSwitchWorkspace,
  } = data;

  return (
    <>
      {modelsHasError && (
        <button className="pill warn" onClick={onOpenSettings}>{t("模型连接异常")}</button>
      )}
      <span className="spacer" />
      {exportMenu}
      <SideToolbar
        key={selected}
        state={side}
        disabled={!selected || !!thread?.subtaskOf}
        trigger={newTabButton}
        projectName={
          codeResources.length === 1
            ? codeResources[0].name
            : codeResources.length
              ? thread?.projectName || "多个工作区"
              : "未关联工作区"
        }
        summary={changeSummary.data}
        summaryUnavailable={!!changeSummary.error || !availableScope || !codeResources.length}
        rangeLabel={runIdForOverview ? (thread?.runtime?.active ? "本轮" : "上一轮") : ""}
        agents={agents.error ? undefined : agents.data}
        currentRun={runIdForOverview}
        related={related}
        seen={seen}
        sources={resources.length + webCount + search.length}
        searchCount={search.length}
        hasWorkspace={!!codeResources.length}
        hasWorktree={codeResources.some(resource => !!resource.worktreeOf)}
        canSwitchWorkspace={canSwitchWorkspace}
        onOpen={onOpenSideTab}
        onToggle={onToggleSide}
        onAgent={onOpenAgent}
        onAddSource={onAddSource}
        onReadSources={() => onOpenSideTab("sources")}
        onChanges={snapshot => {
          if (snapshot && !changeSummary.error && changeSummary.data?.frames.length) {
            onOpenCodeReview({
              conversationId: selected,
              changeId: "",
              kind: "range",
              runId: runIdForOverview,
              frames: changeSummary.data.frames,
            });
          } else {
            onOpenCodeReview();
          }
        }}
      />
    </>
  );
}

export function AgentHomeProgressPanel({
  selected,
  selectionRef,
  messageElement,
  events,
  onInspectEvidence,
  onClose,
}: {
  selected: string;
  selectionRef: RefObject<string>;
  messageElement: RefObject<HTMLElement | null>;
  events: EventRow[];
  onInspectEvidence: (action: string | null, run?: string, owner?: string, gap?: EvidenceGap) => void;
  onClose: () => void;
}) {
  const jump = (id: string) => {
    const owner = selected;
    const reveal = () => {
      if (selectionRef.current !== owner) return;
      const target = messageElement.current?.querySelector<HTMLElement>(
        '[data-conversation-item-id="' + CSS.escape(id) + '"]',
      );
      if (!target) return;
      const group = target.closest<HTMLDetailsElement>(
        "details.tool-activity-group:not([open]),details.conversation-process:not([open])",
      );
      if (!group) {
        target.scrollIntoView({ block: "center" });
        return;
      }
      group.querySelector<HTMLElement>(":scope > summary")?.click();
      requestAnimationFrame(() => {
        if (group.open) reveal();
      });
    };
    reveal();
  };

  return (
    <>
      <StageProgress
        conversationId={selected}
        onInspect={(run, gap) => {
          onClose();
          onInspectEvidence(null, run, "", gap);
        }}
      />
      <TurnProgressNav
        events={events}
        onJump={jump}
        onInspectEvidence={(actionId, runId) => onInspectEvidence(actionId, runId)}
        onClose={onClose}
      />
    </>
  );
}
