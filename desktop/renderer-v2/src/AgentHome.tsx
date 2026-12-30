// 对话页协调草稿、资料、运行和证据入口；轮次状态、执行配置与授权范围分别读取后端记录。
// 主要引用方包括 `App.tsx`。

import { useUiLanguage } from "./UiLanguage";
import { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState, type ClipboardEvent, type KeyboardEvent, type Ref } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useApplicationSettings } from "./ApplicationSettings";
import type { ChromeCommand } from "./App";
import { api, APIError, loadJSON, queryString, saveJSON, trackFollowup } from "./client";
import { setConversationEngine } from "./cliEnginesApi";
import { useComposerModel } from "./ComposerModel";
import { ComposerPermissions, type PermissionMode } from "./ComposerPermissions";
import { handleComposerEnterKey } from "./composerShortcuts";
import { useComposerSlash } from "./ComposerSlashMenu";
import { useConversationDock } from "./ConversationDock";
import { ConversationExportMenu } from "./ConversationExportMenu";
import { ConversationHistoryRail } from "./ConversationHistoryRail";
import { ConversationLayout, useNarrowConversationSidebar } from "./ConversationLayout";
import type { WebSource } from "./ConversationSideTabs";
import type { ConversationWorkflowPane } from "./ConversationWorkflowSettings";
import { requestConversationDelegationDraft } from "./DelegationControl";
import { executorConfig, needsExecutor } from "./executorEntry";
import { FirstRunOnboardingModal } from "./FirstRunOnboardingModal";
import type { Delegation, EngineBinding, EvidenceAction, ExecutionConfig, RestorationPlan } from "./generated";
import { PanelVisible } from "./PanelVisibility";
import { RepositoryImportHelp, repositoryImportIssue } from "./RepositoryImportHelp";
import type { ResourceSidePage } from "./ResourceLinks";
import { RoleHeartbeat } from "./RoleHeartbeat";
import { ScheduledTasks } from "./ScheduledTasks";
import { appendDraftText, type DraftTarget, type PendingHandoff, type WriteActiveDraft } from "./ToolHandoff";
import { useToast } from "./ui";
import { UiIcon } from "./UiIcon";
import { useComposerDrafts } from "./useComposerDrafts";
import { useComposerRequests, type RunningSendMode } from "./useComposerRequests";
import { MAX_MESSAGE_ATTACHMENTS, useConversationAttachments } from "./useConversationAttachments";
import { useConversationDiscussion } from "./useConversationDiscussion";
import { useConversationHistoryNavigation } from "./useConversationHistoryNavigation";
import { useConversationNavigation } from "./useConversationNavigation";
import { useConversationProjects } from "./useConversationProjects";
import { useConversationReview } from "./useConversationReview";
import { useConversationScheduling } from "./useConversationScheduling";
import { useConversationScroll } from "./useConversationScroll";
import { useConversationSideTabs } from "./useConversationSideTabs";
import { useNewConversationCreation, useNewConversationSetup } from "./useNewConversationCreation";
import { mergeDictationTranscript, VoiceDictationButton } from "./VoiceDictationButton";
import type { AtlasActivity } from "./workroomAtlasData";
import { WorkroomChangeLinks, type WorkroomFileTarget } from "./WorkroomChangeLink";
import "./conversation-composer.css";
import "./conversation-record.css";
import {
  collectAndClearQueuedFollowups,
  executeConversationSend,
  executeEditResendLastTurn,
  executeRewindQueued,
} from "./home/agentHomeActions";
import {
  buildActiveSlashBuiltins,
  buildNewChatSlashBuiltins,
  computePersistentSendFeedback,
  computeSendReason,
  CONVERSATIONS_BASE,
  extractRestoredAttachmentIds,
  filterExistingAttachments,
  formatRewindFeedback,
  loadUndoableRewinds,
  PERMANENT_UNDO_ERROR_CODES,
  SLASH_FILE_ACCEPT,
  UNDOABLE_REWINDS_STORAGE_KEY,
  type RewindResponse,
  type RewindUndoResponse,
  type UndoableRewind,
} from "./home/agentHomeHelpers";
import {
  delegateConversationRestoration,
  executeChangePolicy,
  executeForkFromMessage,
  executeRefreshAfterRewind,
  executeResumeInterruptedRun,
  executeSaveExecutionPatch,
  executeToggleSandboxDraft,
  executeToggleTakeover,
} from "./home/agentHomeMutations";
import { AgentHomeComposer, RecoveredDraftsPanel } from "./home/AgentHomeComposer";
import { AgentHomeDialogs } from "./home/AgentHomeDialogs";
import { AgentHomeFeed } from "./home/AgentHomeFeed";
import { AgentHomeCaption, AgentHomeProgressPanel, AgentHomeToolbar } from "./home/AgentHomeHeader";
import { AgentHomeSidebar } from "./home/AgentHomeSidebar";
import { AgentHomeSidePanel } from "./home/AgentHomeSidePanel";
import { useAgentHomeData } from "./home/useAgentHomeData";
import {
  useAgentHomeOnboarding,
  useInterjectionHandoff,
  usePendingMessageSettlement,
  useScheduledWaitingDismiss,
} from "./home/useAgentHomeRuntime";
import {
  useAgentBrowserTabs,
  useAgentHomeSideControllers,
  useFailedFollowupsState,
  useNewChatLocalFiles,
  useReceiptReconciliation,
  useReferenceFolderActions,
} from "./home/useAgentHomeSupport";

const base = CONVERSATIONS_BASE;

