// AgentHome 活跃会话输入区与可恢复草稿面板。
import type { ClipboardEvent, KeyboardEvent, ReactNode, RefObject } from "react";
import { BackgroundTasksDock } from "../BackgroundTasksDock";
import { ComposerAddMenu } from "../ComposerAddMenu";
import { attachmentNeedsReselection, LocalFileChips, MessageAttachments } from "../ComposerInputs";
import { ComposerModel, modelInputCeiling, type useComposerModel } from "../ComposerModel";
import { ComposerFeedback } from "../ComposerRunStatus";
import { ComposerSlashMenu, type useComposerSlash } from "../ComposerSlashMenu";
import type { PendingUserMessage } from "../ConversationTimeline";
import type { WorktreeChoice } from "../ConversationWorkspace";
import type { Attachment, EngineBinding, ExecutionConfig } from "../generated";
import type { ReviewLocation } from "../InlineCodeChanges";
import { LegacyContextButton } from "../LegacyRunStatus";
import { ComposerApproval, type usePermissionRequests } from "../PermissionReview";
import { RunningChanges } from "../RunChanges";
import { UiIcon } from "../UiIcon";
import { useUiLanguage } from "../UiLanguage";
import type { RunningSendMode } from "../useComposerRequests";
import { MAX_MESSAGE_ATTACHMENTS, type useConversationAttachments } from "../useConversationAttachments";
import type { ReferenceFolderItem } from "./agentHomeHelpers";
import type { useAgentHomeData } from "./useAgentHomeData";

type ApprovalRequest = NonNullable<ReturnType<typeof usePermissionRequests>["data"]>["requests"][number];
type PendingWorktree = WorktreeChoice & { reason?: string };

export function RecoveredDraftsPanel({
  recoveredDrafts,
  failedSendDrafts,
  disabled,
  onOpenFailedSendDraft,
  onMergeRecoveredDraft,
}: {
  recoveredDrafts: readonly [string, string][];
  failedSendDrafts: readonly [string, string][];
  disabled: boolean;
  onOpenFailedSendDraft: (key: string) => void;
  onMergeRecoveredDraft: (key: string) => void;
}) {
  const { t } = useUiLanguage();
  if (recoveredDrafts.length + failedSendDrafts.length === 0) return null;
  return (
    <details className="composer-recovered">
      <summary>
        {failedSendDrafts.length
          ? t("可恢复的草稿 · {n}", { n: recoveredDrafts.length + failedSendDrafts.length })
          : <>未建档的本机草稿 · {recoveredDrafts.length}</>}
      </summary>
      {failedSendDrafts.map(([key, text]) => (
        <div key={key}>
          <pre>{text}</pre>
          <button type="button" disabled={disabled} onClick={() => onOpenFailedSendDraft(key)}>
            {t("换到输入框")}
          </button>
        </div>
      ))}
      {recoveredDrafts.map(([key, text]) => (
        <div key={key}>
          <pre>{text}</pre>
          <button type="button" disabled={disabled} onClick={() => onMergeRecoveredDraft(key)}>
            加入当前草稿
          </button>
        </div>
      ))}
    </details>
  );
}

