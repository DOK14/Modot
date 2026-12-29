// 应用外壳负责视图切换和资料交接；工程区维护文件草稿、版本冲突与人工运行。
// 执行和授权结果由后端提供，本地存储保留界面状态及用户尚未提交的内容。
// 主要引用方包括 `main.tsx` 和 `AgentHome.tsx`。

import { useCallback, lazy,Suspense,useEffect,useMemo,useRef,useState,type CSSProperties} from "react";
import {useQuery, useQueryClient} from '@tanstack/react-query';
import {api, loadJSON,saveJSON, type AppUpdateState} from "./client";
import {DEFAULT_SHORTCUTS,bound,type ShortcutName} from "./shortcuts";
import {ApplicationSettings,useApplicationSettings} from "./ApplicationSettings";
import type {ReadingWidth} from "./Settings";
import {InterfaceZoomControl} from "./InterfaceZoom";
import { UiLanguageProvider, useUiLanguage } from "./UiLanguage";
import type { UiMessage } from "./uiMessages";
import type {DraftTarget,PendingHandoff,ToolHandoff,WriteActiveDraft} from "./ToolHandoff";
import {AgentHome} from "./AgentHome";
import {ConversationDockProvider} from "./ConversationDock";
import {Dialog} from "./Dialog";
import {MemoryPage} from "./ManagementPages";
import {ModotBrandMark} from "./ModotBrandMark";
import {UiIcon} from "./UiIcon";
import {PanelBoundary} from "./Panels";
import desktopPackage from "../../package.json";
import {ApplicationNavigation} from './ApplicationNavigation';
import {CommandPalette, type CommandPaletteItem} from './CommandPalette';
import {Button, Kbd, ToastHost, ToastProvider, UiDialog, useToast} from './ui';
import {ModelBrandIcon, detectModelBrand, modelBrandLabel, shortModelLabel} from './ModelBrandIcon';
import {conversationsKey} from './useNewConversationCreation';
import {builtinApplications} from './builtinApplications';
import type {ManagementViewRequest} from './PluginManagementShell';
import {useDesktopApplications} from './useDesktopApplications';
import {usePluginLogin} from './usePluginLogin';
import {catalogReadKey, type CatalogRead, type InstalledApplication} from './pluginApplications';
import type { WorkroomFileRequest, WorkroomFileTarget } from "./WorkroomChangeLink";
import {ResourceLinks, type ArtifactSidePage, type ImageArtifactPage, type LinkedFileTarget, type ResourceSidePage, type WebLinkPage} from "./ResourceLinks";
import type {ResourceTarget} from "./resourceOpeners";
import {BrowserPane} from "./BrowserPane";
import { ATLAS_SIDECAR_CHANGED_EVENT, readAtlasSidecarActivity, type AtlasActivity, type AtlasFocusRequest, type AtlasOpenTarget } from "./workroomAtlasData";
import type { AtlasSharedOpened, Conversation, Project } from "./generated";
import { prefetchWorkroomPipeline, type WorkroomBindingRequest } from "./useProjectWorkroomBinding";
import { installScopedSelectAll, performScopedSelectAll } from "./scopedSelectAll";
import { persistentDraftOwner } from "./workroomWindowDrafts";
import "./project-workroom.css";
import "./workroom-layout.css";
import "./workroom-conversation.css";
import "./workroom-link-pages.css";
const WorkroomPage=lazy(()=>import("./WorkroomPage"));
const AtlasApplicationPage=lazy(()=>import("./AtlasApplicationPage"));
const PluginManagementShell=lazy(()=>import('./PluginManagementShell'));
const PluginApplicationHome=lazy(()=>import('./PluginApplicationHome'));
const DataPluginApplication=lazy(()=>import('./DataPluginApplication'));
const GitHubWorkroom=lazy(()=>import('./GitHubWorkroom'));
const DesignGallery=lazy(()=>import('./DesignGallery'));

// 菜单命令由应用壳交给工作间或会话。`serial` 每次递增，区分连续两次相同操作。
export type ChromeCommand = { action: "new-chat" | "new-project" | "workspace" | "right-sidebar" | "history"; serial: number };
const menus = {file:"文件", view:"视图", help:"帮助"} as const;
const helpPages = {shortcuts:"快捷键", about:"关于 Modot"} as const;

