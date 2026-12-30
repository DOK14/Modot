// AgentHome 线程级变更动作：分支、接管、恢复中断、权限与沙箱策略、执行配额与撤回后刷新。
import type { QueryClient } from "@tanstack/react-query";
import type { Dispatch, MutableRefObject, RefObject, SetStateAction } from "react";
import { api, APIError, queryString } from "../client";
import { toggleConversationTakeover } from "../cliEnginesApi";
import type { PermissionMode } from "../ComposerPermissions";
import { clearTimelineSessionCache } from "../ConversationTimeline";
import { executorBody, executorConfig } from "../executorEntry";
import type {
  Conversation,
  ConversationScope,
  EvidenceAction,
  ExecutionConfig,
  ExecutionView,
  RestorationPlan,
} from "../generated";
import { permissionPath } from "../PermissionReview";
import type { UiTranslator } from "../uiMessages";
import { CONVERSATIONS_BASE, type ToastFn } from "./agentHomeHelpers";

export async function executeForkFromMessage(params: {
  owner: string;
  offset: number;
  thread?: Conversation;
  generation?: string;
  forkingMessageRef: MutableRefObject<boolean>;
  selectionRef: RefObject<string>;
  setForkingMessage: (value: boolean) => void;
  refetchConversations: () => Promise<unknown>;
  showConversation: (id: string) => void;
  toast: ToastFn;
  t: UiTranslator;
}) {
  const {
    owner, offset, thread, generation, forkingMessageRef, selectionRef,
    setForkingMessage, refetchConversations, showConversation, toast, t,
  } = params;
  if (!owner || forkingMessageRef.current || thread?.archived || thread?.readonlyEvidence || thread?.subtaskOf) return;
  forkingMessageRef.current = true;
  setForkingMessage(true);
  try {
    const payload: Record<string, unknown> = { position: offset };
    if (generation) payload.generation = generation;
    const child = await api<Conversation>(
      "/api/v2/conversations/threads/" + queryString(owner) + "/fork",
      payload,
    );
    await refetchConversations();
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

export async function executeRefreshAfterRewind(params: {
  owner: string;
  selectionRef: RefObject<string>;
  setRewindEpochs: Dispatch<SetStateAction<Record<string, number>>>;
  clearInterjectionForOwner: (owner: string) => void;
  resetHistory: (owner: string) => Promise<void>;
  resetHistoryNavigation: () => void;
  refetchConversations: () => Promise<unknown>;
  refetchHistory: () => Promise<unknown>;
  queryClient: QueryClient;
}) {
  const {
    owner, selectionRef, setRewindEpochs, clearInterjectionForOwner,
    resetHistory, resetHistoryNavigation, refetchConversations, refetchHistory, queryClient,
  } = params;
  clearTimelineSessionCache(owner);
  setRewindEpochs(old => ({ ...old, [owner]: (old[owner] ?? 0) + 1 }));
  clearInterjectionForOwner(owner);
  await resetHistory(owner);
  if (selectionRef.current === owner) {
    resetHistoryNavigation();
  }
  await Promise.all([
    refetchConversations(),
    selectionRef.current === owner
      ? refetchHistory()
      : queryClient.invalidateQueries({ queryKey: ["history", CONVERSATIONS_BASE, owner] }),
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

export async function executeToggleTakeover(params: {
  selected: string;
  paused: boolean;
  takeoverBusy: boolean;
  setTakeoverBusy: (value: boolean) => void;
  refetchConversations: () => Promise<unknown>;
  toast: ToastFn;
}) {
  const { selected, paused, takeoverBusy, setTakeoverBusy, refetchConversations, toast } = params;
  if (!selected || takeoverBusy) return;
  setTakeoverBusy(true);
  try {
    await toggleConversationTakeover(selected, paused);
    await refetchConversations();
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

export async function executeResumeInterruptedRun(params: {
  selected: string;
  resumingRun: boolean;
  rewindingRef: MutableRefObject<Set<string>>;
  undoingRewindRef: MutableRefObject<Set<string>>;
  selectionRef: RefObject<string>;
  setResumingRun: (value: boolean) => void;
  setError: (value: string, owner?: string) => void;
  refetchConversations: () => Promise<unknown>;
  refetchHistory: () => Promise<unknown>;
  queryClient: QueryClient;
  fail: (error: unknown, owner?: string) => void;
}) {
  const {
    selected, resumingRun, rewindingRef, undoingRewindRef, selectionRef,
    setResumingRun, setError, refetchConversations, refetchHistory, queryClient, fail,
  } = params;
  if (!selected || resumingRun || rewindingRef.current.has(selected) || undoingRewindRef.current.has(selected)) return;
  const owner = selected;
  setResumingRun(true);
  setError("", owner);
  try {
    await api(`${CONVERSATIONS_BASE}/threads/${encodeURIComponent(owner)}/resume`, {});
    await Promise.all([
      refetchConversations(),
      selectionRef.current === owner
        ? refetchHistory()
        : queryClient.invalidateQueries({ queryKey: ["history", CONVERSATIONS_BASE, owner] }),
      queryClient.invalidateQueries({ queryKey: ["agents", owner] }),
      queryClient.invalidateQueries({ queryKey: ["subtasks", owner] }),
    ]);
  } catch (e) {
    fail(e, owner);
  } finally {
    setResumingRun(false);
  }
}

export async function executeChangePolicy(params: {
  owner: string;
  draftKeyOwner: string;
  value: PermissionMode;
  savedPermission?: { revision: number };
  saveDraftPolicy: () => void;
  setError: (value: string, owner?: string) => void;
  queryClient: QueryClient;
  t: UiTranslator;
}) {
  const { owner, value, savedPermission, saveDraftPolicy, setError, queryClient, t } = params;
  if (
    !savedPermission ||
    (value === "full" &&
      !window.confirm(
        t(
          "为这条会话开启完全访问权限？可读写本机非底线文件、在宿主终端运行命令并联网免审批；私钥凭据与系统关键目录始终受保护。",
        ),
      ))
  ) {
    return;
  }
  if (!owner) {
    saveDraftPolicy();
    return;
  }
  try {
    await api(permissionPath(owner), {
      mode: value,
      expectedRevision: savedPermission.revision,
      confirm: value === "full",
    });
  } catch (err) {
    setError(err instanceof Error ? err.message : String(err), owner);
  } finally {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["permission-profile", owner], exact: true }),
      queryClient.invalidateQueries({ queryKey: ["scope", owner], exact: true }),
    ]);
  }
}

export async function executeToggleSandboxDraft(params: {
  owner: string;
  next: boolean;
  savedPermission?: { revision: number };
  saveDraftSandbox: () => void;
  setError: (value: string, owner?: string) => void;
  refetchProfile: () => Promise<unknown>;
}) {
  const { owner, next, savedPermission, saveDraftSandbox, setError, refetchProfile } = params;
  if (!owner) {
    saveDraftSandbox();
    return;
  }
  if (!savedPermission) return;
  try {
    await api(permissionPath(owner), { sandboxDraft: next, expectedRevision: savedPermission.revision });
  } catch (err) {
    setError(err instanceof Error ? err.message : String(err), owner);
  } finally {
    await refetchProfile();
  }
}

export async function delegateConversationRestoration(
  plan: RestorationPlan,
  provided: EvidenceAction | undefined,
  refetchConversations: () => Promise<unknown>,
) {
  const owner = plan.conversationId;
  const source =
    provided ||
    (await api<EvidenceAction>(
      CONVERSATIONS_BASE +
        "/threads/" +
        owner +
        "/evidence/" +
        encodeURIComponent(plan.sourceActionId || ""),
    ));
  const text = `请执行我在恢复影响预览中明确授权的单文件恢复：resource_id=${plan.resourceId}，plan_id=${plan.id}。使用 restore_project_file，核对结果；版本冲突或未知时停止，不改成其他恢复命令。`;
  await api(CONVERSATIONS_BASE + "/threads/" + owner + "/corrections", {
    id: plan.id,
    text,
    target: {
      kind: "action",
      id: source.id,
      revision: source.evidenceRevision,
    },
  });
  const listing = await api<{ threads: Conversation[] }>(CONVERSATIONS_BASE + "/threads");
  const actual = listing.threads.find(item => item.id === owner);
  if (actual && !actual.runtime?.active && actual.runtime?.state !== "unknown") {
    const scope = await api<ConversationScope>(CONVERSATIONS_BASE + "/threads/" + owner + "/scope");
    await api(CONVERSATIONS_BASE + "/threads/" + owner + "/send", {
      text: "请处理已明确授权的恢复计划 " + plan.id + "；以排队纠正的具体版本与范围为准。",
      crew: "l0",
      expectedScopeRevision: scope.revision,
    });
  }
  await refetchConversations();
}

export async function executeSaveExecutionPatch(params: {
  owner: string;
  chosen: ExecutionConfig;
  patch: Partial<Pick<ExecutionConfig, "contextLimit" | "compactThresholdPercent">>;
  queryClient: QueryClient;
  setExecutionBusy: (value: boolean, owner?: string) => void;
  setNewExecution: (value: ExecutionConfig) => void;
}): Promise<ExecutionConfig> {
  const { owner, chosen, patch, queryClient, setExecutionBusy, setNewExecution } = params;
  setExecutionBusy(true, owner);
  const config = { ...chosen, ...patch };
  try {
    if (owner) {
      const url = `${CONVERSATIONS_BASE}/threads/${owner}/execution`;
      const persist = async (next: ExecutionConfig) => {
        const saved = await api<ExecutionView>(url, executorBody(next));
        queryClient.setQueryData(["execution", owner], saved);
        return saved;
      };
      const normField = (row: Partial<ExecutionConfig>, k: keyof typeof patch) =>
        k === "contextLimit" ? (row.contextLimit ?? 0) : (row.compactThresholdPercent ?? 80);
      try {
        return (await persist(config)).next;
      } catch (error) {
        if (!(error instanceof APIError) || error.code !== "execution_changed") {
          void queryClient.invalidateQueries({ queryKey: ["execution", owner] });
          throw error;
        }
        const latest = await api<ExecutionView>(url);
        queryClient.setQueryData(["execution", owner], latest);
        const { next } = latest;
        const alreadyMatched = Object.entries(patch).every(
          ([k, v]) => normField(next, k as keyof typeof patch) === v,
        );
        if (alreadyMatched) return next;
        const conflicted = Object.entries(patch).some(
          ([k]) => normField(next, k as keyof typeof patch) !== normField(chosen, k as keyof typeof patch),
        );
        if (conflicted) throw error;
        return (await persist({ ...next, ...patch })).next;
      }
    }
    const value = executorConfig(config);
    setNewExecution(value);
    return value;
  } finally {
    setExecutionBusy(false, owner);
  }
}
