// AgentHome 主内容区组件：新建会话设置页与活跃会话监督横幅 / 时间线。
import type { ReactNode, RefObject } from "react";
import { engineBadgeMeta } from "../cliEnginesApi";
import { ComposerAddMenu } from "../ComposerAddMenu";
import { LocalFileChips } from "../ComposerInputs";
import { ComposerModel, type useComposerModel } from "../ComposerModel";
import { ComposerSlashMenu, type useComposerSlash } from "../ComposerSlashMenu";
import { ConversationTimeline, type PendingUserMessage } from "../ConversationTimeline";
import { ForkOrigin } from "../ForkOrigin";
import type { Conversation, EngineBinding, ExecutionConfig, Project, SubtaskOverviewItem } from "../generated";
import { HistoryControls } from "../HistoryControls";
import type { ReviewLocation } from "../InlineCodeChanges";
import { NewConversationHome, type SetupDraft } from "../NewConversationSetup";
import type { BlockedFollowupStatus } from "../QueuedFollowups";
import { UiIcon } from "../UiIcon";
import { useUiLanguage } from "../UiLanguage";
import { MAX_MESSAGE_ATTACHMENTS } from "../useConversationAttachments";
import type { useAgentHomeData } from "./useAgentHomeData";

function SupervisionBanner({
  thread,
  takeoverBusy,
  onOpenParent,
  onToggleTakeover,
}: {
  thread: Conversation;
  takeoverBusy: boolean;
  onOpenParent: (id: string) => void;
  onToggleTakeover: (paused: boolean) => void;
}) {
  if (!thread.handoffFrom) return null;
  return (
    <div className="supervision-banner" data-paused={thread.supervisorPaused ? "true" : "false"}>
      <div className="supervision-banner-main">
        <UiIcon name="agents" size="sm" />
        <span>由</span>
        <button
          type="button"
          className="supervision-parent-link"
          onClick={() => onOpenParent(thread.handoffFrom!.conversationId)}
          title={thread.handoffFrom.title}
        >
          {thread.handoffFrom.title}
        </button>
        <span>派发监督</span>
        {thread.engineBinding && (
          <span className="sidebar-engine-badge" data-tone={engineBadgeMeta(thread.engineBinding).tone}>
            {engineBadgeMeta(thread.engineBinding).detailLabel}
          </span>
        )}
        {(thread.reworkCount ?? 0) > 0 && (
          <span className="sidebar-sub-rework">返工 #{thread.reworkCount}</span>
        )}
        {thread.supervisorPaused && (
          <span className="sidebar-sub-paused">已人工接管</span>
        )}
      </div>
      <button
        type="button"
        className="supervision-takeover-btn"
        disabled={takeoverBusy}
        onClick={() => onToggleTakeover(!thread.supervisorPaused)}
      >
        <UiIcon name="hand" size="sm" />
        <span>{thread.supervisorPaused ? "恢复自动监督" : "人工接管"}</span>
      </button>
    </div>
  );
}

function SupervisedWorkersStrip({
  workers,
  onOpenWorker,
}: {
  workers: readonly Conversation[];
  onOpenWorker: (id: string) => void;
}) {
  if (!workers.length) return null;
  return (
    <div className="supervision-workers-strip" aria-label="正在监督的子会话">
      <span className="supervision-workers-label">
        <UiIcon name="agents" size="sm" />
        <span>监督中 ({workers.length})</span>
      </span>
      <div className="supervision-workers-chips">
        {workers.map(worker => {
          const meta = engineBadgeMeta(worker.engineBinding);
          const wDiff = worker.lastDiffSummary;
          return (
            <button
              key={worker.id}
              type="button"
              className="supervision-worker-chip"
              onClick={() => onOpenWorker(worker.id)}
              title={`点击跳转到子会话「${worker.title}」`}
            >
              <span
                className="sidebar-status-dot"
                data-state={
                  worker.runtime?.state === "waiting_approval" || worker.runtime?.state === "needs_human"
                    ? "waiting"
                    : worker.supervisorPaused || worker.runtime?.state === "paused"
                      ? "paused"
                      : worker.runtime?.active
                        ? "running"
                        : worker.runtime?.state === "failed" ||
                            worker.runtime?.state === "error" ||
                            worker.runtime?.state === "stuck"
                          ? "failed"
                          : worker.runtime?.state === "interrupted"
                            ? "stopped"
                            : "idle"
                }
              />
              <span className="sidebar-engine-badge" data-tone={meta.tone}>{meta.shortLabel}</span>
              <span className="supervision-worker-title">{worker.title}</span>
              {wDiff?.available && (wDiff.added > 0 || wDiff.removed > 0) && (
                <span className="sidebar-sub-diff">
                  <span className="diff-add">+{wDiff.added}</span>
                  <span className="diff-del">-{wDiff.removed}</span>
                </span>
              )}
              {(worker.reworkCount ?? 0) > 0 && (
                <span className="sidebar-sub-rework">#{worker.reworkCount}</span>
              )}
            </button>
          );
        })}
      </div>
    </div>
  );
}

