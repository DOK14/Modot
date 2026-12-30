// AgentHome 运行态与引导 Hook：插话交接窗口、暂态消息结算、定时等待收尾、首次引导向导。
import { useCallback, useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { useQuery, type QueryClient } from "@tanstack/react-query";
import { launchCliOfficialAuth, scheduleCliAuthRefreshOnFocus } from "../cliEnginesApi";
import {
  api,
  completeOnboarding,
  fetchOnboardingStatus,
  followupIds,
  queryString,
  trackFollowup,
  type OnboardingCompleteRequest,
} from "../client";
import { parentEvent } from "../conversationProjection";
import type { PendingUserMessage } from "../ConversationTimeline";
import type { EventRow } from "../domain";
import type { Conversation, EngineBinding } from "../generated";
import type { SetupDraft } from "../NewConversationSetup";
import type { UiTranslator } from "../uiMessages";
import {
  computeScheduledWaitingState,
  PENDING_TERMINAL_STATES,
  type ToastFn,
} from "./agentHomeHelpers";

export function useInterjectionHandoff(
  selected: string,
  pendingMessage: PendingUserMessage | undefined,
  events: readonly EventRow[] | undefined,
  runtimeRunId: string | undefined,
) {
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
    if (!events?.length) return undefined;
    for (let i = events.length - 1; i >= 0; i--) {
      const ev = events[i];
      if (ev.act === "user" && parentEvent(ev) && ev.run_id) return ev.run_id;
    }
    return undefined;
  }, [events]);

  const newestRunPendingRuntimeSync = Boolean(
    latestUserRunInHistory &&
    latestUserRunInHistory !== runtimeRunId &&
    !events?.some(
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

  const clearInterjectionForOwner = useCallback((owner: string) => {
    if (lastInterjectionAt.current?.owner === owner) lastInterjectionAt.current = null;
  }, []);

  return { interjectionHandoff, clearInterjectionForOwner };
}

export function usePendingMessageSettlement(params: {
  selected: string;
  pendingMessage?: PendingUserMessage;
  events?: readonly EventRow[];
  runtimeRunId?: string;
  runtimeActive?: boolean;
  runtimeState?: string;
  conversationVisible: boolean;
  historyBefore: number;
  settleMessage: (owner: string, id: string, runId?: string, followupId?: string) => void;
}) {
  const {
    selected, pendingMessage, events, runtimeRunId, runtimeActive,
    runtimeState, conversationVisible, historyBefore, settleMessage,
  } = params;

  useEffect(() => {
    if (!selected || !pendingMessage) return;
    const rows = events ?? [];
    const state = runtimeState ?? "";
    const active = !!runtimeActive;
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
      pendingMessage.runId === runtimeRunId &&
      !active &&
      PENDING_TERMINAL_STATES.has(state),
    );
    const followupClearedWhileTerminal = Boolean(
      !pendingMessage.runId &&
      pendingMessage.followupId &&
      !active &&
      PENDING_TERMINAL_STATES.has(state) &&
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
    if (
      !pendingMessage.runId &&
      pendingMessage.followupId &&
      !active &&
      PENDING_TERMINAL_STATES.has(state) &&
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
    events,
    runtimeRunId,
    runtimeActive,
    runtimeState,
    conversationVisible,
    historyBefore,
    settleMessage,
  ]);
}

export function useScheduledWaitingDismiss(params: {
  selected: string;
  thread?: Conversation;
  currentRunId?: string;
  pendingApproval: boolean;
  nativeEnd?: EventRow;
  hasQuestion: boolean;
  refetchConversations: () => Promise<unknown>;
  queryClient: QueryClient;
  toast: ToastFn;
  toastTitleForOwner: (owner: string, title: string) => string;
  setError: (value: string, owner?: string) => void;
  t: UiTranslator;
}) {
  const {
    selected, thread, currentRunId, pendingApproval, nativeEnd, hasQuestion,
    refetchConversations, queryClient, toast, toastTitleForOwner, setError, t,
  } = params;
  const [dismissingWaitingOwners, setDismissingWaitingOwners] = useState<Record<string, boolean>>({});
  const dismissingWaitingRef = useRef(new Set<string>());
  const [dismissedWaitingRuns, setDismissedWaitingRuns] = useState<
    Record<string, { convRunId: string; schedRunId: string }>
  >({});

  const waitingState = computeScheduledWaitingState({
    selected,
    thread,
    currentRunId,
    dismissedEntry: selected ? dismissedWaitingRuns[selected] : undefined,
    pendingApproval,
    nativeEnd,
    hasQuestion,
  });

  const dismissingWaiting = Boolean(selected && dismissingWaitingOwners[selected]);

  async function dismissScheduledWaiting() {
    const owner = selected;
    const planIdToDismiss = waitingState.scheduledWaitingPlanId;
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
        refetchConversations(),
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

  return {
    ...waitingState,
    dismissingWaiting,
    dismissScheduledWaiting,
  };
}

export function useAgentHomeOnboarding(params: {
  selected: string;
  inputOwner: string;
  setup: SetupDraft;
  settingsVisible: boolean;
  chatActive: boolean;
  queryClient: QueryClient;
  saveSetup: (owner: string, value?: SetupDraft) => void;
  setNewChatEngine: (binding: EngineBinding | null) => void;
  showNewChatSetup: (projectId: string | null) => void;
  bumpDraftEditRevision: (owner: string) => void;
  setDrafts: (update: (old: Record<string, string>) => Record<string, string>) => void;
  composerInput: RefObject<HTMLTextAreaElement | null>;
  newChatComposerInput: RefObject<HTMLTextAreaElement | null>;
}) {
  const {
    selected, inputOwner, setup, settingsVisible, chatActive, queryClient,
    saveSetup, setNewChatEngine, showNewChatSetup, bumpDraftEditRevision,
    setDrafts, composerInput, newChatComposerInput,
  } = params;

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

  const openOnboardingGuide = useCallback(() => {
    setManualOnboardingOpen(true);
    void queryClient.invalidateQueries({ queryKey: ["onboarding-status"] });
  }, [queryClient]);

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
    return await launchCliOfficialAuth(engineId, "login");
  }, [queryClient]);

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
      saveSetup(inputOwner, { ...setup, permissionMode: payload.selectedPermissionMode });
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
          try {
            field.setSelectionRange(end, end);
          } catch {}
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

  return {
    onboardingStatus,
    onboardingOpen,
    onboardingRefreshing,
    pendingOnboardingSend,
    setPendingOnboardingSend,
    openOnboardingGuide,
    refreshOnboarding,
    handleLoginOnboardingEngine,
    handleCompleteOnboarding,
    handleSkipOnboarding,
  };
}
