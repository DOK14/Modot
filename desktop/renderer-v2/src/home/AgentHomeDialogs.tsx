// AgentHome 弹窗、Portal 与证据查看器：新建/移除/彻底删除项目、工作流设置、上下文明细、讨论草稿与证据检查。
import { createPortal } from "react-dom";
import type { RefObject } from "react";
import { api } from "../client";
import { ContextInspection } from "../ContextInspection";
import { ConversationWorkflowSettings, type ConversationWorkflowPane } from "../ConversationWorkflowSettings";
import { Dialog } from "../Dialog";
import { DiscussionDraftDialog } from "../DiscussionContext";
import { EvidenceInspector } from "../EvidenceInspector";
import type { Delegation, EvidenceAction, RestorationPlan } from "../generated";
import { NewFolderProject } from "../NewFolderProject";
import { RetainedDialog } from "../RetainedDialog";
import { useUiLanguage } from "../UiLanguage";
import type { useConversationDiscussion } from "../useConversationDiscussion";
import type { useConversationProjects } from "../useConversationProjects";
import type { useConversationReview } from "../useConversationReview";
import { CONVERSATIONS_BASE } from "./agentHomeHelpers";
import type { useAgentHomeData } from "./useAgentHomeData";

type DiscussionProps = ReturnType<typeof useConversationDiscussion>["discussion"];

