// 设置里的会话诊断页签展示运行记录、产物和任务验收。草稿仍由聊天页持有。
import { useState } from "react";
import { PanelVisible } from "./PanelVisibility";
import { ApplicationPane } from "./ApplicationPane";
import { CodeActivity } from "./CodeActivity";
import { CorrectionQueue } from "./Corrections";
import { DebugEvidence } from "./DebugEvidence";
import { DelegationControl } from "./DelegationControl";
import { DeliveryReview } from "./DeliveryReview";
import { DiscussionContext } from "./DiscussionContext";
import type { Conversation, ConversationScope, Delegation, RestorationPlan } from "./generated";
import { IntegrationPane } from "./IntegrationPane";
import { RuntimeModelBadge } from "./LegacyRunStatus";
import { SessionArtifactsSection } from "./ProjectWork";
import { RestorationHistory } from "./RestorationControl";
import { SubtaskPane } from "./SubtaskPane";
import { useUiLanguage } from "./UiLanguage";
import { InlineAlert } from "./ui";

const panes = [["records", "运行记录"], ["materials", "产物"], ["task", "任务与验收"]] as const;
export type ConversationWorkflowPane = (typeof panes)[number][0];

interface ConversationWorkflowSettingsProps {
  conversationId: string;
  thread?: Conversation;
  scope?: ConversationScope;
  pane: ConversationWorkflowPane;
  settingsVisible: boolean;
  modelsUnavailable: boolean;
  executionError: Error | null;
  onPane: (pane: ConversationWorkflowPane) => void;
  onError: (error: unknown) => void;
  onAppendDraft: (text: string) => void;
  onSelectConversation: (id: string) => void;
  onDraftDelegation: (job: Delegation) => Promise<void>;
  onInspect: (id: string) => void;
  onResumeCorrections: () => Promise<void>;
  onDelegateRestoration: (plan: RestorationPlan) => Promise<void>;
  onOpenArtifact: (id: string, versionId: string, label: string, isImage: boolean) => void;
  onOpenAgents: () => void;
  onOpenSettings: () => void;
  onWorkbench: () => void;
}

export function ConversationWorkflowSettings({
  conversationId, thread, scope, pane, settingsVisible, modelsUnavailable, executionError,
  onPane, onError, onAppendDraft, onSelectConversation, onDraftDelegation,
  onInspect, onResumeCorrections, onDelegateRestoration, onOpenArtifact, onOpenAgents, onOpenSettings, onWorkbench,
}: ConversationWorkflowSettingsProps) {
  const { t } = useUiLanguage();
  const [artifactNotice, setArtifactNotice] = useState("");
  const [artifactFailure, setArtifactFailure] = useState("");
  const canManage = !thread?.readonlyEvidence && !thread?.subtaskOf;
  const runActive = !!thread?.runtime?.active;
  return <>
    <nav className="workflow-nav" aria-label={t("高级 · 会话诊断")}>
      {panes.map(([id, title]) =>
        <button key={id} type="button" className="workflow-nav-tab" data-workflow-target={id} aria-pressed={pane === id}
          onClick={() => onPane(id)}>{t(title)}</button>)}
    </nav>
    <PanelVisible value={settingsVisible && pane === "materials"}>
    <section
      className="workflow-options"
      data-workflow-pane="materials"
      data-empty-copy={t("当前会话暂无独立成果产物。")}
      hidden={pane !== "materials"}
    >
      <div className="project-work">
        {artifactFailure && <InlineAlert tone="danger" title={artifactFailure} />}
        {artifactNotice && <InlineAlert tone="success" title={artifactNotice} />}
        <SessionArtifactsSection
          key={"artifacts:" + conversationId}
          conversationId={conversationId}
          open={settingsVisible && pane === "materials"}
          onNotice={setArtifactNotice}
          onFailure={setArtifactFailure}
          onOpenArtifact={onOpenArtifact}
        />
      </div>
    </section>
    </PanelVisible>
    <PanelVisible value={settingsVisible && pane === "task"}>
    <section
      className="workflow-options"
      data-workflow-pane="task"
      data-empty-copy={t("当前会话暂无子任务、委托或交付验收记录。")}
      hidden={pane !== "task"}
    >
      {!thread?.subtaskOf &&
        <IntegrationPane key={"integrations:" + conversationId} conversationId={conversationId}
          onSelect={onSelectConversation} onDelegate={onAppendDraft}/>}
      {canManage && <>
        <DelegationControl key={"delegation:" + conversationId} conversationId={conversationId}
          visible={settingsVisible && pane === "task"} runActive={runActive}
          onDraft={onDraftDelegation} onInspect={onInspect}/>
        <CorrectionQueue key={"corrections:" + conversationId} conversationId={conversationId}
          active={runActive} onInspect={onInspect} onResume={onResumeCorrections}/>
        <DeliveryReview key={"delivery:" + conversationId} conversationId={conversationId}
          scope={scope} onInspect={onInspect}/>
        <RestorationHistory key={"restore-history:" + conversationId} conversationId={conversationId}
          onDelegate={onDelegateRestoration}/>
      </>}
      <SubtaskPane key={conversationId} conversationId={conversationId} thread={thread}
        onSelect={onSelectConversation} onOpenTask={onOpenAgents} onDelegate={onAppendDraft}/>
    </section>
    </PanelVisible>
    <PanelVisible value={settingsVisible && pane === "records"}>
    <section
      className="workflow-options"
      data-workflow-pane="records"
      data-empty-copy={t("当前会话暂无运行记录（代码改动、终端命令、调试或应用预览记录会显示在这里）。")}
      hidden={pane !== "records"}
    >
      <RuntimeModelBadge id={conversationId} runId={thread?.runtime?.run_id}/>
      {thread?.discussionOf &&
        <DiscussionContext key={"context:" + conversationId} conversationId={conversationId}
          onParent={onSelectConversation}/>}
      {modelsUnavailable && <div role="status">
        请检查模型配置后开始对话。
        <button onClick={onOpenSettings}>配置模型</button>
      </div>}
      {executionError && <p role="alert">执行设置无法核对：{executionError.message}</p>}
      <CodeActivity key={"code:" + conversationId} conversationId={conversationId}/>
      <DebugEvidence key={"debug:" + conversationId} conversationId={conversationId}
        onWorkbench={onWorkbench}/>
      <ApplicationPane key={"applications:" + conversationId} conversationId={conversationId}
        onError={onError} onFeedback={onAppendDraft}/>
    </section>
    </PanelVisible>
  </>;
}
