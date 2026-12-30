// AgentHome 会话数据查询、只读派生与背景同步副作用。
import { useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { useQuery, type QueryClient } from "@tanstack/react-query";
import { api, loadJSON, saveJSON } from "../client";
import type { useConversationDock } from "../ConversationDock";
import { parentEvent, pendingQuestion, recordedNativeRuns } from "../conversationProjection";
import { useSubtaskOverview, type SearchSource, type SideState, type SideTab } from "../ConversationSideTabs";
import type { Conversation, ConversationScope, ExecutionConfig, ExecutionView } from "../generated";
import type { SetupDraft } from "../NewConversationSetup";
import { usePermissionProfile, usePermissionRequests } from "../PermissionReview";
import { useRunChanges } from "../RunChanges";
import { conversationsKey } from "../useNewConversationCreation";
import { useThreadReader } from "../useThreadReader";
import { useWorkroomFileRequests } from "../useWorkroomFileRequests";
import { readAtlasActivity, type AtlasActivity } from "../workroomAtlasData";
import type { WorkroomFileTarget } from "../WorkroomChangeLink";
import { CONVERSATIONS_BASE } from "./agentHomeHelpers";

export function useAgentHomeData(params: {
  selected: string;
  selectionRef: RefObject<string>;
  select: (id: string) => void;
  conversationVisible: boolean;
  workflowVisible: boolean;
  settingsVisible: boolean;
  visibleTab?: SideTab;
  sideTabs: readonly SideTab[];
  updateSide: (update: (state: SideState) => SideState) => void;
  conversationDock: ReturnType<typeof useConversationDock>;
  messageElement: RefObject<HTMLElement | null>;
  setup: SetupDraft;
  newExecution: ExecutionConfig;
  atlasWatchOwner?: string;
  onAtlasActivity?: (activity: AtlasActivity) => void;
  onOpenWorkroomFile: (file: WorkroomFileTarget) => void;
  queryClient: QueryClient;
}) {
  const {
    selected, selectionRef, select, conversationVisible, workflowVisible, settingsVisible,
    visibleTab, sideTabs, updateSide, conversationDock, messageElement, setup, newExecution,
    atlasWatchOwner, onAtlasActivity, onOpenWorkroomFile, queryClient,
  } = params;

  const [seen, setSeen] = useState<Record<string, number>>(() => loadJSON("conversation-seen-seq", {}));

  const conversations = useQuery<{ threads: Conversation[] }>({
    queryKey: conversationsKey,
    queryFn: () => api(CONVERSATIONS_BASE + "/threads"),
    refetchIntervalInBackground: true,
    refetchInterval: 1500,
  });
  const threadsRef = useRef<Conversation[]>([]);
  threadsRef.current = conversations.data?.threads ?? [];
  const sidebarThreads = useMemo(
    () => conversations.data?.threads.filter(row => !row.subtaskOf) ?? [],
    [conversations.data?.threads],
  );
  const thread = conversations.data?.threads.find(item => item.id === selected);
  const draftOwner = thread && !conversations.error && !thread.archived && !thread.readonlyEvidence && !thread.subtaskOf
    ? thread
    : undefined;

  const agents = useSubtaskOverview(
    thread?.subtaskOf ? "" : selected,
    conversationVisible || !!thread?.runtime?.active,
  );
  useEffect(() => {
    if (!selected || !agents.isSuccess || agents.error || agents.data.tasks.length || !sideTabs.includes("agents")) return;
    updateSide(state => {
      const tabs = state.tabs.filter(tab => tab !== "agents");
      return {
        ...state,
        tabs: tabs.length ? tabs : ["start"],
        active: state.active === "agents" ? (tabs.at(-1) ?? "start") : state.active,
      };
    });
  }, [selected, agents.isSuccess, agents.error, agents.data, sideTabs]);

  const related = (conversations.data?.threads ?? []).filter(
    row =>
      !row.subtaskOf &&
      !row.archived &&
      (row.discussionOf?.conversationId === selected ||
        row.questionOf?.conversationId === selected ||
        row.forkOf?.conversationId === selected),
  );

  useEffect(() => {
    if (thread?.subtaskOf) select(thread.subtaskOf.parentId);
  }, [thread?.subtaskOf]);

  const execution = useQuery<ExecutionView>({
    queryKey: ["execution", selected],
    queryFn: () => api(CONVERSATIONS_BASE + "/threads/" + selected + "/execution"),
    enabled: !!selected && (conversationVisible || workflowVisible),
    refetchInterval: 3000,
  });

  const currentScope = useQuery<ConversationScope>({
    queryKey: ["scope", selected],
    queryFn: () => api(CONVERSATIONS_BASE + "/threads/" + encodeURIComponent(selected) + "/scope"),
    enabled: !!selected && (conversationVisible || workflowVisible),
    staleTime: 2500,
    gcTime: 5 * 60_000,
    refetchInterval: 3000,
    refetchIntervalInBackground: !!selected,
  });

  // 自动分配可能在第一次写入时才发生。短任务结束时立即核对检出目录，不等下次轮询。
  const checkedRun = useRef<{ owner: string; run?: string; active?: boolean } | null>(null);
  useEffect(() => {
    const before = checkedRun.current;
    const run = thread?.runtime?.run_id;
    const active = thread?.runtime?.active;
    if (before?.owner === selected && before.active && !active) {
      void window.workbench?.browser?.({ operation: "clear-focus" }).catch(() => {});
    }
    if (
      conversationVisible &&
      thread?.projectId &&
      !active &&
      before?.owner === selected &&
      (before.active || (run && run !== before.run))
    ) {
      void queryClient.invalidateQueries({ queryKey: ["scope", selected], exact: true });
    }
    checkedRun.current = { owner: selected, run, active };
  }, [conversationVisible, selected, thread?.projectId, thread?.runtime?.run_id, thread?.runtime?.active, queryClient]);

  const watchingAtlas = !settingsVisible && !!selected && atlasWatchOwner === selected;
  const historyState = useThreadReader(
    CONVERSATIONS_BASE,
    selected,
    !!thread?.runtime?.active,
    messageElement,
    conversationVisible || watchingAtlas,
  );
  const { history, visibleHistory, historyBefore } = historyState;

  useEffect(() => {
    if (watchingAtlas && history.data && !history.error) {
      onAtlasActivity?.(readAtlasActivity(selected, history.data.generation, history.data.events));
    }
  }, [watchingAtlas, selected, history.data, history.error, onAtlasActivity]);

  useWorkroomFileRequests(selected, selectionRef, conversationVisible, history.data?.events, onOpenWorkroomFile);

  const currentRunId = thread?.runtime?.run_id;
  const lastGitHubRequest = useRef("");
  const githubRequest = history.data?.events
    .filter(event => event.act === "github_page_requested" && event.run_id === currentRunId && parentEvent(event))
    .at(-1)?.githubPageRequest as { id: string; expiresAt: number } | undefined;
  useEffect(() => {
    if (
      !conversationDock?.navigateGitHubPage ||
      !conversationVisible ||
      !githubRequest ||
      Date.now() >= githubRequest.expiresAt * 1000 ||
      lastGitHubRequest.current === githubRequest.id
    ) {
      return;
    }
    lastGitHubRequest.current = githubRequest.id;
    void conversationDock.navigateGitHubPage(githubRequest.id).catch(() => {});
  }, [conversationDock, conversationVisible, githubRequest]);

  const awaitingQuestion = pendingQuestion(history.data?.events ?? [], currentRunId);
  const answerRunId = awaitingQuestion && !thread?.scheduledPlanId ? currentRunId : undefined;
  const executionRun = execution.error ? undefined : execution.data?.current;
  const currentConfig = executionRun?.runId === currentRunId ? executionRun?.config : undefined;
  const refetchExecution = execution.refetch;
  useEffect(() => {
    if (answerRunId && executionRun?.runId !== answerRunId) void refetchExecution();
  }, [answerRunId, executionRun?.runId, refetchExecution]);

  const runIdForOverview = thread?.runtime?.run_id || "";
  const currentNativeRuns = useMemo(
    () => recordedNativeRuns(history.data?.events ?? [], executionRun),
    [history.data?.events, executionRun],
  );
  const pastNativeRuns = useMemo(() => {
    const runs = recordedNativeRuns(historyBefore ? visibleHistory?.events ?? [] : [], executionRun);
    if (runIdForOverview && currentNativeRuns.has(runIdForOverview)) runs.add(runIdForOverview);
    return runs;
  }, [historyBefore, visibleHistory?.events, executionRun, runIdForOverview, currentNativeRuns]);
  const nativeRun = currentNativeRuns.has(runIdForOverview);
  const nativeEnd = nativeRun
    ? history.data?.events
        .filter(
          event =>
            event.act === "end" &&
            event.run_id === runIdForOverview &&
            parentEvent(event) &&
            (!event.role || event.role === "executor"),
        )
        .at(-1)
    : undefined;

  useEffect(() => {
    if (nativeEnd?.run_id && thread?.runtime?.active) void conversations.refetch();
    if (nativeEnd?.run_id && selected) {
      void queryClient.invalidateQueries({ queryKey: ["context-usage", selected] });
      void queryClient.invalidateQueries({ queryKey: ["run-changes", selected, nativeEnd.run_id] });
    }
  }, [nativeEnd?.run_id, thread?.runtime?.active, selected, conversations.refetch, queryClient]);

  useEffect(() => {
    if (selected && conversationVisible && !historyBefore && history.data && !history.error) {
      const total = Math.max(0, ...history.data.events.map(row => row.seq || 0));
      setSeen(old => (old[selected] === total ? old : { ...old, [selected]: total }));
    }
  }, [selected, conversationVisible, historyBefore, history.data, history.error]);
  useEffect(() => saveJSON("conversation-seen-seq", seen), [seen]);

  const profile = usePermissionProfile(selected);
  const approvals = usePermissionRequests(!!selected && !!thread?.runtime?.active, selected);
  const savedPermission = profile.isError ? undefined : profile.data;
  const permissionMode = (!selected && setup.permissionMode) || savedPermission?.mode;
  const sandboxDraft =
    !selected && typeof setup.sandboxDraft === "boolean"
      ? setup.sandboxDraft
      : !!savedPermission?.sandboxDraft;
  const readOnlyPermission =
    !!savedPermission && (selected || !setup.permissionMode) && savedPermission.sandboxMode === "read-only";
  const chosen = execution.data?.next || newExecution;

  const availableScope = currentScope.error ? undefined : currentScope.data;
  const resources = availableScope?.resources.filter(resource => resource.permission === "read") ?? [];
  const codeResources = resources.filter(resource => resource.kind === "code");
  const primaryCheckout =
    codeResources.find(resource => (resource.worktreeOf || resource.id) === availableScope?.folderResourceId) ??
    codeResources[0];
  const canSwitchWorkspace =
    !!primaryCheckout &&
    !thread?.subtaskOf &&
    !thread?.readonlyEvidence &&
    !thread?.scheduledPlanId &&
    !thread?.archived;

  const searchSources = useQuery({
    queryKey: ["search-sources", selected],
    queryFn: () =>
      api<{ items: SearchSource[] }>(`/api/v2/conversations/threads/${encodeURIComponent(selected)}/search-sources`),
    enabled: conversationVisible && !!selected && !thread?.subtaskOf,
    refetchInterval: 5000,
    refetchIntervalInBackground: true,
  });
  const search = searchSources.error ? [] : searchSources.data?.items ?? [];
  const changeSummary = useRunChanges(selected, runIdForOverview, availableScope?.revision, !!thread?.runtime?.active);

  useEffect(() => {
    if (!conversationVisible || !selected) return;
    if (visibleTab === "sources") {
      void searchSources.refetch();
      void currentScope.refetch();
    } else if (visibleTab === "agents") {
      void agents.refetch();
    }
  }, [conversationVisible, selected, visibleTab]);

  const supervisedWorkers = useMemo(() => {
    if (!selected) return [];
    return sidebarThreads.filter(
      row =>
        !row.archived &&
        (row.handoffFrom?.conversationId === selected || row.forkOf?.conversationId === selected),
    );
  }, [selected, sidebarThreads]);

  const delegationReply = currentConfig?.crew === "l0" && !!currentConfig.delegationId;
  const question =
    currentConfig?.crew === "l0" && currentConfig.purpose !== "delegation_draft"
      ? awaitingQuestion
      : undefined;

  return {
    seen,
    setSeen,
    conversations,
    threadsRef,
    sidebarThreads,
    thread,
    draftOwner,
    agents,
    related,
    execution,
    currentScope,
    historyState,
    currentRunId,
    awaitingQuestion,
    answerRunId,
    executionRun,
    currentConfig,
    runIdForOverview,
    currentNativeRuns,
    pastNativeRuns,
    nativeRun,
    nativeEnd,
    profile,
    approvals,
    savedPermission,
    permissionMode,
    sandboxDraft,
    readOnlyPermission,
    chosen,
    availableScope,
    resources,
    codeResources,
    primaryCheckout,
    canSwitchWorkspace,
    search,
    changeSummary,
    supervisedWorkers,
    delegationReply,
    question,
  };
}