export function AgentHomeFeed({
  selected,
  inputOwner,
  data,
  setup,
  draft,
  projects,
  readerHeading,
  newChatFilePick,
  newChatFilesForOwner,
  setupDestinationError,
  newChatBlockedReason,
  busy,
  creatingChat,
  error,
  pendingMessage,
  firstSendBlocked,
  settingsVisible,
  chatActive,
  newChatSlash,
  newChatComposerInput,
  newChatComposing,
  permissionControl,
  modelControl,
  newChatEngine,
  newExecution,
  voiceControl,
  recoverDrafts,
  returnToId,
  thinkMode,
  outputMode,
  takeoverBusy,
  rewindEpoch,
  importRecovery,
  pendingApproval,
  conversationVisible,
  localPreviews,
  rewinding,
  forkBusy,
  onAddNewChatFiles,
  onDropNewChatFiles,
  onRemoveNewChatFile,
  onDismissNewChatError,
  onOpenProjectCreation,
  onPasteNewChatText,
  onAppendNewChatDraft,
  onOpenSettings,
  onOpenCliSettings,
  onNewChatEngineChange,
  onResetNewChatBudget,
  onSetupChange,
  onNewChatTextChange,
  onConfirmNewChat,
  onReturnToConversation,
  onShowConversation,
  onToggleTakeover,
  onMessageSettled,
  onRestoreFollowup,
  onRewindQueued,
  onRewindLastTurn,
  onEditResendLastTurn,
  onFailedFollowupsChange,
  onSummary,
  onReview,
  onSubtask,
  onSources,
  onArtifact,
  onDiscuss,
  onSendReply,
  onForkAt,
  onEvidence,
}: {
  selected: string;
  inputOwner: string;
  data: ReturnType<typeof useAgentHomeData>;
  setup: SetupDraft;
  draft: string;
  projects: Project[];
  readerHeading: RefObject<HTMLHeadingElement | null>;
  newChatFilePick: RefObject<HTMLInputElement | null>;
  newChatFilesForOwner: { id: string; file: File }[];
  setupDestinationError: string;
  newChatBlockedReason: string;
  busy: boolean;
  creatingChat: boolean;
  error: string;
  pendingMessage?: PendingUserMessage;
  firstSendBlocked: string;
  settingsVisible: boolean;
  chatActive: boolean;
  newChatSlash: ReturnType<typeof useComposerSlash>;
  newChatComposerInput: RefObject<HTMLTextAreaElement | null>;
  newChatComposing: RefObject<boolean>;
  permissionControl: ReactNode;
  modelControl: ReturnType<typeof useComposerModel>;
  newChatEngine: EngineBinding | null;
  newExecution: ExecutionConfig;
  voiceControl: ReactNode;
  recoverDrafts: ReactNode;
  returnToId?: string;
  thinkMode: string;
  outputMode: string;
  takeoverBusy: boolean;
  rewindEpoch: number;
  importRecovery?: { runId: string; actionId: string; panel: ReactNode };
  pendingApproval: boolean;
  conversationVisible: boolean;
  localPreviews: Record<string, string>;
  rewinding: boolean;
  forkBusy: boolean;
  onAddNewChatFiles: (files: File[]) => void;
  onDropNewChatFiles: (files: File[]) => void;
  onRemoveNewChatFile: (id: string) => void;
  onDismissNewChatError?: () => void;
  onOpenProjectCreation: () => void;
  onPasteNewChatText: (pasted: string, range: { start: number; end: number }, html?: string) => boolean;
  onAppendNewChatDraft: (value: string) => void;
  onOpenSettings: () => void;
  onOpenCliSettings: () => void;
  onNewChatEngineChange: (binding: EngineBinding | null) => void;
  onResetNewChatBudget: () => Promise<ExecutionConfig>;
  onSetupChange: (value: SetupDraft) => void;
  onNewChatTextChange: (text: string) => void;
  onConfirmNewChat: (sendFirst: boolean) => void;
  onReturnToConversation?: () => void;
  onShowConversation: (id: string) => void;
  onToggleTakeover: (paused: boolean) => void;
  onMessageSettled: (owner: string, id: string, runId?: string, followupId?: string) => void;
  onRestoreFollowup?: (followupId: string, text: string) => void;
  onRewindQueued?: (followupId: string, fallbackText: string) => void;
  onRewindLastTurn?: (meta?: { expectedRunId?: string; fallbackText?: string }) => void;
  onEditResendLastTurn?: (
    editedText: string,
    meta?: { expectedRunId?: string; fallbackText?: string },
  ) => Promise<{ ok: boolean; error?: string }>;
  onFailedFollowupsChange: (owner: string, failed: BlockedFollowupStatus[]) => void;
  onSummary?: (role: string | undefined, runId?: string) => void;
  onReview: (initial?: ReviewLocation) => void;
  onSubtask: (task: SubtaskOverviewItem) => void;
  onSources: (run: string) => void;
  onArtifact: (id: string, version: string, imageLabel?: string, artifactLabel?: string) => void;
  onDiscuss: (text: string) => void;
  onSendReply: (text: string) => void;
  onForkAt?: (offset: number) => void;
  onEvidence: (id: string | null, run?: string) => void;
}) {
  const { t } = useUiLanguage();
  const {
    thread, supervisedWorkers, historyState, currentNativeRuns, pastNativeRuns,
    nativeEnd, question, agents, conversations,
  } = data;
  const { history, visibleHistory, historyBefore } = historyState;

  if (!selected) {
    return (
      <>
        <input
          ref={newChatFilePick}
          type="file"
          multiple
          hidden
          onChange={e => {
            const files = Array.from(e.target.files || []);
            e.target.value = "";
            onAddNewChatFiles(files);
          }}
        />
        <NewConversationHome
          key={inputOwner}
          draft={setup}
          text={draft}
          projects={projects}
          heading={readerHeading}
          blockedReason={setupDestinationError || newChatBlockedReason}
          busy={busy && creatingChat}
          error={error}
          onDismissError={onDismissNewChatError}
          pendingMessage={pendingMessage}
          onNewProject={onOpenProjectCreation}
          sendBlocked={firstSendBlocked}
          hasAttachments={newChatFilesForOwner.length > 0}
          attachments={
            <LocalFileChips
              files={newChatFilesForOwner.filter(
                entry => !pendingMessage?.localFiles?.some(pendingEntry => pendingEntry.id === entry.id),
              )}
              busy={busy && creatingChat}
              onRemove={onRemoveNewChatFile}
            />
          }
          onFiles={onDropNewChatFiles}
          onPasteText={onPasteNewChatText}
          addMenu={
            <ComposerAddMenu
              owner=""
              allowFiles={true}
              active={!settingsVisible && chatActive}
              disabled={busy || !!setup.attempt}
              attachmentsBusy={false}
              existingAttachments={[]}
              selectedAttachmentCount={newChatFilesForOwner.length}
              maxMessageAttachments={MAX_MESSAGE_ATTACHMENTS}
              onPickFiles={accept => {
                const input = newChatFilePick.current;
                if (!input) return;
                input.accept = accept;
                input.click();
              }}
              onAttach={() => {}}
              onAppend={(_owner, value) => onAppendNewChatDraft(value)}
            />
          }
          slashMenu={
            <ComposerSlashMenu
              open={newChatSlash.open}
              pending={newChatSlash.pending}
              loading={newChatSlash.loading}
              listboxId={newChatSlash.listboxId}
              menuRef={newChatSlash.menuRef}
              items={newChatSlash.items}
              activeIndex={newChatSlash.activeIndex}
              onActiveIndexChange={newChatSlash.setActiveIndex}
              onSelect={newChatSlash.selectItem}
            />
          }
          slashOpen={newChatSlash.open}
          slashListboxId={newChatSlash.listboxId}
          slashActiveOptionId={newChatSlash.activeOptionId}
          onSlashKeyDown={newChatSlash.handleKeyDown}
          onSlashCaretChange={newChatSlash.setCaret}
          canSubmitSlashBuiltin={newChatSlash.isBuiltinSubmission}
          composerInputRef={newChatComposerInput}
          composerComposingRef={newChatComposing}
          permissions={permissionControl}
          model={
            <ComposerModel
              control={modelControl}
              onSettings={onOpenSettings}
              onOpenCliSettings={onOpenCliSettings}
              engineBinding={newChatEngine}
              onEngineBindingChange={onNewChatEngineChange}
              sessionBudget={newExecution.contextLimit ?? 0}
              budgetDisabled={busy || !!setup.attempt}
              onResetSessionBudget={onResetNewChatBudget}
            />
          }
          voiceControl={voiceControl}
          onChange={onSetupChange}
          onText={onNewChatTextChange}
          onConfirm={onConfirmNewChat}
          onReturn={returnToId ? onReturnToConversation : undefined}
        >
          {recoverDrafts}
        </NewConversationHome>
      </>
    );
  }

  return (
    <div className={`conversation-reading think-${thinkMode} output-${outputMode}`}>
      {thread?.forkOf && <ForkOrigin key={"origin:" + selected} chat={thread} onOpen={onShowConversation} />}
      {thread?.handoffFrom && (
        <SupervisionBanner
          thread={thread}
          takeoverBusy={takeoverBusy}
          onOpenParent={onShowConversation}
          onToggleTakeover={onToggleTakeover}
        />
      )}
      <SupervisedWorkersStrip workers={supervisedWorkers} onOpenWorker={onShowConversation} />
      <HistoryControls state={historyState} />
      <ConversationTimeline
        key={`${selected}:${rewindEpoch}`}
        events={visibleHistory?.events || []}
        nativeRuns={historyBefore ? pastNativeRuns : currentNativeRuns}
        historyLoading={!visibleHistory && history.isPending}
        importRecovery={importRecovery}
        active={!historyBefore && !!thread?.runtime?.active && !nativeEnd}
        runId={historyBefore ? undefined : thread?.runtime?.run_id}
        activeRunId={thread?.runtime?.active && !nativeEnd ? thread.runtime.run_id : undefined}
        runStatus={historyBefore ? undefined : thread?.runtime?.state}
        awaitingApproval={pendingApproval}
        awaitingQuestion={!!question}
        submitting={busy}
        pendingMessage={conversationVisible && !historyBefore ? pendingMessage : undefined}
        localPreviews={localPreviews}
        showFollowups={conversationVisible && !historyBefore}
        onMessageSettled={onMessageSettled}
        onRestoreFollowup={onRestoreFollowup}
        onRewindQueued={onRewindQueued}
        onRewindLastTurn={onRewindLastTurn}
        onEditResendLastTurn={onEditResendLastTurn}
        rewinding={rewinding}
        onFailedFollowupsChange={onFailedFollowupsChange}
        onSummary={onSummary}
        conversationId={selected}
        onReview={onReview}
        subtasks={agents.error ? undefined : agents.data?.tasks}
        onSubtask={onSubtask}
        conversations={conversations.data?.threads}
        onOpenConversation={onShowConversation}
        onSources={onSources}
        onArtifact={(id, version, imageLabel, artifactLabel) =>
          onArtifact(id, version, imageLabel, artifactLabel || t("成果"))
        }
        onDiscuss={onDiscuss}
        onSendReply={onSendReply}
        onForkAt={onForkAt}
        forkBusy={forkBusy}
        onEvidence={onEvidence}
      />
    </div>
  );
}
