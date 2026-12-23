// 新会话建档只迁移发起时的草稿，首条消息须等实际工作范围确认。
import { useEffect, useRef, useState, type RefObject } from "react";
import { useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { APIError, api, loadJSON, saveJSON } from "./client";
import { hasSelectedWorktree, prepareConversationWorktree, type WorktreeChoice } from "./ConversationWorkspace";
import { executorBody } from "./executorEntry";
import { useUiLanguage } from "./UiLanguage";
import type { Conversation, ConversationScope, EngineBinding, ExecutionConfig, ExecutionView } from "./generated";
import type { CreationAttempt, SetupDraft } from "./NewConversationSetup";
import { moveFailedSendDrafts, type useComposerDrafts } from "./useComposerDrafts";
import type { useComposerRequests } from "./useComposerRequests";

const threadsPath = "/api/v2/conversations/threads";
export const conversationsKey = ["conversations"] as const;
type NewChatRoute = { entry: string | null; returnTo: string };
type PendingWorktree = WorktreeChoice & { reason?: string };
const defaultRoute: NewChatRoute = { entry: null, returnTo: "" };
const setupKey = (entry: string | null) => entry ? "project-draft:" + entry : "";

export function useNewConversationSetup(selected: string) {
  const [route, setRoute] = useState(() => loadJSON("new-chat-route", defaultRoute));
  const routeRef = useRef(route);
  const [drafts, setDrafts] = useState<Record<string, SetupDraft>>(() => loadJSON("new-chat-setup", {}));
  const draftStore = useRef(drafts);
  const inputOwner = selected || setupKey(route.entry);
  const setup = drafts[inputOwner] ?? { projectId: route.entry, title: "", workFolder: true };

  function enter(projectId: string | null, previous: string) {
    const next = { entry: projectId, returnTo: previous || routeRef.current.returnTo };
    routeRef.current = next;
    setRoute(next);
    saveJSON("new-chat-route", next);
    return next;
  }

  function save(owner: string, value?: SetupDraft) {
    const next = { ...draftStore.current };
    if (value) next[owner] = value;
    else delete next[owner];
    draftStore.current = next;
    setDrafts(next);
    saveJSON("new-chat-setup", next);
  }

  function read(owner: string): SetupDraft | undefined {
    return draftStore.current[owner];
  }

  function update(value: SetupDraft) {
    if (!read(inputOwner)?.attempt) save(inputOwner, value);
  }

  function adoptProject(origin: NewChatRoute, projectId: string) {
    const owner = setupKey(origin.entry);
    const current = read(owner) ?? { projectId: origin.entry, title: "", workFolder: true };
    if (!current.attempt) save(owner, { ...current, projectId, worktreeResourceId: undefined, worktreeMode: undefined, worktreeSource: undefined });
  }

  return { route, routeRef, inputOwner, setup, enter, save, read, update, adoptProject };
}

function creationMayHaveCompleted(error: unknown) {
  return !(error instanceof APIError) || ["unknown", "protocol", "client_version", "data_version"].includes(error.code) ||
    error.status === 202 || error.status === 408 || error.status >= 500;
}

type CreationOptions = {
  selected: string;
  selectionRef: RefObject<string>;
  destination: ReturnType<typeof useNewConversationSetup>;
  composer: Pick<ReturnType<typeof useComposerDrafts>,
    "isSubmitting" | "movePendingMessage" | "persistDrafts" | "presentMessage" | "readDraft" | "restoreFailedSendDraft" |
    "setBusy" | "setDrafts" | "settleMessage">;
  currentScope: Pick<UseQueryResult<ConversationScope>, "data" | "error" | "refetch">;
  defaultExecution: ExecutionConfig;
  sendComposerMessage: ReturnType<typeof useComposerRequests>["sendComposerMessage"];
  getBlockedReason: () => string;
  destinationError: string;
  firstSendBlocked: string;
  setError: (message: string, owner: string) => void;
  fail: (error: unknown, owner: string) => void;
  refreshConversations: () => Promise<unknown>;
  showConversation: (id: string) => void;
  focusNewConversation: (id: string) => void;
  uploadNewChatFiles: (owner: string, conversationId: string, selectUploaded?: boolean) => Promise<string[]>;
  readNewChatFiles: (owner: string) => readonly { id: string; file: File }[];
  restoreUploadedAttachments: (owner: string, ids: readonly string[]) => void;
  discardAttachmentSelection: (owner: string, ids: readonly string[]) => void;
  engineBinding?: EngineBinding | null;
};

export function useNewConversationCreation({
  selected, selectionRef, destination, composer, currentScope, defaultExecution, sendComposerMessage,
  getBlockedReason, destinationError, firstSendBlocked, setError, fail, refreshConversations,
  showConversation, focusNewConversation, uploadNewChatFiles, readNewChatFiles, restoreUploadedAttachments, discardAttachmentSelection, engineBinding,
}: CreationOptions) {
  const { t } = useUiLanguage();
  const queryClient = useQueryClient();
  const creatingChat = useRef(false);
  const [revealedChat, setRevealedChat] = useState<Conversation>();
  const [worktreeChoices, setWorktreeChoices] = useState<Record<string, PendingWorktree>>(() =>
    loadJSON("new-chat-worktree-choices", {}));
  const worktreeStore = useRef(worktreeChoices);
  const chosenWorktree = worktreeChoices[selected];
  const worktreePending = chosenWorktree && (currentScope.error || !hasSelectedWorktree(currentScope.data, chosenWorktree));
  const { isSubmitting, movePendingMessage, persistDrafts, presentMessage, readDraft, restoreFailedSendDraft, setBusy, setDrafts, settleMessage } = composer;
  useEffect(() => {
    if (chosenWorktree && !worktreePending) rememberWorktree(selected);
  }, [selected, chosenWorktree, worktreePending]);

  function rememberWorktree(owner: string, value?: PendingWorktree) {
    const next = { ...worktreeStore.current };
    if (value) next[owner] = value;
    else delete next[owner];
    worktreeStore.current = next;
    setWorktreeChoices(next);
    saveJSON("new-chat-worktree-choices", next);
  }

  async function confirmNewChat(sendFirst: boolean) {
    if (selectionRef.current || getBlockedReason() || destinationError || (sendFirst && firstSendBlocked)) return;
    const route = destination.routeRef.current;
    const owner = setupKey(route.entry);
    const requested = destination.read(owner) ?? destination.setup;
    const firstText = readDraft(owner);
    const stagedFiles = [...readNewChatFiles(owner)];
    const shouldSendFirst = sendFirst && Boolean(firstText.trim() || stagedFiles.length > 0);
    const firstFileTitle = stagedFiles[0]?.file.name
      ? Array.from(stagedFiles[0].file.name).slice(0, 60).join("")
      : "";
    const attempt: CreationAttempt = requested.attempt ?? {
      id: crypto.randomUUID(),
      body: {
        title: Array.from(firstText.trim().split(/\r?\n/, 1)[0]).slice(0, 60).join("") || requested.title.trim() || firstFileTitle || t("新对话"),
        projectId: requested.projectId,
        workFolder: !requested.projectId,
        ...(requested.projectId && { worktreeMode: requested.worktreeResourceId ? "manual" : requested.worktreeMode ?? "auto" }),
        ...(requested.permissionMode && { permissionMode: requested.permissionMode, confirmFullAccess: requested.permissionMode === "full" }),
        ...(typeof requested.sandboxDraft === "boolean" && { sandboxDraft: requested.sandboxDraft }),
        ...(engineBinding ? { engineBinding } : {}),
      },
      worktreeResourceId: requested.projectId ? requested.worktreeResourceId : undefined,
      worktreeSource: requested.worktreeSource,
      firstMessage: shouldSendFirst ? firstText : undefined,
      sendFirst: shouldSendFirst || undefined,
    };
    const wantsFirstSend = Boolean(attempt.sendFirst || attempt.firstMessage);
    const initialLocalFiles = wantsFirstSend ? stagedFiles : [];
    const outgoing = wantsFirstSend
      ? presentMessage(owner, attempt.firstMessage ?? "", undefined, initialLocalFiles.length ? initialLocalFiles : undefined)
      : undefined;
    let pendingOwner = owner;
    creatingChat.current = true;
    setBusy(true, owner);
    setError("", owner);
    if (!requested.attempt) destination.save(owner, { ...requested, attempt });
    // 首条消息确认发送瞬间同步清空首页输入框，避免一边飞出气泡一边残留重复文本；任一建档或附件环节失败时再无损恢复。
    if (outgoing && attempt.firstMessage && firstText === attempt.firstMessage) {
      setDrafts(old => (old[owner] === firstText ? { ...old, [owner]: "" } : old));
    }
    const restoreFirstDraft = (targetOwner: string) => {
      if (attempt.firstMessage) restoreFailedSendDraft(targetOwner, attempt.id, attempt.firstMessage);
    };
    let created: Conversation | undefined;
    try {
      const record = await api<Conversation>(threadsPath, attempt.body, false, attempt.id);
      if (!record.id || record.projectId !== attempt.body.projectId)
        throw new APIError(502, "protocol", "创建回执中的会话归属待核对，已保留草稿。");
      created = record;
      setBusy(true, record.id);
      const threadRoute = threadsPath + "/" + encodeURIComponent(record.id);
      const choice = record.projectId && attempt.worktreeResourceId
        ? { projectId: record.projectId, resourceId: attempt.worktreeResourceId, source: attempt.worktreeSource } : undefined;
      if (choice) rememberWorktree(record.id, choice);
      let scope: ConversationScope | undefined;
      let next: ExecutionConfig | undefined;
      try {
        next = (await api<ExecutionView>(threadRoute + "/execution", executorBody({ ...defaultExecution, revision: 1 }))).next;
      } catch (failure) {
        setError("会话已创建，运行偏好未保存。" + (failure instanceof Error ? failure.message : String(failure)), record.id);
      }
      if (choice) {
        try {
          scope = await prepareConversationWorktree(record.id, choice, t("独立工作树"));
          queryClient.setQueryData(["scope", record.id], scope);
          rememberWorktree(record.id);
        } catch (failure) {
          rememberWorktree(record.id, { ...choice, reason: failure instanceof Error ? failure.message : String(failure) });
        }
      }
      setDrafts(old => {
        const text = [...new Set([old[record.id], old[owner]].filter(Boolean))].join("\n\n");
        const drafts = { ...old, [record.id]: text };
        delete drafts[owner];
        moveFailedSendDrafts(drafts, owner, record.id);
        return drafts;
      });
      persistDrafts();
      destination.save(owner);
      queryClient.setQueryData<{ threads: Conversation[] }>(conversationsKey, old => ({
        threads: [record, ...(old?.threads.filter(thread => thread.id !== record.id) ?? [])],
      }));
      if (outgoing) {
        pendingOwner = record.id;
        movePendingMessage(owner, record.id, outgoing.id);
      }
      if (!selectionRef.current && destination.routeRef.current === route) {
        showConversation(record.id);
        setRevealedChat(record);
        focusNewConversation(record.id);
      }
      let uploadedAttachmentIds: string[] = [];
      let attachmentsReady = false;
      try {
        uploadedAttachmentIds = await uploadNewChatFiles(owner, record.id, !outgoing);
        attachmentsReady = true;
      } catch (failure) {
        fail(failure, record.id);
      }
      // 建档和导入可以部分完成；首条消息等附件和工作范围都确认再发送。
      const firstMessageText = attempt.firstMessage ?? "";
      if (
        attachmentsReady &&
        next &&
        wantsFirstSend &&
        outgoing &&
        (!choice || scope) &&
        (Boolean(firstMessageText.trim()) || uploadedAttachmentIds.length > 0)
      ) {
        try {
          scope = await api<ConversationScope>(threadRoute + "/scope");
          if (scope.projectId !== record.projectId ||
              attempt.body.workFolder && !scope.resources.some(resource => resource.kind === "code" && resource.permission === "read" && resource.write))
            throw Error("会话工作目录待核对，消息已保存在草稿。");
          const result = await sendComposerMessage(
            record.id, firstMessageText, next, scope.revision, attempt.id + "-first-message",
            uploadedAttachmentIds.length ? uploadedAttachmentIds : undefined,
          );
          settleMessage(record.id, outgoing.id, result.runId);
          discardAttachmentSelection(record.id, uploadedAttachmentIds);
        } catch (failure) {
          settleMessage(record.id, outgoing.id);
          restoreFirstDraft(record.id);
          if (uploadedAttachmentIds.length) restoreUploadedAttachments(record.id, uploadedAttachmentIds);
          fail(failure, record.id);
        }
      } else if (outgoing) {
        settleMessage(record.id, outgoing.id);
        restoreFirstDraft(record.id);
        if (attachmentsReady && uploadedAttachmentIds.length) restoreUploadedAttachments(record.id, uploadedAttachmentIds);
      }
      void refreshConversations();
    } catch (failure) {
      if (outgoing) settleMessage(pendingOwner, outgoing.id);
      const receiptStorageUnavailable = requested.attempt && failure instanceof APIError && failure.code.startsWith("receipt_");
      if (!creationMayHaveCompleted(failure) && !receiptStorageUnavailable) {
        destination.save(owner, { ...requested, attempt: undefined });
        restoreFirstDraft(pendingOwner);
      } else if (created || !readDraft(owner)) {
        // An unconfirmed creation still owns its original text in the persisted attempt.
        restoreFirstDraft(pendingOwner);
      }
      fail(failure, owner);
    } finally {
      creatingChat.current = false;
      setBusy(false, owner);
      if (created) setBusy(false, created.id);
    }
  }

  async function retryNewWorktree() {
    const owner = selected;
    if (!chosenWorktree || isSubmitting(owner)) return;
    setBusy(true, owner);
    try {
      const scope = await prepareConversationWorktree(owner, chosenWorktree, t("独立工作树"));
      queryClient.setQueryData(["scope", owner], scope);
      rememberWorktree(owner);
    } catch (failure) {
      rememberWorktree(owner, { ...chosenWorktree, reason: failure instanceof Error ? failure.message : String(failure) });
      await currentScope.refetch();
    } finally {
      setBusy(false, owner);
    }
  }

  return { creatingChat, revealedChat, chosenWorktree, worktreePending, rememberWorktree, confirmNewChat, retryNewWorktree };
}
