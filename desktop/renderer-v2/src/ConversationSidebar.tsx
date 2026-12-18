// 按项目 ID 组织会话入口，项目内保留置顶、搜索、改名与归档。
// 主要引用方包括 `AgentHome.tsx`。
import { useUiLanguage } from "./UiLanguage";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { UiIcon } from "./UiIcon";
import { useToast } from "./ui";
import { ArchiveDeleteDialog, deleteArchivedConversation } from "./ArchiveDeleteDialog";
import type { Conversation, Project } from "./generated";
import { api, loadJSON, queryString, saveJSON } from "./client";
import { copyLocationPath, revealLocation, type LocationTarget } from "./workFolders";
import { groupSidebarConversations, sidebarConversationsInScope } from "./conversationSidebarGroups";
import "./sidebar-interactions.css";

type ConversationLocationSummary = {
  conversationId: string;
  projectId?: string | null;
  sessionFolder: string;
  sessionFolderExists: boolean;
  workFolder?: string | null;
  workFolderExists: boolean;
  assetsPath: string;
  assetsExists: boolean;
  artifactCount: number;
  attachmentCount: number;
  hasAssets: boolean;
  transcriptPath: string;
  worktrees: Array<{ id: string; name: string; branch: string; path: string; active: boolean; exists: boolean }>;
  diagnosticsPath: string;
  diagnosticsExists: boolean;
};

// revision 来自列表中的组织版本，token 仅标识当前界面编辑。
type RenameDraft = { id: string; title: string; revision: number; token: number };
const scopes = [["all", "全部会话"], ["project", "仅项目会话"], ["ordinary", "仅普通会话"]] as const;
type SidebarScope = typeof scopes[number][0];
const expansionKey = "conversation-project-expansion";
const emptyProjects: readonly Project[] = [];
const rowSelector = (id: string) => '[data-conversation-id="' + CSS.escape(id) + '"]';
const projectSelector = (id: string) => '[data-project-group="' + CSS.escape(id) + '"]';
const ordinaryHeading = "#sidebar-ordinary-heading";
const projectHeading = "#sidebar-projects-heading";
const menuSelector = 'details[name="conversation-sidebar-menus"][open]';

function initialExpansion() {
  const saved = loadJSON<unknown>(expansionKey, {});
  return new Map<string, boolean>(
    saved && typeof saved === "object" && !Array.isArray(saved)
      ? Object.entries(saved).filter((entry): entry is [string, boolean] => typeof entry[1] === "boolean")
      : [],
  );
}

function threadStatus(thread: Conversation, pendingApprovalFor?: string): { state: string; text: import('./uiMessages').UiMessage } | undefined {
  const runtime = thread.runtime;
  if (thread.id === pendingApprovalFor || runtime?.state === "waiting_approval" || runtime?.state === "needs_human") return { state: "waiting", text: "待回应" };
  if (runtime?.state === "unknown") return { state: "unknown", text: "状态待核对" };
  if (runtime?.active) return { state: "running", text: "运行中" };
  if (runtime?.state === "failed") return { state: "failed", text: "运行失败" };
  if (runtime?.state === "interrupted") return { state: "stopped", text: "已停止" };
}

function StatusDot({ state, text }: { state: string; text: string }) {
  return <span className="sidebar-status-dot" data-state={state} title={text} aria-hidden="true"/>;
}

