// 按项目 ID 组织会话入口，项目内保留置顶、搜索、改名与归档。
import { useUiLanguage } from "./UiLanguage";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import { UiIcon } from "./UiIcon";
import { useToast } from "./ui";
import { ArchiveDeleteDialog, deleteArchivedConversation, isScheduleActiveRunError } from "./ArchiveDeleteDialog";
import type { Conversation, EngineBinding, Project } from "./generated";
import { api, loadJSON, queryString, saveJSON } from "./client";
import { copyLocationPath, revealLocation, type LocationTarget } from "./workFolders";
import {
  buildSupervisionTree,
  collectSubtreeRows,
  countSubtreeDescendants,
  filterSupervisionTree,
  formatSidebarThreadTitle,
  groupSidebarByEngine,
  groupSidebarConversations,
  parentConversationId,
} from "./conversationSidebarGroups";
import {
  cliEngineQuotaQueryKey,
  engineBadgeMeta,
  engineSupportsQuota,
  fetchCliEngineQuota,
  launchCliOfficialAuth,
  releaseWarmPool,
  resolveCliModelEffortMeta,
  scheduleCliAuthRefreshOnFocus,
  sortCliEnginesForDisplay,
  useCliEngines,
  useWarmPoolStatus,
  type CliEngineQuotaResponse,
  type CliQuotaInfo,
} from "./cliEnginesApi";
import { formatCompactQuotaPill, LocalSessionsAttachDialog } from "./CliEnginesSettings";
import { TeamCockpitDialog } from "./TeamCockpitDialog";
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
type SidebarGroupMode = "project" | "engine";
type SidebarDensity = "dual" | "compact";
const expansionKey = "conversation-project-expansion";
export const SIDEBAR_GROUP_MODE_KEY = "conversation-sidebar-group-mode";
export const SIDEBAR_DENSITY_KEY = "conversation-sidebar-density";
export const SIDEBAR_PREFS_EVENT = "modot:sidebar-prefs-changed";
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
  const scheduledWaitingCleared = Boolean(
    thread.scheduledPlanId &&
    thread.scheduledWaiting === null &&
    !runtime?.active &&
    thread.id !== pendingApprovalFor,
  );
  if (
    thread.id === pendingApprovalFor ||
    Boolean(thread.scheduledWaiting) ||
    (!scheduledWaitingCleared && (
      runtime?.state === "waiting_approval" ||
      runtime?.state === "needs_human" ||
      runtime?.state === "waiting_human"
    ))
  ) {
    return { state: "waiting", text: "待回应" };
  }
  if (thread.supervisorPaused || runtime?.state === "paused") return { state: "paused", text: "已暂停" };
  if (runtime?.state === "unknown") return { state: "unknown", text: "状态待核对" };
  if (runtime?.active) return { state: "running", text: "运行中" };
  if (runtime?.state === "failed" || runtime?.state === "error" || runtime?.state === "stuck") return { state: "failed", text: "运行失败" };
  if (runtime?.state === "interrupted") return { state: "stopped", text: "已停止" };
}

function StatusDot({ state, text }: { state: string; text: string }) {
  return <span className="sidebar-status-dot" data-state={state} title={text} aria-hidden="true"/>;
}

