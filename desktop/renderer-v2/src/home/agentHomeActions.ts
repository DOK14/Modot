// AgentHome 异步编排动作：排队追问回收、编辑重发、撤回排队消息、消息发送、分支创建与恢复委托。
import type { QueryClient } from "@tanstack/react-query";
import type { Dispatch, MutableRefObject, RefObject, SetStateAction } from "react";
import { api, clearPendingReceipt, followupIds, queryString, trackFollowup } from "../client";
import type { GitHubPageReference } from "../ConversationDock";
import type { WebSource } from "../ConversationSideTabs";
import type { PendingUserMessage } from "../ConversationTimeline";
import type {
  Attachment,
  Conversation,
  ConversationScope,
  ExecutionConfig,
  ExecutionView,
} from "../generated";
import type { UiTranslator } from "../uiMessages";
import type { useComposerDrafts } from "../useComposerDrafts";
import type { RunningSendMode, useComposerRequests } from "../useComposerRequests";
import type { useConversationAttachments } from "../useConversationAttachments";
import {
  CONVERSATIONS_BASE,
  extractRestoredAttachmentIds,
  formatRewindFeedback,
  type RewindResponse,
  type ToastFn,
  type UndoableRewind,
} from "./agentHomeHelpers";

type CachedFollowupReceipt = {
  state?: string;
  response?: { messageText?: string; out?: { code?: string } };
};