// 从本机保存的选择恢复当前会话，将同一身份传给应用设置和应用壳。
export function App() {
  const [gallery, setGallery] = useState(() => window.location.hash === "#/design-gallery");
  useEffect(() => {
    const sync = () => setGallery(window.location.hash === "#/design-gallery");
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  const [conversationId,setConversationId]=useState(()=>loadJSON<string>('conversation-selected',''));
  useEffect(()=>saveJSON('conversation-selected',conversationId),[conversationId]);
  function clearDeletedConversation(id:string) {
    setConversationId(current=>current===id?"":current);
  }
  if (gallery) {
    return <Suspense fallback={null}><DesignGallery onExit={() => { window.location.hash = ""; }} /></Suspense>;
  }
  return <UiLanguageProvider><ToastProvider><ApplicationSettings conversationId={conversationId} onSelectConversation={setConversationId} onConversationDeleted={clearDeletedConversation}><ConversationDockProvider owner={conversationId}>
    <ApplicationShell conversationId={conversationId} onSelection={setConversationId} onConversationDeleted={clearDeletedConversation}/>
  </ConversationDockProvider></ApplicationSettings></ToastProvider></UiLanguageProvider>;
}

// 页面首次访问后保持挂载，切换视图或打开设置时隐藏/禁用交互，保留草稿和局部状态。
function ApplicationShell({conversationId,onSelection,onConversationDeleted}:{conversationId:string;onSelection:(id:string)=>void;onConversationDeleted:(id:string)=>void}) {
  const {t} = useUiLanguage();
  const {toast} = useToast();
  const {preferences,updatePreferences,zoom,theme,openSettingsAt,closeSettings,settingsPage,catalogRequest,conversationJumpRequest}=useApplicationSettings();
  useEffect(()=>{window.workbench.chromeTheme(theme).catch(()=>{});},[theme]);
  useEffect(() => {
    const cleanupKey = installScopedSelectAll();
    const cleanupMenu = window.workbench.onSelectAll?.((source) => {
      const preferContextMenu = source !== "application-menu";
      if (!performScopedSelectAll({ preferContextMenu })) void window.workbench.edit("selectAll").catch(() => {});
    });
    return () => {
      cleanupKey();
      cleanupMenu?.();
    };
  }, []);
  const [memoryVisited,setMemoryVisited]=useState(false),[extensionsVisited,setExtensionsVisited]=useState(false),[atlasVisited,setAtlasVisited]=useState(false);
  const [atlasEntry, setAtlasEntry] = useState<{ target?: AtlasOpenTarget }>();
  const dismissAtlasEntry = useCallback(() => setAtlasEntry(undefined), []);
  const [atlasFocus,setAtlasFocus]=useState<AtlasFocusRequest>();
  const atlasFocusSerial = useRef(0);
  useEffect(() => { setAtlasFocus(undefined); }, [conversationId]);
  const onAtlasFocusApplied = useCallback((serial: number) => {
    setAtlasFocus(current => current?.serial === serial ? { ...current, path: undefined } : current);
  }, []);
  const [managementRequest,setManagementRequest]=useState<ManagementViewRequest>();
  const [handoff, setHandoff] = useState<PendingHandoff>();
  const [draftTarget,setDraftTarget] = useState<DraftTarget>();
  const draftWriter = useRef<WriteActiveDraft>(null);
  const [workroomFile, setWorkroomFile] = useState<WorkroomFileRequest>();
  const [atlasWatchOwner, setAtlasWatchOwner] = useState("");
  const [atlasActivity, setAtlasActivity] = useState<AtlasActivity>();
  const [sharedRoot, setSharedRoot] = useState<WorkroomBindingRequest>();
  const updateAtlasActivity = useCallback((activity: AtlasActivity) => {
    setAtlasActivity(old => {
      const sameOwner = old?.owner === activity.owner;
      return sameOwner && old.latest === activity.latest &&
        JSON.stringify(old.revisions) === JSON.stringify(activity.revisions) &&
        JSON.stringify(old.runs) === JSON.stringify(activity.runs) ? old : activity;
    });
  }, []);
  const [sidebarPages,setSidebarPages]=useState<ResourceSidePage[]>([]);
  const [workroomPages,setWorkroomPages]=useState<WebLinkPage[]>([]);
  const [workroomTabs,setWorkroomTabs]=useState<Record<string,string>>({});
  const ownedWorkroomPages=workroomPages.filter(page=>page.owner===conversationId);
  const activeWorkroomPage=ownedWorkroomPages.find(page=>page.id===workroomTabs[conversationId]);
  const fileSerial = useRef(0);
  const handoffSerial = useRef(0);
  const [surface, setSurface] = useState("agent");
  const queryClient = useQueryClient();
  const atlasSidecarActivity = useQuery({
    queryKey: ["atlas-sidecar-activity"],
    queryFn: readAtlasSidecarActivity,
    refetchInterval: query => (query.state.data?.active ? 900 : 3500),
    retry: false,
  });
  useEffect(() => {
    const sync = () => { void queryClient.invalidateQueries({ queryKey: ["atlas-sidecar-activity"] }); };
    window.addEventListener(ATLAS_SIDECAR_CHANGED_EVENT, sync);
    return () => window.removeEventListener(ATLAS_SIDECAR_CHANGED_EVENT, sync);
  }, [queryClient]);
  const {catalog, apps, shortcuts, github, offer, error:bundleError, retry:retryBundle} = useDesktopApplications(theme);
  const login = usePluginLogin(catalog.complete, catalog.packages);
  const pluginSurface = surface.startsWith('plugin:');
  const activeApp = apps.find(app => surface === 'plugin:' + app.id);
  const [visitedGitHub, setVisitedGitHub] = useState("");
  const githubSurface = github && 'plugin:' + github.id;
  // 用已登记的应用实例 ID 切换页面，包内同名页仍有独立身份。
  const openApplication = (id:string) => {
    if (switchSurface('plugin:' + id) && id === github?.id) setVisitedGitHub(id);
  };
  useEffect(() => {
    if (surface === 'extensions' || pluginSurface) void queryClient.invalidateQueries({queryKey:['plugins','catalog']});
  }, [surface,pluginSurface,queryClient]);
  useEffect(() => {
    if (!settingsPage && pluginSurface && catalog.complete && !activeApp) openCatalog({page:'packages'});
  }, [settingsPage,pluginSurface,catalog.complete,activeApp]);
  const [toolsVisited, setToolsVisited] = useState(false);
  useEffect(() => { void persistentDraftOwner(); }, []);
  const workroomChunkPreloaded = useRef(false);
  const editorChunkPreloaded = useRef(false);
  const preloadEditorChunk = useCallback(() => {
    if (editorChunkPreloaded.current) return;
    editorChunkPreloaded.current = true;
    void import("./EditorView").catch(() => {
      editorChunkPreloaded.current = false;
    });
  }, []);
  const preloadWorkroom = useCallback((eagerEditor = false) => {
    const chunkPromise = workroomChunkPreloaded.current
      ? Promise.resolve()
      : (() => {
          workroomChunkPreloaded.current = true;
          return import("./WorkroomPage").catch(() => {
            workroomChunkPreloaded.current = false;
          });
        })();
    void persistentDraftOwner();
    void prefetchWorkroomPipeline(queryClient, conversationId).then(wsId => {
      if (!wsId) return;
      const savedLayout = loadJSON<{ activeFile?: string } | null>("workroom-layout:" + wsId, null);
      const savedTabs = loadJSON<unknown[]>("workroom-tabs:" + wsId, []);
      if (eagerEditor || savedLayout?.activeFile || savedTabs.length > 0) {
        void chunkPromise.then(() => preloadEditorChunk());
      }
    });
    if (eagerEditor) {
      void chunkPromise.then(() => preloadEditorChunk());
    }
  }, [conversationId, queryClient, preloadEditorChunk]);
  useEffect(() => {
    if (surface === "workbench") return;
    const idleApi = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (id: number) => void;
    };
    let editorTimer: number | undefined;
    const run = () => {
      preloadWorkroom(false);
      // 首屏稳定后再静默预热 CodeMirror，打开文件或恢复标签时零卡顿。
      editorTimer = window.setTimeout(() => preloadEditorChunk(), 900);
    };
    if (typeof idleApi.requestIdleCallback === "function") {
      const id = idleApi.requestIdleCallback(run, { timeout: 1800 });
      return () => {
        idleApi.cancelIdleCallback?.(id);
        if (editorTimer !== undefined) window.clearTimeout(editorTimer);
      };
    }
    const timer = window.setTimeout(run, 900);
    return () => {
      window.clearTimeout(timer);
      if (editorTimer !== undefined) window.clearTimeout(editorTimer);
    };
  }, [preloadWorkroom, preloadEditorChunk, surface]);
  const [leftOpen, setLeftOpen] = useState(() => loadJSON("conversation-left-open", !matchMedia("(max-width: 780px)").matches));
  const [command, setCommand] = useState<ChromeCommand>();
  const [newChatBlockedReason, setNewChatBlockedReason] = useState("");
  const [menu, setMenu] = useState<"" | keyof typeof menus>("");
  const [help, setHelp] = useState<"" | keyof typeof helpPages>("");
  const [appUpdateState, setAppUpdateState] = useState<AppUpdateState | null>(null);
  useEffect(() => {
    let active = true;
    const apiCall = window.workbench.appUpdate;
    if (!apiCall) return;
    void apiCall({ action: "status" })
      .then(res => { if (active && res && "currentVersion" in res) setAppUpdateState(res); })
      .catch(() => {});
    const off = window.workbench.onAppUpdateState?.(next => { if (active) setAppUpdateState(next); });
    return () => { active = false; off?.(); };
  }, []);
  const showUpdatePill = !!(
    appUpdateState &&
    (appUpdateState.status === "available" || appUpdateState.status === "downloaded") &&
    appUpdateState.latest?.version &&
    appUpdateState.latest.version !== appUpdateState.dismissedVersion
  );
  const [paletteOpen, setPaletteOpen] = useState(false);
  const paletteConversations = useQuery<{ threads: Conversation[] }>({
    queryKey: conversationsKey,
    queryFn: () => api("/api/v2/conversations/threads"),
    enabled: paletteOpen,
    staleTime: 5000,
  });
  const paletteProjects = useQuery<{ projects: Project[]; removed?: Project[] }>({
    queryKey: ["projects"],
    queryFn: () => api("/api/v2/projects"),
    enabled: paletteOpen,
    staleTime: 5000,
  });
  const paletteModels = useQuery<{
    revision: string;
    main: string;
    profiles: Array<{ id: string; name: string; model: string; base_url?: string; provider_name?: string }>;
  }>({
    queryKey: ["models"],
    queryFn: () => api("/api/models"),
    enabled: paletteOpen,
    staleTime: 5000,
  });
  const projectNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const proj of paletteProjects.data?.projects ?? []) map.set(proj.id, proj.name);
    return map;
  }, [paletteProjects.data?.projects]);
  async function selectPaletteModel(profile: { id: string; name: string; model: string }) {
    const data = paletteModels.data;
    if (!data?.revision) return;
    const displayName = profile.name?.trim() || shortModelLabel(profile.model);
    if (profile.id === data.main) {
      toast({ title: t("已切换默认模型"), description: displayName, tone: "info", durationMs: 2200 });
      return;
    }
    try {
      await api("/api/models", { act: "select", role: "main", id: profile.id, expectedRevision: data.revision });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
      toast({ title: t("已切换默认模型"), description: displayName, tone: "success", durationMs: 2600 });
    } catch (failure) {
      toast({
        title: t("默认模型未保存，请重新读取当前配置。"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 4200,
      });
    }
  }
  const titlebar = useRef<HTMLElement>(null);
  useEffect(() => saveJSON("conversation-left-open", leftOpen), [leftOpen]);
  useEffect(() => {
    // 标题栏之外的指针操作退出已展开菜单。
    function close(event: PointerEvent) { if (!titlebar.current?.contains(event.target as Node)) setMenu(""); }
    document.addEventListener("pointerdown", close);
    return () => {document.removeEventListener("pointerdown", close);};
  }, []);
  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.isComposing || event.keyCode === 229) return;
      if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setMenu("");
        setPaletteOpen(open => !open);
      }
    }
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, []);
  // 首次进入才挂载图谱。确认前保留原页面和工作间传来的检出目录、文件定位。
  function switchSurface(value: string, target?: AtlasOpenTarget) {
    if (value === "atlas" && !atlasVisited) {
      setMenu("");
      setAtlasEntry({ target });
      return false;
    }
    return activateSurface(value, target);
  }
  // 离开应用设置须通过未保存编辑的离开检查。已访问应用保留本地状态。
  function activateSurface(value: string, target?: AtlasOpenTarget) {
    if (!closeSettings(false)) return false;
    setMenu("");
    if (value !== "workbench") setWorkroomFile(undefined);
    if (value === "workbench") setToolsVisited(true);
    if (value === "atlas") {
      setAtlasVisited(true);
      if (target) setAtlasFocus({ ...target, serial: ++atlasFocusSerial.current });
    }
    if(value==='memory')setMemoryVisited(true);
    if(value==='extensions')setExtensionsVisited(true);
    setSurface(value);
    return true;
  }
  function openAtlasApp(target?: AtlasOpenTarget) {
    if (!settingsPage) switchSurface("atlas", target);
  }
  function openSharedAtlasProject(target: AtlasSharedOpened) {
    if (!switchSurface("workbench")) return;
    setWorkroomFile(undefined);
    setSharedRoot(target);
    onSelection(target.conversationId);
  }
  function openWorkroomFile(file: WorkroomFileTarget) {
    if (settingsPage) return;
    // 本机非项目目录文件（如普通会话或跨目录打开）直接在对话右侧新标签页展示，无需切去空工作间。
    if (file.resourceId === "local" && file.absolutePath) {
      const label = file.path.split(/[\\/]/).at(-1) || file.path;
      const once = file.scopeRevision?.startsWith("local:");
      openFileReview({
        kind: "file",
        href: file.absolutePath,
        label,
        path: file.path,
        line: file.line,
        conversationId: file.conversationId,
        agentRequestId: once ? file.agentRequestId : undefined,
        file: {
          conversationId: file.conversationId,
          resourceId: "local",
          path: file.path,
          scopeRevision: file.scopeRevision || "local",
          revision: file.revision,
          mode: file.mode || "readonly",
          mimeType: file.mimeType || "text/plain",
          absolutePath: file.absolutePath,
          defaultOpen: true,
        },
      });
      if (file.agentRequestId && !once) {
        void api("/api/v2/workroom/file-open-response", {
          conversationId: file.conversationId,
          id: file.agentRequestId,
          state: "opened",
        }).catch(() => {});
      }
      return;
    }
    setWorkroomTabs(old=>({...old,[conversationId]:""}));
    setWorkroomFile({ ...file, serial: ++fileSerial.current });
    switchSurface("workbench");
  }
  function openWebPage(target:ResourceTarget,place:"sidebar"|"workroom") {
    if(settingsPage||target.kind!=="web"||!conversationId)return;
    const page:WebLinkPage={kind:"web",id:crypto.randomUUID(),owner:conversationId,url:target.href,label:target.label};
    if(place==="workroom"){
      setWorkroomPages(old=>[...old,page]);
      setWorkroomTabs(old=>({...old,[conversationId]:page.id}));
    }else setSidebarPages(old=>[...old,page]);
    switchSurface(place==="workroom"?"workbench":"agent");
  }
  function openFileReview(target:LinkedFileTarget) {
    if(settingsPage||!conversationId)return;
    const label=target.file.path.split(/[\\/]/).at(-1)||target.label;
    const id=crypto.randomUUID();
    setSidebarPages(old=>{
      // 同一份文件从正文、文件列表和差异来回打开时只激活原页签。
      // 模型发起的工作间请求仍各自保留回执。
      const existing=!target.agentRequestId && old.find(page=>page.kind==="file" && !page.target.agentRequestId &&
        page.owner===conversationId && page.target.file.conversationId===target.file.conversationId &&
        page.target.file.resourceId===target.file.resourceId && page.target.file.scopeRevision===target.file.scopeRevision &&
        page.target.file.absolutePath===target.file.absolutePath);
      const next:ResourceSidePage={kind:"file",id:existing?existing.id:id,owner:conversationId,label,target};
      return existing?old.map(page=>page===existing?next:page):[...old,next];
    });
    switchSurface("agent");
  }
  function openImageArtifact(owner:string, artifactId:string, versionId:string, label:string) {
    if (!owner || owner !== conversationId || settingsPage) return;
    const id = "image:" + owner + ":" + artifactId + ":" + versionId;
    const page:ImageArtifactPage = {kind:"artifact-image", id, owner, label, artifactId, versionId};
    setSidebarPages(old => old.some(item => item.id === id) ? old : [...old, page]);
    switchSurface("agent");
    return id;
  }
  function openArtifactTab(owner:string, artifactId:string, versionId:string, label:string) {
    if (!owner || owner !== conversationId || settingsPage) return;
    const id = "artifact:" + owner + ":" + artifactId + ":" + versionId;
    const page:ArtifactSidePage = {kind:"artifact", id, owner, label, artifactId, versionId};
    setSidebarPages(old => old.some(item => item.id === id) ? old : [...old, page]);
    switchSurface("agent");
    return id;
  }
  function closeWorkroomPage(id:string) {
    setWorkroomPages(old=>old.filter(page=>page.id!==id));
    setWorkroomTabs(old=>old[conversationId]===id?{...old,[conversationId]:""}:old);
  }
  // 扩展管理用序号区分连续打开的同一个目标页。
  function openCatalog(target: ManagementViewRequest['target']) {
    if (!switchSurface('extensions')) return;
    setManagementRequest(old => ({serial:(old?.serial ?? 0) + 1, target}));
  }
  useEffect(() => { if (catalogRequest) openCatalog({page:'packages'}); }, [catalogRequest]);
  useEffect(() => {
    if (!conversationJumpRequest) return;
    if (activateSurface("agent")) onSelection(conversationJumpRequest.id);
  }, [conversationJumpRequest]);
  // 插件页面的内容交给原会话草稿，归属已切换时丢弃迟到的交接。
  function addToDraft(value:ToolHandoff, owner:string) {
    if (owner !== conversationId) return;
    setHandoff({...value,id:++handoffSerial.current,owner});switchSurface('agent');
  }
  function appendDataPageDraft(owner: string, text: string) {
    if (settingsPage || owner !== conversationId || !draftWriter.current) throw Error('当前会话草稿已变化。');
    draftWriter.current(owner, text);
    switchSurface('agent');
  }
  function applicationHome(app: InstalledApplication) {
    const server = app.pkg.servers.find(item => item.name === app.connection?.server);
    const loginPackage = catalog.packages.find(pkg => pkg.id === app.packageId && pkg.revision === app.pkg.revision);
    const catalogRead = app.connection ? queryClient.getQueryData<CatalogRead>(catalogReadKey(app.pkg,app.connection.server)) : undefined;
    return <PluginApplicationHome key={app.id} app={app} theme={theme} fontSize={preferences.fontSize} catalogRead={catalogRead}
      onManage={()=>openCatalog({page:'package',id:app.packageId,manage:true})}
      onConnect={catalog.complete && loginPackage && server?.githubAppConfigured
        ? () => void login.start(loginPackage, server.name, app.name) : undefined}
      login={login}
      onDraft={value=>addToDraft(value,conversationId)}/>;
  }
  // 同一个菜单动作也递增序号，让使用方能区分连续两次相同的用户操作。
  function dispatchChrome(action: ChromeCommand["action"]) {
    if (!switchSurface(action === "workspace" ? "workbench" : "agent")) return;
    setCommand(old => ({action,serial:(old?.serial ?? 0)+1}));
  }
  const navEntries = builtinApplications.map(entry=>[entry.id,entry.name] as const);
  const panelDisabled = !!settingsPage || surface !== "agent";
  // 先关闭标题栏菜单再执行命令，保留禁用原因的可访问描述。
  const menuButton = (id: string, label: UiMessage, fn: () => void, disabled = false, describedBy?: string) =>
    <button key={id} data-menu-command={id} type="button" disabled={disabled} aria-describedby={describedBy} onClick={()=>{setMenu("");fn();}}>{t(label)}</button>;
  const inWorkroom=surface==='workbench'&&!settingsPage;
  const recentThreads = useMemo(() => {
    const list = (paletteConversations.data?.threads ?? []).filter(row => !row.subtaskOf && !row.archived);
    return list;
  }, [paletteConversations.data?.threads]);
  const paletteItems: CommandPaletteItem[] = [
    ...recentThreads.map((row, index) => {
      const projectName = row.projectId ? projectNameById.get(row.projectId) : undefined;
      return {
        id: "thread:" + row.id,
        group: t("最近会话"),
        label: row.title || t("未命名会话"),
        hint: projectName || t("普通会话"),
        keywords: `${row.title} ${projectName ?? ""} chat thread 会话`,
        icon: "compose" as const,
        badge: row.id === conversationId ? t("当前") : undefined,
        onlyWhenSearching: index >= 6,
        onSelect: () => {
          if (switchSurface("agent")) onSelection(row.id);
        },
      };
    }),
    ...(paletteModels.data?.profiles ?? []).map(profile => {
      const brand = detectModelBrand({
        model: profile.model,
        name: profile.name,
        baseUrl: profile.base_url,
        providerName: profile.provider_name,
      });
      const shortId = shortModelLabel(profile.model);
      const displayName = profile.name?.trim() || shortId;
      const hint = shortId.toLocaleLowerCase() === displayName.toLocaleLowerCase()
        ? (profile.provider_name || modelBrandLabel(brand))
        : shortId;
      return {
        id: "model:" + profile.id,
        group: t("切换默认模型"),
        label: displayName,
        hint,
        keywords: `${profile.name} ${profile.model} ${profile.provider_name ?? ""} ${modelBrandLabel(brand)} model 模型`,
        leading: <ModelBrandIcon model={profile.model} name={profile.name} baseUrl={profile.base_url} providerName={profile.provider_name} size="sm" />,
        badge: paletteModels.data?.main === profile.id ? t("当前") : undefined,
        onSelect: () => { void selectPaletteModel(profile); },
      };
    }),
    ...builtinApplications.map(entry => ({
      id: "surface:" + entry.id,
      group: t("视图切换"),
      label: t(entry.name),
      hint: t(entry.description),
      keywords: `${entry.id} ${entry.name}`,
      icon: (entry.icon === "conversation" ? "compose" : entry.icon === "workroom" ? "code" : entry.icon) as CommandPaletteItem["icon"],
      badge: !settingsPage && surface === entry.id ? t("当前") : undefined,
      onSelect: () => { switchSurface(entry.id); },
    })),
    ...shortcuts.filter(item => item.available).map(item => ({
      id: "plugin:" + item.id,
      group: t("插件应用"),
      label: item.name,
      keywords: `${item.packageId} ${item.pageId} plugin`,
      icon: "extensions" as const,
      badge: !settingsPage && surface === "plugin:" + item.id ? t("当前") : undefined,
      onSelect: () => openApplication(item.id),
    })),
    {
      id: "action:new-chat",
      group: t("快捷操作"),
      label: t("新建对话"),
      hint: newChatBlockedReason || undefined,
      keywords: "new chat conversation 对话",
      icon: "compose",
      disabled: !!newChatBlockedReason,
      onSelect: () => dispatchChrome("new-chat"),
    },
    {
      id: "action:new-project",
      group: t("快捷操作"),
      label: t("新建项目"),
      keywords: "new project folder 项目",
      icon: "folder",
      onSelect: () => dispatchChrome("new-project"),
    },
    {
      id: "action:workspace",
      group: t("快捷操作"),
      label: t("打开工作区"),
      keywords: "open workspace folder workroom 工作区",
      icon: "folder-open",
      onSelect: () => dispatchChrome("workspace"),
    },
    {
      id: "action:left-sidebar",
      group: t("快捷操作"),
      label: t(leftOpen ? "收起会话侧栏" : "展开会话侧栏"),
      keywords: "sidebar left rail 侧栏",
      icon: "sidebar",
      disabled: panelDisabled,
      onSelect: () => setLeftOpen(open => !open),
    },
    {
      id: "action:right-sidebar",
      group: t("快捷操作"),
      label: t("切换右侧栏"),
      keywords: "right sidebar panel 右侧栏",
      icon: "right-sidebar",
      disabled: panelDisabled || !conversationId,
      onSelect: () => dispatchChrome("right-sidebar"),
    },
    {
      id: "action:history",
      group: t("快捷操作"),
      label: t("对话历史"),
      keywords: "history timeline 历史",
      icon: "list",
      disabled: panelDisabled || !conversationId,
      onSelect: () => dispatchChrome("history"),
    },
    {
      id: "settings:appearance",
      group: t("快捷操作"),
      label: t("打开外观设置"),
      keywords: "settings appearance theme font 外观 设置",
      icon: "palette",
      onSelect: () => openSettingsAt("appearance"),
    },
    {
      id: "settings:models",
      group: t("快捷操作"),
      label: t("打开模型设置"),
      keywords: "settings models provider api key 模型 设置",
      icon: "model",
      onSelect: () => openSettingsAt("models"),
    },
    {
      id: "settings:permissions",
      group: t("快捷操作"),
      label: t("打开权限设置"),
      keywords: "settings permissions approval 权限 设置",
      icon: "shield",
      onSelect: () => openSettingsAt("permissions"),
    },
    {
      id: "settings:general",
      group: t("快捷操作"),
      label: t("打开常规设置"),
      keywords: "settings general language 常规 语言",
      icon: "settings",
      onSelect: () => openSettingsAt("general"),
    },
    {
      id: "settings:storage",
      group: t("快捷操作"),
      label: t("打开存储设置"),
      keywords: "settings storage archive 存储 归档",
      icon: "memory",
      onSelect: () => openSettingsAt("storage"),
    },
    {
      id: "theme:light",
      group: t("外观与密度"),
      label: t("切换到浅色主题"),
      keywords: "theme light 浅色 白天",
      icon: "sun",
      badge: preferences.theme === "light" ? t("当前") : undefined,
      onSelect: () => updatePreferences({ theme: "light" }),
    },
    {
      id: "theme:dark",
      group: t("外观与密度"),
      label: t("切换到深色主题"),
      keywords: "theme dark 深色 夜间",
      icon: "moon",
      badge: preferences.theme === "dark" ? t("当前") : undefined,
      onSelect: () => updatePreferences({ theme: "dark" }),
    },
    {
      id: "theme:contrast",
      group: t("外观与密度"),
      label: t("切换到高对比度主题"),
      keywords: "theme contrast high 高对比度",
      icon: "contrast",
      badge: preferences.theme === "contrast" ? t("当前") : undefined,
      onSelect: () => updatePreferences({ theme: "contrast" }),
    },
    {
      id: "theme:system",
      group: t("外观与密度"),
      label: t("主题跟随系统"),
      keywords: "theme system auto 系统",
      icon: "sparkles",
      badge: preferences.theme === "system" ? t("当前") : undefined,
      onSelect: () => updatePreferences({ theme: "system" }),
    },
    {
      id: "density:toggle",
      group: t("外观与密度"),
      label: t(preferences.compact ? "恢复舒适密度" : "开启紧凑密度"),
      keywords: "density compact comfortable 紧凑 密度",
      icon: "collapse",
      onSelect: () => {
        const next = !preferences.compact;
        updatePreferences({ compact: next });
        toast({ title: t(next ? "紧凑密度已开启" : "已恢复舒适密度"), tone: "info", durationMs: 2200 });
      },
    },
    ...(
      [
        ["standard", "标准 (850px)"],
        ["wide", "宽屏 (1020px)"],
        ["xwide", "超宽 (1200px)"],
        ["full", "自适应铺满"],
      ] as readonly [ReadingWidth, UiMessage][]
    ).map(([width, label]) => ({
      id: `reading-width:${width}`,
      group: t("外观与密度"),
      label: `${t("正文阅读宽度")} · ${t(label)}`,
      keywords: `reading width wide full 宽屏 全屏 正文 宽度 ${width}`,
      icon: "sidebar" as const,
      badge: (preferences.readingWidth ?? "standard") === width ? t("当前") : undefined,
      onSelect: () => {
        updatePreferences({ readingWidth: width });
        toast({ title: `${t("正文阅读宽度")}：${t(label)}`, tone: "info", durationMs: 2000 });
      },
    })),
    {
      id: "gallery:open",
      group: t("外观与密度"),
      label: t("组件规范预览"),
      keywords: "design gallery tokens ui components 设计规范",
      icon: "palette",
      onSelect: () => { window.location.hash = "#/design-gallery"; },
    },
    {
      id: "onboarding:open",
      group: t("快捷操作"),
      label: t("打开首启引导"),
      keywords: "onboarding wizard guide setup cli 首启 引导 向导",
      icon: "sparkles",
      onSelect: () => {
        if (switchSurface("agent")) {
          window.dispatchEvent(new CustomEvent("modot-open-onboarding"));
        }
      },
    },
  ];
  const navigation=<ApplicationNavigation surface={surface} theme={theme} settingsOpen={!!settingsPage}
    atlasBusy={!!atlasSidecarActivity.data?.active} atlasStatusMessage={atlasSidecarActivity.data?.message || ""}
    onSelect={switchSurface} onPreload={id => { if (id === "workbench") preloadWorkroom(true); }} onSettings={()=>{setMenu("");openSettingsAt('appearance');}}
    applications={shortcuts} onSelectApplication={openApplication} onApplications={()=>openCatalog({page:'applications'})}/>;
  return (
    <ResourceLinks owner={conversationId} scope={conversationId+":"+surface+":"+!!settingsPage}
      onWeb={openWebPage} onFile={openWorkroomFile} onReview={openFileReview}>
    <div className={'application-shell theme-'+theme} data-settings-open={!!settingsPage} data-workroom-open={inWorkroom}>
      <header ref={titlebar} className="application-titlebar" aria-label={t("应用顶栏")} onKeyDown={e=>{if(e.key==="Escape"&&menu){e.stopPropagation();e.currentTarget.querySelector<HTMLButtonElement>(`[data-app-menu="${menu}"]`)?.focus();setMenu("");}}}>
        {inWorkroom?<><strong className="workroom-brand"><b aria-hidden="true"><ModotBrandMark /></b>Modot</strong>
          <span className="workroom-window-title">{activeWorkroomPage?t("工作间"):t("代码工作间")}</span></>:
          <><button type="button" className="conversation-sidebar-toggle" disabled={panelDisabled} aria-label={leftOpen?t("收起会话侧栏"):t("展开会话侧栏")} aria-expanded={leftOpen} aria-controls="conversation-sidebar" onClick={()=>{setMenu("");setLeftOpen(open=>!open);}}><UiIcon name="sidebar"/></button>
          {(!leftOpen || panelDisabled) && <strong className="application-brand">Modot</strong>}</>}
        <nav aria-label={t("应用菜单")}>{(Object.keys(menus) as (keyof typeof menus)[]).map(id=><div className="application-menu" key={id}>
          <button type="button" data-app-menu={id} aria-expanded={menu===id} onClick={()=>setMenu(menu===id?"":id)}>{t(menus[id])}</button>
          {menu===id&&<div className="application-menu-items" aria-label={t("{name}菜单",{name:t(menus[id])})}>
            {id==="file"&&<>
              {menuButton("new-chat","新建对话",()=>dispatchChrome("new-chat"),!!newChatBlockedReason,newChatBlockedReason?"menu-new-chat-status":undefined)}
              {newChatBlockedReason&&<small id="menu-new-chat-status" className="application-menu-status" role="status">{newChatBlockedReason}</small>}
              {menuButton("new-project","新建项目",()=>dispatchChrome("new-project"))}
              {menuButton("workspace","打开工作区",()=>dispatchChrome("workspace"))}
            </>}
            {id==="view"&&<>
              <InterfaceZoomControl zoom={zoom} className="application-menu-zoom"/>
              <label className="application-menu-zoom">
                <span>{t("正文宽度")}</span>
                <select
                  aria-label={t("正文阅读宽度")}
                  value={preferences.readingWidth ?? "standard"}
                  onChange={event => updatePreferences({ readingWidth: event.currentTarget.value as ReadingWidth })}
                >
                  <option value="standard">{t("标准 (850px)")}</option>
                  <option value="wide">{t("宽屏 (1020px)")}</option>
                  <option value="xwide">{t("超宽 (1200px)")}</option>
                  <option value="full">{t("自适应铺满")}</option>
                </select>
              </label>
              {menuButton("left-sidebar",leftOpen?"收起会话侧栏":"展开会话侧栏",()=>setLeftOpen(open=>!open),panelDisabled)}
              {menuButton("right-sidebar","切换右侧栏",()=>dispatchChrome("right-sidebar"),panelDisabled||!conversationId)}
              {menuButton("history","对话历史",()=>dispatchChrome("history"),panelDisabled||!conversationId)}
              {navEntries.map(([app,name])=>menuButton(app,name,()=>switchSurface(app)))}
            </>}
            {id==="help"&&<>
              {menuButton("onboarding","快速上手引导",()=>{ if (switchSurface("agent")) window.dispatchEvent(new CustomEvent("modot-open-onboarding")); })}
              {(Object.keys(helpPages) as (keyof typeof helpPages)[]).map(page=>menuButton(page,helpPages[page],()=>setHelp(page)))}
            </>}
          </div>}
        </div>)}</nav>
        <button
          type="button"
          className="global-palette-trigger"
          aria-label={t("打开命令面板")}
          aria-haspopup="dialog"
          aria-expanded={paletteOpen}
          onClick={() => { setMenu(""); setPaletteOpen(true); }}
        >
          <UiIcon name="search" size="sm" />
          <span className="global-palette-trigger-label">{t("搜索命令或跳转…")}</span>
          <Kbd>Ctrl K</Kbd>
        </button>
        {showUpdatePill && appUpdateState?.latest && (
          <span
            className="app-update-pill"
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 4,
              marginInlineStart: 6,
              padding: "2px 8px",
              borderRadius: 999,
              fontSize: "var(--text-xs)",
              background: "var(--accent-soft, rgba(217,119,6,0.14))",
              color: "var(--accent-text, var(--accent))",
              border: "1px solid var(--border-subtle)",
              WebkitAppRegion: "no-drag",
            } as CSSProperties}
          >
            <button
              type="button"
              style={{ all: "unset", cursor: "pointer", fontWeight: 500 }}
              onClick={() => {
                setMenu("");
                openSettingsAt("general");
              }}
            >
              {appUpdateState.status === "downloaded"
                ? t("更新已就绪 v{version}", { version: appUpdateState.latest.version })
                : t("新版本 v{version}", { version: appUpdateState.latest.version })}
            </button>
            <button
              type="button"
              aria-label={t("暂时隐藏本次更新提示")}
              title={t("暂时隐藏本次更新提示")}
              style={{ all: "unset", cursor: "pointer", opacity: 0.75, paddingInlineStart: 2, lineHeight: 1 }}
              onClick={() => {
                void window.workbench.appUpdate?.({ action: "dismiss", version: appUpdateState.latest?.version });
              }}
            >
              ×
            </button>
          </span>
        )}
      </header>
      {navigation}
      {github && visitedGitHub === github.id && <div className="application-surface" data-surface={githubSurface}
        inert={!!settingsPage} hidden={surface!==githubSurface}>
        <PanelBoundary><Suspense fallback={<p role="status">{t("正在打开 GitHub…")}</p>}>
          <GitHubWorkroom key={github.id} conversationId={conversationId} visible={surface===githubSurface&&!settingsPage}
            pluginId={github.packageId} pluginRevision={github.pkg.revision}
            canQuote={draftTarget?.id===conversationId && !!conversationId}
            onOpenConversation={()=>switchSurface("agent")} connection={applicationHome(github)}
            onQuote={(owner,text,source)=>{
              if (!draftWriter.current) throw Error(t("当前会话草稿已变化。"));
              draftWriter.current(owner,text,source);
            }}/>
        </Suspense></PanelBoundary>
      </div>}
      {pluginSurface && surface!==githubSurface && <div className="application-surface" inert={!!settingsPage} data-surface={surface}>
        <PanelBoundary><Suspense fallback={<p role="status">正在打开插件应用…</p>}>{activeApp
          ? activeApp.dataPageRevision !== undefined
            ? <DataPluginApplication key={activeApp.id} app={{...activeApp,dataPageRevision:activeApp.dataPageRevision}}
                fontSize={preferences.fontSize} login={login} interactive={!settingsPage}
                target={draftTarget?.id === conversationId ? draftTarget : undefined} onAppend={appendDataPageDraft}
                onManage={()=>{if(!settingsPage)openCatalog({page:'package',id:activeApp.packageId,manage:true});}}/>
            : applicationHome(activeApp)
          : <p role="status">{catalog.error || t("正在核对安装记录…")} {catalog.error && <button onClick={()=>void catalog.retry()}>{t("重新读取插件")}</button>} <button onClick={()=>openCatalog({page:'packages'})}>{t("查看插件目录")}</button></p>}
        </Suspense></PanelBoundary>
      </div>}
      <AgentHome chatActive={surface==="agent"} schedulesActive={surface==="schedules"}
          onOpenSchedules={()=>switchSurface("schedules")} onOpenChat={()=>switchSurface("agent")} sidebarOpen={leftOpen} onHideSidebar={()=>setLeftOpen(false)} chromeCommand={command} onWorkbench={() => switchSurface("workbench")} onOpenWorkroomFile={openWorkroomFile} handoff={handoff}
          linkPages={sidebarPages} onCloseLinkPage={id=>setSidebarPages(old=>old.filter(page=>page.id!==id))}
          onOpenImageArtifact={openImageArtifact} onOpenArtifact={openArtifactTab} atlasWatchOwner={atlasWatchOwner} onAtlasActivity={updateAtlasActivity}
          onOpenWeb={(owner,url)=>{if(owner===conversationId)openWebPage({kind:"web",href:url.href,label:url.host,conversationId:owner},"sidebar");}}
          onHandoffHandled={() => setHandoff(undefined)} selected={conversationId} onSelection={onSelection} onConversationDeleted={onConversationDeleted}
          onDraftTarget={setDraftTarget} draftWriter={draftWriter} onNewChatBlockedReason={setNewChatBlockedReason} />
      {memoryVisited&&<div className="application-surface" inert={!!settingsPage} data-surface="memory" hidden={surface!=='memory'}><MemoryPage visible={surface==='memory'} conversationId={conversationId} onManageMemory={()=>openCatalog({page:'memory'})}/></div>}
      {extensionsVisited&&<div className="application-surface" inert={!!settingsPage} data-surface="extensions" hidden={surface!=='extensions'}>
        <PanelBoundary><Suspense fallback={<p role="status">正在打开插件管理…</p>}>
          <PluginManagementShell visible={surface==='extensions'&&!settingsPage} request={managementRequest} conversationId={conversationId}
            catalog={catalog} offer={offer} bundleError={bundleError} onRetryBundle={retryBundle} login={login}
            applications={apps} onOpenApplication={openApplication} onWorkroom={()=>switchSurface('workbench')} onUseSkill={addToDraft}/>
        </Suspense></PanelBoundary>
      </div>}
      {atlasVisited && <div className="application-surface" inert={!!settingsPage} data-surface="atlas" hidden={surface !== "atlas"}>
        <PanelBoundary><Suspense fallback={<p role="status">{t("正在打开图谱应用…")}</p>}>
          <AtlasApplicationPage conversationId={conversationId} visible={surface === "atlas" && !settingsPage}
            atlasActivity={atlasActivity} focusRequest={atlasFocus}
            onSelectBoundRoot={openAtlasApp}
            onClearFocusRequest={() => setAtlasFocus(undefined)} onFocusApplied={onAtlasFocusApplied}
            onOpenFile={openWorkroomFile} onAtlasWatch={setAtlasWatchOwner}
            onSelectConversation={onSelection} onOpenConversation={() => switchSurface("agent")}
            onOpenSharedProject={openSharedAtlasProject} />
        </Suspense></PanelBoundary>
      </div>}
      {toolsVisited && <div className="application-surface workroom-link-surface" inert={!!settingsPage} hidden={surface !== "workbench"} data-surface="workbench">
        {!!ownedWorkroomPages.length&&<nav className="workroom-web-tabs" aria-label={t("工作间标签")}>
          <button type="button" aria-current={!activeWorkroomPage?"page":undefined} onClick={()=>setWorkroomTabs(old=>({...old,[conversationId]:""}))}>{t("文件")}</button>
          {ownedWorkroomPages.map(page=><div key={page.id} data-current={activeWorkroomPage?.id===page.id}>
            <button type="button" title={page.label} aria-current={activeWorkroomPage?.id===page.id?"page":undefined}
              onClick={()=>setWorkroomTabs(old=>({...old,[conversationId]:page.id}))}>{page.label}</button>
            <button type="button" aria-label={`关闭${page.label}标签`} onClick={()=>closeWorkroomPage(page.id)}><UiIcon name="close"/></button>
          </div>)}
        </nav>}
        <div className="workroom-file-view" hidden={!!activeWorkroomPage}>
        <PanelBoundary><Suspense fallback={
          <div className="workroom-suspense-shell" role="status" aria-live="polite">
            <div className="workroom-suspense-bar" aria-hidden="true">
              <span className="workroom-skeleton-pill" style={{ width: 132 }}/>
              <span className="workroom-skeleton-pill" style={{ width: 76, marginInlineStart: "auto" }}/>
              <span className="workroom-skeleton-pill" style={{ width: 58 }}/>
            </div>
            <div className="workroom-loading-shell">
              <div className="workroom-loading-sidebar" aria-hidden="true">
                <div className="workroom-skeleton-row" style={{ width: "54%" }}/>
                <div className="workroom-skeleton-row" style={{ width: "78%" }}/>
                <div className="workroom-skeleton-row" style={{ width: "64%" }}/>
                <div className="workroom-skeleton-row" style={{ width: "86%" }}/>
                <div className="workroom-skeleton-row" style={{ width: "48%" }}/>
                <div className="workroom-skeleton-row" style={{ width: "70%" }}/>
              </div>
              <div className="workroom-loading-main">
                <span className="workroom-loading-pill"><i className="workroom-loading-dot" aria-hidden="true"/>{t("正在打开工作间…")}</span>
              </div>
            </div>
            <div className="workroom-loading-statusbar" aria-hidden="true"/>
          </div>
        }><WorkroomPage conversationId={conversationId} chromeCommand={command}
          fileRequest={workroomFile} rootRequest={sharedRoot?.conversationId === conversationId ? sharedRoot : undefined}
          onClearFileRequest={()=>{setWorkroomFile(undefined);setSharedRoot(undefined)}} onOpenConversation={()=>switchSurface('agent')}
          onOpenFile={openWorkroomFile} onOpenFullAtlas={openAtlasApp}
          visible={inWorkroom && !activeWorkroomPage} onHandoff={(value,newDraft,stayInWorkroom)=>{
          setHandoff({...value,id:++handoffSerial.current,owner:newDraft?"":conversationId});
          if(newDraft || !stayInWorkroom)switchSurface("agent");
        }}/></Suspense></PanelBoundary>
        </div>
        {workroomPages.map(page=><div className="workroom-web-page" key={page.id} hidden={activeWorkroomPage?.id!==page.id}>
          <BrowserPane conversationId={page.owner} initialUrl={page.url} visible={inWorkroom&&activeWorkroomPage?.id===page.id}
            onClose={()=>closeWorkroomPage(page.id)}/>
        </div>)}
      </div>}
      {settingsPage}
      <CommandPalette open={paletteOpen} items={paletteItems} onClose={() => setPaletteOpen(false)} />
      <UiDialog open={!!atlasEntry} title={t("打开 Atlas 图谱？")} onClose={dismissAtlasEntry}
        footer={<>
          <Button data-atlas-entry-cancel onClick={dismissAtlasEntry}>{t("取消")}</Button>
          <Button data-atlas-entry-confirm variant="primary" onClick={() => {
            dismissAtlasEntry();
            activateSurface("atlas", atlasEntry?.target);
          }}>{t("打开图谱")}</Button>
        </>}>
        <p>{t("加载大型项目的图谱会占用较多内存，可能导致电脑卡顿。")}</p>
      </UiDialog>
      <ToastHost />
      {help&&<div className="modal-backdrop" onClick={()=>setHelp("")}><Dialog className={"application-help"+(help==="about"?" application-about":"")} label={t(helpPages[help])} onClose={()=>setHelp("")}>
        <header><h2>{t(helpPages[help])}</h2><button type="button" className="application-help-close" onClick={()=>setHelp("")}>{t("关闭")}</button></header>
        {help==="shortcuts"?<dl>{(Object.keys(DEFAULT_SHORTCUTS) as ShortcutName[]).map(key=><div key={key}><dt>{t(({files:"打开文件",commands:"打开命令",terminal:"终端",send:"发送",save:"保存",previous:"前个会话",next:"下个会话"} as const)[key])}</dt><dd><kbd>{bound(key,preferences.shortcuts)}</kbd></dd></div>)}</dl>:
        <div className="application-about-body">
          <div className="application-about-hero">
            <span className="application-about-mark" aria-hidden="true"><ModotBrandMark framed/></span>
            <div className="application-about-meta">
              <strong>{appUpdateState?.productName || "Modot"}</strong>
              <p className="application-help-version">
                {(appUpdateState?.productName || "Modot") + " " + (appUpdateState?.currentVersion || desktopPackage.version)}
              </p>
            </div>
            {window.workbench.appUpdate && (
              <Button
                variant="secondary"
                size="sm"
                style={{ marginInlineStart: "auto" }}
                onClick={() => {
                  setHelp("");
                  openSettingsAt("general");
                  void window.workbench.appUpdate?.({ action: "check" });
                }}
              >
                {t("检查更新")}
              </Button>
            )}
          </div>
          <p className="application-about-desc">{t("面向工程任务与长期项目的本地优先 AI 桌面工作台，内置可核验执行证据、可控工作间与 4D 代码架构图谱。")}</p>
          <div className="application-about-links" aria-label={t("开源仓库")}>
            <a className="application-about-link" href="https://github.com/DOK14/Modot" target="_blank" rel="noreferrer">
              <span className="application-about-link-icon"><UiIcon name="code" size="sm"/></span>
              <span className="application-about-link-copy">
                <strong>{t("Modot 主仓库")}</strong>
                <small>{t("桌面端工作台、任务编排、证据审查与模型路由")}</small>
                <code>github.com/DOK14/Modot</code>
              </span>
              <UiIcon name="open" size="sm"/>
            </a>
            <a className="application-about-link" href="https://github.com/DOK14/modot-atlas" target="_blank" rel="noreferrer">
              <span className="application-about-link-icon"><UiIcon name="atlas" size="sm"/></span>
              <span className="application-about-link-copy">
                <strong>{t("Modot Atlas 图谱")}</strong>
                <small>{t("四层代码架构图谱与独立副核心语义解读引擎")}</small>
                <code>github.com/DOK14/modot-atlas</code>
              </span>
              <UiIcon name="open" size="sm"/>
            </a>
          </div>
        </div>}
      </Dialog></div>}
    </div>
    </ResourceLinks>
  );
}
