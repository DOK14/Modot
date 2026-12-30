// AgentHome 支撑型 Hook：浏览器代理页签、新建会话本地文件、参考目录、失败插话与回执核对。
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import type { QueryClient } from "@tanstack/react-query";
import type { AgentBrowserTabSummary } from "../BrowserPane";
import { api, followupIds, loadJSON, reconcileReceipts, saveJSON } from "../client";
import type { SideTab, WebSource } from "../ConversationSideTabs";
import type { Attachment, Conversation, ConversationScope, Project } from "../generated";
import { detectMarkdownPaste, insertRestoredPaste } from "../markdownPaste";
import type { BlockedFollowupStatus } from "../QueuedFollowups";
import type { UiTranslator } from "../uiMessages";
import {
  MAX_MESSAGE_ATTACHMENTS,
  uploadAttachmentFile,
  type ImportFilesOptions,
  type PendingUpload,
} from "../useConversationAttachments";
import {
  CONVERSATIONS_BASE,
  formatReceiptNote,
  type ReferenceFolderItem,
  type ToastFn,
} from "./agentHomeHelpers";

export function useAgentBrowserTabs(
  selected: string,
  showTabFor: (owner: string, tab: SideTab) => void,
) {
  const [agentBrowserTabs, setAgentBrowserTabs] = useState<
    Record<string, { active?: string; tabs: AgentBrowserTabSummary[] }>
  >({});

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
  const manualPages = useRef(
    new Map<
      string,
      { owner: string; tab: SideTab; page: AgentBrowserTabSummary; retain: () => void }
    >(),
  );

  function registerManualPage(
    owner: string,
    tab: SideTab,
    page: AgentBrowserTabSummary,
    retain: () => void,
  ) {
    manualPages.current.set(page.tabId, { owner, tab, page, retain });
    return () => {
      manualPages.current.delete(page.tabId);
    };
  }

  useEffect(
    () =>
      window.workbench?.onBrowserAgentOpened?.(info => {
        if (!info?.tabId) return;
        const owner = info.conversationId || selected;
        if (!owner) return;
        if (info.closed) return removeBrowserTab(owner, info.tabId);
        // 子页加载完只更新标签标题，不能把用户刚切回的原页再次顶掉。
        if (info.updateOnly) {
          setAgentBrowserTabs(old => {
            const cur = old[owner];
            if (!cur) return old;
            const tabs = cur.tabs.map(tab =>
              tab.tabId === info.tabId ? { ...tab, title: info.title, url: info.url } : tab,
            );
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
        const manual = [...manualPages.current.values()].find(
          item => item.owner === owner && item.tab === "browser",
        );
        manual?.retain();
        setAgentBrowserTabs(old => {
          const cur = old[owner] ?? { tabs: manual ? [manual.page] : [] };
          const existingIdx = cur.tabs.findIndex(item => item.tabId === info.tabId);
          const entry: AgentBrowserTabSummary = {
            tabId: info.tabId,
            title: info.title,
            url: info.url,
          };
          const nextTabs =
            existingIdx >= 0
              ? cur.tabs.map((item, idx) => (idx === existingIdx ? { ...item, ...entry } : item))
              : [...cur.tabs, entry];
          return { ...old, [owner]: { active: info.tabId, tabs: nextTabs } };
        });
        showTabFor(owner, "browser");
      }),
    [selected, showTabFor, removeBrowserTab],
  );

  return {
    agentBrowserTabs,
    setAgentBrowserTabs,
    removeBrowserTab,
    manualPages,
    registerManualPage,
  };
}

export function useNewChatLocalFiles(params: {
  inputOwner: string;
  isSubmitting: (owner: string) => boolean;
  attachmentsList?: readonly Attachment[];
  pendingUploads: readonly PendingUpload[];
  importFiles: (files: File[], options?: ImportFilesOptions) => PendingUpload[];
  removeComposerAttachment: (id: string, owner?: string) => Promise<boolean>;
  upsertAttachmentCache: (owner: string, item: Attachment) => void;
  addAttachmentSelection: (owner: string, id: string, imported: boolean) => unknown;
  setDrafts: (update: (old: Record<string, string>) => Record<string, string>) => void;
  queryClient: QueryClient;
  toast: ToastFn;
  dismiss: (id: string) => void;
  t: UiTranslator;
}) {
  const {
    inputOwner, isSubmitting, attachmentsList, pendingUploads, importFiles,
    removeComposerAttachment, upsertAttachmentCache, addAttachmentSelection,
    setDrafts, queryClient, toast, dismiss, t,
  } = params;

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

  async function uploadNewChatFiles(
    owner: string,
    conversationId: string,
    selectUploaded = true,
  ): Promise<string[]> {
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

  function tryConvertMarkdownPaste(
    raw: string,
    range: { start: number; end: number },
    targetSelected: string,
    originalDraft: string,
    html?: string,
  ) {
    const existingNames = targetSelected
      ? [
          ...(attachmentsList?.map(a => a.name) ?? []),
          ...pendingUploads.map(p => p.name),
        ]
      : (newChatFiles[inputOwner] ?? []).map(entry => entry.file.name);
    const detected = detectMarkdownPaste(raw, existingNames, html);
    if (!detected) return false;
    const ownerKey = targetSelected || inputOwner;
    const restore = (owner: string) =>
      setDrafts(old => ({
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
              newChatFilesRef.current[key].some(entry => entry.id === added.id),
            );
            if (owner !== undefined && !isSubmitting(owner) && removeNewChatFile(added.id, owner)) {
              restore(owner);
            }
          },
        },
      });
    }
    return true;
  }

  return {
    newChatFiles,
    newChatFilesRef,
    newChatFilePick,
    plainPasteUntil,
    addNewChatFiles,
    removeNewChatFile,
    uploadNewChatFiles,
    tryConvertMarkdownPaste,
  };
}

export function useReferenceFolderActions(params: {
  selected: string;
  activeProject?: Project;
  availableScope?: ConversationScope;
  referenceFolders: readonly ReferenceFolderItem[];
  refetchProjects: () => Promise<unknown>;
  queryClient: QueryClient;
  toast: ToastFn;
  t: UiTranslator;
}) {
  const { selected, activeProject, availableScope, referenceFolders, refetchProjects, queryClient, toast, t } = params;
  // 每条会话顺序应用目录改动。前一次失败也不会拦住该会话的下一次操作。
  const referenceFolderOperations = useRef(new Map<string, Promise<void>>());

  async function queueReferenceFolderOperation(owner: string, operation: () => Promise<void>) {
    const previous = referenceFolderOperations.current.get(owner) ?? Promise.resolve();
    const pending = previous.then(operation, operation);
    referenceFolderOperations.current.set(owner, pending);
    try {
      await pending;
    } finally {
      if (referenceFolderOperations.current.get(owner) === pending) {
        referenceFolderOperations.current.delete(owner);
      }
    }
  }

  async function updateReferenceFolderScope(
    owner: string,
    projectId: string,
    modify: (ids: string[]) => string[],
  ) {
    const scopeRoute = `${CONVERSATIONS_BASE}/threads/${encodeURIComponent(owner)}/scope`;
    const scope = await api<ConversationScope>(scopeRoute);
    if (scope.projectId !== projectId) return false;
    const ids = scope.resources
      .filter(item => item.kind !== "attachment")
      .map(item => item.worktreeOf || item.id);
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
        const resource =
          existing ??
          (await api<{ id: string; name: string; path: string; permission?: string }>(
            projectRoute + "/resources",
            { path: chosenPath, kind: "documents" },
          ));
        if (resource.permission !== "read") {
          await api(`${projectRoute}/resources/${encodeURIComponent(resource.id)}/permission`, {
            permission: "read",
            confirm: true,
          });
        }
        if (
          await updateReferenceFolderScope(owner, project.id, ids =>
            Array.from(new Set([...ids, resource.id])),
          )
        ) {
          await refetchProjects();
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
        if (
          (await updateReferenceFolderScope(owner, project.id, ids =>
            ids.filter(id => id !== resourceId),
          )) &&
          targetName
        ) {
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

  return { attachReferenceFolder, removeReferenceFolder };
}

export function useFailedFollowupsState(selected: string) {
  const [failedFollowupsByOwner, setFailedFollowupsByOwner] = useState<
    Record<string, BlockedFollowupStatus[]>
  >({});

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

  const clearFailedFollowup = useCallback((owner: string, followupId: string) => {
    setFailedFollowupsByOwner(old => {
      const prev = old[owner];
      if (!prev?.some(item => item.id === followupId)) return old;
      const kept = prev.filter(item => item.id !== followupId);
      const next = { ...old };
      if (kept.length) next[owner] = kept;
      else delete next[owner];
      return next;
    });
  }, []);

  const blockedFollowups = selected ? (failedFollowupsByOwner[selected] ?? []) : [];
  return {
    blockedFollowups,
    hasFailedFollowup: blockedFollowups.length > 0,
    hasRestorableFollowup: blockedFollowups.some(item => item.restorable),
    handleFailedFollowupsChange,
    clearFailedFollowup,
  };
}

export function useAgentHomeSideControllers(params: {
  selected: string;
  sideActive?: SideTab;
  showTab: (tab: SideTab) => void;
  toggleCollapsed: () => void;
  closeSettings: (focus?: boolean) => boolean;
  openConversationDetails: () => void;
  setDrafts: (update: (old: Record<string, string>) => Record<string, string>) => void;
}) {
  const { selected, sideActive, showTab, toggleCollapsed, closeSettings, openConversationDetails, setDrafts } = params;
  const [webSources, setWebSources] = useState<Record<string, WebSource[]>>(() =>
    loadJSON("conversation-web-sources", {}),
  );
  const [handoffOwner, setHandoffOwner] = useState("");
  const [sourceFocus, setSourceFocus] = useState<{ owner: string; run: string }>();
  const [agentFocus, setAgentFocus] = useState<{ owner: string; id?: string; run?: string; serial: number }>();
  useEffect(() => saveJSON("conversation-web-sources", webSources), [webSources]);

  function revealConversation() {
    if (!closeSettings(false)) return false;
    openConversationDetails();
    return true;
  }
  function openSideTab(tab: SideTab, handoffPreview = true) {
    if (!selected || !revealConversation()) return;
    if (tab === "handoff") setHandoffOwner(handoffPreview ? selected : "");
    showTab(tab);
  }
  function openAgent(id?: string, run?: string) {
    setAgentFocus(old => ({ owner: selected, id, run, serial: (old?.serial ?? 0) + 1 }));
    openSideTab("agents");
  }
  function toggleSide() {
    if (!sideActive) {
      openSideTab("start");
      return;
    }
    toggleCollapsed();
  }
  function recordWebSource(owner: string, source: WebSource) {
    setWebSources(old => ({
      ...old,
      [owner]: [
        { ...source, sent: old[owner]?.find(item => item.url === source.url)?.sent },
        ...(old[owner] ?? []).filter(item => item.url !== source.url),
      ].slice(0, 50),
    }));
  }
  function quoteWeb(owner: string, text: string, source: WebSource) {
    if (!/^https?:\/\//i.test(source.url)) return;
    setDrafts(old => ({ ...old, [owner]: (old[owner] || "") + "\n" + text }));
    recordWebSource(owner, source);
  }

  return {
    webSources,
    setWebSources,
    handoffOwner,
    sourceFocus,
    setSourceFocus,
    agentFocus,
    revealConversation,
    openSideTab,
    openAgent,
    toggleSide,
    recordWebSource,
    quoteWeb,
  };
}

export function useReceiptReconciliation(
  selectionRef: RefObject<string>,
  threadsRef: RefObject<Conversation[]>,
  setError: (value: string, owner?: string) => void,
  setGlobalError: (value: string) => void,
) {
  useEffect(() => {
    const warn = () => setGlobalError("草稿存储空间不足，请复制保存输入内容后再关闭。");
    window.addEventListener("workbench-storage-error", warn);
    const check = () =>
      reconcileReceipts()
        .then(records => {
          if (!records.length) return;
          const activeId = selectionRef.current;
          const globalNotes: string[] = [];
          for (const rec of records) {
            if (rec.conversationId && followupIds(rec.conversationId).includes(rec.id)) continue;
            if (rec.conversationId) {
              const isCurrent = rec.conversationId === activeId;
              const note = formatReceiptNote(rec, threadsRef.current, isCurrent);
              setError(note, rec.conversationId);
              if (!isCurrent) globalNotes.push(formatReceiptNote(rec, threadsRef.current, false));
            } else {
              globalNotes.push(formatReceiptNote(rec, threadsRef.current, false));
            }
          }
          if (globalNotes.length) setGlobalError(globalNotes.join("\n"));
        })
        .catch(e => setGlobalError(e instanceof Error ? e.message : String(e)));
    check();
    const timer = setInterval(check, 5000);
    return () => {
      clearInterval(timer);
      window.removeEventListener("workbench-storage-error", warn);
    };
  }, []);
}