export function ConversationSidebar({
  threads, selected, onSelect, onStartNewChat, revealedChat, scopeBusy, newChatBlockedReason, seen, onChanged,
  onConversationDeleted, pendingApprovalFor,
  error, onSkills, entries, projects = emptyProjects, removedProjects = emptyProjects,
  onManageProjects, onRemoveProject, onRestoreProject, onDeleteProject, onCloseDrawer, conversationActive = true,
}: {
  threads: Conversation[];
  selected: string;
  pendingApprovalFor?: string;
  onSelect: (id: string) => void;
  onStartNewChat: (projectId: string | null) => void;
  revealedChat?: Pick<Conversation, "id" | "projectId">;
  scopeBusy: boolean;
  newChatBlockedReason: string;
  seen: Record<string, number>;
  onChanged: () => Promise<unknown>;
  onConversationDeleted?: (id: string) => void;
  error?: string;
  onSkills?: () => void;
  entries?: ReactNode;
  projects?: readonly Project[];
  removedProjects?: readonly Project[];
  onManageProjects?: () => void;
  onRemoveProject: (project: Project) => void;
  onRestoreProject: (project: Project) => Promise<void>;
  onDeleteProject: (project: Project) => void;
  onCloseDrawer?: () => void;
  conversationActive?: boolean;
}) {
  const { t, locale } = useUiLanguage();
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchProject, setSearchProject] = useState<string | null>(null);
  const [scope, setScope] = useState<SidebarScope>("all");
  const [archived, setArchived] = useState(false);
  const [onlyActive, setOnlyActive] = useState(false);
  const [removedOpen, setRemovedOpen] = useState(false);
  const [restoringProject, setRestoringProject] = useState("");
  const [restoreError, setRestoreError] = useState("");
  const [ordinaryExpanded, setOrdinaryExpanded] = useState(false);
  const [expansion, setExpansion] = useState(initialExpansion);
  const [searchCollapsed, setSearchCollapsed] = useState<Set<string>>(() => new Set());
  const [editing, setEditing] = useState<RenameDraft | null>(null);
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [deleteTarget, setDeleteTarget] = useState<Conversation>();
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState("");
  const [threadLocations, setThreadLocations] = useState<Record<string, ConversationLocationSummary>>({});
  const pendingForks=useRef(new Set<string>());
  const currentSelection=useRef(selected);
  currentSelection.current=selected;
  const searchField = useRef<HTMLInputElement>(null);
  const searchButton = useRef<HTMLButtonElement>(null);
  const searchOpener = useRef<HTMLElement | null>(null);
  const listMenu = useRef<HTMLDetailsElement>(null);
  const sidebar = useRef<HTMLElement>(null);
  const searchComposing = useRef(false);
  const renameField = useRef<HTMLInputElement>(null);
  const renameComposing = useRef(false);
  const renameDraft = useRef<RenameDraft | null>(null);
  const renameToken = useRef(0);
  const renamePending = useRef(new Set<string>());
  const contextMenuPoint = useRef<{ menu: HTMLDetailsElement; x: number; y: number } | null>(null);
  const newChatStatusId = "sidebar-new-chat-status";
  const newChatDescription = newChatBlockedReason ? newChatStatusId : undefined;
  const current = threads.find(thread => thread.id === selected);
  const query = search.trim().toLocaleLowerCase();
  const activeScope = searchProject === null ? scope : "project";
  const groups = useMemo(() => groupSidebarConversations(threads, [...projects, ...removedProjects]), [threads, projects, removedProjects]);
  const scoped = useMemo(() => {
    const isLiveThread = (thread: Conversation) => {
      const state = threadStatus(thread)?.state;
      return state === "running" || state === "waiting";
    };
    const filterActive = (rows: Conversation[]) => (onlyActive && !archived ? rows.filter(isLiveThread) : rows);
    const ordinary = activeScope === "project" ? [] : filterActive(sidebarConversationsInScope(groups.ordinary, archived, query));
    const projectSections = activeScope === "ordinary" ? [] : groups.projects
      .filter(project => searchProject === null || project.id === searchProject)
      .map(project => ({ ...project, matches: filterActive(sidebarConversationsInScope(project.rows, archived, query, project.name)) }))
      .filter(project => {
        if (project.id === searchProject) return true;
        if (project.matches.length > 0) return true;
        // 仅在日常非归档视图下保留“刚建好、尚无会话”的活跃项目；如果名下会话已全部归档，不再出现在活跃项目栏。
        if (!archived && !onlyActive && !query && project.known && !project.removed && project.rows.length === 0) return true;
        // 已移除项目仅在归档视图或显式搜索时出现，避免日常项目栏出现已移除/归档项目。
        if (project.removed && (archived || !!query) && project.known) return true;
        return false;
      });
    return { ordinary, projectSections };
  }, [activeScope, archived, onlyActive, groups, query, searchProject]);
  const limitOrdinary = scope === "all" && !archived && !onlyActive && !query && !ordinaryExpanded;
  const visibleOrdinary = limitOrdinary ? scoped.ordinary.filter((thread, index) => index < 6 || thread.id === selected) : scoped.ordinary;
  const listedProjects = scoped.projectSections.filter(project => !project.removed);
  const removedSections = (archived || !!query || searchProject !== null)
    ? scoped.projectSections.filter(project => project.removed)
    : [];
  const matchingRemoved = !!query || removedSections.some(project => project.id === searchProject);
  const showRemoved = removedOpen || matchingRemoved || archived;
  const matchCount = scoped.ordinary.length + scoped.projectSections.reduce(
    (count, project) => count + (!project.removed || showRemoved ? project.matches.length : 0), 0);
  const searchedProject = groups.projects.find(project => project.id === searchProject);

  function positionFloatingMenu(menu: HTMLDetailsElement, reclampOnly = false) {
    const panel = menu.querySelector<HTMLElement>(":scope > .sidebar-list-actions");
    if (!panel) return;
    if (!menu.open) {
      delete panel.dataset.positioned;
      return;
    }
    const margin = 8;
    const rect = panel.getBoundingClientRect();
    const panelW = rect.width || 196;
    const panelH = rect.height || 220;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    if (reclampOnly && panel.dataset.positioned === "true") {
      const curLeft = parseFloat(panel.style.left) || rect.left;
      const curTop = parseFloat(panel.style.top) || rect.top;
      panel.style.left = `${Math.round(Math.max(margin, Math.min(curLeft, vw - panelW - margin)))}px`;
      panel.style.top = `${Math.round(Math.max(margin, Math.min(curTop, vh - panelH - margin)))}px`;
      return;
    }
    const summary = menu.querySelector<HTMLElement>(":scope > summary");
    const pt = contextMenuPoint.current?.menu === menu ? contextMenuPoint.current : null;
    if (pt) contextMenuPoint.current = null;
    let left: number;
    let top: number;
    if (pt) {
      left = Math.max(margin, Math.min(pt.x + 2, vw - panelW - margin));
      top = pt.y + 2;
      if (top + panelH > vh - margin) top = Math.max(margin, pt.y - panelH - 2);
    } else if (summary) {
      const anchor = summary.getBoundingClientRect();
      const sidebarRect = sidebar.current?.getBoundingClientRect();
      const minLeft = Math.max(margin, (sidebarRect?.left ?? margin) + 8);
      const rightAligned = anchor.right - panelW;
      left = rightAligned >= minLeft ? rightAligned : anchor.left;
      left = Math.max(minLeft, Math.min(left, vw - panelW - margin));
      top = anchor.bottom + 4;
      if (top + panelH > vh - margin) top = Math.max(margin, anchor.top - panelH - 4);
    } else {
      return;
    }
    panel.style.left = `${Math.round(left)}px`;
    panel.style.top = `${Math.round(top)}px`;
    panel.dataset.positioned = "true";
  }

  useEffect(() => {
    function dismissOutside(event: Event) {
      if (!(event.target instanceof Node)) return;
      const target = event.target;
      for (const menu of sidebar.current?.querySelectorAll<HTMLDetailsElement>(menuSelector) ?? []) {
        if (!menu.contains(target)) menu.open = false;
      }
    }
    function dismissOnViewportChange(event: Event) {
      const target = event.target;
      for (const menu of sidebar.current?.querySelectorAll<HTMLDetailsElement>(menuSelector) ?? []) {
        if (target instanceof Node && menu.contains(target)) continue;
        menu.open = false;
      }
    }
    const nav = sidebar.current;
    document.addEventListener("pointerdown", dismissOutside, true);
    document.addEventListener("focusin", dismissOutside);
    window.addEventListener("resize", dismissOnViewportChange);
    nav?.addEventListener("scroll", dismissOnViewportChange, { passive: true });
    return () => {
      document.removeEventListener("pointerdown", dismissOutside, true);
      document.removeEventListener("focusin", dismissOutside);
      window.removeEventListener("resize", dismissOnViewportChange);
      nav?.removeEventListener("scroll", dismissOnViewportChange);
    };
  }, []);
  useEffect(() => {
    const openMenu = sidebar.current?.querySelector<HTMLDetailsElement>(menuSelector);
    if (!openMenu) return;
    const raf = requestAnimationFrame(() => positionFloatingMenu(openMenu, true));
    return () => cancelAnimationFrame(raf);
  }, [threadLocations]);
  useEffect(() => saveJSON(expansionKey, Object.fromEntries(expansion)), [expansion]);
  useEffect(() => {
    if (revealedChat?.id !== selected) return;
    const projectId = revealedChat.projectId;
    setArchived(false);
    setScope(previous => (projectId && previous === "ordinary") || (!projectId && previous === "project") ? "all" : previous);
    closeSearch(false);
    if (projectId) {
      rememberExpansion(projectId, true);
      if (removedProjects.some(project => project.id === projectId)) setRemovedOpen(true);
    }
  }, [revealedChat]);
  useLayoutEffect(() => {
    if (editing) renameField.current?.focus();
  }, [editing?.token]);

  function visibleElement(selector: string) {
    const element = sidebar.current?.querySelector<HTMLElement>(selector);
    return element?.getClientRects().length && !element.matches(":disabled") ? element : undefined;
  }

  function focusAfterRender(target: () => HTMLElement | null | undefined) {
    requestAnimationFrame(() => {
      if (sidebar.current?.getClientRects().length && !sidebar.current.closest("[inert]")) target()?.focus();
    });
  }

  function setRename(value: RenameDraft | null) {
    renameDraft.current = value;
    setEditing(value);
  }

  function beginRename(thread: Conversation) {
    renameComposing.current = false;
    setErrors(old => ({ ...old, [thread.id]: "" }));
    setRename({ id: thread.id, title: thread.title, revision: thread.organizationRevision || 1, token: ++renameToken.current });
  }

  function finishRename(token: number, restore = true) {
    const draft = renameDraft.current;
    if (draft?.token !== token) return;
    renameComposing.current = false;
    setRename(null);
    if (restore) focusAfterRender(() => visibleElement(rowSelector(draft.id) + " summary") ?? searchField.current ?? searchButton.current);
  }

  // 旧保存回执只能结束发起请求时的编辑。
  async function saveRename(draft: RenameDraft) {
    const owner = threads.find(thread => thread.id === draft.id);
    if (!owner || renamePending.current.has(draft.id) || (owner.organizationRevision || 1) !== draft.revision || !draft.title.trim()) return;
    renamePending.current.add(draft.id);
    setBusy(old => ({ ...old, [draft.id]: true }));
    try {
      await api("/api/v2/conversations/threads/" + queryString(draft.id) + "/organization", { title: draft.title, expectedRevision: draft.revision });
      await onChanged();
      setErrors(old => ({ ...old, [draft.id]: "" }));
      if (renameDraft.current?.token === draft.token) {
        const restore = document.activeElement === document.body || !!renameField.current?.closest("form")?.contains(document.activeElement);
        finishRename(draft.token, restore);
      }
    } catch (failure) {
      setErrors(old => ({ ...old, [draft.id]: (failure as Error).message }));
      await onChanged().catch(() => {});
    } finally {
      renamePending.current.delete(draft.id);
      setBusy(old => ({ ...old, [draft.id]: false }));
    }
  }

  function updateSearch(value: string) {
    setSearch(value);
    setSearchCollapsed(new Set());
  }

  function openSearch(opener: HTMLElement, projectId: string | null = null) {
    searchOpener.current = opener;
    if (!searchOpen || searchProject !== projectId) updateSearch("");
    setSearchProject(projectId);
    setSearchOpen(true);
    focusAfterRender(() => searchField.current);
  }

  function closeSearch(restore = true) {
    const opener = searchOpener.current;
    searchOpener.current = null;
    searchComposing.current = false;
    setSearchOpen(false);
    setSearchProject(null);
    updateSearch("");
    if (restore) focusAfterRender(() => opener?.getClientRects().length ? opener : searchButton.current);
  }

  function projectExpanded(id: string) {
    return query ? !searchCollapsed.has(id) : (expansion.get(id) ?? (current?.projectId === id));
  }

  function rememberExpansion(id: string, expanded: boolean) {
    setExpansion(old => new Map(old).set(id, expanded));
  }

  function toggleProject(id: string) {
    const expanded = projectExpanded(id);
    if (query) {
      setSearchCollapsed(old => {
        const next = new Set(old);
        if (expanded) next.add(id);
        else next.delete(id);
        return next;
      });
    } else {
      rememberExpansion(id, !expanded);
    }
  }

  function closeMenu(menu: HTMLDetailsElement | null, restore = true) {
    if (!menu) return;
    menu.open = false;
    const summary = menu.querySelector<HTMLElement>("summary");
    if (restore) summary?.focus();
    return summary;
  }

  function locateCurrent() {
    if (!current) return;
    closeMenu(listMenu.current, false);
    closeSearch(false);
    setScope("all");
    setArchived(!!current.archived);
    if (current.projectId) {
      rememberExpansion(current.projectId, true);
      if (removedProjects.some(project => project.id === current.projectId)) setRemovedOpen(true);
    }
    focusAfterRender(() => visibleElement(rowSelector(current.id) + " > button") ?? searchButton.current);
  }

  async function fork(thread:Conversation, button:HTMLButtonElement) {
    if(busy[thread.id]||pendingForks.current.has(thread.id))return;
    pendingForks.current.add(thread.id);
    const startedFrom=currentSelection.current;
    closeMenu(button.closest("details"),false);
    setBusy(old=>({...old,[thread.id]:true}));
    try {
      const child=await api<Conversation>("/api/v2/conversations/threads/"+queryString(thread.id)+"/fork",{});
      await onChanged();
      if(currentSelection.current===startedFrom)onSelect(child.id);
    } catch(error) {
      setErrors(old=>({...old,[thread.id]:(error as Error).message}));
    } finally {pendingForks.current.delete(thread.id);setBusy(old=>({...old,[thread.id]:false}));}
  }

  async function change(thread: Conversation, patch: Record<string, unknown>, button: HTMLButtonElement, archive = false) {
    if (busy[thread.id]) return;
    const trigger = closeMenu(button.closest("details"));
    const row = trigger?.closest<HTMLElement>("[data-conversation-id]");
    const adjacent = [row?.nextElementSibling, row?.previousElementSibling]
      .map(element => element?.getAttribute("data-conversation-id"))
      .filter((id): id is string => !!id);
    const wasSelected = thread.id === currentSelection.current;
    setBusy(old => ({ ...old, [thread.id]: true }));
    try {
      await api("/api/v2/conversations/threads/" + queryString(thread.id) + (archive ? "/archive" : "/organization"),
        archive ? patch : { ...patch, expectedRevision: thread.organizationRevision || 1 });
      await onChanged();
      setErrors(old => ({ ...old, [thread.id]: "" }));
      if (archive && patch.archived === true) {
        const threadTitle = thread.title || t("未命名会话");
        toast({
          id: `archive:${thread.id}`,
          title: t("已归档「{title}」", { title: threadTitle }),
          tone: "info",
          durationMs: 5000,
          action: {
            label: t("撤销"),
            onClick: async () => {
              await api("/api/v2/conversations/threads/" + queryString(thread.id) + "/archive", { archived: false });
              await onChanged();
              if (wasSelected) onSelect(thread.id);
              toast({ title: t("已恢复「{title}」", { title: threadTitle }), tone: "success", durationMs: 2600 });
            },
          },
        });
      } else if (archive && patch.archived === false) {
        toast({
          id: `restore:${thread.id}`,
          title: t("已恢复「{title}」", { title: thread.title || t("未命名会话") }),
          tone: "success",
          durationMs: 2600,
        });
      }
      // 归档当前正在查看的会话后，自动切回 Home / 新聊天引导页，避免停留在已禁用的归档页。
      if (archive && patch.archived === true && wasSelected) {
        onStartNewChat(null);
        return;
      }
      focusAfterRender(() => {
        if (document.activeElement !== trigger && document.activeElement !== document.body) return;
        return visibleElement(rowSelector(thread.id) + " summary")
          ?? adjacent.map(id => visibleElement(rowSelector(id) + " > button")).find(Boolean)
          ?? visibleElement(thread.projectId ? projectSelector(thread.projectId) + " .sidebar-project-toggle" : ordinaryHeading)
          ?? visibleElement(projectHeading)
          ?? searchButton.current;
      });
    } catch (failure) {
      setErrors(old => ({ ...old, [thread.id]: (failure as Error).message }));
      await onChanged().catch(() => {});
    } finally {
      setBusy(old => ({ ...old, [thread.id]: false }));
    }
  }

  async function confirmDeleteArchived() {
    const target = deleteTarget;
    if (!target || deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError("");
    setBusy(old => ({ ...old, [target.id]: true }));
    try {
      await deleteArchivedConversation(target, queryClient, onConversationDeleted);
      await onChanged();
      setErrors(old => ({ ...old, [target.id]: "" }));
      setDeleteTarget(undefined);
      const threadTitle = target.title || t("未命名会话");
      toast({
        id: `delete-archive:${target.id}`,
        title: t("已永久删除「{title}」", { title: threadTitle }),
        tone: "success",
        durationMs: 3000,
      });
    } catch (failure) {
      setDeleteError(failure instanceof Error ? failure.message : String(failure));
      await onChanged().catch(() => {});
    } finally {
      setDeleteBusy(false);
      setBusy(old => ({ ...old, [target.id]: false }));
    }
  }

  async function restoreProject(project: Project) {
    if (restoringProject) return;
    setRestoringProject(project.id);
    setRestoreError("");
    try {
      await onRestoreProject(project);
      focusAfterRender(() => document.activeElement === document.body
        ? visibleElement(projectSelector(project.id) + " .sidebar-project-toggle")
        : undefined);
    } catch (failure) {
      setRestoreError((failure as Error).message);
    } finally {
      setRestoringProject("");
    }
  }

  function chooseScope(value: SidebarScope) {
    setScope(value);
    setSearchProject(null);
    setSearchCollapsed(new Set());
  }

  function handleEscape(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing || event.keyCode === 229 ||
      searchComposing.current || renameComposing.current) return;
    const menu = event.currentTarget.querySelector<HTMLDetailsElement>(menuSelector);
    if (menu) closeMenu(menu);
    else if (searchOpen) closeSearch();
    else return;
    event.preventDefault();
    event.stopPropagation();
  }

  function openContextMenu(menu: HTMLDetailsElement | null, point?: { x: number; y: number }) {
    if (!menu) return;
    for (const open of sidebar.current?.querySelectorAll<HTMLDetailsElement>(menuSelector) ?? []) {
      if (open !== menu) open.open = false;
    }
    contextMenuPoint.current = point ? { menu, x: point.x, y: point.y } : null;
    if (menu.open) {
      positionFloatingMenu(menu);
    } else {
      menu.open = true;
    }
  }

  async function loadConversationLocations(conversationId: string) {
    try {
      const info = await api<ConversationLocationSummary>(
        `/api/v2/conversations/threads/${encodeURIComponent(conversationId)}/locations`,
      );
      setThreadLocations(prev => ({ ...prev, [conversationId]: info }));
    } catch {
      // Menu items still work via backend resolve even if summary prefetch fails.
    }
  }

  async function openLocation(
    selection: { target: LocationTarget; projectId?: string; conversationId?: string; worktreeId?: string },
    trigger?: HTMLElement | null,
  ) {
    if (trigger) closeMenu(trigger.closest("details"), false);
    try {
      await revealLocation(selection);
    } catch (err) {
      toast({ title: (err as Error).message || t("无法打开目标位置"), tone: "danger", durationMs: 3600 });
    }
  }

  async function copyPath(
    selection: { target: LocationTarget; projectId?: string; conversationId?: string },
    trigger?: HTMLElement | null,
  ) {
    if (trigger) closeMenu(trigger.closest("details"), false);
    try {
      await copyLocationPath(selection);
      toast({ title: t("已复制路径"), tone: "info", durationMs: 2200 });
    } catch (err) {
      toast({ title: (err as Error).message || t("无法打开目标位置"), tone: "danger", durationMs: 3600 });
    }
  }

  function renderRow(thread: Conversation) {
    const runtime = threadStatus(thread, pendingApprovalFor);
    const lastSeen = seen[thread.id] || 0;
    const cursor = thread.eventCursor ?? 0;
    const record = thread.eventCursor === null || cursor < lastSeen ? { state: "unknown", text: "记录待核对" as const }
      : cursor > lastSeen ? { state: "unread", text: "有新进展" as const } : undefined;
    const dot = runtime ?? record;
    const status = [runtime && t(runtime.text), record && t(record.text), thread.pinned && t("已置顶")].filter(Boolean).join(locale === "en" ? ", " : "，");
    const statusId = status ? "sidebar-thread-status-" + encodeURIComponent(thread.id) : undefined;
    const archivedThread = !!thread.archived;
    const loc = threadLocations[thread.id];
    const activeWorktree = loc?.worktrees.find(w => w.active && w.exists) ?? loc?.worktrees.find(w => w.exists);
    const assetTotal = (loc?.artifactCount ?? 0) + (loc?.attachmentCount ?? 0);
    return <li key={thread.id} className="conversation-row" data-conversation-id={thread.id} data-pinned={thread.pinned || undefined}
      onContextMenu={event => {
        if (thread.subtaskOf) return;
        event.preventDefault();
        openContextMenu(
          event.currentTarget.querySelector<HTMLDetailsElement>(":scope > details.conversation-menu"),
          { x: event.clientX, y: event.clientY },
        );
      }}>
      <button type="button" disabled={scopeBusy} aria-current={conversationActive && selected === thread.id ? "page" : undefined} aria-describedby={statusId} onClick={() => onSelect(thread.id)}>
        <span className="sidebar-conversation-title" title={thread.title}>{thread.title}</span>
        {thread.deletionPending && <span className="sidebar-archive-pending" title={t("删除尚未完成")}>{t("删除未完成")}</span>}
        {thread.scheduledPlanId && <span className="sidebar-schedule-badge" title={t("定时任务")}><UiIcon name="calendar"/>{t("定时任务")}</span>}
        {dot && <StatusDot state={dot.state} text={status}/>}
      </button>
      {statusId && <span id={statusId} hidden>{status}</span>}
      {!thread.subtaskOf && <details className="conversation-menu" name="conversation-sidebar-menus"
        onToggle={event => {
          positionFloatingMenu(event.currentTarget);
          if (event.currentTarget.open) void loadConversationLocations(thread.id);
        }}>
        <summary className="sidebar-quiet-action" aria-label={t("管理会话 {name}",{name:thread.title})} title={t("管理会话")}><UiIcon name="more"/></summary>
        <div className="sidebar-list-actions">
          <button type="button" disabled={busy[thread.id]} onClick={event => void change(thread, { pinned: !thread.pinned }, event.currentTarget)}>
            {thread.pinned ? t("取消置顶") : t("置顶")}
          </button>
          <button type="button" disabled={busy[thread.id]} onClick={event => { closeMenu(event.currentTarget.closest("details"), false); beginRename(thread); }}>
            {t("重命名")}
          </button>
          {!archivedThread&&!thread.readonlyEvidence&&<button type="button" disabled={busy[thread.id]||scopeBusy}
            onClick={e=>void fork(thread,e.currentTarget)}>{t("从此会话分支")}</button>}
          {(!archivedThread || !thread.deletionPending) && (
            <button type="button" disabled={busy[thread.id] || !!thread.runtime?.active}
              onClick={event => void change(thread, { archived: !archivedThread }, event.currentTarget, true)}
              title={t("归档保留历史和草稿；运行中不可归档，已有子任务和调试按原生命周期结束")}>
              {archivedThread ? t("恢复对话") : t("归档")}
            </button>
          )}
          <div className="sidebar-menu-sep" role="separator" />
          <button type="button" onClick={event => void openLocation({ target: "conversation-folder", conversationId: thread.id }, event.currentTarget)}>
            {t("打开会话文件夹")}
          </button>
          {loc?.workFolderExists && (
            <button type="button" title={loc.workFolder || undefined}
              onClick={event => void openLocation({ target: "conversation-work-folder", conversationId: thread.id }, event.currentTarget)}>
              {t("打开会话工作文件夹")}
            </button>
          )}
          {activeWorktree && (
            <button type="button" title={activeWorktree.branch ? `${activeWorktree.branch} · ${activeWorktree.path}` : activeWorktree.path}
              onClick={event => void openLocation({ target: "conversation-worktree", conversationId: thread.id, worktreeId: activeWorktree.id }, event.currentTarget)}>
              {t("打开当前工作树")}
            </button>
          )}
          <button type="button" onClick={event => void openLocation({ target: "conversation-assets", conversationId: thread.id }, event.currentTarget)}>
            {assetTotal > 0 ? `${t("打开会话产物与附件")} (${assetTotal})` : t("打开会话产物与附件")}
          </button>
          <button type="button" onClick={event => void openLocation({ target: "conversation-transcript", conversationId: thread.id }, event.currentTarget)}>
            {t("打开会话记录")}
          </button>
          <button type="button" onClick={event => void openLocation({ target: "conversation-diagnostics", conversationId: thread.id }, event.currentTarget)}>
            {t("打开底层运行日志")}
          </button>
          {(archivedThread || !!thread.scheduledPlanId) && <>
            <div className="sidebar-menu-sep" role="separator" />
            <button
              type="button"
              className="sidebar-action-danger"
              disabled={busy[thread.id] || !!thread.runtime?.active}
              title={
                thread.runtime?.active
                  ? t("这条会话仍有运行或待处理任务，无法删除")
                  : thread.scheduledPlanId
                    ? t("永久删除对应的定时计划与这条定时会话")
                    : t("永久删除这条已归档会话")
              }
              onClick={event => {
                closeMenu(event.currentTarget.closest("details"), false);
                setDeleteError("");
                setDeleteTarget(thread);
              }}
            >
              {thread.scheduledPlanId
                ? t("删除定时任务与会话…")
                : thread.deletionPending
                  ? t("重试删除")
                  : t("永久删除…")}
            </button>
          </>}
        </div>
      </details>}
      {editing?.id === thread.id && <form className="conversation-rename" aria-label={t("重命名会话")}
        onSubmit={event => { event.preventDefault(); const draft = renameDraft.current; if (draft && !renameComposing.current) void saveRename(draft); }}
        onCompositionStart={() => { renameComposing.current = true; }} onCompositionEnd={() => { renameComposing.current = false; }}
        onKeyDown={event => {
          if (event.key !== "Escape" && event.key !== "Enter") return;
          if (event.nativeEvent.isComposing || event.keyCode === 229 || renameComposing.current) {
            event.preventDefault(); event.stopPropagation(); return;
          }
          if (event.key === "Escape") {
            event.preventDefault(); event.stopPropagation();
            if (!busy[thread.id]) finishRename(editing.token);
          }
        }}>
        <input ref={renameField} aria-label={t("会话新名称")} value={editing.title} disabled={busy[thread.id]} maxLength={100} required
          onChange={event => { const draft = renameDraft.current; if (draft?.id === thread.id) setRename({ ...draft, title: event.target.value }); }}/>
        {editing.revision !== (thread.organizationRevision || 1) && <p role="alert">名称已更新，未保存的文字已保留。请重新载入后核对。</p>}
        <button disabled={busy[thread.id] || !editing.title.trim() || editing.revision !== (thread.organizationRevision || 1)}>{t("保存名称")}</button>
        {editing.revision !== (thread.organizationRevision || 1) && <button type="button" disabled={busy[thread.id] || renamePending.current.has(thread.id)}
          onClick={() => beginRename(thread)}>重新载入名称</button>}
        <button type="button" disabled={busy[thread.id]} onClick={() => finishRename(editing.token)}>{t("取消")}</button>
      </form>}
      {errors[thread.id] && <p role="alert">{errors[thread.id]}</p>}
    </li>;
  }

  function renderProject(project: typeof scoped.projectSections[number]) {
    const expanded = projectExpanded(project.id);
    const record = (project.removed ? removedProjects : projects).find(item => item.id === project.id);
    const listId = "sidebar-project-" + encodeURIComponent(project.id);
    const hasCurrent = conversationActive && !expanded && project.matches.some(thread => thread.id === selected);
    const hasWaiting = !expanded && project.matches.some(thread => threadStatus(thread, pendingApprovalFor)?.state === "waiting");
    const indicators = hasCurrent || hasWaiting ? listId + "-state" : undefined;
    const projectSourcePath = record?.folderResourceId
      ? record.resources?.[record.folderResourceId]?.path
      : Object.values(record?.resources ?? {}).find(res => res.kind === "code" && res.path)?.path;
    return <section key={project.id} className="sidebar-project-group" data-project-group={project.id} aria-label={project.label}>
      <div className="sidebar-project-heading"
        onContextMenu={event => {
          event.preventDefault();
          openContextMenu(
            event.currentTarget.querySelector<HTMLDetailsElement>(":scope > details.sidebar-project-menu"),
            { x: event.clientX, y: event.clientY },
          );
        }}>
        <h3>
          <button type="button" className="sidebar-project-toggle" aria-label={project.label} aria-expanded={expanded} aria-controls={listId}
            aria-describedby={indicators} data-contains-current={hasCurrent || undefined} title={projectSourcePath ? `${project.label}\n${projectSourcePath}` : project.label} onClick={() => toggleProject(project.id)}>
            <UiIcon name={expanded ? "folder-open" : "folder"}/>
            <span className="sidebar-project-name">{project.name}</span>
            {hasWaiting && <StatusDot state="waiting" text={t("项目内有会话待回应")}/>}
          </button>
        </h3>
        {!archived && project.known && !project.removed && (
          <button
            type="button"
            className="sidebar-icon sidebar-quiet-action sidebar-project-quick-new"
            aria-label={t("在项目 {name} 新建聊天", {name: project.label})}
            title={newChatBlockedReason || t("打开预选此项目的新聊天设置")}
            disabled={!!newChatBlockedReason}
            aria-describedby={newChatDescription}
            onClick={() => onStartNewChat(project.id)}
          >
            <UiIcon name="plus" size="sm" />
          </button>
        )}
        <details className="sidebar-project-menu" name="conversation-sidebar-menus"
          onToggle={event => positionFloatingMenu(event.currentTarget)}>
          <summary className="sidebar-quiet-action" aria-label={t("项目操作 {name}", {name: project.label})} title={t("项目操作")}><UiIcon name="more"/></summary>
          <div className="sidebar-list-actions">
            <button type="button" aria-label={t("搜索项目 {name}", {name: project.label})} onClick={event => {
              const trigger = closeMenu(event.currentTarget.closest("details"), false);
              if (trigger) openSearch(trigger, project.id);
            }}>{t("搜索会话")}</button>
            {!archived && project.known && !project.removed && <button type="button" aria-label={t("在项目 {name} 新建聊天", {name: project.label})}
              title={newChatBlockedReason || t("打开预选此项目的新聊天设置")} disabled={!!newChatBlockedReason} aria-describedby={newChatDescription}
              onClick={event => {
                closeMenu(event.currentTarget.closest("details"), false);
                onStartNewChat(project.id);
              }}>{t("新建聊天")}</button>}
            {record && <>
              <div className="sidebar-menu-sep" role="separator" />
              {projectSourcePath && <>
                <button type="button" title={projectSourcePath} onClick={event => void openLocation({ target: "project-source", projectId: project.id }, event.currentTarget)}>
                  {t("打开项目文件夹")}
                </button>
                <button type="button" title={projectSourcePath} onClick={event => void copyPath({ target: "project-source", projectId: project.id }, event.currentTarget)}>
                  {t("复制路径")}
                </button>
              </>}
              <button type="button" onClick={event => void openLocation({ target: "project-sessions", projectId: project.id }, event.currentTarget)}>
                {t("打开项目会话目录")}
              </button>
              <div className="sidebar-menu-sep" role="separator" />
            </>}
            {record && (project.removed
              ? <>
                  <button type="button" disabled={!!restoringProject} onClick={event => {
                    closeMenu(event.currentTarget.closest("details"));
                    void restoreProject(record);
                  }}>{t("恢复项目")}</button>
                  <div className="sidebar-menu-sep" role="separator" />
                  <button type="button" className="sidebar-action-danger" disabled={!!restoringProject} onClick={event => {
                    closeMenu(event.currentTarget.closest("details"), false);
                    onDeleteProject(record);
                  }}>{t("彻底删除项目…")}</button>
                </>
              : <button type="button" onClick={event => {
                  closeMenu(event.currentTarget.closest("details"));
                  onRemoveProject(record);
                }}>{t("从 Modot 移除项目")}</button>)}
          </div>
        </details>
      </div>
      {indicators && <span id={indicators} hidden>{[hasCurrent && "含当前会话", hasWaiting && "有会话待回应"].filter(Boolean).join("，")}</span>}
      <div className="sidebar-project-content" id={listId} hidden={!expanded}>
        {expanded && (project.matches.length ? <ul className="sidebar-conversation-rows">
          {project.matches.map(renderRow)}
        </ul> : <p className="sidebar-section-empty">{query ? t("没有匹配的会话") : t("暂无会话")}</p>)}
      </div>
    </section>;
  }

  return <nav ref={sidebar} className="col agent-sidebar-list" aria-label={t("会话侧栏")} onKeyDown={handleEscape}>
    <header className="sidebar-controls">
      <div className="sidebar-header">
        <strong className="sidebar-brand">Modot</strong>
        <button ref={searchButton} type="button" className="sidebar-icon" title={t("搜索会话")} aria-label={t("搜索会话")}
          aria-expanded={searchOpen && !searchProject} aria-controls={searchOpen ? "sidebar-search-panel" : undefined}
          onClick={event => searchOpen && !searchProject ? closeSearch() : openSearch(event.currentTarget)}><UiIcon name="search"/></button>
        <details className="sidebar-list-menu" ref={listMenu} name="conversation-sidebar-menus"
          onToggle={event => positionFloatingMenu(event.currentTarget)}>
          <summary title={t("会话列表选项")} aria-label={t("会话列表选项")}><UiIcon name="more"/></summary>
          <div className="sidebar-list-actions">
            <button type="button" onClick={locateCurrent} disabled={!current}>{t("定位当前会话")}</button>
            <button type="button" className="archive-filter" aria-pressed={archived} onClick={() => {
              setArchived(!archived);
              setOnlyActive(false);
              setSearchCollapsed(new Set());
              closeMenu(listMenu.current);
            }}>{archived ? t("返回对话") : t("显示归档")}</button>
            <fieldset className="sidebar-conversation-scopes">
              <legend>{t("会话范围")}</legend>
              {scopes.map(([key, label]) => <label key={key}>
                <input type="radio" name="conversation-sidebar-scope" value={key} checked={activeScope === key}
                  onChange={() => chooseScope(key)}
                  onClick={event => { if (event.detail > 0) closeMenu(listMenu.current); }}
                  onKeyDown={event => {
                    if (event.nativeEvent.isComposing || !["Enter", " "].includes(event.key)) return;
                    event.preventDefault();
                    chooseScope(key);
                    closeMenu(listMenu.current);
                  }}/>{t(label)}
              </label>)}
            </fieldset>
          </div>
        </details>
        {onCloseDrawer && <button type="button" className="sidebar-icon sidebar-drawer-close" aria-label={t("关闭会话侧栏")} title={t("关闭会话侧栏")}
          onClick={onCloseDrawer}><UiIcon name="close"/></button>}
      </div>
      {searchOpen && <div id="sidebar-search-panel">
        {searchProject && <p className="sidebar-search-scope" title={searchedProject?.label}>项目内搜索 · {searchedProject?.name ?? "项目名称待核对"}</p>}
        <div className="ssearch conversation-search">
          <input ref={searchField} id="sessq" aria-label={t("搜索对话")} value={search} onChange={event => updateSearch(event.target.value)}
            onCompositionStart={() => { searchComposing.current = true; }} onCompositionEnd={() => { searchComposing.current = false; }}
            placeholder={searchProject ? t("搜索项目会话") : t("搜索会话")}/>
          {search && <button type="button" aria-label={t("清除搜索条件")} title={t("清除搜索条件")} onClick={() => {
            updateSearch(""); searchField.current?.focus();
          }}><UiIcon name="reload"/></button>}
          <button type="button" aria-label={t("关闭搜索")} title={t("关闭搜索")} onClick={() => closeSearch()}><UiIcon name="close"/></button>
        </div>
        <p className="sidebar-search-feedback" role="status" aria-atomic="true">
          {matchCount ? (archived ? "已归档 · " : "") + matchCount + " 个结果" : "没有匹配的会话。"}
        </p>
      </div>}
    </header>
    <button id="newchat" className="sitem" type="button" title={newChatBlockedReason || t("设置新聊天的归属和草稿")}
      aria-current={conversationActive && !selected ? "page" : undefined} disabled={!!newChatBlockedReason} aria-describedby={newChatDescription} onClick={()=>onStartNewChat(null)}>
      <UiIcon name="compose"/><span>{t("新聊天")}</span>
    </button>
    <div className="sidebar-filter-strip" role="group" aria-label={t("筛选会话状态")}>
      <button type="button" aria-pressed={!archived && !onlyActive} onClick={() => { setArchived(false); setOnlyActive(false); setSearchCollapsed(new Set()); }}>{t("全部")}</button>
      <button type="button" aria-pressed={!archived && onlyActive} onClick={() => { setArchived(false); setOnlyActive(true); setSearchCollapsed(new Set()); }}>{t("进行中")}</button>
      <button type="button" aria-pressed={archived} onClick={() => { setArchived(true); setOnlyActive(false); setSearchCollapsed(new Set()); }}>{t("已归档")}</button>
    </div>
    <p id={newChatStatusId} className="sidebar-new-chat-status" role="status">{newChatBlockedReason}</p>
    {entries}
    {onSkills && <button id="openskills" className="sitem" type="button" onClick={onSkills}>{t("装了什么")}</button>}
    {archived && <small className="sidebar-archive-state">{!query && !matchCount && !error ? "暂无已归档的会话" : t("已归档的会话")}</small>}

    {activeScope !== "ordinary" && <section className="conversation-group" data-conversation-section="projects" aria-labelledby="sidebar-projects-heading">
      <div className="sidebar-section-heading">
        <h2 id="sidebar-projects-heading" tabIndex={-1}>{t("项目")}</h2>
        {onManageProjects && !archived && <button id="addproj" className="sidebar-icon" type="button" aria-label={t("新建项目")} title={t("新建项目")} disabled={scopeBusy || !!newChatBlockedReason}
          onClick={onManageProjects}><UiIcon name="plus"/></button>}
      </div>
      {listedProjects.map(renderProject)}
      {removedSections.length > 0 && <div className="sidebar-removed-projects">
        <button type="button" className="sidebar-show-ordinary" aria-expanded={showRemoved} aria-controls="sidebar-removed-projects"
          disabled={matchingRemoved} onClick={() => setRemovedOpen(!removedOpen)}>{t("已移除的项目")}</button>
        <div id="sidebar-removed-projects" hidden={!showRemoved}>{showRemoved && removedSections.map(renderProject)}</div>
      </div>}
      {!listedProjects.length && !removedSections.length && <p className="sidebar-section-empty">{query ? t("没有匹配的项目会话") : onlyActive && !archived ? t("没有运行中或待回应的会话") : t("暂无项目会话")}</p>}
    </section>}
    {activeScope !== "project" && <section className="conversation-group" data-conversation-section="ordinary" aria-labelledby="sidebar-ordinary-heading">
      <h2 id="sidebar-ordinary-heading" tabIndex={-1}>{t("普通会话")}</h2>
      {visibleOrdinary.length ? <ul className="sidebar-conversation-rows" id="sidebar-ordinary-rows">
        {visibleOrdinary.map(renderRow)}
      </ul> : <p className="sidebar-section-empty">{onlyActive && !archived ? t("没有运行中或待回应的会话") : t("暂无普通会话")}</p>}
      {scope === "all" && !archived && !query && scoped.ordinary.length > 6 &&
        <button type="button" className="sidebar-show-ordinary" aria-expanded={ordinaryExpanded} aria-controls="sidebar-ordinary-rows"
          onClick={() => setOrdinaryExpanded(!ordinaryExpanded)}>{ordinaryExpanded ? t("收起普通会话") : t("查看全部普通会话")}</button>}
    </section>}
    {restoreError && <p role="alert">{restoreError}</p>}
    {error && <p role="alert">{error}</p>}
    <ArchiveDeleteDialog
      target={deleteTarget}
      busy={deleteBusy}
      error={deleteError}
      onCancel={() => { if (!deleteBusy) { setDeleteTarget(undefined); setDeleteError(""); } }}
      onConfirm={() => void confirmDeleteArchived()}
    />
  </nav>;
}