export async function collectAndClearQueuedFollowups(
  owner: string,
  pending: PendingUserMessage | undefined,
  queryClient: QueryClient,
  stashRecoverableDraft: (owner: string, operationId: string, text: string) => void,
) {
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

export async function executeEditResendLastTurn(params: {
  owner: string;
  editedText: string;
  meta?: { expectedRunId?: string; fallbackText?: string };
  canRewindThread: boolean;
  rewindingRef: MutableRefObject<Set<string>>;
  undoingRewindRef: MutableRefObject<Set<string>>;
  historyGeneration?: string;
  threadRunId?: string;
  pendingMessage?: PendingUserMessage;
  selectionRef: RefObject<string>;
  setOwnerRewinding: (owner: string, value: boolean) => void;
  setError: (value: string, owner?: string) => void;
  requestLastTurnRewind: (owner: string, payload: Record<string, unknown>) => Promise<RewindResponse>;
  clearUndoableRewind: (owner: string) => void;
  collectQueued: (owner: string, pending?: PendingUserMessage) => Promise<{ fid: string; text: string }[]>;
  settleMessage: ReturnType<typeof useComposerDrafts>["settleMessage"];
  refreshAfterRewind: (owner: string) => Promise<void>;
  send: (
    replyText: string,
    options?: {
      afterRewind?: boolean;
      extraAttachmentIds?: readonly string[];
      preserveDraft?: boolean;
      owner?: string;
      onError?: (reason: string) => void;
    },
  ) => Promise<boolean>;
  bumpDraftEditRevision: (owner: string) => void;
  restoreDraftToComposer: ReturnType<typeof useComposerDrafts>["restoreDraftToComposer"];
  addAttachmentSelection: ReturnType<typeof useConversationAttachments>["addAttachmentSelection"];
  focusComposerEnd: (owner: string) => void;
  setUndoableRewinds: Dispatch<SetStateAction<Record<string, UndoableRewind>>>;
  handleUndoRewind: (owner: string, rewindId: string) => Promise<void>;
  toastTitleForOwner: (owner: string, title: string) => string;
  toast: ToastFn;
  t: UiTranslator;
}): Promise<{ ok: boolean; error?: string }> {
  const {
    owner, editedText, meta, canRewindThread, rewindingRef, undoingRewindRef,
    historyGeneration, threadRunId, pendingMessage, selectionRef,
    setOwnerRewinding, setError, requestLastTurnRewind, clearUndoableRewind,
    collectQueued, settleMessage, refreshAfterRewind, send, bumpDraftEditRevision,
    restoreDraftToComposer, addAttachmentSelection, focusComposerEnd,
    setUndoableRewinds, handleUndoRewind, toastTitleForOwner, toast, t,
  } = params;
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
    if (historyGeneration) payload.expectedGeneration = historyGeneration;
    const expectedRunId = meta?.expectedRunId || threadRunId;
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
    const cancelledQueued = await collectQueued(owner, pendingMessage);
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
      const feedback = formatRewindFeedback(rewindResult, t);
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

export async function executeRewindQueued(params: {
  owner: string;
  followupId: string;
  fallbackText: string;
  canRewindThread: boolean;
  rewindingRef: MutableRefObject<Set<string>>;
  undoingRewindRef: MutableRefObject<Set<string>>;
  rewindingQueuedRef: MutableRefObject<Set<string>>;
  pendingMessage?: PendingUserMessage;
  selectionRef: RefObject<string>;
  queryClient: QueryClient;
  setOwnerRewinding: (owner: string, value: boolean) => void;
  settleMessage: ReturnType<typeof useComposerDrafts>["settleMessage"];
  bumpDraftEditRevision: (owner: string) => void;
  restoreDraftToComposer: ReturnType<typeof useComposerDrafts>["restoreDraftToComposer"];
  addAttachmentSelection: ReturnType<typeof useConversationAttachments>["addAttachmentSelection"];
  focusComposerEnd: (owner: string) => void;
  refetchConversations: () => Promise<unknown>;
  refetchHistory: () => Promise<unknown>;
  setUndoableRewinds: Dispatch<SetStateAction<Record<string, UndoableRewind>>>;
  handleUndoRewind: (owner: string, rewindId: string) => Promise<void>;
  toastTitleForOwner: (owner: string, title: string) => string;
  toast: ToastFn;
  t: UiTranslator;
}) {
  const {
    owner, followupId, fallbackText, canRewindThread, rewindingRef, undoingRewindRef,
    rewindingQueuedRef, pendingMessage, selectionRef, queryClient,
    setOwnerRewinding, settleMessage, bumpDraftEditRevision, restoreDraftToComposer,
    addAttachmentSelection, focusComposerEnd, refetchConversations, refetchHistory,
    setUndoableRewinds, handleUndoRewind, toastTitleForOwner, toast, t,
  } = params;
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
      `${CONVERSATIONS_BASE}/threads/${queryString(owner)}/rewind`,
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
      refetchConversations(),
      selectionRef.current === owner
        ? refetchHistory()
        : queryClient.invalidateQueries({ queryKey: ["history", CONVERSATIONS_BASE, owner] }),
    ]);
    const feedback = formatRewindFeedback({ ...result, cancelledQueued: true }, t);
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

export async function executeConversationSend(params: {
  id: string;
  selected: string;
  draft: string;
  replyText: string;
  options?: {
    afterRewind?: boolean;
    extraAttachmentIds?: readonly string[];
    preserveDraft?: boolean;
    owner?: string;
    onError?: (reason: string) => void;
    skipSlash?: boolean;
    sourceDraftText?: string;
  };
  threadsRef: RefObject<Conversation[]>;
  thread?: Conversation;
  resolveSlashSubmission: (
    text: string,
    guard: { canSend: () => boolean; blockedReason: () => string },
  ) => Promise<{ kind: "none" } | { kind: "handled"; ok: boolean } | { kind: "expanded"; text: string }>;
  sendReason: (text: string) => string;
  nativeModelUnavailable: string;
  emptyDraftFeedback: string;
  undoingRewindRef: MutableRefObject<Set<string>>;
  isSubmitting: (owner: string) => boolean;
  setError: (value: string, owner?: string) => void;
  clearUndoableRewind: (owner: string) => void;
  captureGitHubPage?: () => Promise<GitHubPageReference | null> | undefined;
  newChatFilesRef: RefObject<Record<string, { id: string; file: File }[]>>;
  readAttachmentSelection: ReturnType<typeof useConversationAttachments>["readAttachmentSelection"];
  queryClient: QueryClient;
  selectedAttachmentsData?: { attachments: Attachment[] };
  bumpDraftEditRevision: (owner: string) => void;
  setBusy: ReturnType<typeof useComposerDrafts>["setBusy"];
  runningSendMode: RunningSendMode;
  presentMessage: ReturnType<typeof useComposerDrafts>["presentMessage"];
  setDrafts: ReturnType<typeof useComposerDrafts>["setDrafts"];
  discardAttachmentSelection: ReturnType<typeof useConversationAttachments>["discardAttachmentSelection"];
  nativeEnd: boolean;
  selectionRef: RefObject<string>;
  toLatestHistory: () => void;
  currentScopeRevision?: string;
  uploadNewChatFiles: (owner: string, conversationId: string, selectUploaded?: boolean) => Promise<string[]>;
  selectedExecutionData?: ExecutionView;
  sendExistingReply: ReturnType<typeof useComposerRequests>["sendExistingReply"];
  answerRunId?: string;
  newExecution: ExecutionConfig;
  settleMessage: ReturnType<typeof useComposerDrafts>["settleMessage"];
  setWebSources: Dispatch<SetStateAction<Record<string, WebSource[]>>>;
  refetchConversations: () => Promise<unknown>;
  refetchHistory: () => Promise<unknown>;
  restoreFailedSendDraft: ReturnType<typeof useComposerDrafts>["restoreFailedSendDraft"];
  restoreAttachmentSelection: ReturnType<typeof useConversationAttachments>["restoreAttachmentSelection"];
  addAttachmentSelection: ReturnType<typeof useConversationAttachments>["addAttachmentSelection"];
  fail: (error: unknown, owner?: string) => void;
  t: UiTranslator;
}): Promise<boolean> {
  const {
    id, selected, draft, replyText, options, threadsRef, thread,
    resolveSlashSubmission, sendReason, nativeModelUnavailable, emptyDraftFeedback,
    undoingRewindRef, isSubmitting, setError, clearUndoableRewind, captureGitHubPage,
    newChatFilesRef, readAttachmentSelection, queryClient, selectedAttachmentsData,
    bumpDraftEditRevision, setBusy, runningSendMode, presentMessage, setDrafts,
    discardAttachmentSelection, nativeEnd, selectionRef, toLatestHistory,
    currentScopeRevision, uploadNewChatFiles, selectedExecutionData, sendExistingReply,
    answerRunId, newExecution, settleMessage, setWebSources, refetchConversations,
    refetchHistory, restoreFailedSendDraft, restoreAttachmentSelection,
    addAttachmentSelection, fail, t,
  } = params;
  if (!id) return false;
  const afterRewind = !!options?.afterRewind;
  const extraAttachmentIds = options?.extraAttachmentIds ?? [];
  const targetThread = threadsRef.current.find(item => item.id === id) ?? (id === selected ? thread : undefined);
  let sourceDraftText = options?.sourceDraftText ?? replyText;
  let effectiveReplyText = replyText;
  if (!afterRewind && !options?.skipSlash && id === selected && replyText.trimStart().startsWith("/")) {
    const slashResult = await resolveSlashSubmission(replyText, {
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
  const githubPage = !afterRewind ? captureGitHubPage?.() : undefined;
  const localFilesForSend = afterRewind ? [] : [...(newChatFilesRef.current[id] ?? [])];
  const selectedEntriesForSend = afterRewind ? [] : readAttachmentSelection(id);
  const initialAttachmentIds = [...new Set([...selectedEntriesForSend.map(entry => entry.id), ...extraAttachmentIds])];
  const attachmentList =
    queryClient.getQueryData<{ attachments: Attachment[] }>(["attachments", id]) ??
    (id === selected ? selectedAttachmentsData : undefined);
  const resolvedAttachments = initialAttachmentIds.flatMap(attachmentId =>
    attachmentList?.attachments.find(item => item.id === attachmentId && item.permission === "read") ?? []);
  let outgoing: ReturnType<typeof presentMessage> | undefined;
  let clearedDraft = false;
  let clearedSelections = false;
  let newlyUploadedIds: string[] = [];
  bumpDraftEditRevision(id);
  setBusy(true, id);
  setError("", id);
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
    if (!options?.preserveDraft && sourceDraftText === draft && sourceDraftText) {
      clearedDraft = true;
      setDrafts(old => (old[id] === sourceDraftText ? { ...old, [id]: "" } : old));
    }
    if (selectedEntriesForSend.length) {
      clearedSelections = true;
      discardAttachmentSelection(id, selectedEntriesForSend.map(entry => entry.id));
    }
    if ((!effectivelyActive || nativeEnd) && selectionRef.current === id) toLatestHistory();
    let scopeRevision = afterRewind
      ? (await api<ConversationScope>(`${CONVERSATIONS_BASE}/threads/${encodeURIComponent(id)}/scope`)).revision
      : currentScopeRevision;
    let attachmentsForSend = initialAttachmentIds;
    if (localFilesForSend.length) {
      newlyUploadedIds = await uploadNewChatFiles(id, id, false);
      scopeRevision = (await api<ConversationScope>(`${CONVERSATIONS_BASE}/threads/${encodeURIComponent(id)}/scope`)).revision;
      attachmentsForSend = [...new Set([...attachmentsForSend, ...newlyUploadedIds])];
    }
    const targetExecution =
      queryClient.getQueryData<ExecutionView>(["execution", id]) ??
      (id === selected ? selectedExecutionData : undefined);
    const sendReceipt = await sendExistingReply({
      owner: id, text, operationId: outgoing.id, scopeRevision,
      attachmentIds: attachmentsForSend, githubPage,
      answerRunId: afterRewind ? undefined : answerRunId,
      active: effectivelyActive,
      sendMode: runningSendMode, execution: targetExecution, fallback: newExecution,
    });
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
    setWebSources(old => old[id] ? {
      ...old,
      [id]: old[id].map(item => (text.includes("地址：" + item.url + "\n") ? { ...item, sent: true } : item)),
    } : old);
    if (!options?.preserveDraft && !clearedDraft) {
      setDrafts(old => ({ ...old, [id]: old[id] === sourceDraftText ? "" : old[id] }));
    }
    if (attachmentsForSend.length) discardAttachmentSelection(id, attachmentsForSend);
    setBusy(false, id);
    await Promise.all([
      refetchConversations(),
      selectionRef.current === id
        ? refetchHistory()
        : queryClient.invalidateQueries({ queryKey: ["history", CONVERSATIONS_BASE, id] }),
    ]);
    return true;
  } catch (e) {
    if (outgoing) settleMessage(id, outgoing.id);
    if (clearedDraft && outgoing) restoreFailedSendDraft(id, outgoing.id, sourceDraftText);
    if (clearedSelections && selectedEntriesForSend.length) restoreAttachmentSelection(id, selectedEntriesForSend);
    if (newlyUploadedIds.length) {
      for (const uploadedId of newlyUploadedIds) addAttachmentSelection(id, uploadedId, true);
    }
    options?.onError?.(e instanceof Error ? e.message : String(e));
    fail(e, id);
    await refetchConversations();
    return false;
  } finally {
    setBusy(false, id);
  }
}