export function AgentHomeDialogs({
  selected,
  selectionRef,
  data,
  projectsState,
  reviewState,
  projectDeletionChats,
  deleteProjectChats,
  onDeleteProjectChatsChange,
  workflowPane,
  workflowVisible,
  workflowSettings,
  modelsUnavailable,
  onWorkflowPaneChange,
  onWorkflowError,
  onAppendDraft,
  onSelectConversation,
  onShowConversation,
  onDraftDelegation,
  onDelegateRestoration,
  onOpenWorkflowArtifact,
  onOpenAgentsTab,
  onOpenSettings,
  onWorkbench,
  contextOpen,
  onCloseContext,
  discussion,
  onCloseDiscussion,
  onSetDraftForChild,
}: {
  selected: string;
  selectionRef: RefObject<string>;
  data: ReturnType<typeof useAgentHomeData>;
  projectsState: ReturnType<typeof useConversationProjects>;
  reviewState: ReturnType<typeof useConversationReview>;
  projectDeletionChats: number;
  deleteProjectChats: boolean;
  onDeleteProjectChatsChange: (checked: boolean) => void;
  workflowPane: ConversationWorkflowPane;
  workflowVisible: boolean;
  workflowSettings: Element;
  modelsUnavailable: boolean;
  onWorkflowPaneChange: (pane: ConversationWorkflowPane) => void;
  onWorkflowError: (err: unknown) => void;
  onAppendDraft: (text: string) => void;
  onSelectConversation: (id: string) => void;
  onShowConversation: (id: string) => void;
  onDraftDelegation: (job: Delegation) => Promise<void>;
  onDelegateRestoration: (plan: RestorationPlan, provided?: EvidenceAction) => Promise<void>;
  onOpenWorkflowArtifact: (id: string, version: string, label: string, isImage: boolean) => void;
  onOpenAgentsTab: () => void;
  onOpenSettings: () => void;
  onWorkbench: () => void;
  contextOpen: boolean;
  onCloseContext: () => void;
  discussion?: DiscussionProps;
  onCloseDiscussion: () => void;
  onSetDraftForChild: (childId: string, text: string) => void;
}) {
  const { t } = useUiLanguage();
  const { thread, currentScope, execution, conversations } = data;
  const {
    projectCreation, newFolderProject, adoptFolderProject, closeProjectCreation,
    projectRemoval, setProjectRemoval, removingProject, projectRemovalError, confirmProjectRemoval,
    projectDeletion, setProjectDeletion, deletingProject, projectDeletionError, confirmProjectDeletion,
  } = projectsState;
  const { evidence, inspectEvidence, selectEvidence, closeEvidence, reviewFromEvidence } = reviewState;

  return (
    <>
      {projectCreation && (
        <NewFolderProject
          onCreate={newFolderProject}
          onImported={adoptFolderProject}
          onClose={closeProjectCreation}
        />
      )}
      {projectRemoval && (
        <div
          className="new-project-backdrop"
          onClick={() => { if (!removingProject) setProjectRemoval(undefined); }}
        >
          <Dialog
            className="new-project-dialog remove-project-dialog"
            label={t("从 Modot 移除项目")}
            onClose={() => { if (!removingProject) setProjectRemoval(undefined); }}
          >
            <header><h2>{t("从 Modot 移除项目")}</h2></header>
            <p>
              {t(
                "将移除「{name}」的项目入口。目录和已有会话会保留，可从已移除的项目中恢复。",
                { name: projectRemoval.name },
              )}
            </p>
            {projectRemoval.folderResourceId && (
              <p className="work-folder-location">
                {projectRemoval.resources[projectRemoval.folderResourceId]?.path}
              </p>
            )}
            {projectRemovalError && <p role="alert">{projectRemovalError}</p>}
            <footer>
              <button type="button" disabled={removingProject} onClick={() => setProjectRemoval(undefined)}>
                {t("取消")}
              </button>
              <button
                type="button"
                className="remove-project-confirm"
                disabled={removingProject}
                onClick={() => void confirmProjectRemoval()}
              >
                {removingProject ? t("正在移除…") : t("移除项目")}
              </button>
            </footer>
          </Dialog>
        </div>
      )}
      {projectDeletion && (
        <div
          className="new-project-backdrop"
          onClick={() => { if (!deletingProject) setProjectDeletion(undefined); }}
        >
          <Dialog
            className="new-project-dialog remove-project-dialog"
            label={t("彻底删除项目")}
            onClose={() => { if (!deletingProject) setProjectDeletion(undefined); }}
          >
            <header><h2>{t("彻底删除项目")}</h2></header>
            <p>
              {t(
                "将永久删除「{name}」在 Modot 中的项目登记，不会删除你本机磁盘上的文件夹。此操作不可恢复。",
                { name: projectDeletion.name },
              )}
            </p>
            {projectDeletion.folderResourceId && (
              <p className="work-folder-location">
                {projectDeletion.resources[projectDeletion.folderResourceId]?.path}
              </p>
            )}
            {projectDeletionChats > 0 && (
              <label className="project-delete-chats-option">
                <input
                  type="checkbox"
                  checked={deleteProjectChats}
                  disabled={deletingProject}
                  onChange={event => onDeleteProjectChatsChange(event.target.checked)}
                />
                <span>
                  {t(
                    "同时彻底删除该项目下的 {count} 条会话（不勾选则保留为普通会话）",
                    { count: projectDeletionChats },
                  )}
                </span>
              </label>
            )}
            {projectDeletionError && <p role="alert">{projectDeletionError}</p>}
            <footer>
              <button type="button" disabled={deletingProject} onClick={() => setProjectDeletion(undefined)}>
                {t("取消")}
              </button>
              <button
                type="button"
                className="remove-project-confirm"
                disabled={deletingProject}
                onClick={() => void (async () => {
                  const deletingId = projectDeletion.id;
                  const deletingCurrent = deleteProjectChats && thread?.projectId === deletingId && !thread.scheduledPlanId;
                  const ok = await confirmProjectDeletion(deleteProjectChats);
                  if (ok && deletingCurrent && selectionRef.current === selected) onShowConversation("");
                })()}
              >
                {deletingProject ? t("正在删除…") : t("彻底删除")}
              </button>
            </footer>
          </Dialog>
        </div>
      )}
      {selected &&
        createPortal(
          <ConversationWorkflowSettings
            conversationId={selected}
            thread={thread}
            scope={currentScope.data}
            pane={workflowPane}
            settingsVisible={workflowVisible}
            modelsUnavailable={modelsUnavailable}
            executionError={execution.error}
            onPane={onWorkflowPaneChange}
            onError={onWorkflowError}
            onAppendDraft={onAppendDraft}
            onSelectConversation={onShowConversation}
            onDraftDelegation={onDraftDelegation}
            onInspect={id => inspectEvidence(id)}
            onResumeCorrections={async () => {
              await api(CONVERSATIONS_BASE + "/threads/" + selected + "/send", {
                text: "请处理尚未应用的纠正意见，遵守其目标版本与现有授权。",
                crew: "l0",
                expectedScopeRevision: currentScope.data?.revision,
              });
              await conversations.refetch();
            }}
            onDelegateRestoration={onDelegateRestoration}
            onOpenArtifact={onOpenWorkflowArtifact}
            onOpenAgents={onOpenAgentsTab}
            onOpenSettings={onOpenSettings}
            onWorkbench={onWorkbench}
          />,
          workflowSettings,
        )}
      <RetainedDialog open={contextOpen} label="上下文详细记录" onClose={onCloseContext}>
        {selected && <ContextInspection key={selected} conversationId={selected} forceOpen={contextOpen} />}
      </RetainedDialog>
      {discussion && (
        <RetainedDialog open={true} compact label={t("用这段回复开新会话")} onClose={onCloseDiscussion}>
          <DiscussionDraftDialog {...discussion} />
        </RetainedDialog>
      )}
      {selected && evidence && (
        <EvidenceInspector
          key={evidence.request}
          conversationId={evidence.owner || selected}
          selected={evidence.action}
          initialRun={evidence.run}
          initialGap={evidence.gap}
          onSelect={selectEvidence}
          onClose={closeEvidence}
          onReview={reviewFromEvidence}
          allowCorrections={!thread?.readonlyEvidence && !thread?.subtaskOf && !evidence.owner}
          onRestore={thread?.readonlyEvidence || thread?.subtaskOf || evidence.owner ? undefined : onDelegateRestoration}
          onQuestion={
            thread?.readonlyEvidence
              ? undefined
              : async child => {
                  onSetDraftForChild(child.id, child.text);
                  await conversations.refetch();
                  if (selectionRef.current === selected) onSelectConversation(child.id);
                }
          }
        />
      )}
    </>
  );
}