// 草稿、待确认操作和侧栏按所有者保存，异步回执归属于发起时的会话。
export function AgentHome({
  onWorkbench, onOpenWorkroomFile, handoff, onHandoffHandled, selected, onSelection: select,
  onConversationDeleted, onDraftTarget, draftWriter, onNewChatBlockedReason, sidebarOpen,
  onHideSidebar, chromeCommand, chatActive, schedulesActive, onOpenSchedules, onOpenChat,
  linkPages, onCloseLinkPage, onOpenWeb, onOpenImageArtifact, onOpenArtifact, atlasWatchOwner, onAtlasActivity,
}: {
  onWorkbench: () => void; onOpenWorkroomFile: (file: WorkroomFileTarget) => void;
  handoff?: PendingHandoff; onHandoffHandled: () => void; selected: string; onSelection: (id: string) => void;
  onConversationDeleted?: (id: string) => void; onNewChatBlockedReason: (reason: string) => void;
  onDraftTarget?: (target: DraftTarget | undefined) => void; draftWriter?: Ref<WriteActiveDraft>;
  sidebarOpen: boolean; onHideSidebar: () => void; chromeCommand?: ChromeCommand;
  chatActive: boolean; schedulesActive: boolean; onOpenSchedules: () => void; onOpenChat: () => void;
  linkPages: readonly ResourceSidePage[]; onCloseLinkPage: (id: string) => void;
  onOpenImageArtifact: (owner: string, artifactId: string, versionId: string, label: string) => string | undefined;
  onOpenArtifact: (owner: string, artifactId: string, versionId: string, label: string) => string | undefined;
  onOpenWeb: (owner: string, url: URL) => void;
  atlasWatchOwner?: string; onAtlasActivity?: (activity: AtlasActivity) => void;
}) {
  const { t, locale } = useUiLanguage();
  const { toast, dismiss } = useToast();
  const queryClient = useQueryClient();
  const [forkingMessage, setForkingMessage] = useState(false);
  const forkingMessageRef = useRef(false);
  const [rewindingOwners, setRewindingOwners] = useState<Record<string, boolean>>({});
  const rewindingRef = useRef(new Set<string>());
  const rewindingQueuedRef = useRef(new Set<string>());
  const [rewindEpochs, setRewindEpochs] = useState<Record<string, number>>({});
  const [undoableRewinds, setUndoableRewinds] = useState<Record<string, UndoableRewind>>(() => loadUndoableRewinds());
  const undoableRewindsRef = useRef(undoableRewinds);
  undoableRewindsRef.current = undoableRewinds;
  useEffect(() => { saveJSON(UNDOABLE_REWINDS_STORAGE_KEY, undoableRewinds); }, [undoableRewinds]);
  const [undoingRewinds, setUndoingRewinds] = useState<Record<string, boolean>>({});
  const undoingRewindRef = useRef(new Set<string>());
  const [dockedProjectPanel, setDockedProjectPanel] = useState<"" | "activity" | "work">("");
  const emptyDraftFeedback = t("输入内容后发送。");
  const {
    preferences, theme, openSettings, openSettingsAt, closeSettings,
    workflowSettings, workflowVisible, newExecution, setNewExecution, display: look, settingsVisible,
  } = useApplicationSettings();
  const visible = chatActive && !settingsVisible;
  const narrowSidebar = useNarrowConversationSidebar();
  const sidebarDrawerOpen = visible && sidebarOpen && narrowSidebar;
  const {
    selectionRef, drawerActive, readerHeading, showConversation, closeSidebarDrawer, selectFromSidebar, focusReader,
  } = useConversationNavigation(
    selected, select, sidebarDrawerOpen, onHideSidebar,
    () => closeSettings(false), () => historyNavigation.reset(),
  );
  const consumedHandoff = useRef(0);
  useEffect(() => { if (needsExecutor(newExecution)) setNewExecution(executorConfig(newExecution)); }, [newExecution, setNewExecution]);
  const registeredDock = useConversationDock();
  const conversationDock = registeredDock?.owner === selected ? registeredDock : null;
  const conversationVisible = !settingsVisible && (chatActive || conversationDock?.expanded === true);
  const composing = useRef(false);
  const destination = useNewConversationSetup(selected);
  const { route: setupRoute, routeRef: setupRouteRef, inputOwner, setup } = destination;
  const composerDrafts = useComposerDrafts(inputOwner);
  const {
    drafts, draft, setDrafts, appendSavedDraft, busy, isSubmitting, setBusy,
    pendingMessage, presentMessage, settleMessage, failedSendDrafts,
    restoreFailedSendDraft, restoreDraftToComposer, stashRecoverableDraft, openFailedSendDraft,
  } = composerDrafts;
  const draftEditRevisionsRef = useRef<Record<string, number>>({});
  const [draftEditRevisions, setDraftEditRevisions] = useState<Record<string, number>>({});
  function bumpDraftEditRevision(ownerKey: string) {
    const next = (draftEditRevisionsRef.current[ownerKey] ?? 0) + 1;
    draftEditRevisionsRef.current = { ...draftEditRevisionsRef.current, [ownerKey]: next };
    setDraftEditRevisions(old => ({ ...old, [ownerKey]: next }));
  }
  const readDraftEditRevision = (ownerKey: string) => draftEditRevisionsRef.current[ownerKey] ?? 0;
  const { sendComposerMessage, sendExistingReply } = useComposerRequests();
  const [runningSendMode, setRunningSendMode] = useState<RunningSendMode>(() => {
    const saved = loadJSON<string>("composer-running-send-mode", "steer");
    return saved === "interrupt_now" || saved === "queued" ? saved : "steer";
  });
  useEffect(() => { saveJSON("composer-running-send-mode", runningSendMode); }, [runningSendMode]);
  const [executionOwners, setExecutionOwners] = useState<Record<string, boolean>>({});
  const executionBusy = !!executionOwners[selected];
  function setExecutionBusy(value: boolean, owner = selected) {
    setExecutionOwners(old => (old[owner] === value ? old : { ...old, [owner]: value }));
  }
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [globalError, setGlobalError] = useState("");
  const error = errors[inputOwner] || globalError;
  function setError(value: string, owner = inputOwner) { setErrors(old => ({ ...old, [owner]: value })); }
  const fail = (e: unknown, owner = selected) => setError(e instanceof Error ? e.message : String(e), owner);
  const [workflowPane, setWorkflowPane] = useState<ConversationWorkflowPane>("records");
  const sideTabs = useConversationSideTabs(selected, linkPages, onCloseLinkPage);
  const { side, visibleTab, updateSide, showTab, showTabFor, closeSideTab, toggleCollapsed } = sideTabs;
  const newTabButton = useRef<HTMLButtonElement>(null);
  const browserTabs = useAgentBrowserTabs(selected, showTabFor);
  const openConversationDetails = () => { if (conversationDock) conversationDock.openConversation(); };
  const sideCtrl = useAgentHomeSideControllers({
    selected, sideActive: side.active, showTab, toggleCollapsed, closeSettings, openConversationDetails, setDrafts,
  });
  const { webSources, setWebSources, setSourceFocus, revealConversation, openSideTab, openAgent, toggleSide, recordWebSource } = sideCtrl;
  const reviewState = useConversationReview(selected, revealConversation, openSideTab, closeSideTab);
  const { openCodeReview, inspectEvidence } = reviewState;
  const projectsState = useConversationProjects(
    selected, selectionRef, destination, getNewChatBlockedReason, showNewChatSetup, closeSidebarDrawer,
    conversationVisible || (schedulesActive && !settingsVisible),
  );
  const { projects, destinationError: setupDestinationError, projectBusy, folderOpening, openProjectCreation, openProjectRemoval, changeProjectVisibility, openProjectDeletion, projectDeletion } = projectsState;
  const messageElement = useRef<HTMLElement>(null);
  const data = useAgentHomeData({
    selected, selectionRef, select, conversationVisible, workflowVisible, settingsVisible,
    visibleTab, sideTabs: side.tabs, updateSide, conversationDock, messageElement, setup, newExecution,
    atlasWatchOwner, onAtlasActivity, onOpenWorkroomFile, queryClient,
  });
  const {
    seen, conversations, threadsRef, sidebarThreads, thread, draftOwner, agents, execution, currentScope,
    historyState, currentRunId, awaitingQuestion, answerRunId, executionRun, currentConfig,
    runIdForOverview, nativeRun, nativeEnd, profile, approvals, savedPermission, permissionMode,
    sandboxDraft, readOnlyPermission, chosen, availableScope, codeResources, question,
  } = data;
  const { history, visibleHistory, historyBefore } = historyState;
  const [deleteProjectChats, setDeleteProjectChats] = useState(false);
  const projectDeletionChats = useMemo(() => {
    if (!projectDeletion) return 0;
    return (conversations.data?.threads ?? []).filter(
      item => item.projectId === projectDeletion.id && !item.subtaskOf && !item.scheduledPlanId,
    ).length;
  }, [projectDeletion, conversations.data?.threads]);
  const modelControl = useComposerModel();
  const { models } = modelControl;
  useEffect(() => {
    onDraftTarget?.(draftOwner ? { id: draftOwner.id, title: draftOwner.title } : undefined);
  }, [draftOwner?.id, draftOwner?.title, onDraftTarget]);

  function appendActiveDraft(owner: string, text: string, source?: WebSource) {
    if (!owner || draftOwner?.id !== owner || selectionRef.current !== owner) {
      throw Error("当前会话已切换或草稿不可编辑，请重新选择。");
    }
    if (source && !/^https?:\/\//i.test(source.url)) throw Error("无法核对网页来源。");
    appendSavedDraft(owner, text);
    if (source) recordWebSource(owner, source);
  }
  useImperativeHandle(draftWriter, () => appendActiveDraft);
  const { discussion, openDiscussion, closeDiscussion } = useConversationDiscussion(
    selected, thread, selectionRef, select, openConversationDetails, conversations.refetch,
  );
  const forkFromMessage = (offset: number) => executeForkFromMessage({
    owner: selected, offset, thread, generation: visibleHistory?.generation,
    forkingMessageRef, selectionRef, setForkingMessage,
    refetchConversations: conversations.refetch, showConversation, toast, t,
  });
  function showNewChatSetup(projectId: string | null) {
    const route = destination.enter(projectId, selectionRef.current);
    showConversation("");
    closeSidebarDrawer();
    requestAnimationFrame(() => {
      if (setupRouteRef.current === route && !selectionRef.current && !drawerActive.current) {
        readerHeading.current?.focus({ preventScroll: true });
      }
    });
  }
  const attachmentsState = useConversationAttachments(selected, projectBusy || executionBusy, isSubmitting, fail, {
    visible: conversationVisible,
    onClearError: owner => setError("", owner),
    onSelectionLimitReached: owner => toast({
      id: `attachment-selection-limit:${owner}`,
      tone: "warning",
      durationMs: 6500,
      title: t("单条消息最多附带 {n} 个附件，其余已保存到会话附件库（可从 + 菜单分批发送）", { n: MAX_MESSAGE_ATTACHMENTS }),
    }),
    onUploadError: (err, fileName) => toast({
      tone: "danger",
      title: t("附件导入失败"),
      description: `${fileName}：${err instanceof Error ? err.message : String(err)}`,
    }),
  });
  const {
    attachments, attachmentBusy, scopeBusy, selectedAttachmentIds, pendingUploads, localPreviews, importFiles,
    readAttachmentSelection, restoreAttachmentSelection, addAttachmentSelection, discardAttachmentSelection,
    upsertAttachmentCache, removeComposerAttachment,
  } = attachmentsState;
  const existingAttachments = useMemo(
    () => filterExistingAttachments(attachments.data?.attachments, !!attachments.error, selectedAttachmentIds),
    [attachments.error, attachments.data?.attachments, selectedAttachmentIds],
  );
  const {
    newChatFiles, newChatFilesRef, newChatFilePick, plainPasteUntil,
    addNewChatFiles, removeNewChatFile, uploadNewChatFiles, tryConvertMarkdownPaste,
  } = useNewChatLocalFiles({
    inputOwner, isSubmitting, attachmentsList: attachments.data?.attachments, pendingUploads, importFiles,
    removeComposerAttachment, upsertAttachmentCache, addAttachmentSelection, setDrafts, queryClient, toast, dismiss, t,
  });
  const { interjectionHandoff, clearInterjectionForOwner } = useInterjectionHandoff(
    selected, pendingMessage, history.data?.events, thread?.runtime?.run_id,
  );
  usePendingMessageSettlement({
    selected, pendingMessage, events: history.data?.events, runtimeRunId: thread?.runtime?.run_id,
    runtimeActive: thread?.runtime?.active, runtimeState: thread?.runtime?.state,
    conversationVisible, historyBefore, settleMessage,
  });
  const lastVisible = visibleHistory?.events.at(-1);
  const scroll = useConversationScroll(
    messageElement, selected,
    `${visibleHistory?.generation}:${lastVisible?.sourceOffset}:${lastVisible?.seq}:${pendingMessage?.id ?? ""}:${thread?.runtime?.run_id ?? ""}:${thread?.runtime?.active ? 1 : 0}`,
    settingsVisible, historyBefore === 0,
  );
  const historyNavigation = useConversationHistoryNavigation(selected, messageElement, historyState, scroll, setError);
  const { scheduleRequest, scheduledPlan, openScheduledPage, closeScheduledPage, openScheduledConversation } =
    useConversationScheduling(thread?.scheduledPlanId, conversationVisible, {
      onOpenSchedules, onOpenChat, closeSidebarDrawer, selectFromSidebar, focusReader,
      closeHistoryMenu: historyNavigation.closeMenu, jumpToRound: historyNavigation.jumpToRound,
      refreshConversations: conversations.refetch,
    });
  useEffect(() => {
    if (!handoff || consumedHandoff.current === handoff.id) return;
    consumedHandoff.current = handoff.id;
    let owner = handoff.owner;
    if (owner) showConversation(owner);
    else {
      showNewChatSetup(null);
      if (destination.read("")?.attempt) owner = "local-draft:" + crypto.randomUUID();
    }
    setDrafts(old => ({ ...old, [owner]: appendDraftText(old[owner], handoff.text) }));
    onHandoffHandled();
  }, [handoff, onHandoffHandled]);
  useReceiptReconciliation(selectionRef, threadsRef, setError, setGlobalError);

  const filePick = useRef<HTMLInputElement>(null);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const newChatComposerInput = useRef<HTMLTextAreaElement>(null);
  const newChatComposing = useRef(false);
  const [newChatEngine, setNewChatEngine] = useState<EngineBinding | null>(null);
  const [takeoverBusy, setTakeoverBusy] = useState(false);
  const {
    onboardingStatus, onboardingOpen, onboardingRefreshing, pendingOnboardingSend, setPendingOnboardingSend,
    openOnboardingGuide, refreshOnboarding, handleLoginOnboardingEngine, handleCompleteOnboarding, handleSkipOnboarding,
  } = useAgentHomeOnboarding({
    selected, inputOwner, setup, settingsVisible, chatActive, queryClient,
    saveSetup: destination.save, setNewChatEngine, showNewChatSetup,
    bumpDraftEditRevision, setDrafts, composerInput, newChatComposerInput,
  });
  const applyVoiceTranscript = useCallback(
    (owner: string, targetRef: { current: HTMLTextAreaElement | null }, transcript: string) => {
      const el = targetRef.current;
      const range = el && typeof el.selectionStart === "number" && typeof el.selectionEnd === "number"
        ? { start: el.selectionStart, end: el.selectionEnd } : null;
      let nextCaret = 0;
      bumpDraftEditRevision(owner);
      setDrafts(old => {
        const merged = mergeDictationTranscript(old[owner] ?? "", transcript, range);
        nextCaret = merged.caret;
        return { ...old, [owner]: merged.text };
      });
      if (errors[owner]) setError("", owner);
      requestAnimationFrame(() => {
        const field = targetRef.current;
        if (!field) return;
        field.focus();
        try { field.setSelectionRange(nextCaret, nextCaret); } catch {}
      });
    },
    [errors],
  );
  const activeEngineIsCli = selected ? thread?.engineBinding?.kind === "cli" : newChatEngine?.kind === "cli";
  const nativeModelUnavailable = modelControl.pendingMessage || (
    models.isPending ? t("正在读取模型设置…")
      : models.error || models.data?.error ? t("模型设置读取失败，请在模型入口核对。") : ""
  );
  const modelUnavailable = activeEngineIsCli ? "" : nativeModelUnavailable;
  const firstSendBlocked = activeEngineIsCli
    ? "" : modelUnavailable || (!models.data?.effective?.main?.model ? t("请先选择可用模型。") : "");
  const { creatingChat, revealedChat, chosenWorktree, worktreePending, rememberWorktree, confirmNewChat, retryNewWorktree } =
    useNewConversationCreation({
      selected, selectionRef, currentScope, destination, composer: composerDrafts,
      defaultExecution: newExecution, sendComposerMessage,
      getBlockedReason: getNewChatBlockedReason, destinationError: setupDestinationError, firstSendBlocked,
      setError, fail, refreshConversations: conversations.refetch, showConversation,
      focusNewConversation: focusReader, uploadNewChatFiles,
      readNewChatFiles: owner => newChatFilesRef.current[owner] ?? [],
      restoreUploadedAttachments: (owner, ids) => { for (const uploadedId of ids) addAttachmentSelection(owner, uploadedId, true); },
      discardAttachmentSelection, engineBinding: newChatEngine,
    });
  useEffect(() => {
    if (!pendingOnboardingSend || selected) return;
    setPendingOnboardingSend(0);
    void confirmNewChat(true);
  }, [pendingOnboardingSend, selected, newChatEngine]);

  const draftAttachmentCount = selected ? selectedAttachmentIds.length + (newChatFiles[selected]?.length ?? 0) : 0;
  const hasDraftAttachments = draftAttachmentCount > 0;
  const tooManyDraftAttachments = draftAttachmentCount > MAX_MESSAGE_ATTACHMENTS;
  function sendReason(text: string) {
    return computeSendReason({
      text, hasDraftAttachments, tooManyDraftAttachments, thread, selected,
      rewinding: Boolean(selected && (rewindingOwners[selected] || rewindingRef.current.has(selected))),
      undoingRewind: Boolean(selected && (undoingRewinds[selected] || undoingRewindRef.current.has(selected))),
      busy, submitting: isSubmitting(inputOwner), interjectionHandoff,
      nativeEndActive: Boolean(nativeEnd && thread?.runtime?.active),
      attachmentBusy, scopeBusy, modelUnavailable,
      hasScopeData: !!currentScope.data, scopeError: !!currentScope.error,
      worktreePending: !!worktreePending, hasExecutionData: !!execution.data, executionError: !!execution.error,
      awaitingQuestionNeedsConfig: Boolean(awaitingQuestion && !thread?.scheduledPlanId && !currentConfig && executionRun?.state !== "retired"),
      emptyDraftFeedback, t,
    });
  }
  function setOwnerRewinding(owner: string, value: boolean) {
    if (value) rewindingRef.current.add(owner); else rewindingRef.current.delete(owner);
    setRewindingOwners(old => (old[owner] === value ? old : { ...old, [owner]: value }));
  }
  function setOwnerUndoingRewind(owner: string, value: boolean) {
    if (value) undoingRewindRef.current.add(owner); else undoingRewindRef.current.delete(owner);
    setUndoingRewinds(old => (old[owner] === value ? old : { ...old, [owner]: value }));
  }
  function clearUndoableRewind(owner: string) {
    dismiss(`rewind:${owner}`);
    setUndoableRewinds(old => {
      if (!old[owner]) return old;
      const next = { ...old };
      delete next[owner];
      return next;
    });
  }
  function focusComposerEnd(owner: string) {
    requestAnimationFrame(() => {
      const field = composerInput.current;
      if (selectionRef.current !== owner || !field?.getClientRects().length || field.closest("[hidden],[inert]")) return;
      field.focus({ preventScroll: true });
      field.setSelectionRange(field.value.length, field.value.length);
    });
  }
  function toastTitleForOwner(owner: string, title: string): string {
    if (selectionRef.current === owner) return title;
    const ownerTitle = threadsRef.current.find(item => item.id === owner)?.title?.trim();
    return ownerTitle ? `「${ownerTitle}」${title}` : title;
  }
  const refreshAfterRewind = (owner: string) => executeRefreshAfterRewind({
    owner, selectionRef, setRewindEpochs, clearInterjectionForOwner,
    resetHistory: historyState.resetHistory, resetHistoryNavigation: historyNavigation.reset,
    refetchConversations: conversations.refetch, refetchHistory: history.refetch, queryClient,
  });
  async function handleUndoRewind(owner: string, rewindId: string) {
    if (!owner || !rewindId || undoingRewindRef.current.has(owner) || rewindingRef.current.has(owner)) return;
    const savedUndo = undoableRewindsRef.current[owner];
    setOwnerUndoingRewind(owner, true);
    try {
      const res = await api<RewindUndoResponse>(
        `${base}/threads/${queryString(owner)}/rewind/undo`,
        { rewindId },
        true,
      );
      if (res.partial && res.retryable) {
        const description = res.warnings?.filter(Boolean).slice(0, 3).join(" ") || t("部分文件尚未恢复，请再次撤销撤回");
        setUndoableRewinds(old => old[owner]?.rewindId === rewindId
          ? { ...old, [owner]: { ...old[owner], description } } : old);
        toast({ id: `rewind-undo:${owner}`, title: toastTitleForOwner(owner, t("部分文件尚未恢复，请再次撤销撤回")),
          description, tone: "warning", durationMs: 6500 });
        await refreshAfterRewind(owner);
        return;
      }
      clearUndoableRewind(owner);
      const restoredSeed = savedUndo?.restoredText?.trim();
      if (restoredSeed) {
        bumpDraftEditRevision(owner);
        setDrafts(old => ((old[owner] ?? "").trim() === restoredSeed ? { ...old, [owner]: "" } : old));
      }
      if (savedUndo?.restoredAttachmentIds?.length) {
        discardAttachmentSelection(owner, savedUndo.restoredAttachmentIds);
      }
      await refreshAfterRewind(owner);
      const restoredCount = res.restoredFiles?.length ?? 0;
      const warnings = res.warnings?.filter(Boolean) ?? [];
      const hasWarning = Boolean(res.partial || warnings.length);
      toast({
        id: `rewind-undo:${owner}`,
        title: toastTitleForOwner(
          owner,
          restoredCount > 0
            ? t("已撤销撤回，并恢复了 {n} 个文件", { n: restoredCount })
            : t("已撤销撤回，对话已恢复"),
        ),
        description: warnings.length ? warnings.slice(0, 3).join(" ") : undefined,
        tone: hasWarning ? "warning" : "success",
        durationMs: hasWarning ? 6500 : 3600,
      });
    } catch (failure) {
      const errMessage = failure instanceof Error ? failure.message : String(failure);
      const isPermanent =
        failure instanceof APIError &&
        ([404, 410].includes(failure.status) ||
          (failure.status === 409 && PERMANENT_UNDO_ERROR_CODES.has(failure.code)));
      if (isPermanent) {
        clearUndoableRewind(owner);
      } else {
        setUndoableRewinds(old => {
          const prev = old[owner];
          if (!prev || prev.rewindId !== rewindId) return old;
          return {
            ...old,
            [owner]: {
              ...prev,
              description: errMessage || prev.description,
            },
          };
        });
      }
      toast({
        id: `rewind-undo-err:${owner}`,
        title: toastTitleForOwner(owner, t("撤销撤回失败")),
        description: errMessage,
        tone: "danger",
        durationMs: isPermanent ? 4200 : 6500,
      });
    } finally {
      setOwnerUndoingRewind(owner, false);
    }
  }
  const canRewindThread = Boolean(
    selected && thread && !thread.readonlyEvidence && !thread.subtaskOf &&
    !thread.scheduledPlanId && !thread.archived && !historyBefore,
  );
  async function requestLastTurnRewind(owner: string, payload: Record<string, unknown>) {
    // A response can be lost after the log was cut. Save the undo handle
    // before dispatch so it also survives a renderer restart.
    const rewindId = crypto.randomUUID().replace(/-/g, "").slice(0, 16);
    const previous = undoableRewindsRef.current[owner];
    const pending = { rewindId, title: t("撤回结果待确认，可尝试撤销撤回") };
    const next = { ...undoableRewindsRef.current, [owner]: pending };
    saveJSON(UNDOABLE_REWINDS_STORAGE_KEY, next);
    undoableRewindsRef.current = next;
    setUndoableRewinds(old => ({ ...old, [owner]: pending }));
    try {
      const result = await api<RewindResponse>(
        `${base}/threads/${queryString(owner)}/rewind`,
        { ...payload, rewindId },
        true,
      );
      if (!result.rewindId) clearUndoableRewind(owner);
      else if (result.rewindId !== rewindId) {
        setUndoableRewinds(old => ({ ...old, [owner]: { ...pending, rewindId: result.rewindId! } }));
      }
      return result;
    } catch (failure) {
      if (failure instanceof APIError && failure.status >= 400 && failure.status < 500) {
        if (previous) setUndoableRewinds(old => ({ ...old, [owner]: previous }));
        else clearUndoableRewind(owner);
      }
      throw failure;
    }
  }
  async function handleRewindLastTurn(meta?: { expectedRunId?: string; fallbackText?: string }) {
    const owner = selected;
    if (!owner || !canRewindThread || rewindingRef.current.has(owner) || undoingRewindRef.current.has(owner)) return;
    setOwnerRewinding(owner, true);
    setError("", owner);
    try {
      const payload: Record<string, unknown> = { target: "last_turn", restoreFiles: true, stopIfRunning: true };
      if (history.data?.generation) payload.expectedGeneration = history.data.generation;
      const expectedRunId = meta?.expectedRunId || thread?.runtime?.run_id;
      if (expectedRunId) payload.expectedRunId = expectedRunId;
      const result = await requestLastTurnRewind(owner, payload);
      const cancelledQueued = await collectAndClearQueuedFollowups(owner, pendingMessage, queryClient, stashRecoverableDraft);
      if (pendingMessage) settleMessage(owner, pendingMessage.id);
      const restoredText = result.restoredText ?? meta?.fallbackText ?? "";
      if (restoredText.trim()) {
        bumpDraftEditRevision(owner);
        restoreDraftToComposer(owner, result.rewindId || crypto.randomUUID(), restoredText);
      }
      const restoredAttachmentIds = extractRestoredAttachmentIds(result.restoredAttachments);
      for (const attId of restoredAttachmentIds) addAttachmentSelection(owner, attId, false);
      await refreshAfterRewind(owner);
      focusComposerEnd(owner);
      const feedback = formatRewindFeedback(result, t);
      const queuedNote = cancelledQueued.length > 0
        ? t("同时取消了 {n} 条排队追问，已保留到「可恢复的草稿」。", { n: cancelledQueued.length }) : "";
      const fullDescription = [feedback.description, queuedNote].filter(Boolean).join(" ") || undefined;
      const rewindId = result.rewindId;
      if (rewindId) {
        setUndoableRewinds(old => ({
          ...old,
          [owner]: { rewindId, title: feedback.title, description: fullDescription, restoredText, restoredAttachmentIds },
        }));
      }
      toast({
        id: `rewind:${owner}`, title: toastTitleForOwner(owner, feedback.title), description: fullDescription,
        tone: feedback.tone, durationMs: rewindId ? 8500 : 4200,
        action: rewindId ? { label: t("撤销撤回"), onClick: () => handleUndoRewind(owner, rewindId) } : undefined,
      });
    } catch (failure) {
      toast({
        id: `rewind-err:${owner}`, title: toastTitleForOwner(owner, t("撤回失败")),
        description: failure instanceof Error ? failure.message : String(failure), tone: "danger", durationMs: 4200,
      });
    } finally {
      setOwnerRewinding(owner, false);
    }
  }
  const handleEditResendLastTurn = (editedText: string, meta?: { expectedRunId?: string; fallbackText?: string }) =>
    executeEditResendLastTurn({
      owner: selected, editedText, meta, canRewindThread, rewindingRef, undoingRewindRef,
      historyGeneration: history.data?.generation, threadRunId: thread?.runtime?.run_id, pendingMessage, selectionRef,
      setOwnerRewinding, setError, requestLastTurnRewind, clearUndoableRewind,
      collectQueued: (owner, pending) => collectAndClearQueuedFollowups(owner, pending, queryClient, stashRecoverableDraft),
      settleMessage, refreshAfterRewind, send, bumpDraftEditRevision, restoreDraftToComposer,
      addAttachmentSelection, focusComposerEnd, setUndoableRewinds, handleUndoRewind, toastTitleForOwner, toast, t,
    });
  const handleRewindQueued = (followupId: string, fallbackText: string) =>
    executeRewindQueued({
      owner: selected, followupId, fallbackText, canRewindThread, rewindingRef, undoingRewindRef, rewindingQueuedRef,
      pendingMessage, selectionRef, queryClient, setOwnerRewinding, settleMessage, bumpDraftEditRevision,
      restoreDraftToComposer, addAttachmentSelection, focusComposerEnd,
      refetchConversations: conversations.refetch, refetchHistory: history.refetch,
      setUndoableRewinds, handleUndoRewind, toastTitleForOwner, toast, t,
    });
  async function send(
    replyText = draft,
    options?: {
      afterRewind?: boolean; extraAttachmentIds?: readonly string[]; preserveDraft?: boolean;
      owner?: string; onError?: (reason: string) => void; skipSlash?: boolean; sourceDraftText?: string;
    },
  ): Promise<boolean> {
    return executeConversationSend({
      id: options?.owner ?? selected, selected, draft, replyText, options, threadsRef, thread,
      resolveSlashSubmission: activeSlash.resolveSubmission, sendReason, nativeModelUnavailable, emptyDraftFeedback,
      undoingRewindRef, isSubmitting, setError, clearUndoableRewind,
      captureGitHubPage: conversationDock?.expanded ? conversationDock.captureGitHubPage : undefined,
      newChatFilesRef, readAttachmentSelection, queryClient, selectedAttachmentsData: attachments.data,
      bumpDraftEditRevision, setBusy, runningSendMode, presentMessage, setDrafts, discardAttachmentSelection,
      nativeEnd: Boolean(nativeEnd), selectionRef, toLatestHistory: () => historyNavigation.toLatest(false, true),
      currentScopeRevision: currentScope.data?.revision, uploadNewChatFiles, selectedExecutionData: execution.data,
      sendExistingReply, answerRunId, newExecution, settleMessage, setWebSources,
      refetchConversations: conversations.refetch, refetchHistory: history.refetch,
      restoreFailedSendDraft, restoreAttachmentSelection, addAttachmentSelection, fail, t,
    });
  }

  function openScope(openAttachments = false) {
    if (!selected || busy || scopeBusy || isSubmitting(inputOwner)) return;
    if (openAttachments) pickComposerFiles(SLASH_FILE_ACCEPT);
    else { setWorkflowPane("records"); openSettingsAt("resources"); }
    return selected;
  }
  const projectBusyRef = useRef(projectBusy);
  projectBusyRef.current = projectBusy;
  function getNewChatBlockedReason() {
    if (creatingChat.current) return t("正在创建会话，请稍候。");
    if (folderOpening.current) return t("正在准备项目，请稍候。");
    if (isSubmitting(inputOwner)) return t("正在提交，请稍候。");
    if (projectBusyRef.current) return t("正在保存设置，请稍候。");
    return "";
  }
  const newChatBlockedReason = getNewChatBlockedReason();
  useEffect(() => onNewChatBlockedReason(newChatBlockedReason), [newChatBlockedReason, onNewChatBlockedReason]);
  const startNewChat = (projectId: string | null = null) => {
    if (!getNewChatBlockedReason()) { setNewChatEngine(null); showNewChatSetup(projectId); }
  };
  const startNewChatWithEngine = (binding: EngineBinding, projectId: string | null = null) => {
    if (!getNewChatBlockedReason()) { setNewChatEngine(binding); showNewChatSetup(projectId); }
  };
  async function handleChangeThreadEngine(binding: EngineBinding | null) {
    if (!selected) { setNewChatEngine(binding); return; }
    await setConversationEngine(selected, binding);
    await conversations.refetch();
  }
  const handleToggleTakeover = (paused: boolean) =>
    executeToggleTakeover({ selected, paused, takeoverBusy, setTakeoverBusy, refetchConversations: conversations.refetch, toast });
  const chromeHandled = useRef(0);
  useEffect(() => {
    if (!chromeCommand || chromeCommand.serial === chromeHandled.current) return;
    chromeHandled.current = chromeCommand.serial;
    if (chromeCommand.action === "right-sidebar" && selected && !thread?.subtaskOf) toggleSide();
    if (chromeCommand.action === "history" && selected) historyNavigation.openMenu();
    if (chromeCommand.action === "new-chat") startNewChat();
    if (chromeCommand.action === "new-project") openProjectCreation();
  }, [chromeCommand]);
  async function requestDraft(job: Delegation) {
    setWorkflowPane("task");
    if (!settingsVisible) openSettingsAt("resources");
    await requestConversationDelegationDraft(job);
    await conversations.refetch();
  }
  const delegateRestoration = (plan: RestorationPlan, provided?: EvidenceAction) =>
    delegateConversationRestoration(plan, provided, conversations.refetch);

  const [contextOpen, setContextOpen] = useState(false);
  function pickComposerFiles(accept: string) {
    const picker = filePick.current;
    if (!picker) return;
    picker.accept = accept;
    picker.click();
  }
  function appendComposerDraft(owner: string, text: string) {
    bumpDraftEditRevision(owner);
    appendActiveDraft(owner, text);
    requestAnimationFrame(() => {
      const field = composerInput.current;
      if (selectionRef.current !== owner || !field?.getClientRects().length || field.closest("[hidden],[inert]")) return;
      field.focus({ preventScroll: true });
      field.setSelectionRange(field.value.length, field.value.length);
    });
  }
  useEffect(() => { setContextOpen(false); setWorkflowPane("records"); }, [selected]);
  const saveExecutionPatch = (patch: Partial<Pick<ExecutionConfig, "contextLimit" | "compactThresholdPercent">>) =>
    executeSaveExecutionPatch({ owner: selected, chosen, patch, queryClient, setExecutionBusy, setNewExecution });
  const saveContextLimit = (contextLimit: number) => saveExecutionPatch({ contextLimit });
  const saveCompactPercent = (compactThresholdPercent: number) => saveExecutionPatch({ compactThresholdPercent });
  const changePolicy = (value: PermissionMode) => executeChangePolicy({
    owner: selected, draftKeyOwner: inputOwner, value, savedPermission,
    saveDraftPolicy: () => destination.save(inputOwner, { ...setup, permissionMode: value }),
    setError, queryClient, t,
  });
  const toggleSandboxDraft = (next: boolean) => executeToggleSandboxDraft({
    owner: selected, next, savedPermission,
    saveDraftSandbox: () => destination.save(inputOwner, { ...setup, sandboxDraft: next }),
    setError, refetchProfile: profile.refetch,
  });
  const captionProjectName =
    projects.data?.projects.find(project => project.id === thread?.projectId)?.name || thread?.projectName || "项目名称待核对";
  const activeProject = projects.data?.projects.find(item => item.id === (availableScope?.projectId ?? thread?.projectId));
  const primaryProjectFolderId = activeProject?.folderResourceId;
  const referenceFolders = useMemo(() => {
    if (!activeProject || !availableScope) return [];
    return availableScope.resources
      .filter(resource => resource.kind !== "attachment" && (resource.worktreeOf || resource.id) !== primaryProjectFolderId)
      .map(resource => ({ id: resource.worktreeOf || resource.id, name: resource.name, path: resource.path }));
  }, [activeProject, availableScope, primaryProjectFolderId]);
  const { attachReferenceFolder, removeReferenceFolder } = useReferenceFolderActions({
    selected, activeProject, availableScope, referenceFolders, refetchProjects: projects.refetch, queryClient, toast, t,
  });
  const web = (webSources[selected] ?? []).filter(item => item.sent || draft.includes("地址：" + item.url + "\n"));

  const [outputHandoff, setOutputHandoff] = useState<{ role: string; runId?: string }>();
  const onHandoffPresentation = useCallback((role: string | undefined, runId?: string) => {
    setOutputHandoff(old => (old?.role === role && old?.runId === runId ? old : role ? { role, runId } : undefined));
  }, []);
  const summaryRole = !nativeRun && !historyBefore && outputHandoff?.runId === runIdForOverview ? outputHandoff?.role : undefined;
  const runtime = thread?.runtime;
  const pendingApproval =
    summaryRole !== "planner" && !nativeEnd && runtime?.active && !approvals.error
      ? approvals.data?.requests.find(row => row.state === "pending" && row.sessionId === selected && row.runId === runtime.run_id)
      : undefined;
  const visibleImport = useMemo(() => repositoryImportIssue(visibleHistory?.events ?? []), [visibleHistory?.events]);
  const importIssue =
    thread && !pendingApproval && !history.error && !thread.readonlyEvidence && !thread.subtaskOf && !thread.archived &&
    (!historyBefore || visibleImport?.ssh) ? visibleImport : undefined;
  const importRecovery = importIssue && {
    runId: importIssue.runId,
    actionId: importIssue.actionId,
    panel: (
      <RepositoryImportHelp
        key={selected + ":" + importIssue.runId + ":" + importIssue.actionId}
        issue={importIssue} active={!!runtime?.active || busy} hasDraft={!!draft.trim()}
        sessionId={selected} projectId={availableScope ? availableScope.projectId : thread?.projectId}
        scope={availableScope} onScope={() => openScope()}
        onSend={text => { if (selectionRef.current !== selected) return; if (historyBefore) historyState.setHistoryBefore(0); void send(text); }}
        onRetry={text => {
          if (selectionRef.current !== selected) return;
          setDrafts(old => (old[selected]?.trim() ? old : { ...old, [selected]: text }));
          document.getElementById("agent-composer")?.focus();
        }}
      />
    ),
  };
  const sendFeedback = sendReason(draft);
  const persistentSendFeedback = computePersistentSendFeedback({
    thread, attachmentBusy, tooManyDraftAttachments, modelUnavailable, selected,
    scopeError: !!currentScope.error, worktreePending: !!worktreePending, executionError: !!execution.error, t,
  });
  const [resumingRun, setResumingRun] = useState(false);
  const { hasFailedFollowup, hasRestorableFollowup, handleFailedFollowupsChange, clearFailedFollowup } =
    useFailedFollowupsState(selected);
  function restoreFollowupToComposer(followupId: string, text: string) {
    if (!selected || thread?.archived || thread?.subtaskOf || !text.trim()) return;
    const owner = selected;
    restoreDraftToComposer(owner, followupId, text);
    setError("", owner);
    const encodedSendPath = `/threads/${encodeURIComponent(owner)}/send`;
    const rawSendPath = `/threads/${owner}/send`;
    setGlobalError(prev => (prev.includes(encodedSendPath) || prev.includes(rawSendPath) ? "" : prev));
    clearFailedFollowup(owner, followupId);
    trackFollowup(owner, followupId, false);
    requestAnimationFrame(() => composerInput.current?.focus());
  }
  const resumableRun = Boolean(
    selected && thread && !runtime?.active && !interjectionHandoff && !hasFailedFollowup && !busy &&
    !rewindingOwners[selected] && !undoingRewinds[selected] && !thread.archived && !thread.subtaskOf &&
    !thread.readonlyEvidence && !pendingApproval && !question && runtime?.run_id &&
    (runtime.state === "unknown" || runtime.state === "paused" || runtime.state === "interrupted" ||
      nativeEnd?.status === "paused" || nativeEnd?.status === "interrupted"),
  );
  const resumeInterruptedRun = () => executeResumeInterruptedRun({
    selected, resumingRun, rewindingRef, undoingRewindRef, selectionRef, setResumingRun, setError,
    refetchConversations: conversations.refetch, refetchHistory: history.refetch, queryClient, fail,
  });
  const {
    locallyDismissedWaiting, isScheduledWaiting, suppressStaleScheduledWaiting, dismissingWaiting, dismissScheduledWaiting,
  } = useScheduledWaitingDismiss({
    selected, thread, currentRunId, pendingApproval: !!pendingApproval, nativeEnd, hasQuestion: !!question,
    refetchConversations: conversations.refetch, queryClient, toast, toastTitleForOwner, setError, t,
  });
  const hasDraftInput = Boolean(draft.trim() || hasDraftAttachments);
  const canStopActiveRun = Boolean(runtime?.active && !nativeEnd);
  const composerPrimaryMode: "stop" | "resume" | "send" =
    canStopActiveRun && !hasDraftInput ? "stop" : resumableRun && !hasDraftInput ? "resume" : "send";
  const stopActiveRun = () => {
    if (!selected || rewindingRef.current.has(selected) || undoingRewindRef.current.has(selected)) return;
    return api(`${base}/threads/${selected}/stop`, {}).then(() => conversations.refetch()).catch(fail);
  };
  const activeRewindBusy = !!(selected && (rewindingOwners[selected] || undoingRewinds[selected]));
  const activeSlashBuiltins = useMemo(
    () => buildActiveSlashBuiltins({
      t, newChatBlockedReason, canStopActiveRun, isSubtask: !!thread?.subtaskOf, activeRewindBusy,
      canRewindThread, canAttachFiles: Boolean(draftOwner && !busy && !scopeBusy),
      onStartNewChat: () => startNewChat(),
      onStopActiveRun: () => { void stopActiveRun(); },
      onRewindLastTurn: () => { void handleRewindLastTurn(); },
      onClearDraft: () => { bumpDraftEditRevision(selected); setDrafts(old => ({ ...old, [selected]: "" })); setError("", selected); },
      onPickFiles: () => pickComposerFiles(SLASH_FILE_ACCEPT),
      onOpenExtensions: () => openSettingsAt("extensions"),
      onOpenEngines: () => openSettingsAt("engines"),
      onOpenSchedules: () => onOpenSchedules(),
      onOpenSettings: () => openSettings(),
      onOpenOnboarding: openOnboardingGuide,
    }),
    [t, newChatBlockedReason, canStopActiveRun, thread?.subtaskOf, activeRewindBusy, canRewindThread, selected, draftOwner, busy, scopeBusy, openSettingsAt, onOpenSchedules, openSettings, openOnboardingGuide],
  );
  const activeSlash = useComposerSlash({
    owner: selected,
    draftTarget: selected,
    draftRevision: draftEditRevisions[selected] ?? 0,
    readDraftRevision: () => readDraftEditRevision(selected),
    projectId: availableScope?.projectId ?? thread?.projectId ?? "",
    active: Boolean(selected && !settingsVisible && (chatActive || !!conversationDock)),
    disabled: Boolean(!draftOwner || busy || activeRewindBusy),
    text: selected ? draft : "",
    textareaRef: composerInput,
    composingRef: composing,
    builtins: activeSlashBuiltins,
    onChangeText: value => {
      if (!selected || selectionRef.current !== selected) return;
      setDrafts(old => ({ ...old, [selected]: value }));
      if (errors[selected]) setError("", selected);
    },
    onSendExpanded: (expandedText, sourceText) => send(expandedText, { skipSlash: true, sourceDraftText: sourceText }),
    onError: message => { setError(message, selected); toast({ title: message, tone: "danger", durationMs: 4200 }); },
    onNotice: message => { toast({ id: `slash-skip:${selected}`, title: message, tone: "info", durationMs: 3600 }); },
    canSendReason: () => sendReason(draft),
  });
  const newChatSlashBuiltins = useMemo(
    () => buildNewChatSlashBuiltins({
      t, newChatBlockedReason, hasProjectId: !!setup.projectId, filesDisabled: busy || !!setup.attempt,
      onStartNewChat: () => startNewChat(null),
      onClearDraft: () => { bumpDraftEditRevision(inputOwner); setDrafts(old => ({ ...old, [inputOwner]: "" })); setError("", inputOwner); },
      onPickFiles: () => { const input = newChatFilePick.current; if (!input) return; input.accept = SLASH_FILE_ACCEPT; input.click(); },
      onOpenExtensions: () => openSettingsAt("extensions"),
      onOpenEngines: () => openSettingsAt("engines"),
      onOpenSchedules: () => onOpenSchedules(),
      onOpenSettings: () => openSettings(),
      onOpenOnboarding: openOnboardingGuide,
    }),
    [t, newChatBlockedReason, setup.projectId, setup.attempt, inputOwner, busy, openSettingsAt, onOpenSchedules, openSettings, openOnboardingGuide],
  );
  const newChatSlash = useComposerSlash({
    owner: "",
    draftTarget: !selected ? inputOwner : "",
    draftRevision: !selected ? (draftEditRevisions[inputOwner] ?? 0) : 0,
    readDraftRevision: () => (!selected ? readDraftEditRevision(inputOwner) : 0),
    projectId: setup.projectId ?? "",
    active: !selected && !settingsVisible && chatActive,
    disabled: busy || !!setup.attempt,
    text: !selected ? draft : "",
    textareaRef: newChatComposerInput,
    composingRef: newChatComposing,
    builtins: newChatSlashBuiltins,
    onChangeText: value => {
      if (selectionRef.current) return;
      setDrafts(old => ({ ...old, [inputOwner]: value }));
      if (errors[inputOwner]) setError("", inputOwner);
    },
    onSendExpanded: async (expandedText) => {
      if (selectionRef.current) return false;
      if (getNewChatBlockedReason() || setupDestinationError || firstSendBlocked) return false;
      const owner = inputOwner;
      bumpDraftEditRevision(owner);
      setDrafts(old => ({ ...old, [owner]: expandedText }));
      await confirmNewChat(true);
      return true;
    },
    onError: message => { setError(message, inputOwner); toast({ title: message, tone: "danger", durationMs: 4200 }); },
    onNotice: message => { toast({ id: `slash-skip:${inputOwner || "new-chat"}`, title: message, tone: "info", durationMs: 3600 }); },
    canSendReason: () => getNewChatBlockedReason() || setupDestinationError || firstSendBlocked,
  });
  async function handleConfirmNewChat(sendFirst: boolean) {
    if (!sendFirst) {
      await confirmNewChat(false);
      return;
    }
    if (selectionRef.current) return;
    const owner = inputOwner;
    const routeSnapshot = destination.routeRef.current;
    const currentText = composerDrafts.readDraft(owner);
    if (currentText.trimStart().startsWith("/")) {
      const submittedRevision = readDraftEditRevision(owner);
      const slashResult = await newChatSlash.resolveSubmission(currentText, {
        canSend: () => !getNewChatBlockedReason() && !setupDestinationError && !firstSendBlocked,
        blockedReason: () => getNewChatBlockedReason() || setupDestinationError || firstSendBlocked,
      });
      if (selectionRef.current || destination.routeRef.current !== routeSnapshot) return;
      if (slashResult.kind === "handled") return;
      if (readDraftEditRevision(owner) !== submittedRevision || composerDrafts.readDraft(owner) !== currentText) return;
      if (slashResult.kind === "expanded") {
        if (getNewChatBlockedReason() || setupDestinationError || firstSendBlocked) return;
        bumpDraftEditRevision(owner);
        setDrafts(old => ({ ...old, [owner]: slashResult.text }));
        await confirmNewChat(true);
        return;
      }
    }
    bumpDraftEditRevision(owner);
    await confirmNewChat(true);
  }
  const activeCliEngine = activeEngineIsCli
    ? ((selected ? thread?.engineBinding?.engine : newChatEngine?.engine) ?? "")
    : "";
  const permissionControl = !thread?.scheduledPlanId && !thread?.subtaskOf && (
    <ComposerPermissions
      key={"permissions:" + inputOwner} policy={permissionMode} readOnly={!!readOnlyPermission}
      sandboxDraft={sandboxDraft} cliEngine={activeCliEngine}
      count={runtime?.active ? approvals.data?.requests.filter(row => row.state === "pending" && row.runId === runtime.run_id).length ?? 0 : 0}
      pending={profile.isPending && !profile.errorUpdatedAt}
      disabled={!!(thread?.archived || thread?.readonlyEvidence || (!selected && (busy || setup.attempt)))}
      onChange={changePolicy} onToggleSandboxDraft={toggleSandboxDraft}
      onRetry={() => void profile.refetch()} onSettings={() => openSettingsAt("permissions")}
    />
  );
  const recoveredDrafts = Object.entries(drafts).filter(([key]) => key.startsWith("local-draft:"));
  const recoverDrafts = (
    <RecoveredDraftsPanel
      recoveredDrafts={recoveredDrafts} failedSendDrafts={failedSendDrafts}
      disabled={!!thread?.archived || !!thread?.subtaskOf}
      onOpenFailedSendDraft={key => { bumpDraftEditRevision(inputOwner); openFailedSendDraft(inputOwner, key); }}
      onMergeRecoveredDraft={key => {
        bumpDraftEditRevision(inputOwner);
        setDrafts(old => {
          const next = { ...old, [inputOwner]: [old[inputOwner], old[key]].filter(Boolean).join("\n\n") };
          delete next[key];
          return next;
        });
      }}
    />
  );
  const scrollToLatest = historyBefore ? () => historyNavigation.toLatest()
    : scroll.awayFromBottom || scroll.hasNew ? () => scroll.toLatest(true) : undefined;
  const showScrollBottom = Boolean(scrollToLatest && !pendingApproval && !(!pendingApproval && question && !busy && !locallyDismissedWaiting));
  const composerNotice =
    (history.data?.historyNotice && !(runtime?.active && history.data.catchingUp && !history.data.gap)
      ? history.data.historyNotice : undefined) ||
    (thread?.archived ? t("此对话已归档，历史与草稿保留。") : undefined) ||
    (isScheduledWaiting
      ? ((typeof thread?.scheduledWaiting?.reason === "string" ? thread.scheduledWaiting.reason.trim() : "") || t("可直接输入回复继续，或结束本次等待"))
      : undefined) ||
    (hasFailedFollowup && !runtime?.active && !draft.trim()
      ? hasRestorableFollowup
        ? t("上一条消息未启动，可点击上方「恢复到输入框」重新发送。")
        : t("上一条消息未启动或结果待核对，请先核对或收起上方回执。")
      : undefined);
  const rewindUndoBar = selected && !rewindingOwners[selected] && undoableRewinds[selected] ? (
    <div className="composer-rewind-undo-bar" role="status">
      <span className="composer-rewind-undo-icon" aria-hidden="true"><UiIcon name="undo" size="sm" /></span>
      <div className="composer-rewind-undo-copy">
        <strong>{undoableRewinds[selected].title}</strong>
        {undoableRewinds[selected].description && <span>{undoableRewinds[selected].description}</span>}
      </div>
      <button type="button" className="composer-rewind-undo-btn" disabled={!!undoingRewinds[selected]}
        onClick={() => void handleUndoRewind(selected, undoableRewinds[selected].rewindId)}>
        {t(undoingRewinds[selected] ? "正在撤销撤回…" : "撤销撤回")}
      </button>
      <button type="button" className="composer-rewind-undo-close" aria-label={t("关闭撤回提示")} title={t("关闭撤回提示")}
        disabled={!!undoingRewinds[selected]} onClick={() => clearUndoableRewind(selected)}>
        <UiIcon name="close" size="sm" />
      </button>
    </div>
  ) : null;
  function handleActiveComposerPaste(e: ClipboardEvent<HTMLTextAreaElement>) {
    bumpDraftEditRevision(selected);
    const files = Array.from(e.clipboardData.files);
    if (files.length) {
      e.preventDefault();
      if (!importFiles(files).length) setError(t("正在提交，草稿仍可继续编辑。"), selected);
      return;
    }
    if (Date.now() > plainPasteUntil.current) {
      const pasted = e.clipboardData.getData("text/plain");
      const pastedHtml = e.clipboardData.getData("text/html");
      const target = e.currentTarget;
      if (pasted && tryConvertMarkdownPaste(pasted, { start: target.selectionStart ?? draft.length, end: target.selectionEnd ?? draft.length }, selected, target.value, pastedHtml)) {
        e.preventDefault();
      }
    }
  }
  function handleActiveComposerKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "v") { plainPasteUntil.current = Date.now() + 400; return; }
    if (activeSlash.handleKeyDown(e)) return;
    handleComposerEnterKey(e, {
      value: draft, composing: composing.current,
      onChange: value => { bumpDraftEditRevision(selected); setDrafts(old => ({ ...old, [selected]: value })); if (errors[selected]) setError("", selected); },
      onSend: () => { void send(); },
    });
  }
  const hasActivityDock = !!selected && !!thread?.projectId && !thread.readonlyEvidence;
  const hasWorkDock = !!selected && !!thread && !thread.readonlyEvidence;
  const dockedPanelOpen = (dockedProjectPanel === "activity" && hasActivityDock) || (dockedProjectPanel === "work" && hasWorkDock);
  useEffect(() => {
    if (!selected) setDockedProjectPanel("");
    else if (dockedProjectPanel === "activity" && !thread?.projectId) setDockedProjectPanel("");
  }, [selected, dockedProjectPanel, thread?.projectId]);

  const caption = selected ? (
    <AgentHomeCaption
      selected={selected} data={data} readerHeading={readerHeading} captionProjectName={captionProjectName}
      visibleTab={visibleTab} scheduledPlan={scheduledPlan} dockedProjectPanel={dockedProjectPanel}
      onOpenSideTab={openSideTab} onOpenScheduledPage={openScheduledPage} onDockedProjectPanelChange={setDockedProjectPanel}
      onSelectProjectActivity={(owner, id) => { showConversation(owner); historyNavigation.jumpToRound(owner, id); }}
      onOpenArtifact={(id, version, label, isImage) => {
        const pageId = isImage ? onOpenImageArtifact(selected, id, version, label) : onOpenArtifact(selected, id, version, label);
        if (pageId) openSideTab(`link:${pageId}`);
      }}
    />
  ) : null;
  const bar = selected ? (
    <AgentHomeToolbar
      selected={selected} data={data} modelsHasError={!!models.data?.error}
      exportMenu={<ConversationExportMenu sessionId={selected} lang={locale} disabled={!selected || !!thread?.subtaskOf} />}
      side={side} newTabButton={newTabButton} webCount={web.length}
      onOpenSettings={openSettings} onOpenSideTab={openSideTab} onToggleSide={toggleSide}
      onOpenAgent={openAgent} onAddSource={() => void openScope(true)} onOpenCodeReview={openCodeReview}
    />
  ) : null;
  const sidebar = (
    <AgentHomeSidebar
      projects={projects.data?.projects} removedProjects={projects.data?.removedProjects}
      threads={sidebarThreads} interjectionHandoff={interjectionHandoff} selected={selected}
      pendingApprovalFor={pendingApproval?.sessionId} revealedChat={revealedChat} chatActive={chatActive}
      sidebarDrawerOpen={sidebarDrawerOpen} scopeBusy={projectBusy} newChatBlockedReason={newChatBlockedReason}
      seen={seen} error={conversations.error?.message}
      onRemoveProject={openProjectRemoval} onRestoreProject={project => changeProjectVisibility(project, false)}
      onDeleteProject={project => { setDeleteProjectChats(false); openProjectDeletion(project); }}
      onStartNewChat={startNewChat} onStartNewChatWithEngine={startNewChatWithEngine}
      onOpenEngineSettings={() => openSettingsAt("engines")} onSelect={selectFromSidebar}
      onConversationDeleted={onConversationDeleted} onHideSidebar={onHideSidebar}
      onManageProjects={openProjectCreation} onChanged={conversations.refetch}
    />
  );
  const composer = selected ? (
    <AgentHomeComposer
      selected={selected} data={data} attachmentsState={attachmentsState} draft={draft}
      active={!settingsVisible && (chatActive || !!conversationDock)} busy={busy} projectBusy={projectBusy}
      pendingApproval={pendingApproval} locallyDismissedWaiting={locallyDismissedWaiting}
      suppressStaleScheduledWaiting={suppressStaleScheduledWaiting} showScrollBottom={showScrollBottom}
      scrollHasNew={scroll.hasNew} onScrollToLatest={scrollToLatest} rewindUndoBar={rewindUndoBar}
      recoverDrafts={recoverDrafts} existingAttachments={existingAttachments} draftAttachmentCount={draftAttachmentCount}
      localFiles={newChatFiles[selected] ?? []} pendingMessage={pendingMessage} referenceFolders={referenceFolders}
      hasActiveProject={!!activeProject} activeSlash={activeSlash} filePick={filePick} composerInput={composerInput}
      composing={composing} permissionControl={permissionControl} modelControl={modelControl}
      runningSendMode={runningSendMode} interjectionHandoff={interjectionHandoff}
      composerPrimaryMode={composerPrimaryMode} rewindingOrUndoing={activeRewindBusy}
      resumingRun={resumingRun} resumableRun={resumableRun} sendFeedback={sendFeedback}
      persistentSendFeedback={persistentSendFeedback} error={error} composerNotice={composerNotice}
      isScheduledWaiting={isScheduledWaiting} dismissingWaiting={dismissingWaiting}
      chosenWorktree={chosenWorktree} worktreePending={Boolean(worktreePending)}
      voiceControl={
        <VoiceDictationButton
          disabled={!draftOwner || !!thread?.subtaskOf || !!thread?.archived}
          language={locale === "en" ? "en" : "zh"}
          onTranscript={text => applyVoiceTranscript(selected, composerInput, text)}
        />
      }
      onOpenCodeReview={openCodeReview} onOpenAgent={openAgent}
      onInspectEvidence={(actionId, run, owner) => inspectEvidence(actionId, run, owner)}
      onSend={text => void send(text)}
      onRemoveAttachment={id => { dismiss("md-paste-" + id); void removeComposerAttachment(id); }}
      onRemoveNewChatFile={id => removeNewChatFile(id, selected)}
      onPaste={handleActiveComposerPaste} onKeyDown={handleActiveComposerKeyDown}
      onChangeDraft={(value, caret) => {
        bumpDraftEditRevision(selected); setDrafts(old => ({ ...old, [selected]: value }));
        activeSlash.setCaret(caret); if (errors[selected]) setError("", selected);
      }}
      onAttachReferenceFolder={() => void attachReferenceFolder()}
      onRemoveReferenceFolder={id => void removeReferenceFolder(id)}
      onPickFiles={pickComposerFiles} onAppendDraft={appendComposerDraft}
      onOpenSettings={openSettings} onOpenCliSettings={() => openSettingsAt("engines")}
      onEngineBindingChange={handleChangeThreadEngine} onSaveContextLimit={saveContextLimit}
      onSaveCompactPercent={saveCompactPercent} onSaveExecutionPatch={saveExecutionPatch}
      onOpenContextDetails={() => { openConversationDetails(); setContextOpen(true); }}
      onRunningSendModeChange={setRunningSendMode} onStopActiveRun={() => void stopActiveRun()}
      onResumeInterruptedRun={() => void resumeInterruptedRun()}
      onDismissError={error ? () => { setError("", inputOwner); setGlobalError(""); } : undefined}
      onDismissScheduledWaiting={() => void dismissScheduledWaiting()}
      onOpenHandoffTab={() => openSideTab("handoff")} onRetryNewWorktree={() => void retryNewWorktree()}
      onRememberWorktree={() => rememberWorktree(selected)}
    />
  ) : null;

  return (
    <PanelVisible value={conversationVisible}>
      <WorkroomChangeLinks onOpen={onOpenWorkroomFile} active={conversationVisible ? selected : ""}>
        <div className="application-surface" hidden={!chatActive} inert={settingsVisible} data-surface="agent">
          <ConversationLayout
            sidebarOpen={sidebarOpen} sidebarDrawerOpen={sidebarDrawerOpen} onHideSidebar={onHideSidebar}
            theme={theme} compact={preferences.compact} fontSize={preferences.fontSize}
            feedRef={messageElement} reviewOpen={!!selected && !!visibleTab} dockedPanelOpen={dockedPanelOpen}
            chatSetup={!selected} conversationDock={conversationDock} onFeedMoved={scroll.viewportMoved}
            history={selected && (
              <ConversationHistoryRail
                key={selected} conversation={selected} feed={messageElement}
                revision={`${historyBefore}:${lastVisible?.seq}:${visibleHistory?.generation}`}
                running={!!thread?.runtime?.active} menuOpen={historyNavigation.menuOpen}
                onCloseMenu={historyNavigation.closeMenu}
                progress={close => (
                  <>
                    <RoleHeartbeat conversationId={selected} runtime={runtime} summaryRole={summaryRole}
                      summaryRunId={summaryRole ? outputHandoff?.runId : undefined}
                      awaitingApproval={!!pendingApproval} nativeEnd={nativeEnd} />
                    <AgentHomeProgressPanel selected={selected} selectionRef={selectionRef}
                      messageElement={messageElement} events={visibleHistory?.events || []}
                      onInspectEvidence={inspectEvidence} onClose={close} />
                  </>
                )}
                onJump={round => historyNavigation.jumpToRound(selected, round.id, round)}
                onLatest={() => historyNavigation.toLatest(true)}
              />
            )}
            slots={{
              bar, sidebar, caption, composer,
              feed: (
                <AgentHomeFeed
                  selected={selected} inputOwner={inputOwner} data={data} setup={setup} draft={draft}
                  projects={projects.data?.projects ?? []} readerHeading={readerHeading}
                  newChatFilePick={newChatFilePick} newChatFilesForOwner={newChatFiles[inputOwner] ?? []}
                  setupDestinationError={setupDestinationError} newChatBlockedReason={newChatBlockedReason}
                  busy={busy} creatingChat={creatingChat.current} error={error} pendingMessage={pendingMessage}
                  firstSendBlocked={firstSendBlocked} settingsVisible={settingsVisible} chatActive={chatActive}
                  newChatSlash={newChatSlash} newChatComposerInput={newChatComposerInput}
                  newChatComposing={newChatComposing} permissionControl={permissionControl}
                  modelControl={modelControl} newChatEngine={newChatEngine} newExecution={newExecution}
                  voiceControl={
                    <VoiceDictationButton disabled={busy || !!setup.attempt} language={locale === "en" ? "en" : "zh"}
                      onTranscript={text => applyVoiceTranscript(inputOwner, newChatComposerInput, text)} />
                  }
                  recoverDrafts={recoverDrafts}
                  returnToId={setupRoute.returnTo && sidebarThreads.some(row => row.id === setupRoute.returnTo) ? setupRoute.returnTo : undefined}
                  thinkMode={look.think} outputMode={look.output} takeoverBusy={takeoverBusy}
                  rewindEpoch={rewindEpochs[selected] ?? 0} importRecovery={importRecovery}
                  pendingApproval={!!pendingApproval} conversationVisible={conversationVisible}
                  localPreviews={localPreviews} rewinding={activeRewindBusy} forkBusy={forkingMessage}
                  onAddNewChatFiles={files => addNewChatFiles(files)}
                  onDropNewChatFiles={files => { bumpDraftEditRevision(inputOwner); addNewChatFiles(files); }}
                  onRemoveNewChatFile={id => removeNewChatFile(id)}
                  onDismissNewChatError={error ? () => { setError("", inputOwner); setGlobalError(""); } : undefined}
                  onOpenProjectCreation={openProjectCreation}
                  onPasteNewChatText={(pasted, range, html) => { bumpDraftEditRevision(inputOwner); return tryConvertMarkdownPaste(pasted, range, "", draft, html); }}
                  onAppendNewChatDraft={value => { bumpDraftEditRevision(inputOwner); setDrafts(old => ({ ...old, [inputOwner]: appendDraftText(old[inputOwner], value) })); }}
                  onOpenSettings={openSettings} onOpenCliSettings={() => openSettingsAt("engines")}
                  onNewChatEngineChange={binding => setNewChatEngine(binding)}
                  onResetNewChatBudget={() => saveContextLimit(0)} onSetupChange={destination.update}
                  onNewChatTextChange={text => { bumpDraftEditRevision(inputOwner); setDrafts(old => ({ ...old, [inputOwner]: text })); if (errors[inputOwner]) setError("", inputOwner); }}
                  onConfirmNewChat={sendFirst => void handleConfirmNewChat(sendFirst)}
                  onReturnToConversation={() => { showConversation(setupRoute.returnTo); focusReader(setupRoute.returnTo); }}
                  onShowConversation={showConversation} onToggleTakeover={paused => void handleToggleTakeover(paused)}
                  onMessageSettled={settleMessage}
                  onRestoreFollowup={!thread?.archived && !thread?.subtaskOf ? restoreFollowupToComposer : undefined}
                  onRewindQueued={canRewindThread ? handleRewindQueued : undefined}
                  onRewindLastTurn={canRewindThread ? handleRewindLastTurn : undefined}
                  onEditResendLastTurn={canRewindThread ? handleEditResendLastTurn : undefined}
                  onFailedFollowupsChange={handleFailedFollowupsChange}
                  onSummary={historyBefore ? undefined : onHandoffPresentation}
                  onReview={openCodeReview} onSubtask={task => openAgent(task.id, task.runId)}
                  onSources={run => { setSourceFocus({ owner: selected, run }); openSideTab("sources"); }}
                  onArtifact={(id, version, imageLabel, artifactLabel) => {
                    const pageId = imageLabel
                      ? onOpenImageArtifact(selected, id, version, imageLabel)
                      : onOpenArtifact(selected, id, version, artifactLabel || t("成果"));
                    if (pageId) openSideTab(`link:${pageId}`);
                  }}
                  onDiscuss={openDiscussion}
                  onSendReply={text => { if (selectionRef.current !== selected) return; if (historyBefore) historyState.setHistoryBefore(0); void send(text); }}
                  onForkAt={!thread?.archived && !thread?.readonlyEvidence && !thread?.subtaskOf ? forkFromMessage : undefined}
                  onEvidence={(id, run) => {
                    inspectEvidence(id, run, id && thread?.questionOf?.actionId === id ? thread.questionOf.conversationId : "");
                  }}
                />
              ),
            }}
            review={
              <AgentHomeSidePanel
                selected={selected} visible={visible} conversationVisible={conversationVisible}
                data={data} sideTabs={sideTabs} browserTabs={browserTabs} sideCtrl={sideCtrl}
                reviewState={reviewState} web={web} linkPages={linkPages} newTabButton={newTabButton}
                chosenWorktree={chosenWorktree} worktreePending={Boolean(worktreePending)}
                onFeedbackToDraft={text => setDrafts(old => ({ ...old, [selected]: (old[selected] || "") + "\n" + text }))}
                onWorkbench={onWorkbench} onOpenWeb={onOpenWeb} onAppendComposerDraft={appendComposerDraft}
                onAddSource={() => void openScope(true)}
                onInvalidateScope={() => queryClient.invalidateQueries({ queryKey: ["scope", selected], exact: true })}
              />
            }
          >
            <AgentHomeDialogs
              selected={selected} selectionRef={selectionRef} data={data} projectsState={projectsState}
              reviewState={reviewState} projectDeletionChats={projectDeletionChats}
              deleteProjectChats={deleteProjectChats} onDeleteProjectChatsChange={setDeleteProjectChats}
              workflowPane={workflowPane} workflowVisible={workflowVisible} workflowSettings={workflowSettings}
              modelsUnavailable={!models.isPending && (!models.data?.effective?.main?.model || !!models.error)}
              onWorkflowPaneChange={setWorkflowPane} onWorkflowError={fail}
              onAppendDraft={text => setDrafts(old => ({ ...old, [selected]: (old[selected] || "") + "\n" + text }))}
              onSelectConversation={select} onShowConversation={showConversation}
              onDraftDelegation={requestDraft} onDelegateRestoration={delegateRestoration}
              onOpenWorkflowArtifact={(id, version, label, isImage) => {
                closeSettings();
                const pageId = isImage ? onOpenImageArtifact(selected, id, version, label) : onOpenArtifact(selected, id, version, label);
                if (pageId) openSideTab(`link:${pageId}`);
              }}
              onOpenAgentsTab={() => openSideTab("agents")} onOpenSettings={() => openSettings()}
              onWorkbench={onWorkbench} contextOpen={contextOpen} onCloseContext={() => setContextOpen(false)}
              discussion={discussion} onCloseDiscussion={closeDiscussion}
              onSetDraftForChild={(childId, text) => setDrafts(old => ({ ...old, [childId]: text }))}
            />
            <FirstRunOnboardingModal
              open={onboardingOpen} status={onboardingStatus.data ?? null} refreshing={onboardingRefreshing}
              onRefresh={refreshOnboarding} onLoginEngine={handleLoginOnboardingEngine}
              onComplete={handleCompleteOnboarding} onSkip={handleSkipOnboarding}
            />
          </ConversationLayout>
        </div>
        <div className="application-surface scheduled-page" data-surface="schedules" hidden={!schedulesActive} inert={settingsVisible}>
          <ScheduledTasks
            active={schedulesActive && !settingsVisible} planRequest={scheduleRequest}
            projects={projects.data?.projects ?? []} projectsUnavailable={projects.isError}
            conversations={sidebarThreads} conversationsUnavailable={conversations.isError}
            returnLabel={t(selected ? "返回会话" : "返回新聊天")}
            onReturn={closeScheduledPage} onOpenConversation={openScheduledConversation}
          />
        </div>
      </WorkroomChangeLinks>
    </PanelVisible>
  );
}
