// 现有会话和建档页共用草稿与在途提问，异步回执按原所有者和消息 ID 写回。
import { useCallback, useEffect, useRef, useState } from "react";
import { loadJSON, saveJSON } from "./client";
import type { PendingUserMessage } from "./ConversationTimeline";
import { appendDraftText } from "./ToolHandoff";

const draftKey = "conversation-drafts";
const failedSendDraftPrefix = (owner: string) => `failed-send:${JSON.stringify(owner)}:`;

export function moveFailedSendDrafts(drafts: Record<string, string>, owner: string, destination: string) {
  const prefix = failedSendDraftPrefix(owner);
  const target = failedSendDraftPrefix(destination);
  for (const [key, text] of Object.entries(drafts)) {
    if (!key.startsWith(prefix)) continue;
    drafts[target + key.slice(prefix.length)] = text;
    delete drafts[key];
  }
}

export function useComposerDrafts(inputOwner: string) {
  const [drafts, updateDrafts] = useState<Record<string, string>>(() => loadJSON(draftKey, {}));
  const draftStore = useRef(drafts);
  const [busyOwners, setBusyOwners] = useState<Record<string, boolean>>({});
  const busyKeys = useRef(new Set<string>());
  const [pendingMessages, setPendingMessages] = useState<Record<string, PendingUserMessage>>({});
  useEffect(() => { saveJSON(draftKey, drafts); }, [drafts]);

  function setDrafts(update: (old: Record<string, string>) => Record<string, string>) {
    const next = update(draftStore.current);
    draftStore.current = next;
    updateDrafts(next);
  }

  function readDraft(owner: string) {
    return draftStore.current[owner] || "";
  }

  function persistDrafts() {
    saveJSON(draftKey, draftStore.current);
  }

  function appendSavedDraft(owner: string, text: string) {
    const next = { ...draftStore.current, [owner]: appendDraftText(draftStore.current[owner], text) };
    if (!saveJSON(draftKey, next, true)) throw Error("草稿未能保存，请检查本机存储后重试。");
    setDrafts(() => next);
  }

  function restoreFailedSendDraft(owner: string, operationId: string, text: string) {
    const key = failedSendDraftPrefix(owner) + operationId;
    setDrafts(old => {
      if (old[owner] === text) return old;
      if (old[owner]) return { ...old, [key]: text };
      const next = { ...old, [owner]: text };
      delete next[key];
      return next;
    });
    persistDrafts();
  }

  function restoreDraftToComposer(owner: string, operationId: string, text: string) {
    const key = failedSendDraftPrefix(owner) + operationId;
    setDrafts(old => {
      const existing = old[owner];
      const next = { ...old, [owner]: text };
      if (existing && existing.trim() && existing !== text) {
        next[key] = existing;
      } else {
        delete next[key];
      }
      return next;
    });
    persistDrafts();
  }

  function stashRecoverableDraft(owner: string, operationId: string, text: string) {
    const trimmed = text.trim();
    if (!trimmed) return;
    const key = failedSendDraftPrefix(owner) + operationId;
    setDrafts(old => {
      if (old[key] === trimmed) return old;
      return { ...old, [key]: trimmed };
    });
    persistDrafts();
  }

  // Move one draft into the composer intact so an unconfirmed send can be retried with its original text.
  function openFailedSendDraft(owner: string, key: string) {
    setDrafts(old => {
      if (!key.startsWith(failedSendDraftPrefix(owner)) || !old[key]) return old;
      const next = { ...old, [owner]: old[key] };
      if (old[owner] && old[owner] !== old[key]) next[key] = old[owner];
      else delete next[key];
      return next;
    });
    persistDrafts();
  }

  function isSubmitting(owner: string) {
    return busyKeys.current.has(owner);
  }

  function setBusy(value: boolean, owner = inputOwner) {
    if (value) busyKeys.current.add(owner);
    else busyKeys.current.delete(owner);
    setBusyOwners(old => old[owner] === value ? old : { ...old, [owner]: value });
  }

  function presentMessage(
    owner: string,
    text: string,
    attachments?: PendingUserMessage["attachments"],
    localFiles?: PendingUserMessage["localFiles"],
    mode?: PendingUserMessage["mode"],
  ) {
    const message: PendingUserMessage = {
      id: crypto.randomUUID(),
      text: text.trim(),
      submittedAt: Date.now(),
      attachments,
      localFiles,
      ...(mode ? { mode } : {}),
    };
    setPendingMessages(previous => ({ ...previous, [owner]: message }));
    return message;
  }

  const settleMessage = useCallback((owner: string, id: string, runId?: string, followupId?: string) => {
    setPendingMessages(previous => {
      const existing = previous[owner];
      if (existing?.id !== id) return previous;
      const next = { ...previous };
      if (runId || followupId) {
        next[owner] = {
          ...existing,
          ...(runId ? { runId } : {}),
          ...(followupId ? { followupId } : {}),
        };
      } else {
        delete next[owner];
      }
      return next;
    });
  }, []);

  function movePendingMessage(owner: string, destination: string, id: string) {
    setPendingMessages(previous => {
      if (previous[owner]?.id !== id) return previous;
      const next = { ...previous, [destination]: previous[owner] };
      delete next[owner];
      return next;
    });
  }

  return {
    drafts, draft: drafts[inputOwner] || "", setDrafts, readDraft, persistDrafts, appendSavedDraft,
    failedSendDrafts: Object.entries(drafts).filter(([key]) => key.startsWith(failedSendDraftPrefix(inputOwner))),
    restoreFailedSendDraft, restoreDraftToComposer, stashRecoverableDraft, openFailedSendDraft,
    busy: !!busyOwners[inputOwner], isSubmitting, setBusy,
    pendingMessage: pendingMessages[inputOwner], presentMessage, settleMessage, movePendingMessage,
  };
}