export function ConversationSidebar({
  threads, selected, onSelect, onStartNewChat, onStartNewChatWithEngine, onOpenEngineSettings, revealedChat, scopeBusy, newChatBlockedReason, seen, onChanged,
  onConversationDeleted, pendingApprovalFor,
  error, onSkills, entries, projects = emptyProjects, removedProjects = emptyProjects,
  onManageProjects, onRemoveProject, onRestoreProject, onDeleteProject, onCloseDrawer, conversationActive = true,
}: {
  threads: Conversation[];
  selected: string;
  pendingApprovalFor?: string;
  onSelect: (id: string) => void;
  onStartNewChat: (projectId: string | null) => void;
  onStartNewChatWithEngine?: (binding: EngineBinding, projectId?: string | null) => void;
  onOpenEngineSettings?: () => void;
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
  const [groupMode, setGroupMode] = useState<SidebarGroupMode>(() => {
    const saved = loadJSON<string>(SIDEBAR_GROUP_MODE_KEY, "project");
    return saved === "engine" ? "engine" : "project";
  });
  const [rowDensity, setRowDensity] = useState<SidebarDensity>(() => {
    const saved = loadJSON<string>(SIDEBAR_DENSITY_KEY, "dual");
    return saved === "compact" ? "compact" : "dual";
  });
  // 用户手动展开/收起过的总控会话；未操作过的按「有运行中/待审批/当前选中子任务才展开」的默认策略。
  const [parentExpansion, setParentExpansion] = useState<Map<string, boolean>>(() => new Map());
  const [engineBarOpen, setEngineBarOpen] = useState(false);
  const [engineSearch, setEngineSearch] = useState("");
  const [enginePopoverStyle, setEnginePopoverStyle] = useState<CSSProperties>({});
  const engineToggleRef = useRef<HTMLButtonElement>(null);
  const enginePopoverRef = useRef<HTMLDivElement>(null);
  const [cockpitOpen, setCockpitOpen] = useState(false);
  const [cockpitTab, setCockpitTab] = useState<"teams" | "warm">("teams");
  const [coolingWarm, setCoolingWarm] = useState(false);
  const [attachModal, setAttachModal] = useState<{ id: string; name: string } | null>(null);
  const cliEngines = useCliEngines(true);
  const warmPool = useWarmPoolStatus(true);
  const sortedCliEngines = useMemo(
    () => sortCliEnginesForDisplay(cliEngines.data?.engines ?? []),
    [cliEngines.data?.engines],
  );
  const installedCliEngines = useMemo(
    () => sortedCliEngines.filter(e => e.installed),
    [sortedCliEngines],
  );
  const installedEngines = useMemo(
    () => sortedCliEngines.filter(e => e.enabled && e.installed),
    [sortedCliEngines],
  );
  const quotaTargetCliEngines = useMemo(
    () => installedCliEngines.filter(engineSupportsQuota),
    [installedCliEngines],
  );
  const cliQuotaQueries = useQueries({
    queries: quotaTargetCliEngines.map(eng => ({
      queryKey: cliEngineQuotaQueryKey(eng.id),
      queryFn: () => fetchCliEngineQuota(eng.id, false),
      enabled: engineBarOpen,
      staleTime: 120_000,
      gcTime: 10 * 60_000,
      refetchOnWindowFocus: false,
      refetchInterval: (q: { state: { data?: CliEngineQuotaResponse } }) =>
        engineBarOpen && q.state.data?.refreshing ? 2500 : false,
    })),
  });
  const quotaByEngine = useMemo(() => {
    const map = new Map<string, CliQuotaInfo | undefined>();
    quotaTargetCliEngines.forEach((eng, idx) => {
      const quota = cliQuotaQueries[idx]?.data?.quota;
      if (quota) map.set(eng.id, quota);
    });
    return map;
  }, [quotaTargetCliEngines, cliQuotaQueries]);

  const updateEnginePopoverPosition = useCallback(() => {
    const btn = engineToggleRef.current;
    if (!btn) return;
    const rect = btn.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 10;
    const gap = 8;
    let maxRight = vw - margin;
    const rightPane = document.querySelector<HTMLElement>(".side-tabs-pane:not([hidden]), .browser-pane:not([hidden])");
    if (rightPane) {
      const pr = rightPane.getBoundingClientRect();
      if (pr.width > 40 && pr.left > margin + 220 && rect.left < pr.left) {
        maxRight = Math.min(maxRight, pr.left - 8);
      }
    }
    const width = Math.min(340, Math.max(248, maxRight - margin));
    const left = Math.round(Math.max(margin, Math.min(rect.left, maxRight - width)));
    const spaceAbove = rect.top - 48 - gap;
    const maxHeight = Math.round(Math.min(500, Math.max(220, spaceAbove)));
    setEnginePopoverStyle({
      left: `${left}px`,
      bottom: `${Math.round(vh - rect.top + gap)}px`,
      width: `${width}px`,
      maxHeight: `${maxHeight}px`,
    });
  }, []);

  useLayoutEffect(() => {
    if (!engineBarOpen) return;
    updateEnginePopoverPosition();
    window.addEventListener("resize", updateEnginePopoverPosition);
    window.addEventListener("scroll", updateEnginePopoverPosition, true);
    return () => {
      window.removeEventListener("resize", updateEnginePopoverPosition);
      window.removeEventListener("scroll", updateEnginePopoverPosition, true);
    };
  }, [engineBarOpen, updateEnginePopoverPosition]);

  useEffect(() => {
    if (!engineBarOpen) {
      setEngineSearch("");
      return;
    }
    void cliEngines.refetch();
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (!engineToggleRef.current?.contains(target) && !enginePopoverRef.current?.contains(target)) {
        setEngineBarOpen(false);
      }
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setEngineBarOpen(false);
        engineToggleRef.current?.focus({ preventScroll: true });
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [engineBarOpen]);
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
  const [deleteForceStopAvailable, setDeleteForceStopAvailable] = useState(false);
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
  const allProjects = useMemo(() => [...projects, ...removedProjects], [projects, removedProjects]);
  const projectNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of allProjects) map.set(p.id, p.name);
    return map;
  }, [allProjects]);
  const groups = useMemo(() => groupSidebarConversations(threads, allProjects), [threads, allProjects]);
  const totalProjectRowsById = useMemo(
    () => new Map(groups.projects.map(project => [project.id, project.rows.length])),
    [groups.projects],
  );
  const globalTree = useMemo(() => {
    const inArchive = threads.filter(row => !!row.archived === archived);
    const ordered = [
      ...inArchive.filter(row => row.pinned),
      ...inArchive.filter(row => !row.pinned),
    ];
    return buildSupervisionTree(ordered);
  }, [threads, archived]);
  const filteredTree = useMemo(() => {
    const isLiveThread = (thread: Conversation) => {
      const state = threadStatus(thread, pendingApprovalFor)?.state;
      return state === "running" || state === "waiting";
    };
    const matchesQuery = (thread: Conversation) => {
      if (!query) return true;
      const engineMeta = engineBadgeMeta(thread.engineBinding);
      const resolvedProjectName = thread.projectId ? (projectNameById.get(thread.projectId) ?? "") : "";
      const names = [resolvedProjectName, thread.projectName ?? "", engineMeta.groupLabel, engineMeta.detailLabel];
      return names.some(name => `${thread.title} ${name}`.toLocaleLowerCase().includes(query));
    };
    return filterSupervisionTree(globalTree.roots, globalTree.childrenByParent, {
      queryActive: !!query,
      onlyActive: onlyActive && !archived,
      matchesQuery,
      matchesActive: isLiveThread,
    });
  }, [globalTree, query, onlyActive, archived, projectNameById, pendingApprovalFor]);
  const scoped = useMemo(() => {
    const rootGroups = groupSidebarConversations(filteredTree.roots, allProjects);
    const ordinaryRoots = activeScope === "project" ? [] : rootGroups.ordinary;
    const projectSections = activeScope === "ordinary" ? [] : rootGroups.projects
      .filter(project => searchProject === null || project.id === searchProject)
      .map(project => {
        const matches = project.rows.flatMap(root => collectSubtreeRows(root, filteredTree.childrenByParent));
        return { ...project, roots: project.rows, matches };
      })
      .filter(project => {
        if (project.id === searchProject) return true;
        if (project.roots.length > 0) return true;
        // 仅在日常非归档视图下保留“刚建好、尚无会话”的活跃项目；如果名下会话已全部归档，不再出现在活跃项目栏。
        const totalRows = totalProjectRowsById.get(project.id) ?? 0;
        if (!archived && !onlyActive && !query && project.known && !project.removed && totalRows === 0) return true;
        // 已移除项目仅在归档视图或显式搜索时出现，避免日常项目栏出现已移除/归档项目。
        if (project.removed && (archived || !!query) && project.known) return true;
        return false;
      });
    return { ordinaryRoots, projectSections };
  }, [activeScope, archived, onlyActive, filteredTree, allProjects, query, searchProject, totalProjectRowsById]);
  const limitOrdinary = scope === "all" && !archived && !onlyActive && !query && !ordinaryExpanded;
  const visibleOrdinaryRoots = useMemo(() => {
    if (!limitOrdinary) return scoped.ordinaryRoots;
    return scoped.ordinaryRoots.filter((root, index) =>
      index < 6 || (!!selected && collectSubtreeRows(root, filteredTree.childrenByParent).some(row => row.id === selected)),
    );
  }, [limitOrdinary, scoped.ordinaryRoots, selected, filteredTree.childrenByParent]);
  const listedProjects = scoped.projectSections.filter(project => !project.removed);
  const removedSections = (archived || !!query || searchProject !== null)
    ? scoped.projectSections.filter(project => project.removed)
    : [];
  const matchingRemoved = !!query || removedSections.some(project => project.id === searchProject);
  const showRemoved = removedOpen || matchingRemoved || archived;
  const ordinaryMatchCount = scoped.ordinaryRoots.reduce(
    (sum, root) => sum + collectSubtreeRows(root, filteredTree.childrenByParent).length,
    0,
  );
  const matchCount = ordinaryMatchCount + scoped.projectSections.reduce(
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
    const syncPrefs = () => {
      const nextGroup = loadJSON<string>(SIDEBAR_GROUP_MODE_KEY, "project");
      setGroupMode(nextGroup === "engine" ? "engine" : "project");
      const nextDensity = loadJSON<string>(SIDEBAR_DENSITY_KEY, "dual");
      setRowDensity(nextDensity === "compact" ? "compact" : "dual");
    };
    window.addEventListener(SIDEBAR_PREFS_EVENT, syncPrefs);
    window.addEventListener("storage", syncPrefs);
    return () => {
      window.removeEventListener(SIDEBAR_PREFS_EVENT, syncPrefs);
      window.removeEventListener("storage", syncPrefs);
    };
  }, []);
  const engineGroups = useMemo(() => {
    if (groupMode !== "engine") return [];
    return groupSidebarByEngine(filteredTree.roots).map(bucket => ({
      ...bucket,
      totalCount: bucket.rows.reduce(
        (sum, root) => sum + collectSubtreeRows(root, filteredTree.childrenByParent).length,
        0,
      ),
    }));
  }, [groupMode, filteredTree]);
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
    setOnlyActive(false);
    setArchived(!!current.archived);
    // 沿父链展开全部祖先节点，并展开最顶层根会话所在的项目组（兼容跨项目与深度 >= 2 子会话）。
    const byId = new Map(threads.map(item => [item.id, item]));
    const ancestors: string[] = [];
    let rootThread = current;
    const seenIds = new Set<string>([current.id]);
    while (true) {
      const pid = parentConversationId(rootThread);
      if (!pid || seenIds.has(pid)) break;
      const parent = byId.get(pid);
      if (!parent || !!parent.archived !== !!current.archived) break;
      seenIds.add(pid);
      ancestors.push(pid);
      rootThread = parent;
    }
    if (ancestors.length) {
      setParentExpansion(prev => {
        const next = new Map(prev);
        for (const aid of ancestors) next.set(aid, true);
        return next;
      });
    }
    const targetProjectId = rootThread.projectId || current.projectId;
    if (targetProjectId) {
      rememberExpansion(targetProjectId, true);
      if (removedProjects.some(project => project.id === targetProjectId)) setRemovedOpen(true);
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

  async function confirmDeleteArchived(forceStop = false) {
    const target = deleteTarget;
    if (!target || deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError("");
    setBusy(old => ({ ...old, [target.id]: true }));
    try {
      await deleteArchivedConversation(target, queryClient, onConversationDeleted, { forceStop });
      await onChanged();
      setErrors(old => ({ ...old, [target.id]: "" }));
      setDeleteTarget(undefined);
      setDeleteForceStopAvailable(false);
      const threadTitle = target.title || t("未命名会话");
      toast({
        id: `delete-archive:${target.id}`,
        title: t("已永久删除「{title}」", { title: threadTitle }),
        tone: "success",
        durationMs: 3000,
      });
    } catch (failure) {
      if (isScheduleActiveRunError(failure)) {
        setDeleteForceStopAvailable(true);
      }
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

  function toggleParentTree(parentId: string, currentlyExpanded: boolean) {
    setParentExpansion(prev => new Map(prev).set(parentId, !currentlyExpanded));
  }

  function renderThreadTree(
    roots: readonly Conversation[],
    childrenByParent: ReadonlyMap<string, Conversation[]>,
  ) {
    return roots.map(root => renderRow(root, childrenByParent, 0));
  }

  function renderRow(
    thread: Conversation,
    childrenByParent: ReadonlyMap<string, Conversation[]>,
    depth = 0,
    visited: ReadonlySet<string> = new Set(),
  ): ReactNode {
    const isChild = depth > 0;
    const nextVisited = new Set(visited);
    nextVisited.add(thread.id);
    const supervisedChildren = (childrenByParent.get(thread.id) ?? []).filter(
      child => !nextVisited.has(child.id),
    );
    const totalDescendants = countSubtreeDescendants(thread.id, childrenByParent, nextVisited);
    const allDescendants = collectSubtreeRows(thread, childrenByParent, visited).slice(1);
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
    const engineMeta = engineBadgeMeta(thread.engineBinding);
    const showEngineBadge = engineMeta.isCli || (!!thread.engineBinding?.model);
    const diff = thread.lastDiffSummary;
    const importedCount = diff?.available ? (diff.importedCount ?? 0) : 0;
    const hasGenuineDiff = !!(diff?.available && (diff.filesChanged > 0 || diff.added > 0 || diff.removed > 0));
    const hasImportedOnly = !!(diff?.available && !hasGenuineDiff && importedCount > 0);
    const hasDiff = hasGenuineDiff || hasImportedOnly;
    const reworkCount = thread.reworkCount ?? 0;
    const isPaused = !!thread.supervisorPaused;
    // 方案 C：总控/主会话保留双行锚点，展开的子任务一律压成单行。
    const hasDualMeta = !isChild && rowDensity === "dual" && (
      showEngineBadge || hasDiff || reworkCount > 0 || isPaused || supervisedChildren.length > 0 || (groupMode === "engine" && !!thread.projectName)
    );
    const hasChildren = supervisedChildren.length > 0;
    const childNeedsAttention = allDescendants.some(child => {
      const childState = threadStatus(child, pendingApprovalFor)?.state;
      return childState === "running" || childState === "waiting" || childState === "failed" || child.id === selected;
    });
    const parentDefaultExpanded = childNeedsAttention || runtime?.state === "running" || runtime?.state === "waiting" || isPaused;
    const parentExpanded = parentExpansion.get(thread.id) ?? parentDefaultExpanded;
    const parentCollapsed = !parentExpanded;
    const dotState =
      runtime?.state === "waiting" ? "waiting"
      : runtime?.state === "paused" || isPaused ? "paused"
      : runtime?.state === "running" ? "running"
      : runtime?.state === "failed" ? "failed"
      : runtime?.state === "stopped" ? "stopped"
      : dot?.state ?? "idle";
    const rightStatus =
      isPaused ? { text: t("人工接管"), tone: "warning" as const, urgent: true }
      : runtime?.state === "paused" ? { text: t("已暂停"), tone: "warning" as const, urgent: true }
      : runtime?.state === "waiting" ? { text: t("待审批"), tone: "warning" as const, urgent: true }
      : runtime?.state === "running"
        ? { text: reworkCount > 0 ? `返工 #${reworkCount}` : t("运行中"), tone: reworkCount > 0 ? ("warning" as const) : ("success" as const), urgent: true }
      : runtime?.state === "failed" ? { text: t("运行失败"), tone: "danger" as const, urgent: true }
      : runtime?.state === "stopped" ? { text: t("已停止"), tone: "warning" as const, urgent: true }
      : (!hasDiff && (isChild || reworkCount > 0)) ? { text: t("已完成"), tone: "muted" as const, urgent: false }
      : null;
    const displayTitle = formatSidebarThreadTitle(
      thread.title,
      engineMeta.shortLabel,
      thread.engineBinding?.engine,
      showEngineBadge && engineMeta.isCli,
    );
    const hasSubLeft = showEngineBadge || (groupMode === "engine" && !!thread.projectName);
    const parentSummaryLabel =
      isPaused ? `${t("人工接管")} · ${totalDescendants}`
      : runtime?.state === "paused" ? `${t("已暂停")} · ${totalDescendants}`
      : runtime?.state === "waiting" ? `${t("待审批")} · ${totalDescendants}`
      : runtime?.state === "running" ? `${t("运行中")} · ${totalDescendants}`
      : runtime?.state === "failed" ? `${t("运行失败")} · ${totalDescendants}`
      : `总控 · ${totalDescendants}`;
    return <li key={thread.id} className="conversation-row" data-conversation-id={thread.id} data-pinned={thread.pinned || undefined}
      data-density={hasDualMeta ? "dual" : "compact"} data-child={isChild || undefined} data-depth={depth || undefined} data-has-children={hasChildren || undefined}
      onContextMenu={event => {
        if (thread.subtaskOf) return;
        event.preventDefault();
        openContextMenu(
          event.currentTarget.querySelector<HTMLDetailsElement>(":scope > details.conversation-menu"),
          { x: event.clientX, y: event.clientY },
        );
      }}>
      <button type="button" className="sidebar-row-trigger" disabled={scopeBusy} aria-current={conversationActive && selected === thread.id ? "page" : undefined} aria-describedby={statusId} onClick={() => onSelect(thread.id)}>
        <span className="sidebar-row-body">
          <span className="sidebar-row-top">
            {hasChildren ? (
              <span
                role="button"
                tabIndex={0}
                className="sidebar-parent-chevron"
                aria-expanded={!parentCollapsed}
                title={parentCollapsed ? t("展开子会话") : t("收起子会话")}
                onClick={event => { event.stopPropagation(); toggleParentTree(thread.id, parentExpanded); }}
                onKeyDown={event => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    event.stopPropagation();
                    toggleParentTree(thread.id, parentExpanded);
                  }
                }}
              >
                <UiIcon name={parentCollapsed ? "chevron-right" : "chevron-down"} size="sm" />
              </span>
            ) : isChild && showEngineBadge ? (
              <span className="sidebar-child-engine" data-tone={engineMeta.tone} data-state={dotState}
                title={status ? `${engineMeta.detailLabel} · ${status}` : engineMeta.detailLabel}>
                {engineMeta.glyph}
              </span>
            ) : (hasDualMeta || dot || isChild) ? (
              <span className="sidebar-lead-slot">
                <StatusDot state={dotState} text={status || t("已完成")} />
              </span>
            ) : null}
            <span className="sidebar-conversation-title" title={thread.title}>{displayTitle}</span>
            {isChild && (rightStatus?.urgent || hasDiff) && (
              <span className="sidebar-child-meta">
                {rightStatus?.urgent ? (
                  <span className="sidebar-sub-status" data-tone={rightStatus.tone} data-urgent="true">{rightStatus.text}</span>
                ) : hasImportedOnly ? (
                  <span
                    className="sidebar-sub-diff sidebar-sub-diff-imported"
                    title={t("本轮引入 {count} 个已有文件（不计入新增行数）", { count: importedCount })}
                  >
                    <span className="diff-imported">{t("引入 {count}", { count: importedCount })}</span>
                  </span>
                ) : (
                  <span
                    className="sidebar-sub-diff"
                    title={importedCount > 0
                      ? t("已修改 {files} 个文件 (+{added} -{removed}) · 另引入 {imported} 个已有文件", {
                          files: diff!.filesChanged,
                          added: diff!.added,
                          removed: diff!.removed,
                          imported: importedCount,
                        })
                      : `已修改 ${diff!.filesChanged} 个文件 (+${diff!.added} -${diff!.removed})`}
                  >
                    {(diff!.added > 0 || diff!.removed > 0) ? (
                      <>
                        <span className="diff-add">+{diff!.added}</span>
                        <span className="diff-del">-{diff!.removed}</span>
                      </>
                    ) : (
                      <span>{t("{count} 个文件", { count: diff!.filesChanged })}</span>
                    )}
                  </span>
                )}
              </span>
            )}
            {!hasDualMeta && !isChild && showEngineBadge && (
              <span className="sidebar-engine-badge sidebar-engine-badge-compact" data-tone={engineMeta.tone} title={engineMeta.detailLabel}>
                <span className="sidebar-engine-glyph" aria-hidden="true">{engineMeta.glyph}</span>
                <span>{engineMeta.shortLabel}</span>
              </span>
            )}
            {thread.deletionPending && <span className="sidebar-archive-pending" title={t("删除尚未完成")}>{t("删除未完成")}</span>}
            {thread.scheduledPlanId && <span className="sidebar-schedule-badge" title={t("定时任务")}><UiIcon name="calendar"/>{t("定时任务")}</span>}
          </span>
          {hasDualMeta && (
            <span className="sidebar-row-sub" data-has-left={hasSubLeft ? "true" : "false"}>
              {hasSubLeft && (
                <span className="sidebar-sub-left">
                  {showEngineBadge && (
                    <span className="sidebar-engine-badge" data-tone={engineMeta.tone} title={engineMeta.detailLabel}>
                      <span className="sidebar-engine-glyph" aria-hidden="true">{engineMeta.glyph}</span>
                      <span>{engineMeta.shortLabel}</span>
                    </span>
                  )}
                  {groupMode === "engine" && thread.projectName && (
                    <span className="sidebar-sub-tag" title={thread.projectName}>{thread.projectName}</span>
                  )}
                </span>
              )}
              <span className="sidebar-sub-right">
                {hasChildren ? (
                  <span
                    className="sidebar-sub-status"
                    data-tone={
                      runtime?.state === "running" ? "success"
                      : runtime?.state === "waiting" || runtime?.state === "paused" || isPaused ? "warning"
                      : runtime?.state === "failed" ? "danger"
                      : "muted"
                    }
                    title={hasGenuineDiff
                      ? `总控 · ${totalDescendants} 个子任务 · +${diff!.added} -${diff!.removed}${importedCount > 0 ? ` · ${t("引入 {count} 个已有文件", { count: importedCount })}` : ""}`
                      : hasImportedOnly
                        ? `总控 · ${totalDescendants} 个子任务 · ${t("引入 {count} 个已有文件", { count: importedCount })}`
                        : `总控 · ${totalDescendants} 个子任务`}
                  >
                    {parentSummaryLabel}
                  </span>
                ) : (
                  <>
                    {rightStatus && (
                      <span
                        className="sidebar-sub-status"
                        data-tone={rightStatus.tone}
                        data-urgent={rightStatus.urgent ? "true" : undefined}
                        title={reworkCount > 0 && rightStatus.tone === "muted" ? `已完成（曾返工 ${reworkCount} 次）` : undefined}
                      >
                        {rightStatus.text}
                      </span>
                    )}
                    {rightStatus && hasDiff && <span className="sidebar-sub-sep" aria-hidden="true">·</span>}
                    {hasDiff && (
                      hasImportedOnly ? (
                        <span
                          className="sidebar-sub-diff sidebar-sub-diff-imported"
                          title={rightStatus
                            ? `${rightStatus.text} · ${t("本轮引入 {count} 个已有文件（不计入新增行数）", { count: importedCount })}`
                            : t("本轮引入 {count} 个已有文件（不计入新增行数）", { count: importedCount })}
                        >
                          <span className="diff-imported">{t("引入 {count}", { count: importedCount })}</span>
                        </span>
                      ) : (
                        <span
                          className="sidebar-sub-diff"
                          title={`${rightStatus ? rightStatus.text : t("已完成")} · ${
                            importedCount > 0
                              ? t("已修改 {files} 个文件 (+{added} -{removed}) · 另引入 {imported} 个已有文件", {
                                  files: diff!.filesChanged,
                                  added: diff!.added,
                                  removed: diff!.removed,
                                  imported: importedCount,
                                })
                              : `已修改 ${diff!.filesChanged} 个文件 (+${diff!.added} -${diff!.removed})`
                          }`}
                        >
                          {(diff!.added > 0 || diff!.removed > 0) ? (
                            <>
                              <span className="diff-add">+{diff!.added}</span>
                              <span className="diff-del">-{diff!.removed}</span>
                            </>
                          ) : (
                            <span>{t("{count} 个文件", { count: diff!.filesChanged })}</span>
                          )}
                        </span>
                      )
                    )}
                  </>
                )}
              </span>
            </span>
          )}
        </span>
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
              disabled={busy[thread.id] || (!thread.scheduledPlanId && !!thread.runtime?.active)}
              title={
                thread.runtime?.active
                  ? thread.scheduledPlanId
                    ? t("该定时任务仍在运行，可在弹窗中选择「停止并删除」")
                    : t("这条会话仍有运行或待处理任务，无法删除")
                  : thread.scheduledPlanId
                    ? t("永久删除对应的定时计划与这条定时会话")
                    : t("永久删除这条已归档会话")
              }
              onClick={event => {
                closeMenu(event.currentTarget.closest("details"), false);
                setDeleteError("");
                setDeleteForceStopAvailable(false);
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
      {supervisedChildren.length > 0 && !parentCollapsed && (
        <ul
          className="sidebar-supervision-children"
          data-depth={depth + 1}
          aria-label={depth === 0 ? "监督子会话" : "嵌套子会话"}
        >
          {supervisedChildren.map(child => renderRow(child, childrenByParent, depth + 1, nextVisited))}
        </ul>
      )}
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
            {project.matches.length > 0 && <span className="sidebar-project-count" aria-hidden="true">{project.matches.length}</span>}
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
        {expanded && (project.roots.length ? <ul className="sidebar-conversation-rows">
          {renderThreadTree(project.roots, filteredTree.childrenByParent)}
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
    <div className="sidebar-newchat-split">
      <button id="newchat" className="sitem" type="button" title={newChatBlockedReason || t("设置新聊天的归属和草稿")}
        aria-current={conversationActive && !selected ? "page" : undefined} disabled={!!newChatBlockedReason} aria-describedby={newChatDescription} onClick={() => onStartNewChat(null)}>
        <UiIcon name="compose"/><span>{t("新聊天")}</span>
      </button>
      <details className="sidebar-newchat-menu" name="conversation-sidebar-menus"
        onToggle={event => positionFloatingMenu(event.currentTarget)}>
        <summary className="sidebar-newchat-caret" aria-label="按引擎发起新聊天" title="指定引擎或挂接本机会话">
          <UiIcon name="chevron-down" size="sm" />
        </summary>
        <div className="sidebar-list-actions">
          <button type="button" disabled={!!newChatBlockedReason} onClick={event => {
            closeMenu(event.currentTarget.closest("details"), false);
            onStartNewChat(null);
          }}>
            Modot 默认 API 会话
          </button>
          {installedEngines.length > 0 ? installedEngines.map(eng => (
            <button
              key={eng.id}
              type="button"
              disabled={!!newChatBlockedReason}
              title={`${eng.name} (${eng.defaultModel || eng.id})`}
              onClick={event => {
                closeMenu(event.currentTarget.closest("details"), false);
                const effortMeta = resolveCliModelEffortMeta(eng, eng.defaultModel);
                const initEffort = effortMeta.supported && !effortMeta.embedded && eng.defaultEffort && effortMeta.efforts.includes(eng.defaultEffort)
                  ? eng.defaultEffort
                  : "";
                const binding: EngineBinding = {
                  kind: "cli",
                  engine: eng.id,
                  model: eng.defaultModel || "",
                  effort: initEffort,
                };
                if (onStartNewChatWithEngine) onStartNewChatWithEngine(binding, current?.projectId ?? null);
                else onStartNewChat(current?.projectId ?? null);
              }}
            >
              {eng.shortBadge || eng.id} · {eng.defaultModel || "官方 CLI"}
            </button>
          )) : (
            <button type="button" disabled>
              尚未检测到已安装的外部 CLI
            </button>
          )}
          <div className="sidebar-menu-sep" role="separator" />
          <button type="button" onClick={event => {
            closeMenu(event.currentTarget.closest("details"), false);
            const preferred = installedEngines.find(e => e.id === "codex" && e.supportsLocalSessions)
              ?? installedEngines.find(e => e.supportsLocalSessions);
            setAttachModal({ id: preferred?.id || "codex", name: preferred?.name || "Codex CLI" });
          }}>
            挂接本机 CLI 历史会话…
          </button>
          {onOpenEngineSettings && (
            <button type="button" onClick={event => {
              closeMenu(event.currentTarget.closest("details"), false);
              onOpenEngineSettings();
            }}>
              外部 CLI 与 MCP 设置…
            </button>
          )}
        </div>
      </details>
    </div>
    <div className="sidebar-filter-strip" role="group" aria-label={t("筛选会话状态")}>
      <button type="button" aria-pressed={!archived && !onlyActive} onClick={() => { setArchived(false); setOnlyActive(false); setSearchCollapsed(new Set()); }}>{t("全部")}</button>
      <button type="button" aria-pressed={!archived && onlyActive} onClick={() => { setArchived(false); setOnlyActive(true); setSearchCollapsed(new Set()); }}>{t("进行中")}</button>
      <button type="button" aria-pressed={archived} onClick={() => { setArchived(true); setOnlyActive(false); setSearchCollapsed(new Set()); }}>{t("已归档")}</button>
    </div>
    <p id={newChatStatusId} className="sr-only" role="status">{newChatBlockedReason}</p>
    {entries}
    {onSkills && <button id="openskills" className="sitem" type="button" onClick={onSkills}>{t("装了什么")}</button>}
    {archived && <small className="sidebar-archive-state">{!query && !matchCount && !error ? "暂无已归档的会话" : t("已归档的会话")}</small>}

    {groupMode === "engine" ? (
      <div className="sidebar-engine-groups">
        {engineGroups.length ? engineGroups.map(bucket => (
          <section key={bucket.id} className="conversation-group" data-engine-group={bucket.id}>
            <div className="sidebar-section-heading">
              <h2>
                <span className="sidebar-engine-badge" data-tone={bucket.tone}>{bucket.label}</span>
                <span className="sidebar-engine-count">{bucket.totalCount}</span>
              </h2>
            </div>
            <ul className="sidebar-conversation-rows">
              {renderThreadTree(bucket.rows, filteredTree.childrenByParent)}
            </ul>
          </section>
        )) : (
          <p className="sidebar-section-empty">{query ? t("没有匹配的会话") : onlyActive && !archived ? t("没有运行中或待回应的会话") : "暂无会话"}</p>
        )}
      </div>
    ) : (
      <>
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
          {visibleOrdinaryRoots.length ? <ul className="sidebar-conversation-rows" id="sidebar-ordinary-rows">
            {renderThreadTree(visibleOrdinaryRoots, filteredTree.childrenByParent)}
          </ul> : <p className="sidebar-section-empty">{onlyActive && !archived ? t("没有运行中或待回应的会话") : t("暂无普通会话")}</p>}
          {scope === "all" && !archived && !query && scoped.ordinaryRoots.length > 6 &&
            <button type="button" className="sidebar-show-ordinary" aria-expanded={ordinaryExpanded} aria-controls="sidebar-ordinary-rows"
              onClick={() => setOrdinaryExpanded(!ordinaryExpanded)}>{ordinaryExpanded ? t("收起普通会话") : t("查看全部普通会话")}</button>}
        </section>}
      </>
    )}
    {restoreError && <p role="alert">{restoreError}</p>}
    {error && <p role="alert">{error}</p>}
    <section className="sidebar-engine-bar" aria-label="外部 CLI 引擎状态">
      {(() => {
        const unauthedCount = installedCliEngines.filter(e => e.authStatus?.authenticated === false).length;
        const toggleLabel = installedCliEngines.length === 0
          ? "CLI 未安装"
          : unauthedCount > 0
            ? `${installedCliEngines.length} CLI · ${unauthedCount}待登`
            : `${installedCliEngines.length} CLI`;
        const toggleTitle = installedCliEngines.length > 0
          ? installedCliEngines
              .map(e => {
                const st = e.authStatus?.authenticated === true
                  ? "已登录"
                  : e.authStatus?.authenticated === false
                    ? "未登录"
                    : "就绪";
                return `${e.shortBadge || e.name} (${st})`;
              })
              .join(" · ")
          : "尚未检测到已安装的外部 CLI，点击展开或前往设置配置";
        const visibleDots = installedCliEngines.slice(0, 6);
        const extraDots = Math.max(0, installedCliEngines.length - visibleDots.length);
        return (
          <button
            ref={engineToggleRef}
            type="button"
            className="sidebar-engine-bar-toggle"
            aria-expanded={engineBarOpen}
            aria-haspopup="dialog"
            title={toggleTitle}
            onClick={() => setEngineBarOpen(v => !v)}
          >
            <span className="sidebar-engine-bar-summary">
              <span className="sidebar-engine-dot-cluster" aria-hidden="true">
                {visibleDots.length > 0 ? visibleDots.map(eng => {
                  const authState = eng.authStatus?.authenticated === true
                    ? "authed"
                    : eng.authStatus?.authenticated === false
                      ? "unauthed"
                      : "installed";
                  return <span key={eng.id} className="sidebar-engine-dot" data-auth={authState} />;
                }) : <span className="sidebar-engine-dot" data-auth="missing" />}
                {extraDots > 0 && <span className="sidebar-engine-dot-more">+{extraDots}</span>}
              </span>
              <span className="sidebar-engine-bar-label">{toggleLabel}</span>
            </span>
            <span className="sidebar-engine-bar-right">
              {(warmPool.data?.totalCount ?? 0) > 0 && (
                <span
                  className="sidebar-warm-mini"
                  title={`当前常驻暖进程 ${warmPool.data?.totalCount}/${warmPool.data?.maxTotal}（${Math.round(warmPool.data?.totalRamMb ?? 0)} MB）`}
                >
                  暖 {warmPool.data?.totalCount}
                </span>
              )}
              <UiIcon name={engineBarOpen ? "chevron-down" : "chevron-up"} size="sm" />
            </span>
          </button>
        );
      })()}
    </section>
    {engineBarOpen && (() => {
      const q = engineSearch.trim().toLocaleLowerCase();
      const matchEngine = (eng: (typeof sortedCliEngines)[number]) =>
        !q || `${eng.name} ${eng.shortBadge || ""} ${eng.id} ${eng.defaultModel || ""}`.toLocaleLowerCase().includes(q);
      const filteredInstalled = installedCliEngines.filter(matchEngine);
      const showSearch = installedCliEngines.length >= 5 || !!q;
      const popoverEl = (
        <div
          ref={enginePopoverRef}
          className="sidebar-engine-popover"
          role="dialog"
          aria-label="外部 CLI 引擎状态面板"
          style={enginePopoverStyle}
        >
          <header className="sidebar-engine-pop-head">
            <div className="sidebar-engine-pop-title">
              <strong>已安装 CLI</strong>
              <span className="sidebar-engine-pop-count">
                {installedCliEngines.length}
              </span>
            </div>
            <div className="sidebar-engine-pop-head-actions">
              <button
                type="button"
                className="sidebar-engine-pop-tool"
                title="打开多引擎总控驾驶舱与暖池监控"
                onClick={() => {
                  setEngineBarOpen(false);
                  setCockpitTab("teams");
                  setCockpitOpen(true);
                }}
              >
                驾驶舱
              </button>
              {onOpenEngineSettings && (
                <button
                  type="button"
                  className="sidebar-engine-pop-tool"
                  title="外部 CLI 与 MCP 设置"
                  onClick={() => {
                    setEngineBarOpen(false);
                    onOpenEngineSettings();
                  }}
                >
                  <UiIcon name="terminal" size="sm" />
                  <span>设置</span>
                </button>
              )}
            </div>
          </header>

          {warmPool.data && (
            <div className="sidebar-warm-strip">
              <button
                type="button"
                className="sidebar-warm-summary"
                title="查看并管理常驻暖进程与内存占用"
                onClick={() => {
                  setEngineBarOpen(false);
                  setCockpitTab("warm");
                  setCockpitOpen(true);
                }}
              >
                <span className="sidebar-warm-dot" data-active={warmPool.data.totalCount > 0 ? "true" : "false"} aria-hidden="true" />
                <span>
                  暖池 {warmPool.data.totalCount}/{warmPool.data.maxTotal}
                  {warmPool.data.totalCount > 0
                    ? ` · ${Math.round(warmPool.data.totalRamMb)} MB${(warmPool.data.busyCount ?? 0) > 0 && (warmPool.data.idleCount ?? 0) === 0 ? " · 执行中" : ""}`
                    : " · 空闲"}
                </span>
              </button>
              {(warmPool.data.idleCount ?? 0) > 0 ? (
                <button
                  type="button"
                  className="sidebar-warm-cool"
                  disabled={coolingWarm}
                  title="安全降温：仅回收空闲暖进程，绝不中断正在运行的会话"
                  onClick={() => {
                    setCoolingWarm(true);
                    void releaseWarmPool({ idleOnly: true, force: false })
                      .then(r => {
                        toast({
                          title: r.notice || `已安全回收 ${r.released ?? 0} 个空闲暖进程`,
                          tone: (r.released ?? 0) > 0 ? "success" : "info",
                          durationMs: 2800,
                        });
                        return warmPool.refetch();
                      })
                      .catch(err => toast({ title: err instanceof Error ? err.message : "降温失败", tone: "danger", durationMs: 3000 }))
                      .finally(() => setCoolingWarm(false));
                  }}
                >
                  {coolingWarm ? "…" : "安全降温"}
                </button>
              ) : (warmPool.data.busyCount ?? 0) > 0 ? (
                <span
                  className="sidebar-warm-protected"
                  title="当前暖进程正在执行任务，已自动保护（不会被动降温中断；如需中止请点会话停止按钮）"
                >
                  受保护
                </span>
              ) : null}
            </div>
          )}

          {showSearch && (
            <div className="sidebar-engine-pop-search">
              <UiIcon name="search" size="sm" />
              <input
                type="search"
                aria-label="筛选外部 CLI"
                placeholder="搜索 CLI 名称或模型…"
                value={engineSearch}
                onChange={e => setEngineSearch(e.target.value)}
              />
            </div>
          )}

          <div className="sidebar-engine-pop-body">
            {filteredInstalled.length > 0 ? (
              <div className="sidebar-engine-pop-list">
                {filteredInstalled.map(eng => {
                  const authState = eng.authStatus?.authenticated === true
                    ? "authed"
                    : eng.authStatus?.authenticated === false
                      ? "unauthed"
                      : "installed";
                  const badgeText = authState === "authed"
                    ? "已登录"
                    : authState === "unauthed"
                      ? "未登录"
                      : "就绪";
                  const quotaPill = formatCompactQuotaPill(quotaByEngine.get(eng.id) ?? eng.quota);
                  const subLine = quotaPill ? `${badgeText} · ${quotaPill.text}` : badgeText;
                  return (
                    <div key={eng.id} className="sidebar-engine-pop-item">
                      <div className="sidebar-engine-bar-row">
                        <span
                          className="sidebar-engine-bar-name"
                          title={`${eng.name}（${badgeText}）${eng.authStatus?.detail ? ` · ${eng.authStatus.detail}` : ""}`}
                        >
                          <span className="sidebar-engine-dot-chip" data-online="true" data-auth={authState}>
                            <span className="sidebar-engine-dot" aria-hidden="true" />
                            <strong>{eng.shortBadge || eng.name}</strong>
                          </span>
                          {eng.version && <small className="sidebar-engine-ver">{eng.version}</small>}
                        </span>
                        <span className="sidebar-engine-bar-actions">
                          <button
                            type="button"
                            title={
                              authState === "authed"
                                ? `切换 ${eng.name} 账号（拉起官方登录终端）`
                                : authState === "unauthed"
                                  ? `打开 ${eng.name} 官方登录终端完成登录`
                                  : `打开 ${eng.name} 官方终端登录或切换账号`
                            }
                            onClick={() => {
                              void launchCliOfficialAuth(eng.id, "login")
                                .then(r => {
                                  if (r.ok) scheduleCliAuthRefreshOnFocus(eng.id, queryClient);
                                  toast({ title: r.notice || "已打开官方登录终端", tone: r.ok ? "info" : "danger", durationMs: 3600 });
                                })
                                .catch(err => {
                                  toast({ title: err instanceof Error ? err.message : "拉起官方认证失败", tone: "danger", durationMs: 3600 });
                                });
                            }}
                          >
                            {authState === "authed" ? "切号" : "登录"}
                          </button>
                          {eng.supportsLocalSessions && (
                            <button
                              type="button"
                              title="只读扫描并挂接本机会话"
                              onClick={() => {
                                setEngineBarOpen(false);
                                setAttachModal({ id: eng.id, name: eng.name });
                              }}
                            >
                              挂接
                            </button>
                          )}
                        </span>
                      </div>
                      <small className="sidebar-engine-quota-line" data-auth={authState} title={quotaPill?.title || badgeText}>
                        {subLine}
                      </small>
                    </div>
                  );
                })}
              </div>
            ) : (
              <p className="sidebar-engine-pop-empty">
                {q ? "没有匹配的已安装 CLI" : "尚未检测到已安装的外部 CLI，可点击右上角「设置」查看安装方式或指定路径。"}
              </p>
            )}
          </div>
        </div>
      );
      return typeof document !== "undefined" ? createPortal(popoverEl, document.body) : popoverEl;
    })()}
    <TeamCockpitDialog
      open={cockpitOpen}
      initialTab={cockpitTab}
      onClose={() => setCockpitOpen(false)}
      onSelectConversation={id => onSelect(id)}
    />
    <LocalSessionsAttachDialog
      open={!!attachModal}
      engineId={attachModal?.id || ""}
      engineName={attachModal?.name || ""}
      onClose={() => setAttachModal(null)}
      onAttached={id => { void onChanged(); onSelect(id); }}
    />
    <ArchiveDeleteDialog
      target={deleteTarget ? (threads.find(item => item.id === deleteTarget.id) ?? deleteTarget) : undefined}
      busy={deleteBusy}
      error={deleteError}
      forceStopAvailable={deleteForceStopAvailable}
      onCancel={() => { if (!deleteBusy) { setDeleteTarget(undefined); setDeleteError(""); setDeleteForceStopAvailable(false); } }}
      onConfirm={() => void confirmDeleteArchived(false)}
      onForceStopConfirm={() => void confirmDeleteArchived(true)}
    />
  </nav>;
}
