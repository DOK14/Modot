// 对话页协调草稿、资料、运行和证据入口；轮次状态、执行配置与授权范围分别读取后端记录。
// 主要引用方包括 `App.tsx`。

import { useUiLanguage } from "./UiLanguage";
import {createPortal} from "react-dom";
import { lazy, Suspense, useCallback, useEffect, useMemo, useState, useRef, useImperativeHandle, type Ref } from "react";
import { UiIcon } from "./UiIcon";
import { ConversationLayout, useNarrowConversationSidebar } from "./ConversationLayout";
import { useConversationDock } from "./ConversationDock";
import { nextRunLabel, ScheduledTasks } from "./ScheduledTasks";
import { RetainedDialog } from "./RetainedDialog";
import { Dialog } from "./Dialog";
import { LegacyContextButton } from "./LegacyRunStatus";
import { ComposerModel, modelInputCeiling, useComposerModel } from "./ComposerModel";
import { handleComposerEnterKey } from "./composerShortcuts";
import { parentEvent, pendingQuestion, recordedNativeRuns } from "./conversationProjection";
import { TurnProgressNav } from "./TurnProgressNav";
import { CodeReviewDrawer } from "./CodeReviewDrawer";
import { RunningChanges, useRunChanges } from "./RunChanges";
import { BackgroundTasksDock } from "./BackgroundTasksDock";
import { BrowserPane, type AgentBrowserTabSummary } from "./BrowserPane";
import { ConversationSidebar } from "./ConversationSidebar";
import { ContextInspection } from "./ContextInspection";
import { ConversationWorkflowSettings, type ConversationWorkflowPane } from "./ConversationWorkflowSettings";
import { AgentOverviewPane, RelatedChatPane, SideStartPage, SideTabs, SideToolbar, SourcesPane, WorkspaceSidePane, sideLabels, useSubtaskOverview, type SearchSource, type SideTab, type WebSource } from "./ConversationSideTabs";
import { ConversationWorkspace } from "./ConversationWorkspace";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError, clearPendingReceipt, completeOnboarding, fetchOnboardingStatus, followupIds, loadJSON, queryString, saveJSON, reconcileReceipts, trackFollowup, type OnboardingCompleteRequest, type ReconciledReceipt } from "./client";
import { useToast } from "./ui";
import { useThreadReader } from "./useThreadReader";
import { clearTimelineSessionCache, ConversationTimeline, type PendingUserMessage } from "./ConversationTimeline";
import type { BlockedFollowupStatus } from "./QueuedFollowups";
import { useConversationScroll } from "./useConversationScroll";
import {ForkOrigin} from "./ForkOrigin";
import { HistoryControls } from "./HistoryControls";
import { ConversationHistoryRail } from "./ConversationHistoryRail";
import { useConversationHistoryNavigation } from "./useConversationHistoryNavigation";
import { useConversationSideTabs } from "./useConversationSideTabs";
import { useConversationReview } from "./useConversationReview";
import { useWorkroomFileRequests } from "./useWorkroomFileRequests";
import { useComposerDrafts } from "./useComposerDrafts";
import { MAX_MESSAGE_ATTACHMENTS, uploadAttachmentFile, useConversationAttachments } from "./useConversationAttachments";
import { detectMarkdownPaste, insertRestoredPaste } from "./markdownPaste";
import { useComposerRequests, type RunningSendMode } from "./useComposerRequests";
import { conversationsKey, useNewConversationCreation, useNewConversationSetup } from "./useNewConversationCreation";
import { useConversationProjects } from "./useConversationProjects";
import { useConversationNavigation } from "./useConversationNavigation";
import { useConversationDiscussion } from "./useConversationDiscussion";
import { useConversationScheduling } from "./useConversationScheduling";
import { requestConversationDelegationDraft } from "./DelegationControl";
import type {ChromeCommand} from "./App";
import { ComposerApproval, permissionPath, usePermissionProfile, usePermissionRequests } from "./PermissionReview";
import { RepositoryImportHelp, repositoryImportIssue } from "./RepositoryImportHelp";
import { Message } from "./Panels";
import { useApplicationSettings } from "./ApplicationSettings";
import {executorBody,executorConfig,needsExecutor} from "./executorEntry";
import "./conversation-composer.css";
import "./conversation-record.css";
import { appendDraftText, type DraftTarget, type PendingHandoff, type WriteActiveDraft } from "./ToolHandoff";
import type { Attachment, Conversation, ConversationScope, EngineBinding, RestorationPlan, EvidenceAction, ExecutionView, ExecutionConfig, Delegation } from "./generated";
import { ConversationExportMenu } from "./ConversationExportMenu";
import { engineBadgeMeta, launchCliOfficialAuth, scheduleCliAuthRefreshOnFocus, setConversationEngine, toggleConversationTakeover } from "./cliEnginesApi";
import { VoiceDictationButton, mergeDictationTranscript } from "./VoiceDictationButton";
import { FirstRunOnboardingModal } from "./FirstRunOnboardingModal";
import {NewFolderProject} from './NewFolderProject';
import { NewConversationHome } from "./NewConversationSetup";
import { WorkroomChangeLinks, type WorkroomFileTarget } from "./WorkroomChangeLink";
import {ResourceLinkOwner, type ResourceSidePage} from "./ResourceLinks";
import { ProjectActivity } from "./ProjectActivity";
import { ProjectWork } from "./ProjectWork";
import { attachmentNeedsReselection, LocalFileChips, MessageAttachments } from "./ComposerInputs";
import {ComposerAddMenu} from "./ComposerAddMenu";
import {ComposerSlashMenu, useComposerSlash} from "./ComposerSlashMenu";
import type {SlashBuiltinAction} from "./composerSlash";
import ImageArtifactTab from "./ImageArtifactTab";
import { PanelVisible } from "./PanelVisibility";
import { StageProgress } from "./StageProgress";
import { RoleHeartbeat } from "./RoleHeartbeat";
import { ComposerPermissions, permissionOptions, type PermissionMode } from "./ComposerPermissions";
import { ComposerFeedback } from "./ComposerRunStatus";
import { EvidenceInspector } from "./EvidenceInspector";
import { DiscussionDraftDialog } from "./DiscussionContext";
import { readAtlasActivity, type AtlasActivity } from "./workroomAtlasData";
const base = "/api/v2/conversations";
type RewindConflictItem = {
  path: string;
  rel?: string;
  reason?: string;
  detail?: string;
};
type RewindFileRollback = {
  status: "rolled_back" | "no_changes" | "no_checkpoint" | "partial";
  restored: string[];
  removed: string[];
  skipped: string[];
  warnings: string[];
  conflicts?: RewindConflictItem[];
};
type RewindResponse = {
  ok: boolean;
  rewindId?: string;
  restoredText?: string;
  restoredAttachments?: unknown[];
  generation?: string;
  remainingTurns?: number;
  stoppedRunning?: boolean;
  cliSessionReset?: boolean;
  cancelledQueued?: boolean;
  fileRollback?: RewindFileRollback;
};
type RewindUndoResponse = {
  ok: boolean;
  rewindId: string;
  generation?: string;
  restoredFiles?: string[];
  warnings?: string[];
  partial?: boolean;
  retryable?: boolean;
  conflicts?: RewindConflictItem[];
};
type UndoableRewind = {
  rewindId: string;
  title: string;
  description?: string;
  restoredText?: string;
  restoredAttachmentIds?: string[];
};
const UNDOABLE_REWINDS_STORAGE_KEY = "undoable-rewinds-v1";
const PERMANENT_UNDO_ERROR_CODES = new Set([
  "rewind_undo_expired",
  "rewind_backup_not_found",
  "rewind_backup_corrupt",
  "rewind_not_committed",
]);
function loadUndoableRewinds(): Record<string, UndoableRewind> {
  const raw = loadJSON<unknown>(UNDOABLE_REWINDS_STORAGE_KEY, {});
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const result: Record<string, UndoableRewind> = {};
  for (const [owner, entry] of Object.entries(raw as Record<string, unknown>)) {
    if (!owner || !entry || typeof entry !== "object" || Array.isArray(entry)) continue;
    const rec = entry as Record<string, unknown>;
    if (typeof rec.rewindId !== "string" || !rec.rewindId || typeof rec.title !== "string") continue;
    result[owner] = {
      rewindId: rec.rewindId,
      title: rec.title,
      description: typeof rec.description === "string" ? rec.description : undefined,
      restoredText: typeof rec.restoredText === "string" ? rec.restoredText : undefined,
      restoredAttachmentIds: Array.isArray(rec.restoredAttachmentIds)
        ? rec.restoredAttachmentIds.filter((id): id is string => typeof id === "string" && !!id)
        : undefined,
    };
  }
  return result;
}
function extractRestoredAttachmentIds(raw?: unknown[]): string[] {
  if (!Array.isArray(raw)) return [];
  const ids: string[] = [];
  for (const item of raw) {
    const id =
      typeof item === "string"
        ? item.trim()
        : item && typeof item === "object" && typeof (item as { id?: unknown }).id === "string"
          ? (item as { id: string }).id.trim()
          : "";
    if (id && !ids.includes(id)) ids.push(id);
  }
  return ids;
}
const PENDING_TERMINAL_STATES = new Set([
  "failed",
  "interrupted",
  "cancelled",
  "stopped",
  "error",
  "stuck",
  "paused",
  "unknown",
  "completed",
  "success",
]);