export function AgentHomeComposer({
  selected,
  data,
  attachmentsState,
  draft,
  active,
  busy,
  projectBusy,
  pendingApproval,
  locallyDismissedWaiting,
  suppressStaleScheduledWaiting,
  showScrollBottom,
  scrollHasNew,
  onScrollToLatest,
  rewindUndoBar,
  recoverDrafts,
  existingAttachments,
  draftAttachmentCount,
  localFiles,
  pendingMessage,
  referenceFolders,
  hasActiveProject,
  activeSlash,
  filePick,
  composerInput,
  composing,
  permissionControl,
  modelControl,
  runningSendMode,
  interjectionHandoff,
  composerPrimaryMode,
  rewindingOrUndoing,
  resumingRun,
  resumableRun,
  sendFeedback,
  persistentSendFeedback,
  error,
  composerNotice,
  isScheduledWaiting,
  dismissingWaiting,
  chosenWorktree,
  worktreePending,
  voiceControl,
  onOpenCodeReview,
  onOpenAgent,
  onInspectEvidence,
  onSend,
  onRemoveAttachment,
  onRemoveNewChatFile,
  onPaste,
  onKeyDown,
  onChangeDraft,
  onAttachReferenceFolder,
  onRemoveReferenceFolder,
  onPickFiles,
  onAppendDraft,
  onOpenSettings,
  onOpenCliSettings,
  onEngineBindingChange,
  onSaveContextLimit,
  onSaveCompactPercent,
  onSaveExecutionPatch,
  onOpenContextDetails,
  onRunningSendModeChange,
  onStopActiveRun,
  onResumeInterruptedRun,
  onDismissError,
  onDismissScheduledWaiting,
  onOpenHandoffTab,
  onRetryNewWorktree,
  onRememberWorktree,
}: {
  selected: string;
  data: ReturnType<typeof useAgentHomeData>;
  attachmentsState: ReturnType<typeof useConversationAttachments>;
  draft: string;
  active: boolean;
  busy: boolean;
  projectBusy: boolean;
  pendingApproval?: ApprovalRequest;
  locallyDismissedWaiting: boolean;
  suppressStaleScheduledWaiting: boolean;
  showScrollBottom: boolean;
  scrollHasNew: boolean;
  onScrollToLatest?: () => void;
  rewindUndoBar: ReactNode;
  recoverDrafts: ReactNode;
  existingAttachments: Attachment[];
  draftAttachmentCount: number;
  localFiles: { id: string; file: File }[];
  pendingMessage?: PendingUserMessage;
  referenceFolders: ReferenceFolderItem[];
  hasActiveProject: boolean;
  activeSlash: ReturnType<typeof useComposerSlash>;
  filePick: RefObject<HTMLInputElement | null>;
  composerInput: RefObject<HTMLTextAreaElement | null>;
  composing: RefObject<boolean>;
  permissionControl: ReactNode;
  modelControl: ReturnType<typeof useComposerModel>;
  runningSendMode: RunningSendMode;
  interjectionHandoff: boolean;
  composerPrimaryMode: "stop" | "resume" | "send";
  rewindingOrUndoing: boolean;
  resumingRun: boolean;
  resumableRun: boolean;
  sendFeedback: string;
  persistentSendFeedback: string;
  error: string;
  composerNotice?: string;
  isScheduledWaiting: boolean;
  dismissingWaiting: boolean;
  chosenWorktree?: PendingWorktree;
  worktreePending: boolean;
  voiceControl: ReactNode;
  onOpenCodeReview: (initial?: ReviewLocation) => void;
  onOpenAgent: (id?: string, run?: string) => void;
  onInspectEvidence: (action: string | null, run?: string, owner?: string) => void;
  onSend: (text?: string) => void;
  onRemoveAttachment: (id: string) => void;
  onRemoveNewChatFile: (id: string) => void;
  onPaste: (e: ClipboardEvent<HTMLTextAreaElement>) => void;
  onKeyDown: (e: KeyboardEvent<HTMLTextAreaElement>) => void;
  onChangeDraft: (value: string, caret: number | null) => void;
  onAttachReferenceFolder: () => void;
  onRemoveReferenceFolder: (resourceId: string) => void;
  onPickFiles: (accept: string) => void;
  onAppendDraft: (owner: string, text: string) => void;
  onOpenSettings: () => void;
  onOpenCliSettings: () => void;
  onEngineBindingChange: (binding: EngineBinding | null) => Promise<void>;
  onSaveContextLimit: (limit: number) => Promise<ExecutionConfig>;
  onSaveCompactPercent: (percent: number) => Promise<ExecutionConfig>;
  onSaveExecutionPatch: (
    patch: Partial<Pick<ExecutionConfig, "contextLimit" | "compactThresholdPercent">>,
  ) => Promise<ExecutionConfig>;
  onOpenContextDetails: () => void;
  onRunningSendModeChange: (mode: RunningSendMode) => void;
  onStopActiveRun: () => void;
  onResumeInterruptedRun: () => void;
  onDismissError?: () => void;
  onDismissScheduledWaiting: () => void;
  onOpenHandoffTab: () => void;
  onRetryNewWorktree: () => void;
  onRememberWorktree: () => void;
}) {
  const { t } = useUiLanguage();
  const {
    thread, draftOwner, availableScope, currentScope, codeResources, historyState,
    conversations, agents, nativeEnd, approvals, question, delegationReply, execution, chosen,
  } = data;
  const {
    attachments, scopeBusy, selectedAttachmentIds, pendingUploads, localPreviews,
    importFiles, cancelPendingUpload, addAttachmentSelection,
  } = attachmentsState;
  const runtime = thread?.runtime;
  const historyEvents = historyState.history.data?.events;
  const historyError = historyState.history.error?.message;

  return (
    <>
      {showScrollBottom && onScrollToLatest && (
        <button
          type="button"
          className="composer-scroll-bottom"
          data-has-new={scrollHasNew || undefined}
          onClick={onScrollToLatest}
          aria-label={t(scrollHasNew ? "有新内容，返回底部" : "返回底部")}
          title={t(scrollHasNew ? "有新内容，返回底部" : "返回底部")}
        >
          <UiIcon name="arrow-down" />
        </button>
      )}
      {thread?.runtime?.active && thread.runtime.run_id && (
        <RunningChanges
          key={selected + ":" + thread.runtime.run_id}
          conversationId={selected}
          runId={thread.runtime.run_id}
          accessVersion={availableScope?.revision}
          onReview={onOpenCodeReview}
        />
      )}
      {selected && !thread?.subtaskOf && !thread?.readonlyEvidence && (
        <BackgroundTasksDock
          key={"bg:" + selected}
          conversationId={selected}
          events={historyEvents ?? []}
          subtasks={agents.error ? undefined : agents.data?.tasks}
          runId={thread?.runtime?.run_id}
          active={!!thread?.runtime?.active && !nativeEnd}
          onOpenSubtask={task => onOpenAgent(task.id, task.runId)}
          onInspectEvidence={(actionId, run) => onInspectEvidence(actionId, run)}
        />
      )}
      {thread?.readonlyEvidence && (
        <section aria-label="只读证据追问">
          <strong>正在讨论这一步</strong>
          <span>依据已保存的动作记录回答</span>
          <button
            onClick={() => {
              const source = thread.questionOf!;
              onInspectEvidence(source.actionId, source.runId || "", source.conversationId);
            }}
          >
            返回原始证据
          </button>
        </section>
      )}
      {runtime?.active && approvals.isError && (
        <div role="alert">
          {t("批准记录暂不可读取")}{" "}
          <button type="button" onClick={() => void approvals.refetch()}>{t("重试")}</button>
        </div>
      )}
      {pendingApproval && (
        <ComposerApproval key={pendingApproval.id} row={pendingApproval} refetch={approvals.refetch} />
      )}
      {!pendingApproval && question && !busy && !locallyDismissedWaiting && (
        <section className="composer-question" role="group" aria-label={t("需要你的选择")} aria-live="polite">
          <strong>{delegationReply ? t("委托需要你答复") : t("Agent 需要你选择")}</strong>
          <p>{question.question}</p>
          {(question.options.length > 0 || delegationReply) && (
            <div className="composer-question-options">
              {question.options.map((option, index) => (
                <button
                  key={index}
                  type="button"
                  disabled={scopeBusy || !!thread?.runtime?.active}
                  onClick={() => onSend(option)}
                >
                  {option}
                </button>
              ))}
              {delegationReply && (
                <button
                  type="button"
                  disabled={!draft.trim() || scopeBusy || !!thread?.runtime?.active}
                  onClick={() => onSend(draft)}
                >
                  回复委托
                </button>
              )}
            </div>
          )}
          <small>{t("也可以在下方输入自己的回复。")}</small>
        </section>
      )}
      {rewindUndoBar}
      {recoverDrafts}
      {selected && (
        <MessageAttachments
          key={selected}
          conversationId={selected}
          items={selectedAttachmentIds.flatMap(
            id =>
              attachments.data?.attachments.find(
                a => a.id === id && (a.permission === "read" || attachmentNeedsReselection(a)),
              ) ?? [],
          )}
          pending={pendingUploads}
          localPreviews={localPreviews}
          busy={busy || scopeBusy}
          onRemove={onRemoveAttachment}
          onCancelPending={cancelPendingUpload}
        />
      )}
      {selected && (
        <LocalFileChips
          files={localFiles.filter(
            entry => !pendingMessage?.localFiles?.some(pendingEntry => pendingEntry.id === entry.id),
          )}
          busy={busy}
          onRemove={onRemoveNewChatFile}
        />
      )}
      <ComposerSlashMenu
        open={activeSlash.open}
        pending={activeSlash.pending}
        loading={activeSlash.loading}
        listboxId={activeSlash.listboxId}
        menuRef={activeSlash.menuRef}
        items={activeSlash.items}
        activeIndex={activeSlash.activeIndex}
        onActiveIndexChange={activeSlash.setActiveIndex}
        onSelect={activeSlash.selectItem}
      />
      <form
        className="cmain"
        onSubmit={e => {
          e.preventDefault();
          if (!composing.current) onSend();
        }}
        onDragOver={e => {
          if (e.dataTransfer.types.includes("Files")) e.preventDefault();
        }}
        onDrop={e => {
          if (e.dataTransfer.files.length) {
            e.preventDefault();
            void importFiles(Array.from(e.dataTransfer.files));
          }
        }}
      >
        <input
          ref={filePick}
          type="file"
          multiple
          hidden
          onChange={e => {
            const files = Array.from(e.target.files || []);
            e.target.value = "";
            void importFiles(files);
          }}
        />
        <label htmlFor="agent-composer" className="sr-only">{t("告诉 Agent 你想做什么")}</label>
        <div className="composer-text-slot">
          <textarea
            ref={composerInput}
            id="agent-composer"
            rows={1}
            aria-describedby="composer-feedback"
            disabled={!!thread?.subtaskOf || !!thread?.archived}
            value={draft}
            aria-expanded={activeSlash.open ? true : undefined}
            aria-controls={activeSlash.open ? activeSlash.listboxId : undefined}
            aria-activedescendant={activeSlash.activeOptionId}
            placeholder={t("告诉 Agent 你想做什么…")}
            onCompositionStart={() => {
              composing.current = true;
            }}
            onCompositionEnd={() => {
              composing.current = false;
            }}
            onPaste={onPaste}
            onKeyDown={onKeyDown}
            onSelect={e => activeSlash.setCaret(e.currentTarget.selectionStart)}
            onClick={e => activeSlash.setCaret(e.currentTarget.selectionStart)}
            onKeyUp={e => activeSlash.setCaret(e.currentTarget.selectionStart)}
            onChange={e => onChangeDraft(e.target.value, e.currentTarget.selectionStart)}
          />
        </div>
        <div className="composer-toolbar">
          <ComposerAddMenu
            owner={selected}
            active={active}
            disabled={!draftOwner || busy || currentScope.isPending}
            attachmentsBusy={scopeBusy}
            scopeRevision={availableScope?.revision}
            existingAttachments={existingAttachments}
            selectedAttachmentCount={draftAttachmentCount}
            maxMessageAttachments={MAX_MESSAGE_ATTACHMENTS}
            referenceFolders={referenceFolders}
            onAttachReferenceFolder={hasActiveProject ? onAttachReferenceFolder : undefined}
            onRemoveReferenceFolder={hasActiveProject ? onRemoveReferenceFolder : undefined}
            onPickFiles={onPickFiles}
            onAttach={id => addAttachmentSelection(selected, id, false)}
            onAppend={onAppendDraft}
          />
          {permissionControl}
          <span className="cspacer" />
          <ComposerModel
            key={"composer-model:" + selected}
            control={modelControl}
            onSettings={onOpenSettings}
            onOpenCliSettings={onOpenCliSettings}
            engineBinding={thread?.engineBinding ?? null}
            onEngineBindingChange={onEngineBindingChange}
            sessionBudget={execution.data && !execution.error ? chosen.contextLimit ?? 0 : undefined}
            budgetDisabled={
              scopeBusy ||
              !!thread?.subtaskOf ||
              !!thread?.readonlyEvidence ||
              !!thread?.archived ||
              (!!selected && !execution.data)
            }
            onResetSessionBudget={() => onSaveContextLimit(0)}
            onRequestDetails={onOpenContextDetails}
          />
          <LegacyContextButton
            key={selected}
            id={selected}
            runId={thread?.runtime?.run_id}
            limit={chosen.contextLimit || 0}
            compactPercent={chosen.compactThresholdPercent ?? 80}
            modelWindow={modelInputCeiling(modelControl.models.data?.effective?.main?.capabilities)}
            engineBinding={thread?.engineBinding ?? null}
            active={!!(runtime?.active && !nativeEnd)}
            disabled={
              projectBusy ||
              !!thread?.subtaskOf ||
              !!thread?.readonlyEvidence ||
              !!thread?.archived ||
              (!!selected && !execution.data)
            }
            onLimitChange={onSaveContextLimit}
            onCompactPercentChange={onSaveCompactPercent}
            onExecutionPatch={onSaveExecutionPatch}
            onDetails={onOpenContextDetails}
          />
          {((runtime?.active && !nativeEnd) || interjectionHandoff) && !thread?.subtaskOf && (
            <select
              className="composer-send-mode"
              data-composer-send-mode
              aria-label={t("运行中插话方式")}
              title={t("选择运行中发送消息的打断方式")}
              disabled={interjectionHandoff && !(runtime?.active && !nativeEnd)}
              value={runningSendMode}
              onChange={e => onRunningSendModeChange(e.target.value as RunningSendMode)}
            >
              <option value="steer">{t("等本步完成再插话")}</option>
              <option value="interrupt_now">{t("立即打断重审")}</option>
              <option value="queued">{t("等本轮结束再发送")}</option>
            </select>
          )}
          {voiceControl}
          {composerPrimaryMode === "stop" ? (
            <button
              type="button"
              id="stop"
              className="composer-primary-action"
              data-composer-action="stop"
              title={t("停止")}
              aria-label={t("请求停止")}
              disabled={!!thread?.subtaskOf || rewindingOrUndoing}
              onClick={onStopActiveRun}
            >
              <span key="stop" className="composer-action-icon"><UiIcon name="stop" /></span>
            </button>
          ) : composerPrimaryMode === "resume" ? (
            <button
              type="button"
              id="go"
              className="primary composer-primary-action composer-resume-run"
              data-composer-action="resume"
              data-resuming={resumingRun ? "true" : undefined}
              disabled={resumingRun}
              aria-label={t(resumingRun ? "正在恢复…" : "继续原任务")}
              title={t(resumingRun ? "正在恢复…" : "继续原任务")}
              onClick={onResumeInterruptedRun}
            >
              <span key={resumingRun ? "resuming" : "resume"} className="composer-action-icon">
                <UiIcon name={resumingRun ? "reload" : "play"} />
              </span>
            </button>
          ) : (
            <button
              id="go"
              className="primary composer-primary-action"
              data-composer-action="send"
              type="submit"
              disabled={!!sendFeedback && !activeSlash.isBuiltinSubmission}
              aria-label={t("发送")}
              title={activeSlash.isBuiltinSubmission ? t("执行") : sendFeedback || t("发送")}
            >
              <span key="send" className="composer-action-icon"><UiIcon name="send" /></span>
            </button>
          )}
        </div>
        <ComposerFeedback
          runtime={runtime}
          end={nativeEnd}
          events={historyError && !nativeEnd && runtime?.active ? undefined : historyEvents}
          runtimeReadFailed={!!conversations.error}
          awaitingApproval={!!pendingApproval}
          interjectionHandoff={interjectionHandoff}
          forceWaitingStatus={isScheduledWaiting}
          suppressWaitingStatus={suppressStaleScheduledWaiting}
          sendFeedback={persistentSendFeedback}
          idleHint={!persistentSendFeedback}
          error={error || historyError}
          onDismissError={onDismissError}
          canResumeRun={resumableRun}
          resumingRun={resumingRun}
          notice={composerNotice}
        >
          {isScheduledWaiting && (
            <button
              type="button"
              className="composer-dismiss-waiting-btn"
              disabled={dismissingWaiting}
              onClick={onDismissScheduledWaiting}
            >
              {t(dismissingWaiting ? "正在结束等待…" : "结束本次等待")}
            </button>
          )}
        </ComposerFeedback>
        {chosenWorktree && worktreePending && (
          <div className="conversation-worktree-choice">
            {chosenWorktree.reason && <span role="status">{chosenWorktree.reason}</span>}
            {codeResources.some(resource => (resource.worktreeOf || resource.id) === chosenWorktree.resourceId) ? (
              <button type="button" disabled={busy || scopeBusy} onClick={onOpenHandoffTab}>
                核对工作树
              </button>
            ) : (
              <button type="button" disabled={busy || scopeBusy} onClick={onRetryNewWorktree}>
                重试准备工作树
              </button>
            )}
            <button
              type="button"
              disabled={busy || scopeBusy || !availableScope}
              onClick={onRememberWorktree}
            >
              使用当前工作范围
            </button>
          </div>
        )}
      </form>
    </>
  );
}