// 草稿、待确认操作和侧栏按所有者保存，异步回执归属于发起时的会话。
const LinkedFileReview=lazy(()=>import("./LinkedFileReview"));
const ArtifactPreviewTab=lazy(()=>import("./ArtifactPreviewTab"));
export function AgentHome({ onWorkbench, onOpenWorkroomFile, handoff, onHandoffHandled, selected, onSelection: select, onConversationDeleted, onDraftTarget, draftWriter, onNewChatBlockedReason, sidebarOpen, onHideSidebar, chromeCommand, chatActive, schedulesActive, onOpenSchedules, onOpenChat, linkPages, onCloseLinkPage, onOpenWeb, onOpenImageArtifact, onOpenArtifact, atlasWatchOwner, onAtlasActivity }: {
  onWorkbench: () => void; onOpenWorkroomFile: (file: WorkroomFileTarget) => void;
  handoff?: PendingHandoff; onHandoffHandled: () => void; selected: string; onSelection: (id: string) => void;
  onConversationDeleted?: (id: string) => void;
  onNewChatBlockedReason: (reason: string) => void;
  onDraftTarget?: (target: DraftTarget | undefined) => void;
  draftWriter?: Ref<WriteActiveDraft>;
  sidebarOpen: boolean; onHideSidebar: () => void; chromeCommand?: ChromeCommand; chatActive:boolean; schedulesActive:boolean;
  onOpenSchedules:()=>void; onOpenChat:()=>void;
  linkPages: readonly ResourceSidePage[]; onCloseLinkPage: (id:string) => void;
  onOpenImageArtifact: (owner:string, artifactId:string, versionId:string, label:string) => string | undefined;
  onOpenArtifact: (owner:string, artifactId:string, versionId:string, label:string) => string | undefined;
  onOpenWeb:(owner:string,url:URL)=>void;
  atlasWatchOwner?: string;
  onAtlasActivity?: (activity: AtlasActivity) => void;
}) {
  const { t, locale } = useUiLanguage();
  const { toast, dismiss } = useToast();
  const [forkingMessage, setForkingMessage] = useState(false);
  const forkingMessageRef = useRef(false);
  const [rewindingOwners, setRewindingOwners] = useState<Record<string, boolean>>({});
  const rewindingRef = useRef(new Set<string>());
  const rewindingQueuedRef = useRef(new Set<string>());
  const [rewindEpochs, setRewindEpochs] = useState<Record<string, number>>({});
  const [undoableRewinds, setUndoableRewinds] = useState<Record<string, UndoableRewind>>(() => loadUndoableRewinds());
  const undoableRewindsRef = useRef(undoableRewinds);
  undoableRewindsRef.current = undoableRewinds;
  useEffect(() => {
    saveJSON(UNDOABLE_REWINDS_STORAGE_KEY, undoableRewinds);
  }, [undoableRewinds]);
  const [undoingRewinds, setUndoingRewinds] = useState<Record<string, boolean>>({});
  const undoingRewindRef = useRef(new Set<string>());
  const [dockedProjectPanel, setDockedProjectPanel] = useState<"" | "activity" | "work">("");
  const emptyDraftFeedback = t("输入内容后发送。");
  const { preferences, theme, openSettings,openSettingsAt,closeSettings,workflowSettings,workflowVisible,newExecution,setNewExecution, display:look, settingsVisible } = useApplicationSettings();
  const visible = chatActive && !settingsVisible;
  const narrowSidebar = useNarrowConversationSidebar();
  const sidebarDrawerOpen = visible && sidebarOpen && narrowSidebar;
  const { selectionRef, drawerActive, readerHeading, showConversation, closeSidebarDrawer, selectFromSidebar, focusReader } =
    useConversationNavigation(selected, select, sidebarDrawerOpen, onHideSidebar,
      () => closeSettings(false), () => historyNavigation.reset());
  const consumedHandoff = useRef(0);
  useEffect(()=>{if(needsExecutor(newExecution))setNewExecution(executorConfig(newExecution));},[newExecution,setNewExecution]);
  const registeredDock = useConversationDock();
  const conversationDock = registeredDock?.owner === selected ? registeredDock : null;
  // 同一个会话视口可以挂在工作间右栏，跟随视口启用事件回读。
  const conversationVisible = !settingsVisible && (chatActive || conversationDock?.expanded === true);
  const composing = useRef(false);
  const destination = useNewConversationSetup(selected);
  const { route: setupRoute, routeRef: setupRouteRef, inputOwner, setup } = destination;
  const composerDrafts = useComposerDrafts(inputOwner);
  const { drafts, draft, setDrafts, appendSavedDraft, busy, isSubmitting, setBusy,
    pendingMessage, presentMessage, settleMessage, failedSendDrafts, restoreFailedSendDraft, restoreDraftToComposer, stashRecoverableDraft, openFailedSendDraft } = composerDrafts;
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
  const [executionOwners, setExecutionOwners] = useState<
    Record<string, boolean>
  >({});
  const executionBusy = !!executionOwners[selected];
  // 将设置保存中的状态记在调用时的会话，切换会话后仍可核对原保存。
  function setExecutionBusy(value: boolean, owner = selected) {
    setExecutionOwners((old) => old[owner]===value?old:({ ...old, [owner]: value }));
  }
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [globalError, setGlobalError] = useState("");
  const error = errors[inputOwner] || globalError;
  // 异步错误写入操作发起时的草稿或会话所有者。
  function setError(value: string, owner = inputOwner) {
    setErrors((old) => ({ ...old, [owner]: value }));
  }
  const [seen, setSeen] = useState<Record<string, number>>(() =>
    loadJSON("conversation-seen-seq", {}),
  );
  const [workflowPane, setWorkflowPane] = useState<ConversationWorkflowPane>("records");
  const [sourceFocus, setSourceFocus] = useState<{owner: string; run: string}>();
  const [agentFocus,setAgentFocus]=useState<{owner:string;id?:string;run?:string;serial:number}>();
  const { sideStates, side, visibleTab, updateSide, showTab, showTabFor, closeSideTab, toggleCollapsed } =
    useConversationSideTabs(selected, linkPages, onCloseLinkPage);
  const newTabButton = useRef<HTMLButtonElement>(null);
  const reviewOpen = visibleTab === "changes";
  const [webSources, setWebSources] = useState<Record<string, WebSource[]>>(() => loadJSON("conversation-web-sources", {}));
  const [agentBrowserTabs, setAgentBrowserTabs] = useState<Record<string, { active?: string; tabs: AgentBrowserTabSummary[] }>>({});
  const removeBrowserTab = useCallback((owner: string, tabId: string) => {
    setAgentBrowserTabs(old => {
      const cur = old[owner];
      if (!cur) return old;
      const remaining = cur.tabs.filter(item => item.tabId !== tabId);
      if (!remaining.length) {
        const next = { ...old };
        delete next[owner];
        return next;
      }
      const active = cur.active === tabId ? remaining.at(-1)?.tabId : cur.active;
      return { ...old, [owner]: { active, tabs: remaining } };
    });
  }, []);
  // 手动网页可能在独立链接页签，也可能就在浏览器面板。按原生实例定位，避免接手时重新挂载或关掉原页。
  const manualPages = useRef(new Map<string, {
    owner: string; tab: SideTab; page: AgentBrowserTabSummary; retain: () => void;
  }>());
  function registerManualPage(owner: string, tab: SideTab, page: AgentBrowserTabSummary, retain: () => void) {
    manualPages.current.set(page.tabId, { owner, tab, page, retain });
    return () => { manualPages.current.delete(page.tabId); };
  }
  useEffect(() => window.workbench?.onBrowserAgentOpened?.(info => {
    if (!info?.tabId) return;
    const owner = info.conversationId || selected;
    if (!owner) return;
    if (info.closed) return removeBrowserTab(owner, info.tabId);
    // 子页加载完只更新标签标题，不能把用户刚切回的原页再次顶掉。
    if (info.updateOnly) {
      setAgentBrowserTabs(old => {
        const cur = old[owner];
        if (!cur) return old;
        const tabs = cur.tabs.map(tab => tab.tabId === info.tabId ? { ...tab, title: info.title, url: info.url } : tab);
        return { ...old, [owner]: { ...cur, tabs } };
      });
      return;
    }
    const page = manualPages.current.get(info.tabId);
    if (page?.owner === owner) {
      showTabFor(owner, page.tab);
      return;
    }
    // 浏览器面板手动打开的页面也要进标签栏，切到新页时保留登录与表单现场。
    // 从链接单独打开的网页有各自的面板，仍沿用原来的入口。
    const manual = [...manualPages.current.values()].find(item => item.owner === owner && item.tab === "browser");
    manual?.retain();
    setAgentBrowserTabs(old => {
      const cur = old[owner] ?? { tabs: manual ? [manual.page] : [] };
      const existingIdx = cur.tabs.findIndex(item => item.tabId === info.tabId);
      const entry: AgentBrowserTabSummary = { tabId: info.tabId, title: info.title, url: info.url };
      const nextTabs = existingIdx >= 0
        ? cur.tabs.map((item, idx) => (idx === existingIdx ? { ...item, ...entry } : item))
        : [...cur.tabs, entry];
      return { ...old, [owner]: { active: info.tabId, tabs: nextTabs } };
    });
    showTabFor(owner, "browser");
  }), [selected, showTabFor, removeBrowserTab]);
  useEffect(() => saveJSON("conversation-web-sources", webSources), [webSources]);
  function openConversationDetails() {
    if (!conversationDock) return;
    conversationDock.openConversation();
  }
  function revealConversation() {
    if (!closeSettings(false)) return false;
    openConversationDetails();
    return true;
  }
  // 从设置进入侧栏时先还原会话视图。
  const [handoffOwner, setHandoffOwner] = useState("");
  function openSideTab(tab: SideTab, handoffPreview = true) {
    if (!selected || !revealConversation()) return;
    if (tab === "handoff") setHandoffOwner(handoffPreview ? selected : "");
    showTab(tab);
  }
  function openAgent(id?: string, run?: string) {
    setAgentFocus(old => ({owner:selected,id,run,serial:(old?.serial ?? 0)+1}));
    openSideTab("agents");
  }
  // Empty sidebars open the navigation page without implying that a worker ran.
  function toggleSide() {
    if (!side.active) {openSideTab("start"); return;}
    toggleCollapsed();
  }
  // 网页选择成为当前草稿及来源记录，发送前用户仍可编辑。
  function quoteWeb(owner: string, text: string, source: WebSource) {
    if (!/^https?:\/\//i.test(source.url)) return;
    setDrafts(old => ({...old, [owner]:(old[owner] || "") + "\n" + text}));
    recordWebSource(owner,source);
  }
  function recordWebSource(owner: string, source: WebSource) {
    setWebSources(old => ({...old, [owner]: [
      {...source, sent: old[owner]?.find(item => item.url === source.url)?.sent},
      ...(old[owner] ?? []).filter(item => item.url !== source.url),
    ].slice(0, 50)}));
  }
  const {
    review, reviewNavigation, reviewBookmark, rememberReview, openCodeReview, closeCodeReview,
    evidence, inspectEvidence, inspectReviewEvidence, selectEvidence, closeEvidence, reviewFromEvidence,
  } = useConversationReview(selected, revealConversation, openSideTab, closeSideTab);
  const {
    projects, destinationError: setupDestinationError, projectBusy, folderOpening,
    projectCreation, openProjectCreation, closeProjectCreation, newFolderProject, adoptFolderProject,
    projectRemoval, setProjectRemoval, removingProject, projectRemovalError,
    openProjectRemoval, confirmProjectRemoval, changeProjectVisibility,
    projectDeletion, setProjectDeletion, deletingProject, projectDeletionError,
    openProjectDeletion, confirmProjectDeletion,
  } = useConversationProjects(selected, selectionRef, destination, getNewChatBlockedReason, showNewChatSetup, closeSidebarDrawer,
    conversationVisible || (schedulesActive && !settingsVisible));
  // 归一异步异常消息并交给发起操作的会话显示。
  const fail = (e: unknown, owner = selected) =>
    setError(e instanceof Error ? e.message : String(e), owner);
  const queryClient = useQueryClient();
  const conversations = useQuery<{ threads: Conversation[] }>({
    queryKey: conversationsKey,
    queryFn: () => api(base + "/threads"),
    refetchIntervalInBackground: true,
    refetchInterval: 1500,
  });
  const threadsRef = useRef<Conversation[]>([]);
  threadsRef.current = conversations.data?.threads ?? [];
  const sidebarThreads = useMemo(() => conversations.data?.threads.filter(row => !row.subtaskOf) ?? [], [conversations.data?.threads]);
  const [deleteProjectChats, setDeleteProjectChats] = useState(false);
  const projectDeletionChats = useMemo(() => {
    if (!projectDeletion) return 0;
    return (conversations.data?.threads ?? []).filter(
      item => item.projectId === projectDeletion.id && !item.subtaskOf && !item.scheduledPlanId,
    ).length;
  }, [projectDeletion, conversations.data?.threads]);
  const modelControl = useComposerModel();
  const { models } = modelControl;
  const thread = conversations.data?.threads.find((t) => t.id === selected);
  const draftOwner = thread && !conversations.error && !thread.archived && !thread.readonlyEvidence && !thread.subtaskOf
    ? thread : undefined;
  useEffect(() => {
    onDraftTarget?.(draftOwner ? {id:draftOwner.id, title:draftOwner.title} : undefined);
  }, [draftOwner?.id, draftOwner?.title, onDraftTarget]);

  // 将插件交接和输入栏添加都追加到同一份当前草稿，保留等待回执期间编辑的文字。
  function appendActiveDraft(owner: string, text: string, source?: WebSource) {
    if (!owner || draftOwner?.id !== owner || selectionRef.current !== owner) {
      throw Error("当前会话已切换或草稿不可编辑，请重新选择。");
    }
    if (source && !/^https?:\/\//i.test(source.url)) throw Error("无法核对网页来源。");
    appendSavedDraft(owner, text);
    if (source) recordWebSource(owner,source);
  }
  useImperativeHandle(draftWriter, () => appendActiveDraft);
  const { discussion, openDiscussion, closeDiscussion } = useConversationDiscussion(
    selected, thread, selectionRef, select, openConversationDetails, conversations.refetch,
  );
  async function forkFromMessage(offset: number) {
    const owner = selected;
    if (!owner || forkingMessageRef.current || thread?.archived || thread?.readonlyEvidence || thread?.subtaskOf) return;
    forkingMessageRef.current = true;
    setForkingMessage(true);
    try {
      const payload: Record<string, unknown> = { position: offset };
      if (visibleHistory?.generation) payload.generation = visibleHistory.generation;
      const child = await api<Conversation>(
        "/api/v2/conversations/threads/" + queryString(owner) + "/fork",
        payload,
      );
      await conversations.refetch();
      if (selectionRef.current === owner) showConversation(child.id);
      toast({
        id: `fork-message:${child.id}`,
        title: t("已从此处创建分支会话"),
        description: child.title,
        tone: "success",
        durationMs: 3000,
      });
    } catch (failure) {
      toast({
        id: "fork-message-error",
        title: t("创建分支失败"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 4200,
      });
    } finally {
      forkingMessageRef.current = false;
      setForkingMessage(false);
    }
  }
  const agents = useSubtaskOverview(thread?.subtaskOf ? "" : selected, conversationVisible || !!thread?.runtime?.active);
  useEffect(()=>{
    if(!selected||!agents.isSuccess||agents.error||agents.data.tasks.length||!side.tabs.includes("agents"))return;
    updateSide(state=>{
      const tabs=state.tabs.filter(tab=>tab!=="agents");
      return {...state,tabs:tabs.length?tabs:["start"],active:state.active==="agents"?(tabs.at(-1)??"start"):state.active};
    });
  },[selected,agents.isSuccess,agents.error,agents.data,side.tabs]);
  const related = (conversations.data?.threads ?? []).filter(row => !row.subtaskOf && !row.archived &&
    (row.discussionOf?.conversationId === selected || row.questionOf?.conversationId === selected || row.forkOf?.conversationId === selected));
  useEffect(() => {
    if (thread?.subtaskOf) select(thread.subtaskOf.parentId);
  }, [thread?.subtaskOf]);
  function showNewChatSetup(projectId: string | null) {
    const route = destination.enter(projectId, selectionRef.current);
    showConversation("");
    closeSidebarDrawer();
    requestAnimationFrame(() => {
      if (setupRouteRef.current === route && !selectionRef.current && !drawerActive.current) readerHeading.current?.focus({ preventScroll: true });
    });
  }
  const execution = useQuery<ExecutionView>({
    queryKey: ["execution", selected],
    queryFn: () => api(base + "/threads/" + selected + "/execution"),
    enabled: !!selected && (conversationVisible || workflowVisible),
    refetchInterval: 3000,
  });
  const currentScope = useQuery<ConversationScope>({
    queryKey: ["scope", selected],
    queryFn: () =>
      api(base + "/threads/" + encodeURIComponent(selected) + "/scope"),
    enabled: !!selected && (conversationVisible || workflowVisible),
    staleTime: 2500,
    gcTime: 5 * 60_000,
    refetchInterval: 3000,
    refetchIntervalInBackground: !!selected,
  });
  // 自动分配可能在第一次写入时才发生。短任务结束时立即核对检出目录，不等下次轮询。
  const checkedRun = useRef<{owner: string; run?: string; active?: boolean} | null>(null);
  useEffect(() => {
    const before = checkedRun.current;
    const run = thread?.runtime?.run_id;
    const active = thread?.runtime?.active;
    if (before?.owner === selected && before.active && !active) {
      // 轮次刚结束时同步释放内置浏览器监看浮窗与页内模拟指针，避免外部 CLI/代理结束后仍残留「正在操作网页」
      void window.workbench?.browser?.({ operation: "clear-focus" }).catch(() => {});
    }
    if (conversationVisible && thread?.projectId && !active && before?.owner === selected &&
        (before.active || (run && run !== before.run))) {
      void queryClient.invalidateQueries({ queryKey: ["scope", selected], exact: true });
    }
    checkedRun.current = {owner: selected, run, active};
  }, [conversationVisible, selected, thread?.projectId, thread?.runtime?.run_id, thread?.runtime?.active, queryClient]);
  const {
    attachments, attachmentBusy, scopeBusy, selectedAttachmentIds,
    pendingUploads, localPreviews, importFiles, cancelPendingUpload,
    readAttachmentSelection, restoreAttachmentSelection,
    addAttachmentSelection, discardAttachmentSelection, upsertAttachmentCache, removeComposerAttachment,
  } = useConversationAttachments(selected, projectBusy || executionBusy, isSubmitting, fail, {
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
  const existingAttachments = useMemo(() => {
    if (attachments.error) return [];
    const list = attachments.data?.attachments ?? [];
    const selectedSet = new Set(selectedAttachmentIds);
    return list
      .map((item, index) => ({ item, index }))
      .filter(({ item }) =>
        item.permission === "read" &&
        item.status === "ready" &&
        !attachmentNeedsReselection(item) &&
        !selectedSet.has(item.id),
      )
      .sort((a, b) => {
        const aTime = (a.item as Attachment & { uploadedAt?: number }).uploadedAt ?? 0;
        const bTime = (b.item as Attachment & { uploadedAt?: number }).uploadedAt ?? 0;
        if (bTime !== aTime) return bTime - aTime;
        return b.index - a.index;
      })
      .map(({ item }) => item);
  }, [attachments.error, attachments.data?.attachments, selectedAttachmentIds]);
  // 会话建档前按入口草稿键暂存，建档后按会话 ID 保存尚未导入的文件。
  const [newChatFiles, setNewChatFiles] = useState<Record<string, { id: string; file: File }[]>>({});
  const newChatFilesRef = useRef(newChatFiles);
  const newChatFilePick = useRef<HTMLInputElement>(null);
  const plainPasteUntil = useRef(0);

  function updateNewChatFiles(next: typeof newChatFiles) {
    newChatFilesRef.current = next;
    setNewChatFiles(next);
  }

  function addNewChatFiles(files: File[], owner = inputOwner) {
    if (!files.length || isSubmitting(owner)) return [];
    const old = newChatFilesRef.current;
    const existing = old[owner] ?? [];
    const remaining = Math.max(0, MAX_MESSAGE_ATTACHMENTS - existing.length);
    const accepted = files.slice(0, remaining);
    if (files.length > remaining) {
      toast({
        id: `new-chat-attachment-limit:${owner}`,
        tone: "warning",
        durationMs: 6500,
        title: t("单条消息最多附带 {n} 个附件，其余文件请在发送后继续添加", { n: MAX_MESSAGE_ATTACHMENTS }),
      });
    }
    if (!accepted.length) return [];
    const created = accepted.map(file => ({ id: crypto.randomUUID(), file }));
    updateNewChatFiles({ ...old, [owner]: [...existing, ...created] });
    return created;
  }

  function removeNewChatFile(id: string, owner = inputOwner) {
    const old = newChatFilesRef.current;
    const files = old[owner];
    if (!files?.some(entry => entry.id === id)) return false;
    const remaining = files.filter(entry => entry.id !== id);
    const next = { ...old };
    if (remaining.length) next[owner] = remaining;
    else delete next[owner];
    updateNewChatFiles(next);
    dismiss("md-paste-" + id);
    return true;
  }

  async function uploadNewChatFiles(owner: string, conversationId: string, selectUploaded = true): Promise<string[]> {
    const old = newChatFilesRef.current;
    if (owner !== conversationId && old[owner]?.length) {
      const next = { ...old, [conversationId]: [...(old[conversationId] ?? []), ...old[owner]] };
      delete next[owner];
      updateNewChatFiles(next);
    }
    const uploadedIds: string[] = [];
    try {
      for (const entry of newChatFilesRef.current[conversationId] ?? []) {
        try {
          const item = await uploadAttachmentFile(conversationId, entry.file, { importId: entry.id });
          if (!item) throw Error(t("附件导入失败"));
          uploadedIds.push(item.id);
          upsertAttachmentCache(conversationId, item);
          if (selectUploaded) addAttachmentSelection(conversationId, item.id, true);
          removeNewChatFile(entry.id, conversationId);
          dismiss("md-paste-" + entry.id);
        } catch (error) {
          throw Error(entry.file.name + "：" + (error instanceof Error ? error.message : String(error)));
        }
      }
    } catch (error) {
      if (!selectUploaded && uploadedIds.length) {
        for (const uploadedId of uploadedIds) addAttachmentSelection(conversationId, uploadedId, true);
      }
      throw error;
    } finally {
      if (uploadedIds.length) void queryClient.invalidateQueries({ queryKey: ["scope", conversationId] });
    }
    return uploadedIds;
  }

  function tryConvertMarkdownPaste(raw: string, range: { start: number; end: number }, targetSelected: string, originalDraft: string, html?: string) {
    const existingNames = targetSelected
      ? [
          ...(attachments.data?.attachments.map(a => a.name) ?? []),
          ...pendingUploads.map(p => p.name),
        ]
      : (newChatFiles[inputOwner] ?? []).map(entry => entry.file.name);
    const detected = detectMarkdownPaste(raw, existingNames, html);
    if (!detected) return false;
    const ownerKey = targetSelected || inputOwner;
    const restore = (owner: string) => setDrafts(old => ({
      ...old,
      [owner]: insertRestoredPaste(old[owner] ?? "", detected.rawText, range, originalDraft),
    }));
    if (targetSelected) {
      const [queued] = importFiles([detected.file], {
        owner: targetSelected,
        onUploaded: (item, addedToMessage) => {
          if (!addedToMessage) return;
          toast({
            id: "md-paste-" + item.id,
            tone: "info",
            durationMs: 6500,
            title: t("已将粘贴内容保存为 {name}", { name: detected.fileName }),
            action: {
              label: t("改为直接粘贴正文"),
              onClick: async () => {
                if (await removeComposerAttachment(item.id, targetSelected)) restore(ownerKey);
              },
            },
          });
        },
        onFailed: error => {
          restore(ownerKey);
          const reason = error instanceof Error ? error.message : String(error ?? "");
          toast({
            id: "md-paste-fallback-" + ownerKey + "-" + Date.now(),
            tone: "warning",
            durationMs: 6500,
            title: t("未能保存为附件，已改为直接粘贴到输入框"),
            ...(reason ? { description: reason } : {}),
          });
          return true;
        },
      });
      if (!queued) {
        toast({
          id: "md-paste-fallback-" + ownerKey + "-" + Date.now(),
          tone: "warning",
          durationMs: 6500,
          title: t("未能保存为附件，已改为直接粘贴到输入框"),
          description: t("当前正在提交消息，已直接粘贴到输入框"),
        });
        return false;
      }
    } else {
      const [added] = addNewChatFiles([detected.file], ownerKey);
      if (!added) return false;
      toast({
        id: "md-paste-" + added.id,
        tone: "info",
        durationMs: 6500,
        title: detected.fileName,
        action: {
          label: t("改为直接粘贴正文"),
          onClick: () => {
            const owner = Object.keys(newChatFilesRef.current).find(key =>
              newChatFilesRef.current[key].some(entry => entry.id === added.id));
            if (owner !== undefined && !isSubmitting(owner) && removeNewChatFile(added.id, owner)) restore(owner);
          },
        },
      });
    }
    return true;
  }
  const messageElement = useRef<HTMLElement>(null);
  const watchingAtlas = !settingsVisible && !!selected && atlasWatchOwner === selected;
  const historyState = useThreadReader(base, selected, !!thread?.runtime?.active, messageElement, conversationVisible || watchingAtlas);
  const { history, visibleHistory, historyBefore } = historyState;
  useEffect(() => {
    if (watchingAtlas && history.data && !history.error) {
      onAtlasActivity?.(readAtlasActivity(selected, history.data.generation, history.data.events));
    }
  }, [watchingAtlas, selected, history.data, history.error, onAtlasActivity]);

  useWorkroomFileRequests(
    selected, selectionRef, conversationVisible, history.data?.events, onOpenWorkroomFile,
  );
  const currentRunId = thread?.runtime?.run_id;
  const lastGitHubRequest = useRef("");
  const githubRequest = history.data?.events.filter(event =>
    event.act==="github_page_requested" && event.run_id===currentRunId && parentEvent(event)).at(-1)?.githubPageRequest as
    {id:string;expiresAt:number}|undefined;
  useEffect(()=>{
    if(!conversationDock?.navigateGitHubPage || !conversationVisible || !githubRequest ||
      Date.now()>=githubRequest.expiresAt*1000 || lastGitHubRequest.current===githubRequest.id)return;
    lastGitHubRequest.current=githubRequest.id;
    void conversationDock.navigateGitHubPage(githubRequest.id).catch(()=>{});
  },[conversationDock,conversationVisible,githubRequest]);
  const awaitingQuestion = pendingQuestion(history.data?.events ?? [], currentRunId);
  const answerRunId = awaitingQuestion && !thread?.scheduledPlanId ? currentRunId : undefined;
  const executionRun = execution.error ? undefined : execution.data?.current;
  const currentConfig = executionRun?.runId === currentRunId ? executionRun?.config : undefined;
  const refetchExecution = execution.refetch;
  useEffect(() => {
    if (answerRunId && executionRun?.runId !== answerRunId) void refetchExecution();
  }, [answerRunId, executionRun?.runId, refetchExecution]);
  const runIdForOverview = thread?.runtime?.run_id || "";
  const currentNativeRuns = useMemo(() => recordedNativeRuns(history.data?.events ?? [], executionRun), [history.data?.events, executionRun]);
  const pastNativeRuns = useMemo(() => {
    const runs = recordedNativeRuns(historyBefore ? visibleHistory?.events ?? [] : [], executionRun);
    if (runIdForOverview && currentNativeRuns.has(runIdForOverview)) runs.add(runIdForOverview);
    return runs;
  }, [historyBefore, visibleHistory?.events, executionRun, runIdForOverview, currentNativeRuns]);
  const nativeRun = currentNativeRuns.has(runIdForOverview);
  const nativeEnd = nativeRun ? history.data?.events.filter(event =>
    event.act === "end" && event.run_id === runIdForOverview && parentEvent(event) && (!event.role || event.role === "executor")).at(-1) : undefined;
  // 插话跨「旧轮暂停 → 新轮派发 → runtime 同步」期间保持状态栏、工具栏与侧栏运行点沉稳衔接，不闪回暂停态。
  const lastInterjectionAt = useRef<{ owner: string; at: number } | null>(null);
  const [interjectionWindowTick, setInterjectionWindowTick] = useState(0);
  void interjectionWindowTick;
  if (
    selected &&
    pendingMessage &&
    (pendingMessage.mode === "interrupt_now" || pendingMessage.mode === "steer")
  ) {
    lastInterjectionAt.current = { owner: selected, at: pendingMessage.submittedAt };
  }
  const latestUserRunInHistory = useMemo(() => {
    const rows = history.data?.events;
    if (!rows?.length) return undefined;
    for (let i = rows.length - 1; i >= 0; i--) {
      const ev = rows[i];
      if (ev.act === "user" && parentEvent(ev) && ev.run_id) return ev.run_id;
    }
    return undefined;
  }, [history.data?.events]);
  const newestRunPendingRuntimeSync = Boolean(
    latestUserRunInHistory &&
    latestUserRunInHistory !== thread?.runtime?.run_id &&
    !history.data?.events.some(
      ev =>
        ev.act === "end" &&
        ev.run_id === latestUserRunInHistory &&
        parentEvent(ev) &&
        (!ev.role || ev.role === "executor"),
    ),
  );
  const interjectionAnchorAt =
    lastInterjectionAt.current?.owner === selected ? lastInterjectionAt.current.at : undefined;
  const recentInterjectionSync = Boolean(
    newestRunPendingRuntimeSync &&
    interjectionAnchorAt !== undefined &&
    Date.now() - interjectionAnchorAt < 45_000,
  );
  useEffect(() => {
    if (!newestRunPendingRuntimeSync || interjectionAnchorAt === undefined) return;
    const remaining = 45_000 - (Date.now() - interjectionAnchorAt);
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => setInterjectionWindowTick(n => n + 1), remaining + 50);
    return () => window.clearTimeout(timer);
  }, [newestRunPendingRuntimeSync, interjectionAnchorAt, selected]);
  const interjectionHandoff = Boolean(
    (pendingMessage &&
      (pendingMessage.mode === "interrupt_now" || pendingMessage.mode === "steer") &&
      (pendingMessage.followupId || pendingMessage.runId)) ||
    recentInterjectionSync,
  );
  // 统一在 AgentHome 收拢 pendingMessage 终态清理，即使处于历史切片（historyBefore !== 0）或切页也能正常结算，避免永久锁死输入框。
  useEffect(() => {
    if (!selected || !pendingMessage) return;
    const rows = history.data?.events ?? [];
    const runtimeState = thread?.runtime?.state ?? "";
    const runtimeActive = !!thread?.runtime?.active;
    const publishedInHistory = rows.some(ev => {
      if (ev.act !== "user" || !parentEvent(ev)) return false;
      if (pendingMessage.runId) return ev.run_id === pendingMessage.runId;
      return (
        typeof ev.at === "number" &&
        ev.at * 1000 >= pendingMessage.submittedAt &&
        (ev.text ?? "").trim() === pendingMessage.text
      );
    });
    const runEndedInHistory = Boolean(
      pendingMessage.runId &&
      rows.some(
        ev =>
          ev.act === "end" &&
          ev.run_id === pendingMessage.runId &&
          parentEvent(ev) &&
          (!ev.role || ev.role === "executor"),
      ),
    );
    const runtimeTerminated = Boolean(
      pendingMessage.runId &&
      pendingMessage.runId === thread?.runtime?.run_id &&
      !runtimeActive &&
      PENDING_TERMINAL_STATES.has(runtimeState),
    );
    const followupClearedWhileTerminal = Boolean(
      !pendingMessage.runId &&
      pendingMessage.followupId &&
      !runtimeActive &&
      PENDING_TERMINAL_STATES.has(runtimeState) &&
      !followupIds(selected).includes(pendingMessage.followupId),
    );
    if (
      ((pendingMessage.runId || pendingMessage.followupId) && publishedInHistory) ||
      runEndedInHistory ||
      runtimeTerminated ||
      followupClearedWhileTerminal
    ) {
      if (pendingMessage.followupId && (publishedInHistory || runEndedInHistory || runtimeTerminated)) {
        trackFollowup(selected, pendingMessage.followupId, false);
      }
      settleMessage(selected, pendingMessage.id);
      return;
    }
    // 兜底：仅有 followupId 且当前不在尾部（QueuedFollowups 未挂载）而旧轮已进入终态时，45s 后自动释放避免永久锁死。
    if (
      !pendingMessage.runId &&
      pendingMessage.followupId &&
      !runtimeActive &&
      PENDING_TERMINAL_STATES.has(runtimeState) &&
      (!conversationVisible || historyBefore !== 0)
    ) {
      const remaining = 45_000 - (Date.now() - pendingMessage.submittedAt);
      if (remaining <= 0) {
        settleMessage(selected, pendingMessage.id);
        return;
      }
      const timer = window.setTimeout(() => settleMessage(selected, pendingMessage.id), remaining + 50);
      return () => window.clearTimeout(timer);
    }
  }, [
    selected,
    pendingMessage,
    history.data?.events,
    thread?.runtime?.run_id,
    thread?.runtime?.active,
    thread?.runtime?.state,
    conversationVisible,
    historyBefore,
    settleMessage,
  ]);
  useEffect(() => {
    if (nativeEnd?.run_id && thread?.runtime?.active) void conversations.refetch();
    if (nativeEnd?.run_id && selected) {
      void queryClient.invalidateQueries({ queryKey: ["context-usage", selected] });
      void queryClient.invalidateQueries({ queryKey: ["run-changes", selected, nativeEnd.run_id] });
    }
  }, [nativeEnd?.run_id, thread?.runtime?.active, selected, conversations.refetch, queryClient]);
  const lastVisible = visibleHistory?.events.at(-1);
  const scroll = useConversationScroll(messageElement, selected,
    `${visibleHistory?.generation}:${lastVisible?.sourceOffset}:${lastVisible?.seq}:${pendingMessage?.id??""}:${thread?.runtime?.run_id??""}:${thread?.runtime?.active?1:0}`, settingsVisible, historyBefore === 0);
  const historyNavigation = useConversationHistoryNavigation(selected, messageElement, historyState, scroll, setError);
  const { scheduleRequest, scheduledPlan, openScheduledPage, closeScheduledPage, openScheduledConversation } =
    useConversationScheduling(thread?.scheduledPlanId, conversationVisible, {
      onOpenSchedules, onOpenChat, closeSidebarDrawer, selectFromSidebar, focusReader,
      closeHistoryMenu: historyNavigation.closeMenu, jumpToRound: historyNavigation.jumpToRound,
      refreshConversations: conversations.refetch,
    });
  // 只有最新历史成功读取后才更新已读游标；浏览旧页不将旧位置写作最新已读位置。
  useEffect(() => {
    if (selected && conversationVisible && !historyBefore && history.data && !history.error) {
      const total = Math.max(
        0,
        ...history.data.events.map((row) => row.seq || 0),
      );
      setSeen((old) =>
        old[selected] === total ? old : { ...old, [selected]: total },
      );
    }
  }, [selected, conversationVisible, historyBefore, history.data, history.error]);
  useEffect(() => saveJSON("conversation-seen-seq", seen), [seen]);
  useEffect(() => {
    if (!handoff || consumedHandoff.current === handoff.id) return;
    // The owner was captured at the human handoff. A delayed render must not
    // append this reference to a subsequently selected unrelated conversation.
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
  useEffect(() => {
    // 收到 `client.ts` 的本地草稿存储告警时提醒保留输入。
    const warn = () =>
      setGlobalError("草稿存储空间不足，请复制保存输入内容后再关闭。");
    window.addEventListener("workbench-storage-error", warn);
    const formatReceiptNote = (rec: ReconciledReceipt, isCurrentThread: boolean) => {
      const targetTitle = rec.conversationId
        ? threadsRef.current.find(item => item.id === rec.conversationId)?.title?.trim()
        : undefined;
      const label = !isCurrentThread && targetTitle ? `「${targetTitle}」` : "";
      if (rec.state === "failed") {
        if (isCurrentThread) return "上一条请求未能完成，请查看当前会话并按需重试。";
        return label ? `会话${label}的原请求未能完成，请切换查看。` : "有一条后台请求未能完成，请查看对应会话。";
      }
      if (rec.state === "completed") {
        if (isCurrentThread) return "原请求已确认收讫，请查看当前会话的最新进度。";
        return label ? `会话${label}的原请求已确认收讫，请查看进度。` : "原请求已确认收讫，请查看对应会话的进度。";
      }
      if (isCurrentThread) return "原请求结果暂未确认，系统不会自动重放，请先核对当前会话进度。";
      return label
        ? `会话${label}的请求结果暂未确认，系统不会自动重放。`
        : "有一条请求结果暂未确认，系统不会自动重放，请查看对应会话。";
    };
    // 轮询 `client.ts` 保留的写入回执，把仍需确认的事实按会话归属反馈到界面，绝不透出裸 API URL。
    const check = () =>
      reconcileReceipts()
        .then((records) => {
          if (!records.length) return;
          const activeId = selectionRef.current;
          const globalNotes: string[] = [];
          for (const rec of records) {
            // QueuedFollowups 已接管的排队插话回执走会话内卡片，不再重复弹全局红条。
            if (rec.conversationId && followupIds(rec.conversationId).includes(rec.id)) continue;
            if (rec.conversationId) {
              const isCurrent = rec.conversationId === activeId;
              setError(formatReceiptNote(rec, isCurrent), rec.conversationId);
              if (!isCurrent) globalNotes.push(formatReceiptNote(rec, false));
            } else {
              globalNotes.push(formatReceiptNote(rec, false));
            }
          }
          if (globalNotes.length) setGlobalError(globalNotes.join("\n"));
        })
        .catch((e) =>
          setGlobalError(e instanceof Error ? e.message : String(e)),
        );
    check();
    const timer = setInterval(check, 5000);
    return () => {
      clearInterval(timer);
      window.removeEventListener("workbench-storage-error", warn);
    };
  }, []);
  const [newChatEngine, setNewChatEngine] = useState<EngineBinding | null>(null);
  const [takeoverBusy, setTakeoverBusy] = useState(false);
  const [manualOnboardingOpen, setManualOnboardingOpen] = useState(false);
  const [onboardingDismissedThisSession, setOnboardingDismissedThisSession] = useState(false);
  const [onboardingRefreshing, setOnboardingRefreshing] = useState(false);
  const [pendingOnboardingSend, setPendingOnboardingSend] = useState(0);
  const onboardingStatus = useQuery({
    queryKey: ["onboarding-status"],
    queryFn: () => fetchOnboardingStatus(false),
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });
  useEffect(() => {
    const onOpenGuide = () => {
      setManualOnboardingOpen(true);
      void queryClient.invalidateQueries({ queryKey: ["onboarding-status"] });
    };
    window.addEventListener("modot-open-onboarding", onOpenGuide);
    return () => window.removeEventListener("modot-open-onboarding", onOpenGuide);
  }, [queryClient]);
  const onboardingOpen = manualOnboardingOpen || (
    !onboardingDismissedThisSession &&
    !settingsVisible &&
    chatActive &&
    onboardingStatus.data?.shouldShow === true
  );
  const refreshOnboarding = useCallback(async () => {
    setOnboardingRefreshing(true);
    try {
      const fresh = await fetchOnboardingStatus(true);
      queryClient.setQueryData(["onboarding-status"], fresh);
      void queryClient.invalidateQueries({ queryKey: ["cli-engines"] });
    } finally {
      setOnboardingRefreshing(false);
    }
  }, [queryClient]);
  const handleLoginOnboardingEngine = useCallback(async (engineId: string) => {
    scheduleCliAuthRefreshOnFocus(engineId, queryClient);
    const res = await launchCliOfficialAuth(engineId, "login");
    return res;
  }, [queryClient]);
  const applyVoiceTranscript = useCallback((
    owner: string,
    targetRef: { current: HTMLTextAreaElement | null },
    transcript: string,
  ) => {
    const el = targetRef.current;
    const range = el && typeof el.selectionStart === "number" && typeof el.selectionEnd === "number"
      ? { start: el.selectionStart, end: el.selectionEnd }
      : null;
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
  }, [errors]);
  const activeEngineIsCli = selected ? thread?.engineBinding?.kind === "cli" : newChatEngine?.kind === "cli";
  const nativeModelUnavailable = modelControl.pendingMessage || (models.isPending ? t("正在读取模型设置…")
    : models.error || models.data?.error ? t("模型设置读取失败，请在模型入口核对。") : "");
  const modelUnavailable = activeEngineIsCli ? "" : nativeModelUnavailable;
  const firstSendBlocked = activeEngineIsCli ? "" : (modelUnavailable || (!models.data?.effective?.main?.model ? t("请先选择可用模型。") : ""));
  const { creatingChat, revealedChat, chosenWorktree, worktreePending, rememberWorktree, confirmNewChat, retryNewWorktree } =
    useNewConversationCreation({
      selected, selectionRef, currentScope, destination, composer: composerDrafts, defaultExecution: newExecution, sendComposerMessage,
      getBlockedReason: getNewChatBlockedReason, destinationError: setupDestinationError, firstSendBlocked,
      setError, fail, refreshConversations: conversations.refetch, showConversation,
      focusNewConversation: focusReader, uploadNewChatFiles,
      readNewChatFiles: owner => newChatFilesRef.current[owner] ?? [],
      restoreUploadedAttachments: (owner, ids) => {
        for (const uploadedId of ids) addAttachmentSelection(owner, uploadedId, true);
      },
      discardAttachmentSelection,
      engineBinding: newChatEngine,
    });
  useEffect(() => {
    if (!pendingOnboardingSend || selected) return;
    setPendingOnboardingSend(0);
    void confirmNewChat(true);
  }, [pendingOnboardingSend, selected, newChatEngine]);
  async function handleCompleteOnboarding(
    payload: OnboardingCompleteRequest,
    launch?: { prompt: string; autoSend: boolean },
  ) {
    await completeOnboarding(payload);
    if (payload.selectedEngine?.kind === "cli" && payload.selectedEngine.engine) {
      setNewChatEngine({
        kind: "cli",
        engine: payload.selectedEngine.engine,
        ...(payload.selectedEngine.model ? { model: payload.selectedEngine.model } : {}),
        ...(payload.selectedEngine.effort ? { effort: payload.selectedEngine.effort } : {}),
      });
    } else if (payload.selectedEngine?.kind === "api") {
      setNewChatEngine(null);
    }
    if (payload.selectedPermissionMode && !selected) {
      destination.save(inputOwner, { ...setup, permissionMode: payload.selectedPermissionMode });
    }
    setManualOnboardingOpen(false);
    setOnboardingDismissedThisSession(true);
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["onboarding-status"] }),
      queryClient.invalidateQueries({ queryKey: ["permission-profile"] }),
      queryClient.invalidateQueries({ queryKey: ["cli-engines"] }),
    ]);
    if (launch?.prompt) {
      if (launch.autoSend) {
        if (selected) showNewChatSetup(null);
        const targetOwner = selected ? "" : inputOwner;
        bumpDraftEditRevision(targetOwner);
        setDrafts(old => ({ ...old, [targetOwner]: launch.prompt }));
        setPendingOnboardingSend(n => n + 1);
      } else {
        const targetOwner = inputOwner;
        bumpDraftEditRevision(targetOwner);
        setDrafts(old => ({ ...old, [targetOwner]: launch.prompt }));
        requestAnimationFrame(() => {
          const field = selected ? composerInput.current : newChatComposerInput.current;
          if (!field) return;
          field.focus();
          const end = field.value.length;
          try { field.setSelectionRange(end, end); } catch {}
        });
      }
    }
  }
  async function handleSkipOnboarding() {
    setManualOnboardingOpen(false);
    setOnboardingDismissedThisSession(true);
    if (onboardingStatus.data?.shouldShow) {
      try {
        await completeOnboarding({ completed: false, skipped: true });
        await queryClient.invalidateQueries({ queryKey: ["onboarding-status"] });
      } catch {}
    }
  }
  // 统一核对会话是否可发送、运行收尾和资料范围。
  const draftAttachmentCount = selected
    ? selectedAttachmentIds.length + (newChatFiles[selected]?.length ?? 0)
    : 0;
  const hasDraftAttachments = draftAttachmentCount > 0;
  const tooManyDraftAttachments = draftAttachmentCount > MAX_MESSAGE_ATTACHMENTS;
  function sendReason(text:string){
    const hasInput = Boolean(text.trim() || hasDraftAttachments);
    if(thread?.archived)return t('此对话已归档，草稿保留。');
    if(thread?.subtaskOf)return t('请返回主会话继续输入。');
    if(selected && (rewindingOwners[selected] || rewindingRef.current.has(selected)))return t('正在撤回…');
    if(selected && (undoingRewinds[selected] || undoingRewindRef.current.has(selected)))return t('正在撤销撤回…');
    if(busy||isSubmitting(inputOwner))return t('正在提交，草稿仍可继续编辑。');
    if(interjectionHandoff)return hasInput ? t('正在结合插话调整…') : emptyDraftFeedback;
    if(nativeEnd&&thread?.runtime?.active)return t('正在同步本轮结束状态…');
    if(attachmentBusy)return t('正在上传附件，请稍候。');
    if(tooManyDraftAttachments)return t('单条消息最多附带 {n} 个附件，请移除多余勾选后再发送。', { n: MAX_MESSAGE_ATTACHMENTS });
    if(scopeBusy)return t('正在保存设置，请稍候。');
    if(modelUnavailable)return modelUnavailable;
    if(selected&&(!currentScope.data||currentScope.error))return currentScope.error?t('会话状态读取失败，请稍后重试。'):t('正在同步会话状态…');
    if(worktreePending)return t("所选工作树待确认，首条消息保存在草稿。");
    if(selected&&(!execution.data||execution.error))return execution.error?t('运行设置读取失败，请打开高级运行设置核对。'):t('正在核对运行设置…');
    if(awaitingQuestion&&!thread?.scheduledPlanId&&!currentConfig&&executionRun?.state!=='retired')return t('正在核对待答轮次…');
    return hasInput ? "" : emptyDraftFeedback;
  }
  function setOwnerRewinding(owner: string, value: boolean) {
    if (value) rewindingRef.current.add(owner);
    else rewindingRef.current.delete(owner);
    setRewindingOwners(old => (old[owner] === value ? old : { ...old, [owner]: value }));
  }
  function setOwnerUndoingRewind(owner: string, value: boolean) {
    if (value) undoingRewindRef.current.add(owner);
    else undoingRewindRef.current.delete(owner);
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
  function formatRewindFeedback(result: RewindResponse): { title: string; description?: string; tone: "success" | "warning" } {
    if (result.cancelledQueued) {
      return {
        title: t("已撤回排队中的消息"),
        description: t("原消息已回填到输入框，可修改后重新发送。"),
        tone: "success",
      };
    }
    const rb = result.fileRollback;
    const changedCount = (rb?.restored?.length ?? 0) + (rb?.removed?.length ?? 0);
    let title: string;
    let tone: "success" | "warning" = "success";
    if (rb?.status === "rolled_back" && changedCount > 0) {
      title = t("已撤回，并还原了 {n} 个文件改动", { n: changedCount });
    } else if (rb?.status === "partial") {
      tone = "warning";
      title = changedCount > 0
        ? t("已撤回，已还原 {n} 个文件改动（部分文件跳过）", { n: changedCount })
        : t("已撤回对话记录（部分文件改动未能自动还原）");
    } else if (rb?.status === "no_checkpoint") {
      title = t("已撤回对话记录（该历史轮次无文件快照）");
    } else {
      title = t("已撤回（无文件改动）");
    }
    const descParts: string[] = [];
    if (result.stoppedRunning) descParts.push(t("已停止当前运行并回退本轮。"));
    if (result.cliSessionReset) descParts.push(t("外部 CLI 将在下次发送时以干净上下文续接。"));
    if (rb?.warnings?.length) {
      descParts.push(...rb.warnings.slice(0, 3));
    } else if (rb?.skipped?.length) {
      descParts.push(rb.skipped.slice(0, 5).join("、"));
    }
    return {
      title,
      description: descParts.length ? descParts.join(" ") : undefined,
      tone,
    };
  }
  function toastTitleForOwner(owner: string, title: string): string {
    if (selectionRef.current === owner) return title;
    const ownerTitle = threadsRef.current.find(item => item.id === owner)?.title?.trim();
    return ownerTitle ? `「${ownerTitle}」${title}` : title;
  }
  async function refreshAfterRewind(owner: string) {
    clearTimelineSessionCache(owner);
    setRewindEpochs(old => ({ ...old, [owner]: (old[owner] ?? 0) + 1 }));
    if (lastInterjectionAt.current?.owner === owner) lastInterjectionAt.current = null;
    await historyState.resetHistory(owner);
    if (selectionRef.current === owner) {
      historyNavigation.reset();
    }
    await Promise.all([
      conversations.refetch(),
      selectionRef.current === owner
        ? history.refetch()
        : queryClient.invalidateQueries({ queryKey: ["history", base, owner] }),
      queryClient.invalidateQueries({ queryKey: ["scope", owner] }),
      queryClient.invalidateQueries({ queryKey: ["execution", owner] }),
      queryClient.invalidateQueries({ queryKey: ["run-changes", owner] }),
      queryClient.invalidateQueries({ queryKey: ["context-usage", owner] }),
      queryClient.invalidateQueries({ queryKey: ["session-usage-breakdown", owner] }),
      queryClient.invalidateQueries({ queryKey: ["agents", owner] }),
      queryClient.invalidateQueries({ queryKey: ["subtasks", owner] }),
      queryClient.invalidateQueries({ queryKey: ["search-sources", owner] }),
      queryClient.invalidateQueries({ queryKey: ["artifacts", owner] }),
      queryClient.invalidateQueries({ queryKey: ["history-round", owner] }),
    ]);
  }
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
    selected &&
    thread &&
    !thread.readonlyEvidence &&
    !thread.subtaskOf &&
    !thread.scheduledPlanId &&
    !thread.archived &&
    !historyBefore,
  );
  async function collectAndClearQueuedFollowups(owner: string, pending?: PendingUserMessage) {
    type CachedFollowupReceipt = {
      state?: string;
      response?: { messageText?: string; out?: { code?: string } };
    };
    const fids = followupIds(owner);
    const preserved: { fid: string; text: string }[] = [];
    const seenTexts = new Set<string>();
    const needLookup: string[] = [];

    for (const fid of fids) {
      const cached = queryClient.getQueryData<CachedFollowupReceipt>(["followup-receipt", owner, fid]);
      const cachedState = cached?.state;
      const cachedCode = cached?.response?.out?.code;
      const isCancelledOrWaiting =
        !cachedState ||
        cachedState === "queued" ||
        cachedState === "processing" ||
        (cachedState === "not_dispatched" && (cachedCode === "rewound" || cachedCode === "rewound_queued"));
      if (!isCancelledOrWaiting) continue;
      const text = (cached?.response?.messageText || (pending?.followupId === fid ? pending.text : "") || "").trim();
      if (text) {
        if (!seenTexts.has(text)) {
          seenTexts.add(text);
          preserved.push({ fid, text });
        }
      } else {
        needLookup.push(fid);
      }
    }

    if (needLookup.length > 0) {
      const lookedUp = await Promise.allSettled(
        needLookup.map(async fid => {
          const { operation } = await api<{ operation: CachedFollowupReceipt }>(
            "/api/operations/" + encodeURIComponent(fid),
          );
          return { fid, operation };
        }),
      );
      for (const entry of lookedUp) {
        if (entry.status !== "fulfilled") continue;
        const { fid, operation } = entry.value;
        const opState = operation?.state;
        const opCode = operation?.response?.out?.code;
        const wasQueued =
          opState === "queued" ||
          opState === "processing" ||
          (opState === "not_dispatched" && (opCode === "rewound" || opCode === "rewound_queued"));
        const text = (operation?.response?.messageText || "").trim();
        if (wasQueued && text && !seenTexts.has(text)) {
          seenTexts.add(text);
          preserved.push({ fid, text });
        }
      }
    }

    if (pending && !pending.followupId && pending.mode === "queued") {
      const text = pending.text.trim();
      if (text && !seenTexts.has(text)) {
        seenTexts.add(text);
        preserved.push({ fid: pending.id, text });
      }
    }

    for (const fid of fids) {
      trackFollowup(owner, fid, false);
      clearPendingReceipt(fid);
      queryClient.removeQueries({ queryKey: ["followup-receipt", owner, fid] });
    }
    for (const item of preserved) {
      stashRecoverableDraft(owner, `cancelled-queued-${item.fid}`, item.text);
    }
    return preserved;
  }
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
      const payload: Record<string, unknown> = {
        target: "last_turn",
        restoreFiles: true,
        stopIfRunning: true,
      };
      if (history.data?.generation) payload.expectedGeneration = history.data.generation;
      const expectedRunId = meta?.expectedRunId || thread?.runtime?.run_id;
      if (expectedRunId) payload.expectedRunId = expectedRunId;
      const result = await requestLastTurnRewind(owner, payload);
      const cancelledQueued = await collectAndClearQueuedFollowups(owner, pendingMessage);
      if (pendingMessage) settleMessage(owner, pendingMessage.id);
      const restoredText = result.restoredText ?? meta?.fallbackText ?? "";
      if (restoredText.trim()) {
        bumpDraftEditRevision(owner);
        restoreDraftToComposer(owner, result.rewindId || crypto.randomUUID(), restoredText);
      }
      const restoredAttachmentIds = extractRestoredAttachmentIds(result.restoredAttachments);
      for (const attId of restoredAttachmentIds) {
        addAttachmentSelection(owner, attId, false);
      }
      await refreshAfterRewind(owner);
      focusComposerEnd(owner);
      const feedback = formatRewindFeedback(result);
      const queuedNote = cancelledQueued.length > 0
        ? t("同时取消了 {n} 条排队追问，已保留到「可恢复的草稿」。", { n: cancelledQueued.length })
        : "";
      const fullDescription = [feedback.description, queuedNote].filter(Boolean).join(" ") || undefined;
      const rewindId = result.rewindId;
      if (rewindId) {
        setUndoableRewinds(old => ({
          ...old,
          [owner]: {
            rewindId,
            title: feedback.title,
            description: fullDescription,
            restoredText,
            restoredAttachmentIds,
          },
        }));
      }
      toast({
        id: `rewind:${owner}`,
        title: toastTitleForOwner(owner, feedback.title),
        description: fullDescription,
        tone: feedback.tone,
        durationMs: rewindId ? 8500 : 4200,
        action: rewindId
          ? {
              label: t("撤销撤回"),
              onClick: () => handleUndoRewind(owner, rewindId),
            }
          : undefined,
      });
    } catch (failure) {
      toast({
        id: `rewind-err:${owner}`,
        title: toastTitleForOwner(owner, t("撤回失败")),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 4200,
      });
    } finally {
      setOwnerRewinding(owner, false);
    }
  }
  async function handleEditResendLastTurn(
    editedText: string,
    meta?: { expectedRunId?: string; fallbackText?: string },
  ): Promise<{ ok: boolean; error?: string }> {
    const owner = selected;
    if (!owner || !canRewindThread || rewindingRef.current.has(owner) || undoingRewindRef.current.has(owner)) {
      return { ok: false, error: t("撤回失败") };
    }
    setOwnerRewinding(owner, true);
    setError("", owner);
    let rewindResult: RewindResponse;
    try {
      const payload: Record<string, unknown> = {
        target: "last_turn",
        restoreFiles: true,
        stopIfRunning: true,
      };
      if (history.data?.generation) payload.expectedGeneration = history.data.generation;
      const expectedRunId = meta?.expectedRunId || thread?.runtime?.run_id;
      if (expectedRunId) payload.expectedRunId = expectedRunId;
      rewindResult = await requestLastTurnRewind(owner, payload);
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : String(failure);
      toast({
        id: `rewind-err:${owner}`,
        title: toastTitleForOwner(owner, t("撤回失败")),
        description: message,
        tone: "danger",
        durationMs: 4200,
      });
      setOwnerRewinding(owner, false);
      return { ok: false, error: message };
    }
    try {
      clearUndoableRewind(owner);
      const cancelledQueued = await collectAndClearQueuedFollowups(owner, pendingMessage);
      if (pendingMessage) settleMessage(owner, pendingMessage.id);
      await refreshAfterRewind(owner);
      const restoredAttachmentIds = extractRestoredAttachmentIds(rewindResult.restoredAttachments);
      const queuedNote = cancelledQueued.length > 0
        ? t("同时取消了 {n} 条排队追问，已保留到「可恢复的草稿」。", { n: cancelledQueued.length })
        : "";
      let sendFailureReason = "";
      const sent = await send(editedText, {
        afterRewind: true,
        extraAttachmentIds: restoredAttachmentIds,
        preserveDraft: true,
        owner,
        onError: reason => {
          sendFailureReason = reason;
        },
      });
      if (!sent) {
        if (editedText.trim()) {
          bumpDraftEditRevision(owner);
          restoreDraftToComposer(owner, rewindResult.rewindId || crypto.randomUUID(), editedText);
        }
        for (const attId of restoredAttachmentIds) addAttachmentSelection(owner, attId, false);
        focusComposerEnd(owner);
        const feedback = formatRewindFeedback(rewindResult);
        const failDescription = [sendFailureReason, queuedNote, feedback.description].filter(Boolean).join(" ") || undefined;
        const rewindId = rewindResult.rewindId;
        if (rewindId) {
          setUndoableRewinds(old => ({
            ...old,
            [owner]: {
              rewindId,
              title: feedback.title,
              description: failDescription,
              restoredText: editedText,
              restoredAttachmentIds,
            },
          }));
        }
        toast({
          id: `rewind-resend-err:${owner}`,
          title: toastTitleForOwner(owner, t("撤回成功，但重新发送失败，已将修改后的内容保留在输入框")),
          description: failDescription,
          tone: "danger",
          durationMs: rewindId ? 8500 : 4800,
          action: rewindId
            ? {
                label: t("撤销撤回"),
                onClick: () => handleUndoRewind(owner, rewindId),
              }
            : undefined,
        });
        return { ok: true };
      }
      if (selectionRef.current === owner && (!document.activeElement || document.activeElement === document.body)) {
        focusComposerEnd(owner);
      }
      const rb = rewindResult.fileRollback;
      const changedCount = (rb?.restored?.length ?? 0) + (rb?.removed?.length ?? 0);
      const isPartialRollback = rb?.status === "partial";
      const successDesc = [
        rewindResult.cliSessionReset ? t("外部 CLI 将在下次发送时以干净上下文续接。") : "",
        isPartialRollback && rb?.warnings?.length ? rb.warnings.slice(0, 2).join(" ") : "",
        queuedNote,
      ].filter(Boolean).join(" ") || undefined;
      toast({
        id: `rewind-resend:${owner}`,
        title: toastTitleForOwner(
          owner,
          isPartialRollback
            ? (changedCount > 0
                ? t("已还原 {n} 个文件改动并重新发送（部分文件跳过）", { n: changedCount })
                : t("已编辑并重新发送（部分文件改动未能自动还原）"))
            : (changedCount > 0
                ? t("已还原 {n} 个文件改动并重新发送", { n: changedCount })
                : t("已编辑并重新发送")),
        ),
        description: successDesc,
        tone: isPartialRollback ? "warning" : "success",
        durationMs: isPartialRollback ? 6000 : 3200,
      });
      return { ok: true };
    } finally {
      setOwnerRewinding(owner, false);
    }
  }
  async function handleRewindQueued(followupId: string, fallbackText: string) {
    const owner = selected;
    if (
      !owner ||
      !canRewindThread ||
      rewindingRef.current.has(owner) ||
      undoingRewindRef.current.has(owner) ||
      rewindingQueuedRef.current.has(followupId)
    ) {
      return;
    }
    rewindingQueuedRef.current.add(followupId);
    setOwnerRewinding(owner, true);
    try {
      const result = await api<RewindResponse>(
        `${base}/threads/${queryString(owner)}/rewind`,
        { target: "queued", requestId: followupId },
        true,
      );
      trackFollowup(owner, followupId, false);
      clearPendingReceipt(followupId);
      queryClient.removeQueries({ queryKey: ["followup-receipt", owner, followupId] });
      if (pendingMessage?.followupId === followupId) settleMessage(owner, pendingMessage.id);
      const restoredText = result.restoredText ?? fallbackText ?? "";
      if (restoredText.trim()) {
        bumpDraftEditRevision(owner);
        restoreDraftToComposer(owner, result.rewindId || followupId, restoredText);
      }
      const restoredAttachmentIds = extractRestoredAttachmentIds(result.restoredAttachments);
      for (const attId of restoredAttachmentIds) {
        addAttachmentSelection(owner, attId, false);
      }
      focusComposerEnd(owner);
      await Promise.all([
        conversations.refetch(),
        selectionRef.current === owner
          ? history.refetch()
          : queryClient.invalidateQueries({ queryKey: ["history", base, owner] }),
      ]);
      const feedback = formatRewindFeedback({ ...result, cancelledQueued: true });
      const rewindId = result.rewindId;
      if (rewindId) {
        setUndoableRewinds(old => ({
          ...old,
          [owner]: {
            rewindId,
            title: feedback.title,
            description: feedback.description,
            restoredText,
            restoredAttachmentIds,
          },
        }));
      }
      toast({
        id: `rewind-queued:${owner}`,
        title: toastTitleForOwner(owner, feedback.title),
        description: feedback.description,
        tone: feedback.tone,
        durationMs: rewindId ? 7000 : 3200,
        action: rewindId
          ? {
              label: t("撤销撤回"),
              onClick: () => handleUndoRewind(owner, rewindId),
            }
          : undefined,
      });
    } catch (failure) {
      toast({
        id: `rewind-queued-err:${owner}`,
        title: toastTitleForOwner(owner, t("撤回失败")),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 4200,
      });
    } finally {
      rewindingQueuedRef.current.delete(followupId);
      setOwnerRewinding(owner, false);
    }
  }
  // 发送前要求资料/配置读取成功且附件取消已核对；修订号交给后端检查期间发生的并发变化。
  async function send(
    replyText = draft,
    options?: {
      afterRewind?: boolean;
      extraAttachmentIds?: readonly string[];
      preserveDraft?: boolean;
      owner?: string;
      onError?: (reason: string) => void;
      skipSlash?: boolean;
      sourceDraftText?: string;
    },
  ): Promise<boolean> {
    const id = options?.owner ?? selected;
    if (!id) return false;
    const afterRewind = !!options?.afterRewind;
    const extraAttachmentIds = options?.extraAttachmentIds ?? [];
    const targetThread = threadsRef.current.find(item => item.id === id) ?? (id === selected ? thread : undefined);
    let sourceDraftText = options?.sourceDraftText ?? replyText;
    let effectiveReplyText = replyText;
    if (!afterRewind && !options?.skipSlash && id === selected && replyText.trimStart().startsWith("/")) {
      const slashResult = await activeSlash.resolveSubmission(replyText, {
        canSend: () => !sendReason(replyText),
        blockedReason: () => sendReason(replyText),
      });
      if (slashResult.kind === "handled") {
        return slashResult.ok;
      }
      if (slashResult.kind === "expanded") {
        effectiveReplyText = slashResult.text;
        sourceDraftText = replyText;
      }
    }
    if (!afterRewind) {
      const blocked = sendReason(effectiveReplyText);
      if (blocked) {
        options?.onError?.(blocked);
        return false;
      }
    } else {
      const hasInput = Boolean(effectiveReplyText.trim() || extraAttachmentIds.length > 0);
      const targetModelUnavailable = targetThread?.engineBinding?.kind === "cli" ? "" : nativeModelUnavailable;
      let blockReason = "";
      if (!hasInput) blockReason = emptyDraftFeedback;
      else if (targetThread?.archived) blockReason = t("此对话已归档，草稿保留。");
      else if (targetThread?.subtaskOf) blockReason = t("请返回主会话继续输入。");
      else if (undoingRewindRef.current.has(id)) blockReason = t("正在撤销撤回…");
      else if (isSubmitting(id)) blockReason = t("正在提交，草稿仍可继续编辑。");
      else if (targetModelUnavailable) blockReason = targetModelUnavailable;
      if (blockReason) {
        setError(blockReason, id);
        options?.onError?.(blockReason);
        return false;
      }
    }
    const text = effectiveReplyText;
    clearUndoableRewind(id);
    const githubPage = !afterRewind && conversationDock?.expanded ? conversationDock.captureGitHubPage?.() : undefined;
    const localFilesForSend = afterRewind ? [] : [...(newChatFilesRef.current[id] ?? [])];
    const selectedEntriesForSend = afterRewind ? [] : readAttachmentSelection(id);
    const initialAttachmentIds = [...new Set([...selectedEntriesForSend.map(entry => entry.id), ...extraAttachmentIds])];
    const attachmentList =
      queryClient.getQueryData<typeof attachments.data>(["attachments", id]) ??
      (id === selected ? attachments.data : undefined);
    const resolvedAttachments = initialAttachmentIds.flatMap(attachmentId =>
      attachmentList?.attachments.find(item => item.id === attachmentId && item.permission === "read") ?? []);
    let outgoing: ReturnType<typeof presentMessage> | undefined;
    let clearedDraft = false;
    let clearedSelections = false;
    let newlyUploadedIds: string[] = [];
    bumpDraftEditRevision(id);
    setBusy(true,id);
    setError('',id);
    try {
      const effectivelyActive = afterRewind ? false : !!targetThread?.runtime?.active;
      const activeSendMode = effectivelyActive ? runningSendMode : undefined;
      outgoing = presentMessage(
        id,
        text,
        resolvedAttachments.length ? resolvedAttachments : undefined,
        localFilesForSend.length ? localFilesForSend : undefined,
        activeSendMode,
      );
      // 确认发送瞬间把正文与已选附件同步移出输入栏，和暂态气泡一起飞出；若后续失败在 catch 里无损恢复。
      if (!options?.preserveDraft && sourceDraftText === draft && sourceDraftText) {
        clearedDraft = true;
        setDrafts((old) => (old[id] === sourceDraftText ? { ...old, [id]: "" } : old));
      }
      if (selectedEntriesForSend.length) {
        clearedSelections = true;
        discardAttachmentSelection(id, selectedEntriesForSend.map(entry => entry.id));
      }
      // 运行中插话沿用原来的阅读位置。已在底部时，滚动组件会继续平滑跟随新消息。
      if ((!effectivelyActive || nativeEnd) && selectionRef.current === id) historyNavigation.toLatest(false, true);
      let scopeRevision = afterRewind
        ? (await api<ConversationScope>(`${base}/threads/${encodeURIComponent(id)}/scope`)).revision
        : currentScope.data?.revision;
      let attachmentsForSend = initialAttachmentIds;
      if (localFilesForSend.length) {
        // 重试新会话留下的附件。任一项仍失败时，本次问题和附件都恢复到原草稿。
        newlyUploadedIds = await uploadNewChatFiles(id, id, false);
        scopeRevision = (await api<ConversationScope>(`${base}/threads/${encodeURIComponent(id)}/scope`)).revision;
        attachmentsForSend = [...new Set([...attachmentsForSend, ...newlyUploadedIds])];
      }
      const targetExecution =
        queryClient.getQueryData<ExecutionView>(["execution", id]) ??
        (id === selected ? execution.data : undefined);
      const sendReceipt = await sendExistingReply({
        owner: id, text, operationId: outgoing.id, scopeRevision,
        attachmentIds: attachmentsForSend, githubPage,
        answerRunId: afterRewind ? undefined : answerRunId,
        active: effectivelyActive,
        sendMode: runningSendMode, execution: targetExecution, fallback: newExecution,
      });
      // 运行中插话（立即打断/步边界调整）在后端返回 queued+requestId 时继续保持暂态气泡接力，
      // 避免 40ms 后气泡从光学眼上方瞬移到底部 QueuedFollowups、旧轮结束又溶出断档。
      const keepInterjectionHandoff =
        !!sendReceipt?.queued &&
        !!sendReceipt.requestId &&
        (activeSendMode === "interrupt_now" || activeSendMode === "steer");
      settleMessage(
        id,
        outgoing.id,
        sendReceipt?.runId,
        keepInterjectionHandoff ? sendReceipt.requestId : undefined,
      );
      setWebSources(old => old[id] ? {...old,[id]:old[id].map(item =>
        text.includes("地址：" + item.url + "\n") ? {...item,sent:true} : item)} : old);
      // 若之前未乐观清空，成功发送后只清空原文，等待期间已被用户改写的草稿继续保留。
      if (!options?.preserveDraft && !clearedDraft) {
        setDrafts((old) => ({ ...old, [id]: old[id] === sourceDraftText ? "" : old[id] }));
      }
      if(attachmentsForSend.length)discardAttachmentSelection(id,attachmentsForSend);
      // 发送请求已成功落盘并清空输入栏，立刻释放提交态，避免用户在后台列表/历史刷新期间粘贴图片被误拒。
      setBusy(false,id);
      await Promise.all([
        conversations.refetch(),
        selectionRef.current === id
          ? history.refetch()
          : queryClient.invalidateQueries({ queryKey: ["history", base, id] }),
      ]);
      return true;
    } catch (e) {
      if (outgoing) settleMessage(id,outgoing.id);
      if (clearedDraft && outgoing) restoreFailedSendDraft(id, outgoing.id, sourceDraftText);
      if (clearedSelections && selectedEntriesForSend.length) restoreAttachmentSelection(id, selectedEntriesForSend);
      if (newlyUploadedIds.length) {
        for (const uploadedId of newlyUploadedIds) addAttachmentSelection(id, uploadedId, true);
      }
      options?.onError?.(e instanceof Error ? e.message : String(e));
      fail(e,id);await conversations.refetch();
      return false;
    } finally {
      setBusy(false,id);
    }
  }
  function openScope(attachments = false) {
    if (!selected || busy || scopeBusy || isSubmitting(inputOwner)) return;
    if (attachments) {
      pickComposerFiles(".txt,.md,.png,.jpg,.jpeg,.pdf,.docx,.csv,.tsv,.xlsx,.mp4,.webm");
    } else {
      setWorkflowPane("records");
      openSettingsAt("resources");
    }
    return selected;
  }
  // 所有新建入口共用草稿与创建检查，避免同时登记同一个编辑起点。
  // 单会话的上下文上限/压缩比例保存仅作用于当前会话的下一轮发送，不阻塞左侧全局「新聊天 / 新建项目」，避免修改滑块时左侧栏抖动。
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

  function startNewChat(projectId: string | null = null) {
    if (!getNewChatBlockedReason()) {
      setNewChatEngine(null);
      showNewChatSetup(projectId);
    }
  }
  function startNewChatWithEngine(binding: EngineBinding, projectId: string | null = null) {
    if (!getNewChatBlockedReason()) {
      setNewChatEngine(binding);
      showNewChatSetup(projectId);
    }
  }
  async function handleChangeThreadEngine(binding: EngineBinding | null) {
    if (!selected) {
      setNewChatEngine(binding);
      return;
    }
    await setConversationEngine(selected, binding);
    await conversations.refetch();
  }
  async function handleToggleTakeover(paused: boolean) {
    if (!selected || takeoverBusy) return;
    setTakeoverBusy(true);
    try {
      await toggleConversationTakeover(selected, paused);
      await conversations.refetch();
      toast({
        title: paused ? "已人工接管该子会话，自动监督与打回已暂停" : "已恢复父会话监督",
        tone: "info",
        durationMs: 2800,
      });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "切换接管状态失败", tone: "danger", durationMs: 3200 });
    } finally {
      setTakeoverBusy(false);
    }
  }
  const supervisedWorkers = useMemo(() => {
    if (!selected) return [];
    return sidebarThreads.filter(row =>
      !row.archived && (row.handoffFrom?.conversationId === selected || row.forkOf?.conversationId === selected),
    );
  }, [selected, sidebarThreads]);
  const chromeHandled=useRef(0);
  useEffect(()=>{
    if(!chromeCommand||chromeCommand.serial===chromeHandled.current)return;
    chromeHandled.current=chromeCommand.serial;
    if(chromeCommand.action==="right-sidebar"&&selected&&!thread?.subtaskOf){toggleSide();}
    if(chromeCommand.action==="history"&&selected){historyNavigation.openMenu();}
    if(chromeCommand.action==="new-chat")startNewChat();
    if(chromeCommand.action==="new-project")openProjectCreation();
  },[chromeCommand]);
  async function requestDraft(job: Delegation) {
    setWorkflowPane("task");
    if (!settingsVisible) openSettingsAt("resources");
    await requestConversationDelegationDraft(job);
    await conversations.refetch();
  }
  // 恢复绑定已预览的计划和原证据版本；先排队纠正，仅在确认原会话不活跃且非 unknown 时唤起。
  async function delegateRestoration(
    plan: RestorationPlan,
    provided?: EvidenceAction,
  ) {
    const owner = plan.conversationId;
    const source =
      provided ||
      (await api<EvidenceAction>(
        base +
          "/threads/" +
          owner +
          "/evidence/" +
          encodeURIComponent(plan.sourceActionId || ""),
      ));
    const text = `请执行我在恢复影响预览中明确授权的单文件恢复：resource_id=${plan.resourceId}，plan_id=${plan.id}。使用 restore_project_file，核对结果；版本冲突或未知时停止，不改成其他恢复命令。`;
    await api(base + "/threads/" + owner + "/corrections", {
      id: plan.id,
      text,
      target: {
        kind: "action",
        id: source.id,
        revision: source.evidenceRevision,
      },
    });
    const listing = await api<{ threads: Conversation[] }>(base + "/threads");
    const actual = listing.threads.find((t) => t.id === owner);
    if (
      actual &&
      !actual.runtime?.active &&
      actual.runtime?.state !== "unknown"
    ) {
      const scope = await api<ConversationScope>(
        base + "/threads/" + owner + "/scope",
      );
      await api(base + "/threads/" + owner + "/send", {
        text:
          "请处理已明确授权的恢复计划 " +
          plan.id +
          "；以排队纠正的具体版本与范围为准。",
        crew: "l0",
        expectedScopeRevision: scope.revision,
      });
    }
    await conversations.refetch();
  }

  const [contextOpen,setContextOpen]=useState(false);
  const filePick=useRef<HTMLInputElement>(null);
  const composerInput=useRef<HTMLTextAreaElement>(null);
  const newChatComposerInput=useRef<HTMLTextAreaElement>(null);
  const newChatComposing=useRef(false);
  function pickComposerFiles(accept: string) {
    const picker=filePick.current;
    if (!picker) return;
    picker.accept=accept;
    picker.click();
  }
  function appendComposerDraft(owner: string, text: string) {
    bumpDraftEditRevision(owner);
    appendActiveDraft(owner,text);
    requestAnimationFrame(()=>{
      const field=composerInput.current;
      if (selectionRef.current!==owner || !field?.getClientRects().length || field.closest("[hidden],[inert]")) return;
      field.focus({preventScroll:true});
      field.setSelectionRange(field.value.length,field.value.length);
    });
  }
  const profile = usePermissionProfile(selected);
  const approvals = usePermissionRequests(!!selected && !!thread?.runtime?.active, selected);
  const savedPermission = profile.isError ? undefined : profile.data;
  const permissionMode = (!selected && setup.permissionMode) || savedPermission?.mode;
  const sandboxDraft = !selected && typeof setup.sandboxDraft === "boolean"
    ? setup.sandboxDraft
    : !!savedPermission?.sandboxDraft;
  const readOnlyPermission = !!savedPermission && (selected || !setup.permissionMode) && savedPermission.sandboxMode === "read-only";
  const chosen=execution.data?.next||newExecution;
  useEffect(()=>{setContextOpen(false);setWorkflowPane("records");},[selected]);
  // 新对话只更新默认偏好；已有会话携带配置 revision 保存下一轮偏好，以识别并发修改。
  async function saveExecutionPatch(patch: Partial<Pick<ExecutionConfig, "contextLimit" | "compactThresholdPercent">>){
    const owner=selected;setExecutionBusy(true,owner);
    const config={...chosen,...patch};
    try{
      if(owner){
        const url=`${base}/threads/${owner}/execution`;
        const persist=async (next:ExecutionConfig)=>{
          const saved=await api<ExecutionView>(url,executorBody(next));
          queryClient.setQueryData(["execution",owner],saved);
          return saved;
        };
        const normField=(row:Partial<ExecutionConfig>,k:keyof typeof patch)=>
          k==="contextLimit"?(row.contextLimit??0):(row.compactThresholdPercent??80);
        try { return (await persist(config)).next; }
        catch(error){
          if(!(error instanceof APIError)||error.code!=="execution_changed"){
            void queryClient.invalidateQueries({queryKey:["execution",owner]});
            throw error;
          }
          const latest=await api<ExecutionView>(url);
          queryClient.setQueryData(["execution",owner],latest);
          const {next}=latest;
          const alreadyMatched = Object.entries(patch).every(([k,v]) => normField(next, k as keyof typeof patch) === v);
          if(alreadyMatched)return next;
          const conflicted = Object.entries(patch).some(([k]) => normField(next, k as keyof typeof patch) !== normField(chosen, k as keyof typeof patch));
          if(conflicted)throw error;
          return (await persist({...next,...patch})).next;
        }
      }
      const value=executorConfig(config);setNewExecution(value);return value;
    }finally{setExecutionBusy(false,owner);}
  }
  const saveContextLimit = (contextLimit:number) => saveExecutionPatch({ contextLimit });
  const saveCompactPercent = (compactThresholdPercent:number) => saveExecutionPatch({ compactThresholdPercent });
  async function changePolicy(value: PermissionMode) {
    const owner = selected;
    const draftOwner = inputOwner;
    if (!savedPermission || (value === "full" && !window.confirm(t("为这条会话开启完全访问权限？可读写本机非底线文件、在宿主终端运行命令并联网免审批；私钥凭据与系统关键目录始终受保护。")))) return;
    if (!owner) {
      destination.save(draftOwner, {...setup, permissionMode: value});
      return;
    }
    try {
      await api(permissionPath(owner), {mode: value, expectedRevision: savedPermission.revision, confirm: value === "full"});
    } catch (error) {
      setError(error instanceof Error ? error.message : String(error), owner);
    } finally {
      await Promise.all([
        queryClient.invalidateQueries({queryKey: ["permission-profile", owner], exact:true}),
        queryClient.invalidateQueries({queryKey: ["scope", owner], exact:true}),
      ]);
    }
  }
  async function toggleSandboxDraft(next: boolean) {
    const owner = selected;
    const draftOwner = inputOwner;
    if (!owner) {
      destination.save(draftOwner, {...setup, sandboxDraft: next});
      return;
    }
    if (!savedPermission) return;
    try {
      await api(permissionPath(owner), {sandboxDraft: next, expectedRevision: savedPermission.revision});
    } catch (error) {
      setError(error instanceof Error ? error.message : String(error), owner);
    } finally {
      await profile.refetch();
    }
  }
  const captionProjectId = thread?.projectId;
  const captionProjectName = projects.data?.projects.find(project=>project.id===captionProjectId)?.name || thread?.projectName || "项目名称待核对";
  const availableScope = currentScope.error ? undefined : currentScope.data;
  const resources = availableScope?.resources.filter(resource => resource.permission === "read") ?? [];
  const codeResources = resources.filter(resource => resource.kind === "code");
  const primaryCheckout = codeResources.find(resource =>
    (resource.worktreeOf || resource.id) === availableScope?.folderResourceId) ?? codeResources[0];
  const canSwitchWorkspace = !!primaryCheckout && !thread?.subtaskOf && !thread?.readonlyEvidence &&
    !thread?.scheduledPlanId && !thread?.archived;
  const caption=selected ? <>
    <h1 ref={readerHeading} tabIndex={-1}>{thread?.title || t("会话")}</h1>
    {captionProjectId && (canSwitchWorkspace
      ? <button type="button" className="conversation-checkout-trigger" aria-label={t("工作位置")}
          aria-expanded={visibleTab === "handoff"} title={`${t("工作位置")} · ${captionProjectName}\n${primaryCheckout.path}`}
          onClick={() => openSideTab("handoff", false)}>
          <UiIcon name={primaryCheckout.worktreeOf ? "branch" : "folder"} size="sm"/>
          <span className="conversation-project-label">{captionProjectName}{primaryCheckout.worktreeOf && " · " + primaryCheckout.name}</span>
          <UiIcon name="chevron-down" size="sm"/>
        </button>
      : <small className="conversation-project-label" title={t("项目会话")}>{captionProjectName}</small>)}
    {thread?.scheduledPlanId && <div className="conversation-schedule">
      <span className="conversation-schedule-label" title={t("定时任务")}><UiIcon name="calendar"/><span>{t("定时任务")}</span></span>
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
      {scheduledPlan && <small className="conversation-schedule-next">
        {scheduledPlan.nextRunAt !== null ? t("下次运行 {time}",{time:nextRunLabel(scheduledPlan,locale)}) : nextRunLabel(scheduledPlan,locale)}
      </small>}
      <button type="button" onClick={()=>openScheduledPage(thread.scheduledPlanId)}>{t("计划设置")}</button>
    </div>}
    {thread?.projectId&&!thread.readonlyEvidence&&<ProjectActivity conversationId={selected}
      open={dockedProjectPanel==="activity"}
      onOpenChange={next=>setDockedProjectPanel(next?"activity":"")}
      onSelect={(owner,id)=>{showConversation(owner);historyNavigation.jumpToRound(owner,id);}}/>}
    {thread&&!thread.readonlyEvidence&&
      <ProjectWork conversationId={selected}
        hasProject={Boolean(thread.projectId || currentScope.data?.resources.some(resource=>resource.kind==="code"))}
        scopeRevision={availableScope?.revision} runId={runIdForOverview} active={!!thread.runtime?.active}
        open={dockedProjectPanel==="work"}
        onOpenChange={next=>setDockedProjectPanel(next?"work":"")}
        onOpenArtifact={(id, version, label, isImage) => {
          const pageId = isImage
            ? onOpenImageArtifact(selected, id, version, label)
            : onOpenArtifact(selected, id, version, label);
          if (pageId) openSideTab(`link:${pageId}`);
        }}/>}
  </> : null;
  // 进度入口可定位时间线和工具原动作。
  const progress=(close:()=>void)=>{
    const jump = (id:string) => {
      const owner=selected;
      const reveal = () => {
        if(selectionRef.current!==owner)return;
        const target=messageElement.current?.querySelector<HTMLElement>('[data-conversation-item-id="'+CSS.escape(id)+'"]');
        if(!target)return;
        const group=target.closest<HTMLDetailsElement>("details.tool-activity-group:not([open]),details.conversation-process:not([open])");
        if(!group){target.scrollIntoView({block:"center"});return;}
        group.querySelector<HTMLElement>(":scope > summary")?.click();
        requestAnimationFrame(()=>{
          if(group.open)reveal();
        });
      };
      reveal();
    };
    return <>
      <StageProgress conversationId={selected} onInspect={(run,gap)=>{
        close();
        inspectEvidence(null,run,"",gap);
      }}/>
      <TurnProgressNav
        events={visibleHistory?.events || []}
        onJump={jump}
        onInspectEvidence={(actionId, runId) => inspectEvidence(actionId, runId)}
        onClose={close}
      />
    </>;
  };
  const activeProject = projects.data?.projects.find(item => item.id === (availableScope?.projectId ?? thread?.projectId));
  const primaryProjectFolderId = activeProject?.folderResourceId;
  // 当前项目会话已额外附加的持久参考文件夹（排除项目主目录及普通附件），仅在 `+` 菜单按需展示与移除。
  const referenceFolders = useMemo(() => {
    if (!activeProject || !availableScope) return [];
    return availableScope.resources
      .filter(resource => resource.kind !== "attachment" && (resource.worktreeOf || resource.id) !== primaryProjectFolderId)
      .map(resource => ({ id: resource.worktreeOf || resource.id, name: resource.name, path: resource.path }));
  }, [activeProject, availableScope, primaryProjectFolderId]);
  // 每条会话顺序应用目录改动。前一次失败也不会拦住该会话的下一次操作。
  const referenceFolderOperations = useRef(new Map<string, Promise<void>>());
  async function queueReferenceFolderOperation(owner: string, operation: () => Promise<void>) {
    const previous = referenceFolderOperations.current.get(owner) ?? Promise.resolve();
    const pending = previous.then(operation, operation);
    referenceFolderOperations.current.set(owner, pending);
    try {
      await pending;
    } finally {
      if (referenceFolderOperations.current.get(owner) === pending) referenceFolderOperations.current.delete(owner);
    }
  }

  async function updateReferenceFolderScope(owner: string, projectId: string, modify: (ids: string[]) => string[]) {
    const scopeRoute = `${base}/threads/${encodeURIComponent(owner)}/scope`;
    // 接口保存的是整份范围。从服务端取最新值，保留排在本次操作之前的改动。
    const scope = await api<ConversationScope>(scopeRoute);
    if (scope.projectId !== projectId) return false;
    const ids = scope.resources.filter(item => item.kind !== "attachment").map(item => item.worktreeOf || item.id);
    await api(scopeRoute, { projectId, resourceIds: modify(ids) });
    await queryClient.invalidateQueries({ queryKey: ["scope", owner], exact: true });
    return true;
  }

  async function attachReferenceFolder() {
    const owner = selected;
    const project = activeProject;
    if (!owner || !project || !availableScope) return;
    try {
      await queueReferenceFolderOperation(owner, async () => {
        const chosenPath = await window.workbench.chooseProject();
        if (!chosenPath) return;
        const projectRoute = `/api/v2/projects/${encodeURIComponent(project.id)}`;
        const currentProject = await api<typeof project>(projectRoute);
        const existing = Object.values(currentProject.resources).find(
          resource => resource.path.toLocaleLowerCase() === chosenPath.toLocaleLowerCase(),
        );
        const resource = existing ?? await api<{ id: string; name: string; path: string; permission?: string }>(
          projectRoute + "/resources", { path: chosenPath, kind: "documents" },
        );
        if (resource.permission !== "read") {
          await api(`${projectRoute}/resources/${encodeURIComponent(resource.id)}/permission`, {
            permission: "read", confirm: true,
          });
        }
        if (await updateReferenceFolderScope(owner, project.id, ids => Array.from(new Set([...ids, resource.id])))) {
          await projects.refetch();
          toast({ tone: "success", title: t("已附加参考文件夹：{name}", { name: resource.name }) });
        }
      });
    } catch (err) {
      toast({
        tone: "danger",
        title: t("附加参考文件夹"),
        description: err instanceof Error ? err.message : String(err),
      });
    }
  }

  async function removeReferenceFolder(resourceId: string) {
    const owner = selected;
    const project = activeProject;
    if (!owner || !project || !availableScope) return;
    const targetName = referenceFolders.find(folder => folder.id === resourceId)?.name ?? "";
    try {
      await queueReferenceFolderOperation(owner, async () => {
        if (await updateReferenceFolderScope(owner, project.id, ids => ids.filter(id => id !== resourceId)) && targetName) {
          toast({ tone: "info", title: t("已移除参考文件夹：{name}", { name: targetName }) });
        }
      });
    } catch (err) {
      toast({
        tone: "danger",
        title: t("参考文件夹"),
        description: err instanceof Error ? err.message : String(err),
      });
    }
  }
  const searchSources = useQuery({queryKey: ["search-sources", selected],
    queryFn: () => api<{items: SearchSource[]}>(`/api/v2/conversations/threads/${encodeURIComponent(selected)}/search-sources`),
    enabled: conversationVisible && !!selected && !thread?.subtaskOf, refetchInterval: 5000, refetchIntervalInBackground: true});
  const search = searchSources.error ? [] : searchSources.data?.items ?? [];
  const changeSummary = useRunChanges(selected, runIdForOverview, availableScope?.revision, !!thread?.runtime?.active);
  const web = (webSources[selected] ?? []).filter(item => item.sent || draft.includes("地址：" + item.url + "\n"));
  // 打开「来源」或「子 Agent」页签时立即拉齐最新数据，确保看到的是当下最新列表。
  useEffect(() => {
    if (!conversationVisible || !selected) return;
    if (visibleTab === "sources") {
      void searchSources.refetch();
      void currentScope.refetch();
    } else if (visibleTab === "agents") {
      void agents.refetch();
    }
  }, [conversationVisible, selected, visibleTab]);
  const bar=<>
    {models.data?.error&&<button className="pill warn" onClick={openSettings}>{t("模型连接异常")}</button>}<span className="spacer"/>
    <ConversationExportMenu sessionId={selected} lang={locale} disabled={!selected || !!thread?.subtaskOf} />
    <SideToolbar key={selected} state={side} disabled={!selected || !!thread?.subtaskOf} trigger={newTabButton}
      projectName={codeResources.length === 1 ? codeResources[0].name : codeResources.length ? thread?.projectName || "多个工作区" : "未关联工作区"}
      summary={changeSummary.data} summaryUnavailable={!!changeSummary.error || !availableScope || !codeResources.length}
      rangeLabel={runIdForOverview ? (thread?.runtime?.active ? "本轮" : "上一轮") : ""}
      agents={agents.error ? undefined : agents.data} currentRun={runIdForOverview} related={related}
      seen={seen} sources={resources.length + web.length + search.length} searchCount={search.length}
      hasWorkspace={!!codeResources.length} hasWorktree={codeResources.some(resource => !!resource.worktreeOf)}
      canSwitchWorkspace={canSwitchWorkspace}
      onOpen={openSideTab} onToggle={toggleSide}
      onAgent={openAgent}
      onAddSource={() => void openScope(true)} onReadSources={() => openSideTab("sources")}
      onChanges={snapshot => {
        if (snapshot && !changeSummary.error && changeSummary.data?.frames.length)
          openCodeReview({conversationId:selected, changeId:"", kind:"range", runId:runIdForOverview, frames:changeSummary.data.frames});
        else openCodeReview();
      }}/>
  </>;
  const delegationReply = currentConfig?.crew === 'l0' && !!currentConfig.delegationId;
  const question = currentConfig?.crew === 'l0' && currentConfig.purpose !== 'delegation_draft'
    ? awaitingQuestion : undefined;
  const [outputHandoff,setOutputHandoff]=useState<{role:string;runId?:string}>();
  const onHandoffPresentation=useCallback((role:string|undefined,runId?:string)=>{
    setOutputHandoff(old=>old?.role===role&&old?.runId===runId?old:role?{role,runId}:undefined);
  },[]);
  const summaryRole = !nativeRun && !historyBefore && outputHandoff?.runId === runIdForOverview ? outputHandoff?.role : undefined;
  const runtime = thread?.runtime;
  // Only requests owned by the current run can appear in this composer.
  const pendingApproval=summaryRole!=="planner"&&!nativeEnd&&runtime?.active&&!approvals.error ? approvals.data?.requests.find(row=>
    row.state==="pending"&&row.sessionId===selected&&row.runId===runtime.run_id) : undefined;
  const displaySidebarThreads = useMemo(() => {
    if (!interjectionHandoff || !selected) return sidebarThreads;
    return sidebarThreads.map(row =>
      row.id === selected && !row.runtime?.active
        ? { ...row, runtime: { ...row.runtime, active: true, state: "running" } }
        : row,
    );
  }, [sidebarThreads, interjectionHandoff, selected]);
  const sidebar=<ConversationSidebar projects={projects.data?.projects} removedProjects={projects.data?.removedProjects}
    threads={displaySidebarThreads} selected={selected} pendingApprovalFor={pendingApproval?.sessionId}
    onRemoveProject={openProjectRemoval}
    onRestoreProject={project=>changeProjectVisibility(project, false)}
    onDeleteProject={project => { setDeleteProjectChats(false); openProjectDeletion(project); }}
    onStartNewChat={startNewChat} onStartNewChatWithEngine={startNewChatWithEngine}
    onOpenEngineSettings={() => openSettingsAt("engines")}
    revealedChat={revealedChat} onSelect={selectFromSidebar}
    onConversationDeleted={onConversationDeleted}
    conversationActive={chatActive}
    onCloseDrawer={sidebarDrawerOpen?onHideSidebar:undefined} onManageProjects={openProjectCreation}
    scopeBusy={projectBusy} newChatBlockedReason={newChatBlockedReason} seen={seen} onChanged={()=>conversations.refetch()} error={conversations.error?.message}/>;
  const visibleImport = useMemo(() => repositoryImportIssue(visibleHistory?.events ?? []), [visibleHistory?.events]);
  const importIssue = thread && !pendingApproval && !history.error && !thread.readonlyEvidence && !thread.subtaskOf && !thread.archived &&
    (!historyBefore || visibleImport?.ssh) ? visibleImport : undefined;
  const importRecovery = importIssue && {runId: importIssue.runId, actionId: importIssue.actionId,
    panel: <RepositoryImportHelp key={selected + ":" + importIssue.runId + ":" + importIssue.actionId}
      issue={importIssue} active={!!runtime?.active || busy} hasDraft={!!draft.trim()}
      sessionId={selected} projectId={availableScope ? availableScope.projectId : thread?.projectId}
      scope={availableScope} onScope={() => openScope()}
      onSend={text => {
        if (selectionRef.current !== selected) return;
        if (historyBefore) historyState.setHistoryBefore(0);
        void send(text);
      }}
      onRetry={text => {
        if (selectionRef.current !== selected) return;
        setDrafts(old => old[selected]?.trim() ? old : {...old, [selected]: text});
        document.getElementById("agent-composer")?.focus();
      }}/>};
  const sendFeedback = sendReason(draft);
  // 底部提示只展示真正需要用户关注的持久阻塞/异常；发送中、同步状态、切换设置等瞬态微状态留在按钮 title，避免任何闪烁或顶动布局。
  const persistentSendFeedback = thread?.archived
    ? t("此对话已归档，草稿保留。")
    : thread?.subtaskOf
      ? t("请返回主会话继续输入。")
      : attachmentBusy
        ? t("正在上传附件，请稍候。")
        : tooManyDraftAttachments
          ? t("单条消息最多附带 {n} 个附件，请移除多余勾选后再发送。", { n: MAX_MESSAGE_ATTACHMENTS })
          : modelUnavailable
          ? modelUnavailable
          : selected && currentScope.error
            ? t("会话状态读取失败，请稍后重试。")
            : worktreePending
              ? t("所选工作树待确认，首条消息保存在草稿。")
              : selected && execution.error
                ? t("运行设置读取失败，请打开高级运行设置核对。")
                : "";
  const [resumingRun, setResumingRun] = useState(false);
  // 记录各会话尚未收起的失败/未知插话回执（区分是否可一键恢复到输入框），防止插话异步失败后主按钮误切为「▶ 继续原任务」而重跑旧目标。
  const [failedFollowupsByOwner, setFailedFollowupsByOwner] = useState<Record<string, BlockedFollowupStatus[]>>({});
  const handleFailedFollowupsChange = useCallback((owner: string, failed: BlockedFollowupStatus[]) => {
    setFailedFollowupsByOwner(old => {
      const prev = old[owner] ?? [];
      if (
        prev.length === failed.length &&
        prev.every((item, idx) => item.id === failed[idx].id && item.restorable === failed[idx].restorable)
      ) {
        return old;
      }
      const next = { ...old };
      if (failed.length) next[owner] = failed;
      else delete next[owner];
      return next;
    });
  }, []);
  useEffect(() => {
    const pruneOwner = (owner: string) => {
      if (!owner) return;
      const live = new Set(followupIds(owner));
      setFailedFollowupsByOwner(old => {
        const prev = old[owner];
        if (!prev?.length) return old;
        const kept = prev.filter(item => live.has(item.id));
        if (kept.length === prev.length) return old;
        const next = { ...old };
        if (kept.length) next[owner] = kept;
        else delete next[owner];
        return next;
      });
    };
    const onReceiptChanged = (event: Event) => {
      const owner = (event as CustomEvent).detail;
      if (typeof owner === "string") pruneOwner(owner);
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === null) {
        setFailedFollowupsByOwner(old => {
          const next: Record<string, BlockedFollowupStatus[]> = {};
          for (const [owner, list] of Object.entries(old)) {
            const live = new Set(followupIds(owner));
            const kept = list.filter(item => live.has(item.id));
            if (kept.length) next[owner] = kept;
          }
          return next;
        });
        return;
      }
      const prefix = "workbench-v2-followup-receipts:";
      if (event.key.startsWith(prefix)) pruneOwner(event.key.slice(prefix.length));
    };
    window.addEventListener("modot-followup-receipts", onReceiptChanged);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener("modot-followup-receipts", onReceiptChanged);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  const blockedFollowups = selected ? (failedFollowupsByOwner[selected] ?? []) : [];
  const hasFailedFollowup = blockedFollowups.length > 0;
  const hasRestorableFollowup = blockedFollowups.some(item => item.restorable);
  function restoreFollowupToComposer(followupId: string, text: string) {
    if (!selected || thread?.archived || thread?.subtaskOf || !text.trim()) return;
    const owner = selected;
    restoreDraftToComposer(owner, followupId, text);
    setError("", owner);
    const encodedSendPath = `/threads/${encodeURIComponent(owner)}/send`;
    const rawSendPath = `/threads/${owner}/send`;
    setGlobalError(prev => (prev.includes(encodedSendPath) || prev.includes(rawSendPath) ? "" : prev));
    setFailedFollowupsByOwner(old => {
      const prev = old[owner];
      if (!prev?.some(item => item.id === followupId)) return old;
      const kept = prev.filter(item => item.id !== followupId);
      const next = { ...old };
      if (kept.length) next[owner] = kept;
      else delete next[owner];
      return next;
    });
    trackFollowup(owner, followupId, false);
    requestAnimationFrame(() => composerInput.current?.focus());
  }
  const resumableRun = Boolean(
    selected &&
    thread &&
    !runtime?.active &&
    !interjectionHandoff &&
    !hasFailedFollowup &&
    !busy &&
    !rewindingOwners[selected] &&
    !undoingRewinds[selected] &&
    !thread.archived &&
    !thread.subtaskOf &&
    !thread.readonlyEvidence &&
    !pendingApproval &&
    !question &&
    runtime?.run_id &&
    (runtime.state === "unknown" ||
      runtime.state === "paused" ||
      runtime.state === "interrupted" ||
      nativeEnd?.status === "paused" ||
      nativeEnd?.status === "interrupted"),
  );
  async function resumeInterruptedRun() {
    if (!selected || resumingRun || rewindingRef.current.has(selected) || undoingRewindRef.current.has(selected)) return;
    const owner = selected;
    setResumingRun(true);
    setError("", owner);
    try {
      await api(`${base}/threads/${encodeURIComponent(owner)}/resume`, {});
      await Promise.all([
        conversations.refetch(),
        selectionRef.current === owner
          ? history.refetch()
          : queryClient.invalidateQueries({ queryKey: ["history", base, owner] }),
        queryClient.invalidateQueries({ queryKey: ["agents", owner] }),
        queryClient.invalidateQueries({ queryKey: ["subtasks", owner] }),
      ]);
    } catch (e) {
      fail(e, owner);
    } finally {
      setResumingRun(false);
    }
  }
  const [dismissingWaitingOwners, setDismissingWaitingOwners] = useState<Record<string, boolean>>({});
  const dismissingWaitingRef = useRef(new Set<string>());
  const [dismissedWaitingRuns, setDismissedWaitingRuns] = useState<
    Record<string, { convRunId: string; schedRunId: string }>
  >({});
  const scheduledWaitingPlanId = thread?.scheduledWaiting?.planId || thread?.scheduledPlanId || "";
  const dismissedEntry = selected ? dismissedWaitingRuns[selected] : undefined;
  const locallyDismissedWaiting = Boolean(
    dismissedEntry &&
    dismissedEntry.convRunId === (currentRunId || "") &&
    (!thread?.scheduledWaiting?.runId || dismissedEntry.schedRunId === thread.scheduledWaiting.runId),
  );
  const hasWaitingPhase = Boolean(
    runtime?.state === "needs_human" ||
    runtime?.state === "waiting_human" ||
    (!runtime?.active && !pendingApproval && runtime?.state === "waiting_approval") ||
    nativeEnd?.status === "needs_human" ||
    nativeEnd?.status === "waiting_human",
  );
  const isScheduledWaiting = Boolean(
    selected &&
    thread &&
    scheduledWaitingPlanId &&
    !thread.archived &&
    !thread.readonlyEvidence &&
    !runtime?.active &&
    !pendingApproval &&
    (
      Boolean(thread.scheduledWaiting) ||
      (thread.scheduledWaiting === undefined && !locallyDismissedWaiting && hasWaitingPhase)
    ),
  );
  const suppressStaleScheduledWaiting = Boolean(
    selected &&
    thread?.scheduledPlanId &&
    !runtime?.active &&
    !pendingApproval &&
    hasWaitingPhase &&
    (locallyDismissedWaiting || (thread.scheduledWaiting === null && !question)),
  );
  const dismissingWaiting = Boolean(selected && dismissingWaitingOwners[selected]);
  async function dismissScheduledWaiting() {
    const owner = selected;
    const planIdToDismiss = scheduledWaitingPlanId;
    const dismissedSnapshot = {
      convRunId: currentRunId || "",
      schedRunId: thread?.scheduledWaiting?.runId || "",
    };
    if (!owner || !planIdToDismiss || dismissingWaitingRef.current.has(owner)) return;
    dismissingWaitingRef.current.add(owner);
    setDismissingWaitingOwners(old => ({ ...old, [owner]: true }));
    setError("", owner);
    try {
      await api<{ ok: boolean; dismissed: number }>(
        "/api/v2/scheduled-tasks/" + queryString(planIdToDismiss) + "/dismiss-waiting",
        {},
        true,
      );
      setDismissedWaitingRuns(old => ({ ...old, [owner]: dismissedSnapshot }));
      await Promise.all([
        conversations.refetch(),
        queryClient.invalidateQueries({ queryKey: ["scheduled-tasks"] }),
      ]);
      toast({
        id: `dismiss-waiting:${owner}`,
        title: toastTitleForOwner(owner, t("已结束本次等待")),
        tone: "success",
        durationMs: 2800,
      });
    } catch (failure) {
      toast({
        id: `dismiss-waiting-err:${owner}`,
        title: toastTitleForOwner(owner, t("结束等待失败")),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 4000,
      });
    } finally {
      dismissingWaitingRef.current.delete(owner);
      setDismissingWaitingOwners(old => ({ ...old, [owner]: false }));
    }
  }
  const hasDraftInput = Boolean(draft.trim() || hasDraftAttachments);
  const canStopActiveRun = Boolean(runtime?.active && !nativeEnd);
  const composerPrimaryMode: "stop" | "resume" | "send" =
    canStopActiveRun && !hasDraftInput
      ? "stop"
      : resumableRun && !hasDraftInput
        ? "resume"
        : "send";
  const stopActiveRun = () => {
    if (!selected || rewindingRef.current.has(selected) || undoingRewindRef.current.has(selected)) return;
    return api(`${base}/threads/${selected}/stop`, {}).then(() => conversations.refetch()).catch(fail);
  };
  const slashFileAccept = ".txt,.md,.png,.jpg,.jpeg,.pdf,.docx,.csv,.tsv,.xlsx,.mp4,.webm";
  const activeRewindBusy = !!(selected && (rewindingOwners[selected] || undoingRewinds[selected]));
  const activeSlashBuiltins = useMemo<SlashBuiltinAction[]>(() => {
    const list: SlashBuiltinAction[] = [
      {
        name: "new",
        description: t("新建对话"),
        keywords: "new chat conversation 新建 对话",
        icon: "compose",
        disabled: !!newChatBlockedReason,
        disabledReason: newChatBlockedReason || undefined,
        onRun: () => startNewChat(),
      },
      {
        name: "stop",
        description: t("停止当前运行"),
        keywords: "stop abort cancel 停止 取消",
        icon: "stop",
        disabled: !canStopActiveRun || !!thread?.subtaskOf || activeRewindBusy,
        disabledReason: t("当前没有正在运行的任务。"),
        onRun: () => { void stopActiveRun(); },
      },
    ];
    if (canRewindThread) {
      list.push({
        name: "rewind",
        description: t("撤回上一轮并还原文件"),
        keywords: "rewind undo rollback 撤回 还原",
        icon: "undo",
        disabled: activeRewindBusy,
        disabledReason: t("正在撤回…"),
        onRun: () => { void handleRewindLastTurn(); },
      });
    }
    list.push(
      {
        name: "clear",
        description: t("清空输入框草稿"),
        keywords: "clear reset draft 清空 草稿",
        icon: "close",
        onRun: () => {
          bumpDraftEditRevision(selected);
          setDrafts(old => ({ ...old, [selected]: "" }));
          setError("", selected);
        },
      },
      {
        name: "files",
        description: t("添加附件文件"),
        keywords: "files attach upload 附件 文件 图片 文档",
        icon: "paperclip",
        disabled: !draftOwner || busy || scopeBusy,
        disabledReason: t("当前无法添加附件。"),
        onRun: () => pickComposerFiles(slashFileAccept),
      },
      {
        name: "plugins",
        description: t("打开插件与扩展设置"),
        keywords: "plugins extensions mcp skills 插件 扩展",
        icon: "extensions",
        onRun: () => openSettingsAt("extensions"),
      },
      {
        name: "engines",
        description: t("打开外部 CLI 与 Local MCP 设置"),
        keywords: "engines cli mcp 引擎 外部",
        icon: "terminal",
        onRun: () => openSettingsAt("engines"),
      },
      {
        name: "schedules",
        description: t("打开定时任务管理"),
        keywords: "schedules cron timer 定时 任务",
        icon: "calendar",
        onRun: () => onOpenSchedules(),
      },
      {
        name: "settings",
        description: t("打开应用设置"),
        keywords: "settings preferences config 设置 偏好",
        icon: "settings",
        onRun: () => openSettings(),
      },
      {
        name: "onboarding",
        description: t("打开首次启动设置与上手向导"),
        keywords: "onboarding guide wizard setup cli 首启 引导 向导",
        icon: "sparkles",
        onRun: () => {
          setManualOnboardingOpen(true);
          void queryClient.invalidateQueries({ queryKey: ["onboarding-status"] });
        },
      },
    );
    return list;
  }, [
    t, newChatBlockedReason, canStopActiveRun, thread?.subtaskOf, activeRewindBusy,
    canRewindThread, selected, draftOwner, busy, scopeBusy,
    openSettingsAt, onOpenSchedules, openSettings,
  ]);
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
    onError: message => {
      setError(message, selected);
      toast({ title: message, tone: "danger", durationMs: 4200 });
    },
    onNotice: message => {
      toast({ id: `slash-skip:${selected}`, title: message, tone: "info", durationMs: 3600 });
    },
    canSendReason: () => sendReason(draft),
  });
  const newChatSlashBuiltins = useMemo<SlashBuiltinAction[]>(() => [
    {
      name: "new",
      description: t("新建对话"),
      keywords: "new chat conversation 新建 对话",
      icon: "compose",
      disabled: !!newChatBlockedReason || !setup.projectId,
      disabledReason: newChatBlockedReason || t("当前已在新建对话页面。"),
      onRun: () => startNewChat(null),
    },
    {
      name: "stop",
      description: t("停止当前运行"),
      keywords: "stop abort cancel 停止 取消",
      icon: "stop",
      disabled: true,
      disabledReason: t("当前没有正在运行的任务。"),
      onRun: () => {},
    },
    {
      name: "clear",
      description: t("清空输入框草稿"),
      keywords: "clear reset draft 清空 草稿",
      icon: "close",
      onRun: () => {
        bumpDraftEditRevision(inputOwner);
        setDrafts(old => ({ ...old, [inputOwner]: "" }));
        setError("", inputOwner);
      },
    },
    {
      name: "files",
      description: t("添加附件文件"),
      keywords: "files attach upload 附件 文件 图片 文档",
      icon: "paperclip",
      disabled: busy || !!setup.attempt,
      disabledReason: t("当前无法添加附件。"),
      onRun: () => {
        const input = newChatFilePick.current;
        if (!input) return;
        input.accept = slashFileAccept;
        input.click();
      },
    },
    {
      name: "plugins",
      description: t("打开插件与扩展设置"),
      keywords: "plugins extensions mcp skills 插件 扩展",
      icon: "extensions",
      onRun: () => openSettingsAt("extensions"),
    },
    {
      name: "engines",
      description: t("打开外部 CLI 与 Local MCP 设置"),
      keywords: "engines cli mcp 引擎 外部",
      icon: "terminal",
      onRun: () => openSettingsAt("engines"),
    },
    {
      name: "schedules",
      description: t("打开定时任务管理"),
      keywords: "schedules cron timer 定时 任务",
      icon: "calendar",
      onRun: () => onOpenSchedules(),
    },
    {
      name: "settings",
      description: t("打开应用设置"),
      keywords: "settings preferences config 设置 偏好",
      icon: "settings",
      onRun: () => openSettings(),
    },
    {
      name: "onboarding",
      description: t("打开首次启动设置与上手向导"),
      keywords: "onboarding guide wizard setup cli 首启 引导 向导",
      icon: "sparkles",
      onRun: () => {
        setManualOnboardingOpen(true);
        void queryClient.invalidateQueries({ queryKey: ["onboarding-status"] });
      },
    },
  ], [
    t, newChatBlockedReason, setup.projectId, setup.attempt, inputOwner, busy,
    openSettingsAt, onOpenSchedules, openSettings,
  ]);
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
    onError: message => {
      setError(message, inputOwner);
      toast({ title: message, tone: "danger", durationMs: 4200 });
    },
    onNotice: message => {
      toast({ id: `slash-skip:${inputOwner || "new-chat"}`, title: message, tone: "info", durationMs: 3600 });
    },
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
  const permissionControl = !thread?.scheduledPlanId && !thread?.subtaskOf && <ComposerPermissions key={"permissions:" + inputOwner} policy={permissionMode} readOnly={!!readOnlyPermission}
    sandboxDraft={sandboxDraft}
    cliEngine={activeCliEngine}
    count={runtime?.active ? approvals.data?.requests.filter(row=>row.state==="pending" && row.runId===runtime.run_id).length ?? 0 : 0}
    pending={profile.isPending && !profile.errorUpdatedAt} disabled={!!(thread?.archived || thread?.readonlyEvidence || (!selected && (busy || setup.attempt)))}
    onChange={changePolicy} onToggleSandboxDraft={toggleSandboxDraft} onRetry={()=>void profile.refetch()} onSettings={()=>openSettingsAt('permissions')}/>;
  const recoveredDrafts = Object.entries(drafts).filter(([key])=>key.startsWith("local-draft:"));
  const recoverDrafts = recoveredDrafts.length + failedSendDrafts.length > 0 && <details className="composer-recovered">
    <summary>{failedSendDrafts.length ? t("可恢复的草稿 · {n}", { n: recoveredDrafts.length + failedSendDrafts.length }) : <>未建档的本机草稿 · {recoveredDrafts.length}</>}</summary>
    {failedSendDrafts.map(([key, text]) => <div key={key}><pre>{text}</pre><button type="button"
      disabled={!!thread?.archived || !!thread?.subtaskOf}
      onClick={() => { bumpDraftEditRevision(inputOwner); openFailedSendDraft(inputOwner, key); }}>{t("换到输入框")}</button></div>)}
    {recoveredDrafts.map(([key,text])=><div key={key}><pre>{text}</pre><button type="button" disabled={!!thread?.archived||!!thread?.subtaskOf}
      onClick={()=>{ bumpDraftEditRevision(inputOwner); setDrafts(old=>{const next={...old,[inputOwner]:[old[inputOwner],old[key]].filter(Boolean).join("\n\n")};delete next[key];return next;}); }}>加入当前草稿</button></div>)}
  </details>;
  const scrollToLatest = historyBefore
    ? () => historyNavigation.toLatest()
    : scroll.awayFromBottom || scroll.hasNew
      ? () => scroll.toLatest(true)
      : undefined;
  const showScrollBottom = Boolean(scrollToLatest && !pendingApproval && !(!pendingApproval && question && !busy && !locallyDismissedWaiting));
  const composer=<>
    {showScrollBottom && (
      <button
        type="button"
        className="composer-scroll-bottom"
        data-has-new={scroll.hasNew || undefined}
        onClick={scrollToLatest}
        aria-label={t(scroll.hasNew ? "有新内容，返回底部" : "返回底部")}
        title={t(scroll.hasNew ? "有新内容，返回底部" : "返回底部")}
      >
        <UiIcon name="arrow-down" />
      </button>
    )}
    {thread?.runtime?.active&&thread.runtime.run_id&&<RunningChanges key={selected+":"+thread.runtime.run_id}
      conversationId={selected} runId={thread.runtime.run_id} accessVersion={currentScope.error?undefined:currentScope.data?.revision} onReview={openCodeReview}/>}
    {selected&&!thread?.subtaskOf&&!thread?.readonlyEvidence&&<BackgroundTasksDock
      key={"bg:"+selected}
      conversationId={selected}
      events={history.data?.events ?? []}
      subtasks={agents.error ? undefined : agents.data?.tasks}
      runId={thread?.runtime?.run_id}
      active={!!thread?.runtime?.active && !nativeEnd}
      onOpenSubtask={task=>openAgent(task.id,task.runId)}
      onInspectEvidence={(actionId, run)=>inspectEvidence(actionId, run)}/>}
          {thread?.readonlyEvidence && (
            <section aria-label="只读证据追问">
              <strong>正在讨论这一步</strong>
              <span>依据已保存的动作记录回答</span>
              <button
                onClick={() => {
                  const source = thread.questionOf!;
                  inspectEvidence(source.actionId, source.runId || "", source.conversationId);
                }}
              >
                返回原始证据
              </button>
            </section>
          )}
    {runtime?.active&&approvals.isError&&<div role="alert">{t("批准记录暂不可读取")} <button type="button" onClick={()=>void approvals.refetch()}>{t("重试")}</button></div>}
    {pendingApproval&&<ComposerApproval key={pendingApproval.id} row={pendingApproval} refetch={approvals.refetch}/>}
    {!pendingApproval&&question&&!busy&&!locallyDismissedWaiting&&<section className="composer-question" role="group" aria-label={t("需要你的选择")} aria-live="polite">
      <strong>{delegationReply ? t("委托需要你答复") : t("Agent 需要你选择")}</strong><p>{question.question}</p>
      {(question.options.length>0||delegationReply)&&<div className="composer-question-options">
        {question.options.map((option,index)=><button key={index} type="button" disabled={scopeBusy||!!thread?.runtime?.active} onClick={()=>void send(option)}>{option}</button>)}
        {delegationReply&&<button type="button" disabled={!draft.trim()||scopeBusy||!!thread?.runtime?.active} onClick={()=>void send(draft)}>回复委托</button>}
      </div>}
      <small>{t("也可以在下方输入自己的回复。")}</small>
    </section>}
    {selected && !rewindingOwners[selected] && undoableRewinds[selected] && (
      <div className="composer-rewind-undo-bar" role="status">
        <span className="composer-rewind-undo-icon" aria-hidden="true">
          <UiIcon name="undo" size="sm" />
        </span>
        <div className="composer-rewind-undo-copy">
          <strong>{undoableRewinds[selected].title}</strong>
          {undoableRewinds[selected].description && (
            <span>{undoableRewinds[selected].description}</span>
          )}
        </div>
        <button
          type="button"
          className="composer-rewind-undo-btn"
          disabled={!!undoingRewinds[selected]}
          onClick={() => void handleUndoRewind(selected, undoableRewinds[selected].rewindId)}
        >
          {t(undoingRewinds[selected] ? "正在撤销撤回…" : "撤销撤回")}
        </button>
        <button
          type="button"
          className="composer-rewind-undo-close"
          aria-label={t("关闭撤回提示")}
          title={t("关闭撤回提示")}
          disabled={!!undoingRewinds[selected]}
          onClick={() => clearUndoableRewind(selected)}
        >
          <UiIcon name="close" size="sm" />
        </button>
      </div>
    )}
    {recoverDrafts}
    {selected&&<MessageAttachments key={selected} conversationId={selected}
      items={selectedAttachmentIds.flatMap(id=>attachments.data?.attachments.find(a=>a.id===id&&
        (a.permission==="read" || attachmentNeedsReselection(a)))??[])}
      pending={pendingUploads} localPreviews={localPreviews}
      busy={busy||scopeBusy} onRemove={id=>{dismiss("md-paste-"+id);void removeComposerAttachment(id);}}
      onCancelPending={cancelPendingUpload}/>}
    {selected && <LocalFileChips files={(newChatFiles[selected] ?? []).filter(entry =>
      !pendingMessage?.localFiles?.some(pendingEntry => pendingEntry.id === entry.id))} busy={busy}
      onRemove={id => removeNewChatFile(id, selected)}/>}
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
    <form className="cmain" onSubmit={e=>{e.preventDefault();if(!composing.current)send();}} onDragOver={e=>{if(e.dataTransfer.types.includes('Files'))e.preventDefault();}} onDrop={e=>{if(e.dataTransfer.files.length){e.preventDefault();void importFiles(Array.from(e.dataTransfer.files));}}}>

      <input ref={filePick} type="file" multiple hidden onChange={e=>{const files=Array.from(e.target.files||[]);e.target.value='';void importFiles(files);}}/>
      <label htmlFor="agent-composer" className="sr-only">{t("告诉 Agent 你想做什么")}</label>
      <div className="composer-text-slot">
      <textarea ref={composerInput} id="agent-composer" rows={1} aria-describedby="composer-feedback" disabled={!!thread?.subtaskOf||!!thread?.archived} value={draft}
        aria-expanded={activeSlash.open ? true : undefined}
        aria-controls={activeSlash.open ? activeSlash.listboxId : undefined}
        aria-activedescendant={activeSlash.activeOptionId}
        placeholder={t("告诉 Agent 你想做什么…")}
        onCompositionStart={()=>{composing.current=true;}} onCompositionEnd={()=>{composing.current=false;}}
        onPaste={e=>{
          bumpDraftEditRevision(selected);
          const files=Array.from(e.clipboardData.files);
          if(files.length){
            e.preventDefault();
            if (!importFiles(files).length) setError(t("正在提交，草稿仍可继续编辑。"), selected);
            return;
          }
          if(Date.now()>plainPasteUntil.current){
            const pasted=e.clipboardData.getData("text/plain");
            const pastedHtml=e.clipboardData.getData("text/html");
            const target=e.currentTarget;
            if(pasted&&tryConvertMarkdownPaste(pasted,{start:target.selectionStart??draft.length,end:target.selectionEnd??draft.length},selected,target.value,pastedHtml)){
              e.preventDefault();
            }
          }
        }}
        onKeyDown={e=>{
          if((e.ctrlKey||e.metaKey)&&e.shiftKey&&e.key.toLowerCase()==='v'){plainPasteUntil.current=Date.now()+400;return;}
          if(activeSlash.handleKeyDown(e))return;
          handleComposerEnterKey(e,{
            value:draft,
            composing:composing.current,
            onChange:value=>{bumpDraftEditRevision(selected);setDrafts(old=>({...old,[selected]:value}));if(errors[selected])setError("",selected);},
            onSend:()=>{send();},
          });
        }}
        onSelect={e=>activeSlash.setCaret(e.currentTarget.selectionStart)}
        onClick={e=>activeSlash.setCaret(e.currentTarget.selectionStart)}
        onKeyUp={e=>activeSlash.setCaret(e.currentTarget.selectionStart)}
        onChange={e=>{const value=e.target.value;bumpDraftEditRevision(selected);setDrafts(old=>({...old,[selected]:value}));activeSlash.setCaret(e.currentTarget.selectionStart);if(errors[selected])setError("",selected);}}/>
      </div>
      <div className="composer-toolbar">
        <ComposerAddMenu owner={selected} active={!settingsVisible && (chatActive || !!conversationDock)}
          disabled={!draftOwner || busy || currentScope.isPending} attachmentsBusy={scopeBusy} scopeRevision={availableScope?.revision}
          existingAttachments={existingAttachments}
          selectedAttachmentCount={draftAttachmentCount}
          maxMessageAttachments={MAX_MESSAGE_ATTACHMENTS}
          referenceFolders={referenceFolders}
          onAttachReferenceFolder={activeProject ? attachReferenceFolder : undefined}
          onRemoveReferenceFolder={activeProject ? removeReferenceFolder : undefined}
          onPickFiles={pickComposerFiles} onAttach={id=>addAttachmentSelection(selected,id,false)} onAppend={appendComposerDraft}/>
        {permissionControl}
        <span className="cspacer"/>
        <ComposerModel key={"composer-model:" + selected} control={modelControl} onSettings={openSettings}
          onOpenCliSettings={() => openSettingsAt("engines")}
          engineBinding={thread?.engineBinding ?? null}
          onEngineBindingChange={handleChangeThreadEngine}
          sessionBudget={execution.data && !execution.error ? chosen.contextLimit ?? 0 : undefined}
          budgetDisabled={scopeBusy||!!thread?.subtaskOf||!!thread?.readonlyEvidence||!!thread?.archived||!!selected&&!execution.data}
          onResetSessionBudget={() => saveContextLimit(0)}
          onRequestDetails={() => {
            openConversationDetails();
            setContextOpen(true);
          }}/>
        <LegacyContextButton key={selected} id={selected} runId={thread?.runtime?.run_id} limit={chosen.contextLimit||0}
          compactPercent={chosen.compactThresholdPercent??80}
          modelWindow={modelInputCeiling(models.data?.effective?.main?.capabilities)}
          engineBinding={thread?.engineBinding ?? null}
          active={!!(runtime?.active&&!nativeEnd)}
          disabled={projectBusy||!!thread?.subtaskOf||!!thread?.readonlyEvidence||!!thread?.archived||!!selected&&!execution.data}
          onLimitChange={saveContextLimit} onCompactPercentChange={saveCompactPercent} onExecutionPatch={saveExecutionPatch} onDetails={()=>{
            openConversationDetails();
            setContextOpen(true);
          }}/>
        {((runtime?.active&&!nativeEnd)||interjectionHandoff)&&!thread?.subtaskOf&&<select className="composer-send-mode" data-composer-send-mode
          aria-label={t("运行中插话方式")} title={t("选择运行中发送消息的打断方式")}
          disabled={interjectionHandoff && !(runtime?.active && !nativeEnd)}
          value={runningSendMode} onChange={e=>setRunningSendMode(e.target.value as RunningSendMode)}>
          <option value="steer">{t("等本步完成再插话")}</option>
          <option value="interrupt_now">{t("立即打断重审")}</option>
          <option value="queued">{t("等本轮结束再发送")}</option>
        </select>}
        <VoiceDictationButton
          disabled={!draftOwner || !!thread?.subtaskOf || !!thread?.archived}
          language={locale === "en" ? "en" : "zh"}
          onTranscript={text => applyVoiceTranscript(selected, composerInput, text)}
        />
        {composerPrimaryMode === "stop" ? (
          <button
            type="button"
            id="stop"
            className="composer-primary-action"
            data-composer-action="stop"
            title={t("停止")}
            aria-label={t("请求停止")}
            disabled={!!thread?.subtaskOf || !!(selected && (rewindingOwners[selected] || undoingRewinds[selected]))}
            onClick={stopActiveRun}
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
            onClick={() => void resumeInterruptedRun()}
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
      <ComposerFeedback runtime={runtime} end={nativeEnd} events={history.error && !nativeEnd && runtime?.active ? undefined : history.data?.events}
        runtimeReadFailed={!!conversations.error} awaitingApproval={!!pendingApproval}
        interjectionHandoff={interjectionHandoff}
        forceWaitingStatus={isScheduledWaiting}
        suppressWaitingStatus={suppressStaleScheduledWaiting}
        sendFeedback={persistentSendFeedback} idleHint={!persistentSendFeedback}
        error={error || history.error?.message}
        onDismissError={error ? () => { setError("", inputOwner); setGlobalError(""); } : undefined}
        canResumeRun={resumableRun}
        resumingRun={resumingRun}
        notice={
          (history.data?.historyNotice &&
          !(runtime?.active && history.data.catchingUp && !history.data.gap)
            ? history.data.historyNotice
            : undefined) ||
          (thread?.archived ? t("此对话已归档，历史与草稿保留。") : undefined) ||
          (isScheduledWaiting
            ? ((typeof thread?.scheduledWaiting?.reason === "string" ? thread.scheduledWaiting.reason.trim() : "") || t("可直接输入回复继续，或结束本次等待"))
            : undefined) ||
          (hasFailedFollowup && !runtime?.active && !draft.trim()
            ? hasRestorableFollowup
              ? t("上一条消息未启动，可点击上方「恢复到输入框」重新发送。")
              : t("上一条消息未启动或结果待核对，请先核对或收起上方回执。")
            : undefined)
        }
      >
        {isScheduledWaiting && (
          <button
            type="button"
            className="composer-dismiss-waiting-btn"
            disabled={dismissingWaiting}
            onClick={() => void dismissScheduledWaiting()}
          >
            {t(dismissingWaiting ? "正在结束等待…" : "结束本次等待")}
          </button>
        )}
      </ComposerFeedback>
      {chosenWorktree && worktreePending && <div className="conversation-worktree-choice">
        {chosenWorktree.reason && <span role="status">{chosenWorktree.reason}</span>}
        {codeResources.some(resource => (resource.worktreeOf || resource.id) === chosenWorktree.resourceId)
          ? <button type="button" disabled={busy || scopeBusy} onClick={()=>openSideTab("handoff")}>核对工作树</button>
          : <button type="button" disabled={busy || scopeBusy} onClick={()=>void retryNewWorktree()}>重试准备工作树</button>}
        <button type="button" disabled={busy || scopeBusy || !currentScope.data || !!currentScope.error}
          onClick={()=>rememberWorktree(selected)}>使用当前工作范围</button>
      </div>}
    </form></>;
  // 关联会话按当前列表解析标题，其他页签用 `ConversationSideTabs.tsx` 的固定名称。
  const sideLabel = (tab: SideTab) => tab.startsWith("link:")
    ? linkPages.find(page=>page.id===tab.slice(5))?.label || "资源"
    : tab.startsWith("chat:")
    ? related.find(chat => chat.id === tab.slice(5))?.title || "侧边聊天"
    : t(sideLabels[tab as keyof typeof sideLabels]);
  const hasActivityDock = !!selected && !!thread?.projectId && !thread.readonlyEvidence;
  const hasWorkDock = !!selected && !!thread && !thread.readonlyEvidence;
  const dockedPanelOpen = (dockedProjectPanel === "activity" && hasActivityDock) || (dockedProjectPanel === "work" && hasWorkDock);
  useEffect(() => {
    if (!selected) {
      setDockedProjectPanel("");
    } else if (dockedProjectPanel === "activity" && !thread?.projectId) {
      setDockedProjectPanel("");
    }
  }, [selected, dockedProjectPanel, thread?.projectId]);
  return <PanelVisible value={conversationVisible}><WorkroomChangeLinks onOpen={onOpenWorkroomFile} active={conversationVisible?selected:""}><div className="application-surface" hidden={!chatActive} inert={settingsVisible} data-surface="agent"><ConversationLayout sidebarOpen={sidebarOpen} sidebarDrawerOpen={sidebarDrawerOpen} onHideSidebar={onHideSidebar} theme={theme} compact={preferences.compact} fontSize={preferences.fontSize} feedRef={messageElement} reviewOpen={!!selected && !!visibleTab} dockedPanelOpen={dockedPanelOpen} chatSetup={!selected}
    conversationDock={conversationDock} onFeedMoved={scroll.viewportMoved}
    history={selected&&<ConversationHistoryRail key={selected} conversation={selected} feed={messageElement} revision={`${historyBefore}:${lastVisible?.seq}:${visibleHistory?.generation}`} running={!!thread?.runtime?.active}
      menuOpen={historyNavigation.menuOpen} onCloseMenu={historyNavigation.closeMenu}
      progress={close=><>
        <RoleHeartbeat conversationId={selected} runtime={runtime} summaryRole={summaryRole}
          summaryRunId={summaryRole ? outputHandoff?.runId : undefined} awaitingApproval={!!pendingApproval} nativeEnd={nativeEnd}/>
        {progress(close)}
      </>} onJump={round => historyNavigation.jumpToRound(selected, round.id, round)} onLatest={() => historyNavigation.toLatest(true)}/>}
    slots={{bar:selected ? bar : null,sidebar,caption,composer:selected ? composer : null,
    feed:!selected ? <><input ref={newChatFilePick} type="file" multiple hidden onChange={e=>{const files=Array.from(e.target.files||[]);e.target.value='';addNewChatFiles(files);}}/><NewConversationHome key={inputOwner} draft={setup} text={draft} projects={projects.data?.projects ?? []} heading={readerHeading}
            blockedReason={setupDestinationError || newChatBlockedReason} busy={busy && creatingChat.current} error={error}
            onDismissError={error ? () => { setError("", inputOwner); setGlobalError(""); } : undefined}
            pendingMessage={pendingMessage}
            onNewProject={openProjectCreation} sendBlocked={firstSendBlocked}
            hasAttachments={(newChatFiles[inputOwner]?.length ?? 0) > 0}
            attachments={<LocalFileChips files={(newChatFiles[inputOwner] ?? []).filter(entry =>
              !pendingMessage?.localFiles?.some(pendingEntry => pendingEntry.id === entry.id))} busy={busy && creatingChat.current} onRemove={id => removeNewChatFile(id)}/>}
            onFiles={files => { bumpDraftEditRevision(inputOwner); addNewChatFiles(files); }}
            onPasteText={(pasted, range, html) => { bumpDraftEditRevision(inputOwner); return tryConvertMarkdownPaste(pasted, range, "", draft, html); }}
            addMenu={<ComposerAddMenu owner="" allowFiles={true} active={!settingsVisible && chatActive} disabled={busy || !!setup.attempt} attachmentsBusy={false} existingAttachments={[]}
              selectedAttachmentCount={newChatFiles[inputOwner]?.length ?? 0}
              maxMessageAttachments={MAX_MESSAGE_ATTACHMENTS}
              onPickFiles={accept => {
              const input = newChatFilePick.current;
              if (!input) return;
              input.accept = accept;
              input.click();
            }} onAttach={() => {}} onAppend={(_owner, value) => { bumpDraftEditRevision(inputOwner); setDrafts(old => ({ ...old, [inputOwner]: appendDraftText(old[inputOwner], value) })); }} />}
            slashMenu={<ComposerSlashMenu
              open={newChatSlash.open}
              pending={newChatSlash.pending}
              loading={newChatSlash.loading}
              listboxId={newChatSlash.listboxId}
              menuRef={newChatSlash.menuRef}
              items={newChatSlash.items}
              activeIndex={newChatSlash.activeIndex}
              onActiveIndexChange={newChatSlash.setActiveIndex}
              onSelect={newChatSlash.selectItem}
            />}
            slashOpen={newChatSlash.open}
            slashListboxId={newChatSlash.listboxId}
            slashActiveOptionId={newChatSlash.activeOptionId}
            onSlashKeyDown={newChatSlash.handleKeyDown}
            onSlashCaretChange={newChatSlash.setCaret}
            canSubmitSlashBuiltin={newChatSlash.isBuiltinSubmission}
            composerInputRef={newChatComposerInput}
            composerComposingRef={newChatComposing}
            permissions={permissionControl} model={<ComposerModel control={modelControl} onSettings={openSettings} onOpenCliSettings={() => openSettingsAt("engines")} engineBinding={newChatEngine} onEngineBindingChange={binding => setNewChatEngine(binding)} sessionBudget={newExecution.contextLimit ?? 0} budgetDisabled={busy || !!setup.attempt} onResetSessionBudget={() => saveContextLimit(0)}/>}
            voiceControl={<VoiceDictationButton disabled={busy || !!setup.attempt} language={locale === "en" ? "en" : "zh"} onTranscript={text => applyVoiceTranscript(inputOwner, newChatComposerInput, text)} />}
            onChange={destination.update}
            onText={text=>{bumpDraftEditRevision(inputOwner);setDrafts(old=>({...old,[inputOwner]:text}));if(errors[inputOwner])setError("",inputOwner);}} onConfirm={sendFirst=>void handleConfirmNewChat(sendFirst)}
            onReturn={setupRoute.returnTo && sidebarThreads.some(row=>row.id===setupRoute.returnTo) ? ()=>{
              showConversation(setupRoute.returnTo);
              focusReader(setupRoute.returnTo);
            } : undefined}>{recoverDrafts}</NewConversationHome></> : <div className={`conversation-reading think-${look.think} output-${look.output}`}>
            {thread?.forkOf && <ForkOrigin key={"origin:"+selected} chat={thread} onOpen={showConversation}/>}
            {thread?.handoffFrom && (
              <div className="supervision-banner" data-paused={thread.supervisorPaused ? "true" : "false"}>
                <div className="supervision-banner-main">
                  <UiIcon name="agents" size="sm" />
                  <span>由</span>
                  <button
                    type="button"
                    className="supervision-parent-link"
                    onClick={() => showConversation(thread.handoffFrom!.conversationId)}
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
                  onClick={() => void handleToggleTakeover(!thread.supervisorPaused)}
                >
                  <UiIcon name="hand" size="sm" />
                  <span>{thread.supervisorPaused ? "恢复自动监督" : "人工接管"}</span>
                </button>
              </div>
            )}
            {supervisedWorkers.length > 0 && (
              <div className="supervision-workers-strip" aria-label="正在监督的子会话">
                <span className="supervision-workers-label">
                  <UiIcon name="agents" size="sm" />
                  <span>监督中 ({supervisedWorkers.length})</span>
                </span>
                <div className="supervision-workers-chips">
                  {supervisedWorkers.map(worker => {
                    const meta = engineBadgeMeta(worker.engineBinding);
                    const wDiff = worker.lastDiffSummary;
                    return (
                      <button
                        key={worker.id}
                        type="button"
                        className="supervision-worker-chip"
                        onClick={() => showConversation(worker.id)}
                        title={`点击跳转到子会话「${worker.title}」`}
                      >
                        <span className="sidebar-status-dot" data-state={
                          worker.runtime?.state === "waiting_approval" || worker.runtime?.state === "needs_human" ? "waiting"
                          : worker.supervisorPaused || worker.runtime?.state === "paused" ? "paused"
                          : worker.runtime?.active ? "running"
                          : worker.runtime?.state === "failed" || worker.runtime?.state === "error" || worker.runtime?.state === "stuck" ? "failed"
                          : worker.runtime?.state === "interrupted" ? "stopped"
                          : "idle"
                        } />
                        <span className="sidebar-engine-badge" data-tone={meta.tone}>{meta.shortLabel}</span>
                        <span className="supervision-worker-title">{worker.title}</span>
                        {wDiff?.available && (wDiff.added > 0 || wDiff.removed > 0) && (
                          <span className="sidebar-sub-diff">
                            <span className="diff-add">+{wDiff.added}</span>
                            <span className="diff-del">-{wDiff.removed}</span>
                          </span>
                        )}
                        {(worker.reworkCount ?? 0) > 0 && <span className="sidebar-sub-rework">#{worker.reworkCount}</span>}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}
            <HistoryControls state={historyState}/>
            <ConversationTimeline key={`${selected}:${rewindEpochs[selected] ?? 0}`} events={visibleHistory?.events || []} nativeRuns={historyBefore ? pastNativeRuns : currentNativeRuns}
              historyLoading={!visibleHistory && history.isPending}
              importRecovery={importRecovery}
              active={!historyBefore&&!!thread?.runtime?.active&&!nativeEnd} runId={historyBefore?undefined:thread?.runtime?.run_id}
              activeRunId={thread?.runtime?.active&&!nativeEnd?thread.runtime.run_id:undefined}
              runStatus={historyBefore?undefined:thread?.runtime?.state}
              awaitingApproval={!!pendingApproval}
              awaitingQuestion={!!question}
              submitting={busy}
              pendingMessage={conversationVisible && !historyBefore ? pendingMessage : undefined}
              localPreviews={localPreviews}
              showFollowups={conversationVisible && !historyBefore}
              onMessageSettled={settleMessage}
              onRestoreFollowup={!thread?.archived && !thread?.subtaskOf ? restoreFollowupToComposer : undefined}
              onRewindQueued={canRewindThread ? handleRewindQueued : undefined}
              onRewindLastTurn={canRewindThread ? handleRewindLastTurn : undefined}
              onEditResendLastTurn={canRewindThread ? handleEditResendLastTurn : undefined}
              rewinding={!!(selected && (rewindingOwners[selected] || undoingRewinds[selected]))}
              onFailedFollowupsChange={handleFailedFollowupsChange}
              onSummary={historyBefore?undefined:onHandoffPresentation}
              conversationId={selected} onReview={openCodeReview}
              subtasks={agents.error ? undefined : agents.data?.tasks}
              onSubtask={task=>openAgent(task.id,task.runId)}
              conversations={conversations.data?.threads}
              onOpenConversation={showConversation}
              onSources={run=>{setSourceFocus({owner:selected,run});openSideTab("sources");}}
              onArtifact={(id,version,imageLabel,artifactLabel)=>{
                if (imageLabel) {
                  const pageId = onOpenImageArtifact(selected,id,version,imageLabel);
                  if (pageId) openSideTab(`link:${pageId}`);
                  return;
                }
                const pageId = onOpenArtifact(selected,id,version,artifactLabel || t("成果"));
                if (pageId) openSideTab(`link:${pageId}`);
              }}
              onDiscuss={openDiscussion}
              onSendReply={text => {
                if (selectionRef.current !== selected) return;
                if (historyBefore) historyState.setHistoryBefore(0);
                void send(text);
              }}
              onForkAt={!thread?.archived && !thread?.readonlyEvidence && !thread?.subtaskOf ? forkFromMessage : undefined}
              forkBusy={forkingMessage}
              onEvidence={(id, run) => {
                inspectEvidence(id, run, id && thread?.questionOf?.actionId === id
                  ? thread.questionOf.conversationId : "");
              }} />
    </div>}}
    review={<SideTabs state={side} labels={sideLabel} onOpen={openSideTab} onClose={closeSideTab}>
      {visibleTab==="start"&&<div className="side-tab-body"><SideStartPage key={selected} related={related}
        hasWorkspace={!!codeResources.length} hasAgents={!agents.error&&!!agents.data?.tasks.length}
        onTab={tab=>tab==="changes"?openCodeReview():openSideTab(tab)} onWorkbench={onWorkbench} onWeb={url=>onOpenWeb(selected,url)}/></div>}
      {linkPages.map(page=>{
        const tab:SideTab=`link:${page.id}`;
        const shown=page.owner===selected&&visibleTab===tab;
        return <div key={page.id} className="side-tab-body" hidden={!shown}>
          {page.kind==="artifact-image" ? visible && shown && <ImageArtifactTab page={page}/> :
            page.kind==="artifact" ? <Suspense fallback={<p role="status">{t("正在读取…")}</p>}><ArtifactPreviewTab page={page} visible={visible&&shown}
              onAsk={text => appendComposerDraft(page.owner, text)}/></Suspense> :
            page.kind==="web"?<BrowserPane conversationId={page.owner} initialUrl={page.url} visible={visible&&shown}
              onManualPage={(view, retain) => registerManualPage(page.owner, tab, view, retain)}
              onNewTab={() => {
                setAgentBrowserTabs(old => {
                  const cur = old[page.owner];
                  return cur ? { ...old, [page.owner]: { ...cur, active: undefined } } : old;
                });
                openSideTab("browser");
              }}
            onClose={()=>closeSideTab(tab)} onQuote={(text, source)=>quoteWeb(page.owner,text,source)}/>:
            <Suspense fallback={<p role="status">正在打开文件审查…</p>}><LinkedFileReview key={page.target.line??"preview"} target={page.target}
              onReview={page.target.review?.conversationId===selected?openCodeReview:undefined}
              visible={visible&&shown}/></Suspense>}
        </div>;
      })}
      {Object.entries(sideStates).filter(([, state]) => state.tabs.includes("browser")).map(([owner]) =>
        <div key={owner} className="side-tab-body" hidden={owner !== selected || visibleTab !== "browser"}>
          <BrowserPane
            conversationId={owner}
            onManualPage={(view, retain) => {
              // 若标签栏里已有页面（例如用户点了「+」新建页后打开了网址），直接并入标签栏并切为当前页，避免切换时丢掉新页。
              if (agentBrowserTabs[owner]?.tabs.length) {
                retain();
                setAgentBrowserTabs(old => {
                  const cur = old[owner] ?? { tabs: [] };
                  const exists = cur.tabs.some(item => item.tabId === view.tabId);
                  const nextTabs = exists
                    ? cur.tabs.map(item => (item.tabId === view.tabId ? { ...item, ...view } : item))
                    : [...cur.tabs, view];
                  return { ...old, [owner]: { active: view.tabId, tabs: nextTabs } };
                });
                return () => {};
              }
              return registerManualPage(owner, "browser", view, retain);
            }}
            attachedTabId={agentBrowserTabs[owner]?.active}
            agentTabs={agentBrowserTabs[owner]?.tabs}
            visible={visible&&owner===selected&&visibleTab==="browser"}
            onSelectAgentTab={tabId => setAgentBrowserTabs(old => {
              const cur = old[owner];
              if (!cur) return old;
              return { ...old, [owner]: { ...cur, active: tabId } };
            })}
            onNewTab={() => {
              // 若此前仅在浏览器面板手动开了 1 个页面（尚未进入多标签数组），先保留并收入标签栏再切空白新页。
              const manual = [...manualPages.current.values()].find(item => item.owner === owner && item.tab === "browser");
              manual?.retain();
              setAgentBrowserTabs(old => {
                const cur = old[owner];
                if (cur) {
                  const hasManual = !manual || cur.tabs.some(item => item.tabId === manual.page.tabId);
                  const tabs = hasManual ? cur.tabs : [...cur.tabs, manual.page];
                  return { ...old, [owner]: { active: undefined, tabs } };
                }
                if (manual) {
                  return { ...old, [owner]: { active: undefined, tabs: [manual.page] } };
                }
                return old;
              });
            }}
            onCloseAgentTab={tabId => {
              void window.workbench?.browser?.({ operation: "close", id: tabId }).catch(() => {});
              removeBrowserTab(owner, tabId);
            }}
            onClose={() => {
              closeSideTab("browser");newTabButton.current?.focus();
            }} onQuote={(text, source) => quoteWeb(owner,text,source)}/>
        </div>)}
      {side.tabs.includes("changes") && <div className="side-tab-body" hidden={!reviewOpen}>
        <CodeReviewDrawer key={`${selected}:${reviewNavigation}`} activation={reviewOpen ? reviewNavigation : undefined}
          conversationId={review?.initial?.conversationId || selected} runId={runIdForOverview}
          bookmark={reviewBookmark} onRemember={rememberReview}
          running={!!thread?.runtime?.active} initial={review?.initial} onClose={closeCodeReview}
          allowCorrections={!thread?.readonlyEvidence&&!thread?.subtaskOf&&(!review?.initial||review.initial.conversationId===selected)}
          onEvidence={inspectReviewEvidence}
          onFeedback={text=>setDrafts(old=>({...old,[selected]:(old[selected]||"")+"\n"+text}))}/>
      </div>}
      {side.tabs.includes("agents") && <div className="side-tab-body" hidden={visibleTab !== "agents"}>
        <AgentOverviewPane key={selected} conversationId={selected} query={agents} currentRun={runIdForOverview}
          visible={conversationVisible&&visibleTab==="agents"} focus={agentFocus?.owner===selected?agentFocus:undefined}/>
      </div>}
      {side.tabs.includes("sources") && <div className="side-tab-body" hidden={visibleTab !== "sources"}>
        <SourcesPane key={selected} resources={resources} web={web} search={search} currentRun={runIdForOverview}
          focusedRun={sourceFocus?.owner === selected ? sourceFocus.run : undefined} onAdd={() => void openScope(true)}/>
      </div>}
      {(["git","terminal"] as const).filter(kind => side.tabs.includes(kind)).map(kind =>
        <div className="side-tab-body" key={selected+kind} hidden={visibleTab !== kind}>
          <WorkspaceSidePane conversationId={selected} kind={kind} resources={codeResources}/>
        </div>)}
      {(["environment","handoff"] as const).filter(kind => side.tabs.includes(kind)).map(kind =>
        <div className="side-tab-body" key={selected+kind} hidden={visibleTab !== kind}>
          <ConversationWorkspace conversation={selected} kind={kind} resources={codeResources}
            visible={conversationVisible && visibleTab === kind} active={!!thread?.runtime?.active}
            onChanged={() => queryClient.invalidateQueries({ queryKey: ["scope",selected], exact: true })}
            previewHandoff={handoffOwner === selected || !!worktreePending}
            initialSource={chosenWorktree && worktreePending ? chosenWorktree.source ?? "committed" : undefined}
            initialResourceId={kind==="handoff" ? chosenWorktree?.resourceId ?? availableScope?.folderResourceId : undefined}/>
        </div>)}
      {side.tabs.filter(tab => tab.startsWith("chat:")).map(tab => {
        const chat = related.find(item => item.id === tab.slice(5));
        return <div className="side-tab-body" key={tab} hidden={visibleTab !== tab}>
          {chat ? <ResourceLinkOwner.Provider value={chat.id}>
            <RelatedChatPane chat={chat} visible={visible&&visibleTab===tab} onRead={cursor=>setSeen(old=>((old[chat.id]??0)>=cursor?old:{...old,[chat.id]:cursor}))}/>
          </ResourceLinkOwner.Provider> : <p>此侧边聊天已不可用。</p>}
        </div>;
      })}
    </SideTabs>}>
    {projectCreation && <NewFolderProject onCreate={newFolderProject} onImported={adoptFolderProject}
      onClose={closeProjectCreation}/>}
    {projectRemoval && <div className="new-project-backdrop" onClick={() => { if (!removingProject) setProjectRemoval(undefined); }}>
      <Dialog className="new-project-dialog remove-project-dialog" label={t("从 Modot 移除项目")}
        onClose={() => { if (!removingProject) setProjectRemoval(undefined); }}>
        <header><h2>{t("从 Modot 移除项目")}</h2></header>
        <p>{t("将移除「{name}」的项目入口。目录和已有会话会保留，可从已移除的项目中恢复。", { name: projectRemoval.name })}</p>
        {projectRemoval.folderResourceId && <p className="work-folder-location">
          {projectRemoval.resources[projectRemoval.folderResourceId]?.path}
        </p>}
        {projectRemovalError && <p role="alert">{projectRemovalError}</p>}
        <footer>
          <button type="button" disabled={removingProject} onClick={() => setProjectRemoval(undefined)}>{t("取消")}</button>
          <button type="button" className="remove-project-confirm" disabled={removingProject} onClick={() => void confirmProjectRemoval()}>
            {removingProject ? t("正在移除…") : t("移除项目")}
          </button>
        </footer>
      </Dialog>
    </div>}
    {projectDeletion && <div className="new-project-backdrop" onClick={() => { if (!deletingProject) setProjectDeletion(undefined); }}>
      <Dialog className="new-project-dialog remove-project-dialog" label={t("彻底删除项目")}
        onClose={() => { if (!deletingProject) setProjectDeletion(undefined); }}>
        <header><h2>{t("彻底删除项目")}</h2></header>
        <p>{t("将永久删除「{name}」在 Modot 中的项目登记，不会删除你本机磁盘上的文件夹。此操作不可恢复。", { name: projectDeletion.name })}</p>
        {projectDeletion.folderResourceId && <p className="work-folder-location">
          {projectDeletion.resources[projectDeletion.folderResourceId]?.path}
        </p>}
        {projectDeletionChats > 0 && (
          <label className="project-delete-chats-option">
            <input
              type="checkbox"
              checked={deleteProjectChats}
              disabled={deletingProject}
              onChange={event => setDeleteProjectChats(event.target.checked)}
            />
            <span>{t("同时彻底删除该项目下的 {count} 条会话（不勾选则保留为普通会话）", { count: projectDeletionChats })}</span>
          </label>
        )}
        {projectDeletionError && <p role="alert">{projectDeletionError}</p>}
        <footer>
          <button type="button" disabled={deletingProject} onClick={() => setProjectDeletion(undefined)}>{t("取消")}</button>
          <button type="button" className="remove-project-confirm" disabled={deletingProject} onClick={() => void (async () => {
            const deletingId = projectDeletion.id;
            const deletingCurrent = deleteProjectChats && thread?.projectId === deletingId && !thread.scheduledPlanId;
            const ok = await confirmProjectDeletion(deleteProjectChats);
            if (ok && deletingCurrent && selectionRef.current === selected) showConversation("");
          })()}>
            {deletingProject ? t("正在删除…") : t("彻底删除")}
          </button>
        </footer>
      </Dialog>
    </div>}
    {selected&&createPortal(<ConversationWorkflowSettings
      conversationId={selected}
      thread={thread}
      scope={currentScope.data}
      pane={workflowPane}
      settingsVisible={workflowVisible}
      modelsUnavailable={!models.isPending && (!models.data?.effective?.main?.model || !!models.error)}
      executionError={execution.error}
      onPane={setWorkflowPane}
      onError={fail}
      onAppendDraft={text => setDrafts(old => ({...old, [selected]: (old[selected] || "") + "\n" + text}))}
      onSelectConversation={showConversation}
      onDraftDelegation={requestDraft}
      onInspect={id => inspectEvidence(id)}
      onResumeCorrections={async () => {
        await api(base + "/threads/" + selected + "/send", {
          text: "请处理尚未应用的纠正意见，遵守其目标版本与现有授权。",
          crew: "l0",
          expectedScopeRevision: currentScope.data?.revision,
        });
        await conversations.refetch();
      }}
      onDelegateRestoration={delegateRestoration}
      onOpenArtifact={(id, version, label, isImage) => {
        closeSettings();
        const pageId = isImage
          ? onOpenImageArtifact(selected, id, version, label)
          : onOpenArtifact(selected, id, version, label);
        if (pageId) openSideTab(`link:${pageId}`);
      }}
      onOpenAgents={() => openSideTab("agents")}
      onOpenSettings={() => openSettings()}
      onWorkbench={onWorkbench}
    />,workflowSettings)}
    <RetainedDialog open={contextOpen} label="上下文详细记录" onClose={()=>setContextOpen(false)}>
      {selected&&<ContextInspection key={selected} conversationId={selected} forceOpen={contextOpen}/>}
    </RetainedDialog>
    {discussion&&<RetainedDialog open={true} compact label={t("用这段回复开新会话")} onClose={closeDiscussion}>
      <DiscussionDraftDialog {...discussion}/>
    </RetainedDialog>}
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
          onRestore={thread?.readonlyEvidence || thread?.subtaskOf || evidence.owner ? undefined : delegateRestoration}
          onQuestion={
            thread?.readonlyEvidence
              ? undefined
              : async (child) => {
                  setDrafts((old) => ({ ...old, [child.id]: child.text }));
                  await conversations.refetch();
                  if (selectionRef.current === selected) {
                    select(child.id);
                  }
                }
          }
        />
      )}
    <FirstRunOnboardingModal
      open={onboardingOpen}
      status={onboardingStatus.data ?? null}
      refreshing={onboardingRefreshing}
      onRefresh={refreshOnboarding}
      onLoginEngine={handleLoginOnboardingEngine}
      onComplete={handleCompleteOnboarding}
      onSkip={handleSkipOnboarding}
    />
  </ConversationLayout></div>
    <div className="application-surface scheduled-page" data-surface="schedules" hidden={!schedulesActive} inert={settingsVisible}>
      <ScheduledTasks active={schedulesActive&&!settingsVisible} planRequest={scheduleRequest}
        projects={projects.data?.projects ?? []} projectsUnavailable={projects.isError}
        conversations={sidebarThreads} conversationsUnavailable={conversations.isError}
        returnLabel={t(selected ? "返回会话" : "返回新聊天")} onReturn={closeScheduledPage}
        onOpenConversation={openScheduledConversation}/>
    </div></WorkroomChangeLinks></PanelVisible>;
}
