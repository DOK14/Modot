// 组织工作间的检出目录、文件编辑、运行和审查入口。
import { useUiLanguage } from "./UiLanguage";
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  workbenchBootstrapPath,
  wsPath,
  loadJSON,
  saveJSON,
} from "./client";
import {
  initialUI,
  reduceUI,
  type WorkspaceSummary,
  type UIState,
  type UIAction,
} from "./domain";
import { chord, bound } from "./shortcuts";
import { WorkroomChanges } from "./WorkroomChanges";
import { WorkroomVersionReview } from "./WorkroomVersionReview";
import { useWorkroomGitReview } from "./useWorkroomGitReview";
import { WorkspacesPane } from "./WorkspacesPane";
import { EditorView } from "./Panels";
import { Inbox } from "./Inbox";
import { JobsPane } from "./JobsPane";
import { useApplicationSettings } from "./ApplicationSettings";
import { ToolHandoffDialog } from "./ToolHandoff";
import { useWorkroomHandoff, workroomFileReference, type WorkroomHandoff } from "./useWorkroomHandoff";
import { useWorkroomLegacyDraft, useWorkroomLegacyTasks, WorkroomLegacyTaskList, WorkroomLegacyHistory, WorkroomLegacyEvidence } from "./WorkroomLegacyTasks";
import { Dialog } from "./Dialog";
import {UiIcon} from "./UiIcon";
import {ProjectWorkroom,WorkroomToolbar} from "./ProjectWorkroom";
import { WorkroomConversationRecord } from "./ConversationRecord";
import type {ChromeCommand} from "./App";
import type {WorkroomContext,WorkroomOpened} from "./generated";
import "./workroom-layout.css";
import { normalizeEditorText } from "./editorText";
import type { WorkroomFileRequest, WorkroomFileTarget } from "./WorkroomChangeLink";
import { ATLAS_WORKROOM_SAVED_EVENT, refreshSharedAtlas, type AtlasOpenTarget } from "./workroomAtlasData";
import type { WorkroomBindingRequest } from "./useProjectWorkroomBinding";
import { WorkroomFileTabs } from "./WorkroomFileTabs";
import {useLanguageSession,languageFor} from './workroomLanguage';
import { persistWindowTabs, usePersistentDraftOwner } from "./workroomWindowDrafts";
import { WorkroomWorkspaceState, useWorkspaceState } from "./WorkroomWorkspaceState";
import {WorkroomFileReader} from "./WorkroomTextReader";
import {WorkroomQuickOpen} from './WorkroomQuickOpen';
import {WorkroomConversation} from './WorkroomConversation';
import {WorkroomFileTree} from './WorkroomFiles';
import {useWorkroomFileBrowser} from './useWorkroomFileBrowser';
import { useWorkroomFileNavigation, useWorkroomFileRequest } from "./useWorkroomFileNavigation";
import { useWorkroomFileEditing } from "./useWorkroomFileEditing";
import { WorkroomRunPanel } from "./WorkroomRunPanel";
import { useWorkroomRunSettings, useWorkroomRuntime } from "./useWorkroomRuntime";
import {documentLanguage} from './editorSnippets';
import './workroom-conversation.css';

type WorkroomPageProps = {
  conversationId: string;
  visible: boolean;
  chromeCommand?: ChromeCommand;
  onHandoff: WorkroomHandoff;
  fileRequest?: WorkroomFileRequest;
  rootRequest?: WorkroomBindingRequest;
  onClearFileRequest: () => void;
  onOpenConversation: () => void;
  onOpenFile: (target: WorkroomFileTarget) => void;
  onOpenFullAtlas?: (target?: AtlasOpenTarget) => void;
};

export default function WorkroomPage({
  conversationId, visible, chromeCommand, onHandoff, fileRequest, rootRequest, onClearFileRequest, onOpenConversation,
  onOpenFile, onOpenFullAtlas,
}: WorkroomPageProps) {
  const { t } = useUiLanguage();
  const primary = usePersistentDraftOwner();
  return (
    <WorkroomWorkspaceState>
      <ProjectWorkroom
        conversationId={conversationId}
        visible={visible}
        projectRequest={chromeCommand?.action === "workspace" ? chromeCommand.serial : 0}
        bindingRequest={fileRequest ?? rootRequest}
        onClearBindingRequest={onClearFileRequest}
      >
        {(binding, context, followConversation) => {
          if (fileRequest?.kind === "conversation-record") {
            return <WorkroomConversationRecord key={fileRequest.serial} request={fileRequest}
              visible={visible} onClose={onClearFileRequest} />;
          }
          if (fileRequest?.kind === "linked-file-readonly") {
            return <div className="workroom-linked-file" aria-label={t("工作间只读文件")}>
              <header><strong title={fileRequest.path}>{fileRequest.path}</strong>
                <button type="button" onClick={onClearFileRequest}>{t("关闭只读查看")}</button>
              </header>
              <WorkroomFileReader key={fileRequest.serial} workspace={binding.workspaceId}
                path={fileRequest.path} visible={visible}
                conversationId={context.conversationId || undefined}
                resourceId={binding.resourceId} scopeRevision={binding.scopeRevision} />
            </div>;
          }
          if (primary === undefined) return null;
          return <WorkbenchApp key={binding.workspaceId} primary={primary} binding={binding}
            context={context} conversationId={conversationId} visible={visible} onHandoff={onHandoff}
            fileRequest={fileRequest} onOpenConversation={onOpenConversation} followConversation={followConversation}
            onOpenFile={onOpenFile} onOpenFullAtlas={onOpenFullAtlas} />;
        }}
      </ProjectWorkroom>
    </WorkroomWorkspaceState>
  );
}

// 工程工具按需挂载；会话输入、文件草稿和运行记录分别保留自己的工作区归属。
type WorkbenchProps = Pick<WorkroomPageProps, "conversationId" | "visible" | "fileRequest" | "onOpenConversation" | "onHandoff"
  | "onOpenFile" | "onOpenFullAtlas"> & {
  binding: WorkroomOpened;
  context: WorkroomContext;
  followConversation: () => void;
  primary: boolean;
};

function WorkbenchApp({
  onHandoff, visible, binding, context, conversationId, fileRequest, onOpenConversation, followConversation, primary,
  onOpenFile, onOpenFullAtlas,
}: WorkbenchProps) {
  const initialWorkspaceId = binding.workspaceId;
  const { t } = useUiLanguage();
  const [bottomOpen,setBottomOpen]=useWorkspaceState(initialWorkspaceId,'bottomOpen',false);
  const [configOpen,setConfigOpen]=useWorkspaceState(initialWorkspaceId,'configOpen',false);
  const [filesOpen,setFilesOpen]=useWorkspaceState(initialWorkspaceId,'filesOpen',()=>!matchMedia('(max-width:900px)').matches);
  const container=useRef<HTMLDivElement>(null);
  const [editTools,setEditTools]=useState<HTMLDivElement|null>(null);
  useEffect(()=>{
    const media=matchMedia('(max-width:900px)');
    const compact=()=>{if(media.matches){const active=document.activeElement,root=container.current,inFiles=!!root?.querySelector('.navigation')?.contains(active),inRun=!!root?.querySelector('.bottom-panel')?.contains(active);setFilesOpen(false);setBottomOpen(false);if(inFiles||inRun)queueMicrotask(()=>{if(inRun)root?.querySelector<HTMLButtonElement>('.workroom-run-bar>button')?.focus();else document.querySelector<HTMLButtonElement>('.workroom-toolbar .workroom-tree-toggle')?.focus();});}};
    compact();media.addEventListener('change',compact);return()=>media.removeEventListener('change',compact);
  },[]);
  useEffect(()=>{
    if(!visible)return;
    const menus=()=>Array.from(document.querySelectorAll<HTMLDetailsElement>('.project-workroom .workroom-actions-menu[open]'));
    const outside=(event:PointerEvent)=>{for(const menu of menus())if(!menu.contains(event.target as Node))menu.removeAttribute('open');};
    const escape=(event:KeyboardEvent)=>{if(event.key!=='Escape'||event.defaultPrevented||(event.target as Element)?.closest('[role="dialog"]'))return;const open=menus();if(open.length){event.preventDefault();open.at(-1)?.querySelector('summary')?.focus();open.forEach(menu=>menu.removeAttribute('open'));}};
    document.addEventListener('pointerdown',outside);document.addEventListener('keydown',escape);return()=>{document.removeEventListener('pointerdown',outside);document.removeEventListener('keydown',escape);};
  },[visible]);
  const { preferences, theme, openSettings, defaultPolicy, setDefaultPolicy } = useApplicationSettings();
  const {
    conversation, matched, handoffBusy, setHandoffBusy, setHandoffPreview, closeHandoff, attachToDock, dialog,
  } = useWorkroomHandoff({ binding, context, conversationId, visible, onHandoff });
  const [ui,setUI]=useWorkspaceState<UIState>(initialWorkspaceId,'ui',()=>{
    const saved=loadJSON<UIState>('layout',initialUI),legacy=saved.workspaceId===initialWorkspaceId?saved:reduceUI(saved,{type:'workspace',id:initialWorkspaceId});
    const restored=loadJSON<UIState>('workroom-layout:'+initialWorkspaceId,{...legacy,layout:'develop',navigation:'files',rightVisible:false});
    // 图谱已独立为专属页面，旧缓存残留的 navigation="atlas" 自动回退到文件树。
    return ['files','search','changes','tasks','inbox'].includes(restored.navigation)?restored:{...restored,navigation:'files'};
  });
  const applyUI=(action:UIAction)=>setUI(old=>reduceUI(old,action));
  const [error, setError] = useWorkspaceState(initialWorkspaceId,"error",() => new URLSearchParams(location.search).get("bootError") || "");
  const runSettings = useWorkroomRunSettings(initialWorkspaceId);
  const [breakLine, setBreakLine] = useWorkspaceState(initialWorkspaceId,"breakLine",1);
  const current = useRef(ui);
  current.current = ui;
  // 文件树只需要工作区登记，Git 状态由当前目录的请求单独更新。
  const bootstrap = useQuery<{
    workspaces: WorkspaceSummary[];
    policy: string;
    hostTransportBlocks: { terminal: string | null; debug: string | null };
  }>({
    queryKey: ["policy-v2"],
    queryFn: () => api(workbenchBootstrapPath),
    enabled: visible,
    staleTime: 3000,
    placeholderData: (prev) => prev,
  });
  const workspaces = bootstrap.data?.workspaces ?? [];
  const query = useQueryClient();
  const w = workspaces.find((w) => w.id === ui.workspaceId);
  const base = w ? wsPath(w.id) : "";
  const {
    folder, setFolder, files, search, setSearch, contentSearch, setContentSearch, matches,
    commandOpen, commandKind, quickQuery, changeQuickQuery, openQuickOpen, closeQuickOpen,
  } = useWorkroomFileBrowser({
    owner: initialWorkspaceId, workspace: w?.id, base, visible, navigation: ui.navigation,
    resourceId: binding.resourceId, context, fileRequest,
  });
  useEffect(() => {
    if (!visible) {
      closeQuickOpen();
      closeHandoff();
    }
  }, [visible]);
  const fail = (e: unknown) =>
    setError(e instanceof Error ? e.message : String(e));
  // 通过 `domain.ts` 应用工作间状态变化，并交给持久化状态管理。
  const dispatch = (action:UIAction) => {
    if(action.type==='workspace'&&action.id!==initialWorkspaceId){
      setError('请在工作间顶部选择项目和代码目录。');return;
    }
    applyUI(action);
  };
  const {
    active, tabs, openFiles, tabsRef, setTabs, positions, rememberPosition, editor, lineJump,
    locationNote, clearLocationNote, openFile, selectFile, removeFile,
  } = useWorkroomFileNavigation({
    owner: initialWorkspaceId, workspace: w?.id, base, primary, ui, current, container, fileRequest,
    dispatch, setFolder, closeQuickOpen, setError,
    onFileRemoved: instance => clearFileState(instance),
  });
  const language=useLanguageSession(binding,context,visible&&active&&!active.readOnly?languageFor(active.path):undefined,tabsRef);
  const refresh = () => query.invalidateQueries();
  useEffect(() => {
    saveJSON("workroom-layout:"+initialWorkspaceId, ui);
  }, [ui]);
  useEffect(() => {
    const warn = () =>
      setError(
        "本机草稿存储空间不足。当前编辑仍在内存中，请保存到工程文件后再关闭窗口。",
      );
    window.addEventListener("workbench-storage-error", warn);
    return () => window.removeEventListener("workbench-storage-error", warn);
  }, []);
  const legacyDraft = useWorkroomLegacyDraft(initialWorkspaceId, ui.workspaceId, ui.threadId);
  useEffect(() => {
    persistWindowTabs(initialWorkspaceId,primary,tabs);
  }, [initialWorkspaceId,primary,tabs]);
  const policy = bootstrap.data?.policy;
  useEffect(() => {
    if (policy) setDefaultPolicy(policy);
  }, [policy, setDefaultPolicy]);
  const connection = useQuery({
    queryKey: ["connection"],
    queryFn: () => api("/api/health?full=1"),
    enabled: visible,
    staleTime: 10000,
    refetchInterval: visible ? 10000 : false,
  });
  const {
    disk, diskNeedsReader, largeOnDisk, fileStates, clearFileState, editDraft, saveFile,
    creating, newFile, changeCreatePath, createFile, cancelCreate,
    closing, closeFile, cancelClose, saveAndClose, discardAndClose,
    conflict, compareDisk, resolveConflict, closeConflict,
  } = useWorkroomFileEditing({
    owner: initialWorkspaceId, workspace: ui.workspaceId, base, folder, visible, active, tabsRef,
    setTabs, openFile, removeFile, refresh, fail,
    onSaved: () => {
      window.dispatchEvent(new Event(ATLAS_WORKROOM_SAVED_EVENT));
      if (context.conversationId) void refreshSharedAtlas({
        conversationId: context.conversationId, resourceId: binding.resourceId, scopeRevision: binding.scopeRevision,
      }).catch(error => fail(Error(t("文件已保存，共享图谱更新失败。") + " " + error.message)));
    },
  });
  const { gitHead, git, diffFile, diffReference, revisionLabel, changeList, versionReview } = useWorkroomGitReview({
    owner: initialWorkspaceId, workspaceId: ui.workspaceId, workspace: w?.id, base, visible,
    viewingChanges: ui.navigation === "changes", refresh, fail,
  });
  function shareDiff() {
    const reference = diffReference();
    if (reference) setHandoffPreview(reference);
  }

  const readingDirectory = w ? files.isPending : bootstrap.isPending || bootstrap.isFetching;
  const directoryError = w ? files.isError : !readingDirectory;
  const legacyTasks = useWorkroomLegacyTasks({
    owner: initialWorkspaceId, workspace: w?.id, base, visible, ui, draft: legacyDraft, dispatch, refresh, fail,
  });
  const { threads, reader: { history } } = legacyTasks;
  const runtime = useWorkroomRuntime({
    owner: initialWorkspaceId, workspaceId: ui.workspaceId, workspace: w?.id, base, visible, settings: runSettings,
    bottomOpen, configOpen, setBottomOpen, setConfigOpen, transportBlocks: bootstrap.data?.hostTransportBlocks,
    policyError: !!bootstrap.error, handoffBusy, setHandoffBusy, setHandoffPreview, refresh, fail,
  });
  const {
    bottom, setBottom, currentRun, selectedChecks, setSelectedRun, checks, runPending, argvError,
    pendingPreset, setPendingPreset, applyPreset, showTool, runCheck, terminal, previewRun,
  } = runtime;
  useEffect(() => {
    const e = [
      files.error,
      threads.error,
      history.error,
      checks.error,
    ].find(Boolean);
    if (e) fail(e);
  }, [
    files.error,
    threads.error,
    history.error,
    checks.error,
  ]);
  useEffect(() => {
    // 隐藏工具页、输入法组合和模态框期间不处理工作台快捷键，防止操作落到后台页面。
    const handler = (e: KeyboardEvent) => {
      if (
        !visible ||
        e.isComposing ||
        e.keyCode === 229 ||
        document.querySelector('[aria-modal="true"]')
      )
        return;
      const key = chord(e),
        keys = preferences.shortcuts;
      if (key === bound("files", keys) || key === bound("commands", keys)) {
        e.preventDefault();
        openQuickOpen(key === bound("commands", keys) ? "command" : "file");
      }
      if (key === bound("terminal", keys)) {
        e.preventDefault();
        showTool("terminal");
      }
      if (key === bound("save", keys)) {
        e.preventDefault();
        saveFile();
      }
      if (key === bound("previous", keys) || key === bound("next", keys)) {
        e.preventDefault();
        legacyTasks.stepThread(current.current.threadId, key === bound("next", keys) ? 1 : -1);
      }
      if (e.key === "Escape") closeQuickOpen();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [visible, preferences.shortcuts, threads.data, active, w?.id]);
  async function chooseProject() {
    closeQuickOpen();requestAnimationFrame(()=>{const picker=document.querySelector<HTMLDetailsElement>('.workroom-project-picker');if(picker){picker.open=true;picker.querySelector('select')?.focus();}});
  }
  useWorkroomFileRequest({
    visible, workspace: w?.id, resourceId: binding.resourceId, conversationId: context.conversationId,
    fileRequest, activePath: active?.path, openFile, clearLocationNote, setError,
  });
  // 把检查栈或日志里的文件位置换算为工作区相对路径，再交给编辑器定位源码。
  function navigateStack(path: string, line: number) {
    const normalized = path.replaceAll("\\", "/"),
      root = (w?.path || "").replaceAll("\\", "/");
    const relative = normalized
      .toLowerCase()
      .startsWith(root.toLowerCase() + "/")
      ? normalized.slice(root.length + 1)
      : normalized;
    openFile(relative, line);
  }
  const fileReference = () => workroomFileReference(active, editor.current?.view);
  function addContext() {
    const value = fileReference();
    if (value) setHandoffPreview(value);
  }
  function openAtlasPage(path?: string) {
    if (!onOpenFullAtlas) return;
    const activeRoot = context.roots.find(item => item.resourceId === binding.resourceId);
    const projectId = binding.projectId ?? context.project?.id ?? undefined;
    if (context.conversationId) {
      onOpenFullAtlas({
        conversationId: context.conversationId,
        projectId,
        resourceId: binding.resourceId,
        originResourceId: activeRoot?.originResourceId,
        scopeRevision: binding.scopeRevision,
        checkoutPath: binding.path,
        checkout: binding.checkout,
        ...(path ? { path } : {}),
      });
    } else if (projectId) {
      onOpenFullAtlas({
        projectId,
        resourceId: binding.resourceId,
        originResourceId: activeRoot?.originResourceId,
        scopeRevision: binding.scopeRevision,
        checkoutPath: binding.path,
        checkout: binding.checkout,
        ...(path ? { path } : {}),
      });
    } else {
      onOpenFullAtlas();
    }
  }
  function locateInAtlas(path: string) {
    if (!context.conversationId && !binding.projectId && !context.project?.id) return;
    openAtlasPage(path);
  }
  const commands = [
    ["查看旧任务记录", legacyTasks.openHistory],
    ["交给当前会话", addContext],
    ["打开项目", chooseProject],
    ["保存文件", saveFile],
    ["开发布局", () => dispatch({ type: "layout", layout: "develop" })],
    ["排障布局", () => dispatch({ type: "layout", layout: "debug" })],
    ["审查布局", () => dispatch({ type: "layout", layout: "review" })],
    ["新建终端", terminal],
    ["运行当前配置", runCheck],
    ["设置", () => openSettings()],
  ] as const;
  const cursorDraft=active&&!active.readOnly?active.draft:'';
  const cursorText=useMemo(()=>normalizeEditorText(cursorDraft),[cursorDraft]);
  const offset=active?Math.min(positions[active.path]?.head??0,cursorText.length):0;
  const cursor=useMemo(()=>{
    const before=cursorText.slice(0,offset);
    return {line:before.split('\n').length,column:offset-before.lastIndexOf('\n')};
  },[cursorText,offset]);
  return (
    <div ref={container}
      className={
        "workbench workroom-workspace layout-" +
        ui.layout +
        (preferences.compact ? " compact" : "")
      }
      data-theme={theme}
      style={
        {
          fontSize: preferences.fontSize + "px",
          "--editor-font": "var(--app-code-size)",
        } as any
      }
    >
      {visible&&<WorkroomToolbar>
        <button type="button" className="workroom-tree-toggle" aria-label={filesOpen?t("收起文件栏"):t("展开文件栏")} aria-expanded={filesOpen} onClick={()=>setFilesOpen(!filesOpen)}><UiIcon name="sidebar"/></button>
        {onOpenFullAtlas && <button type="button" className="workroom-atlas-open" data-workroom-atlas-open
          aria-label={t("图谱")} title={t("在专属图谱页打开当前项目")}
          onClick={() => openAtlasPage()}>
          <UiIcon name="atlas"/><span className="optional-label">{t("图谱")}</span>
        </button>}
        <details className="workroom-actions-menu workroom-utilities"><summary aria-label={t("工作间更多操作")}><UiIcon name="more"/></summary><div onClick={event=>{if((event.target as Element).closest('button'))event.currentTarget.closest('details')?.removeAttribute('open');}}>
          <button type="button" data-workroom-quick-open aria-label={t("快速打开文件")} onClick={()=>openQuickOpen("file")}>{t("快速打开文件")}</button>
          <button type="button" aria-label={t("运行当前配置")} onClick={()=>void runCheck()} disabled={!w||runPending||!!argvError}>{t("运行当前配置")}</button>
          <button type="button" onClick={()=>{dispatch({type:'navigation',navigation:'search'});setFilesOpen(true);}}>搜索项目</button>
          <button type="button" onClick={()=>{dispatch({type:'navigation',navigation:'changes'});setFilesOpen(true);}}>代码变更</button>
          <button type="button" disabled={!active || active.readOnly} onClick={addContext}>当前文件或选区</button>
          <button type="button" disabled={!currentRun||handoffBusy} onClick={()=>void previewRun()}>当前运行结果</button>
          <button type="button" disabled={!versionReview.diff.data||ui.navigation!=='changes'} onClick={shareDiff}>当前差异</button>
          <button type="button" onClick={()=>void window.workbench.chooseEditor().catch(fail)}>{t("选择外部编辑器…")}</button>
          <button type="button" onClick={() => {
            dispatch({ type: "navigation", navigation: "tasks" });
            setFilesOpen(true);
            if (!ui.rightVisible) dispatch({ type: "right" });
          }}>旧任务记录</button>
          <button type="button" onClick={()=>{dispatch({type:'navigation',navigation:'inbox'});setFilesOpen(true);}}>待处理授权</button>
          {ui.rightVisible&&<button type="button" onClick={()=>dispatch({type:'right'})}>收起旧任务记录</button>}
          <button type="button" onClick={()=>openSettings()}>{t("应用设置")}</button>
        </div></details>
      </WorkroomToolbar>}
      {error && (
        <div className="error" role="alert">
          <span>{error}</span>
          <button
            onClick={() => {
              setError("");
              refresh();
            }}
          >
            {t("刷新状态")}
          </button>
          <button onClick={() => setError("")}>{t("关闭提示")}</button>
        </div>
      )}
      {locationNote?.path===active?.path && locationNote && <p className="workroom-location-note" role="status">{locationNote.message}</p>}
      <div className="workspace-body">
        <aside className="navigation" hidden={!filesOpen} aria-label={t("项目文件与导航")}>
          <div className="nav-tabs">
            {([
              ["files", "文件"],
              ["search", "搜索"],
              ["changes", "变更"],
              ["tasks", "任务"],
            ] as const).map(([id, label]) => (
              <button
                key={id}
                className={ui.navigation === id ? "selected" : ""}
                aria-pressed={ui.navigation === id}
                onClick={() => dispatch({ type: "navigation", navigation: id })}
              >
                {t(label)}
                {id === "changes" && changeList.changes.data?.changeCount
                  ? ` ${changeList.changes.data.changeCount}`
                  : ""}
              </button>
            ))}
          </div>
          <div className="nav-content">
            {ui.navigation === "files" && (
              <>
                <div className="section-title workroom-tree-title"><strong>{t("文件")}</strong>
                  <button type="button" className="workroom-find-file" aria-label={t("查找文件")} title={t("查找文件") + " (" + bound("files",preferences.shortcuts) + ")"}
                    onClick={()=>openQuickOpen("file")}><UiIcon name="search"/>{t("查找文件")}</button>
                  <button onClick={newFile} aria-label={t("新文件")} title={t("在 {folder} 新建文件",{folder:folder||t("项目根目录")})}><UiIcon name="plus"/></button>
                  <small title={t("根目录条目数")}>{files.data?.entries.length}</small>
                </div>
                {readingDirectory&&<p role="status">{t("正在读取目录…")}</p>}
                {directoryError&&<p role="alert">{t("目录读取失败。")}<button type="button" onClick={()=>void (w ? files : bootstrap).refetch()}>{t("重试目录")}</button></p>}
                {!files.isPending&&!files.error&&files.data?.entries.length===0&&<p className="muted">{t("当前目录没有文件。")}</p>}
                {w&&files.data&&<WorkroomFileTree base={base} workspace={w.id} entries={files.data.entries} active={active?.path}
                  folder={folder} dirty={new Set(openFiles.filter(f=>!f.readOnly&&f.text!==f.draft).map(f=>f.path))}
                  onFolder={setFolder} onFile={path=>void openFile(path)}/>}
              </>
            )}
            {ui.navigation === "search" && (
              <>
                <input
                  id="workroom-file-search"
                  aria-label="工程搜索"
                  placeholder="文件路径或代码内容"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                />
                {search&&<button type="button" onClick={()=>{setSearch('');container.current?.querySelector<HTMLInputElement>('#workroom-file-search')?.focus();}}>清除工程搜索</button>}
                <label>
                  <input
                    type="checkbox"
                    checked={contentSearch}
                    onChange={(e) => setContentSearch(e.target.checked)}
                  />
                  搜索文件内容
                </label>
                <p role={matches.error?'alert':'status'}>{search.length<2?'输入至少两个字符开始搜索。':matches.isFetching?'正在搜索…':matches.error?'工程搜索失败。':matches.data?.matches.length?'已显示 '+matches.data.matches.length+' 个结果':t("当前查询没有匹配结果。")}{search.length>1&&matches.error&&<button type="button" onClick={()=>void matches.refetch()}>重试搜索</button>}</p>
                {matches.data?.matches.map((m, i) => (
                  <button
                    className="search-result"
                    key={i}
                    onClick={() => openFile(m.path, m.line)}
                  >
                    <strong>
                      {m.path}:{m.line}
                    </strong>
                    <small>{m.text}</small>
                  </button>
                ))}
              </>
            )}
            {ui.navigation === "changes" && (
              <WorkroomChanges workspaceId={ui.workspaceId} {...changeList} onError={fail} />
            )}
            {ui.navigation === "tasks" && <WorkroomLegacyTaskList tasks={legacyTasks} revision={git?.revision} />}
            {ui.navigation === "workspaces" && w && (
              <WorkspacesPane
                key={w.id}
                workspace={w}
                workspaces={workspaces}
                git={gitHead.error ? undefined : gitHead.data}
                draftWorkspaces={
                  new Set(
                    tabs
                      .filter((f) => !f.readOnly && f.draft !== f.text)
                      .map((f) => f.workspaceId),
                  )
                }
                onSelect={(id) => dispatch({ type: "workspace", id })}
                onRefresh={refresh}
                onError={fail}
              />
            )}
            {ui.navigation === "inbox" && w && (
              <Inbox
                key={w.id}
                workspaceId={w.id}
                onThread={legacyTasks.selectThread}
                onError={fail}
                onDone={refresh}
              />
            )}
          </div>
          {(connection.isError||(connection.isPending&&!bootstrap.data))&&<footer>
            <span>
              {connection.isError
                ? "连接中断 · 保留草稿"
                : connection.isPending
                  ? "正在连接"
                  : "本机后端已连接 · v2"}
            </span>
            <small>
              {w?.kind === "worktree" ? "独立工作区" : "前台工作区"}
            </small>
          </footer>}
        </aside>
        <main className="editor-area">
          <WorkroomFileTabs files={openFiles} active={ui.activeFile}
            onSelect={key => { selectFile(key); }}
            onClose={closeFile}/>
          <div className="editor-toolbar">
            <span>
              {ui.navigation === "changes"
                ? diffFile || "工作区全部差异"
                : active?.path.split('/').join(' › ') || t("项目工作台")}
            </span>
            {active&&!active.readOnly&&<span className="file-feedback" role={fileStates[active.instance]?.failed?'alert':'status'}>{fileStates[active.instance]?.message==='已保存'&&active.draft!==active.text?t("未保存"):fileStates[active.instance]?.message||(active.draft!==active.text?t("未保存"):'')}</span>}
            <div className="spacer" />
            <div className="workroom-edit-tools" ref={setEditTools}/>
            {active && (
              <>
                {active.readOnly ? <span>{t("只读")}</span> : <>
                {largeOnDisk ? <small>{t("磁盘文件已超过编辑上限，现有草稿已保留")}</small> :
                  diskNeedsReader ? <small>{t("磁盘文件已变为二进制，现有草稿已保留")}</small> :
                  disk.data && disk.data.revision !== active.revision && <small>{t("磁盘已更新，请比较后保存")}</small>}
                <button className="workroom-save" disabled={!!fileStates[active.instance]?.pending||active.draft===active.text} onClick={()=>void saveFile()}><UiIcon name="save"/>{fileStates[active.instance]?.pending?t('保存中…'):t("保存")}</button>
                </>}
                <details className="workroom-file-options workroom-actions-menu"><summary aria-label={t("文件操作")}><UiIcon name="more"/></summary><div>
                {onOpenFullAtlas&&(context.conversationId||context.project?.id)&&active.workspaceId===binding.workspaceId&&
                  <button type="button" data-workroom-locate-atlas onClick={()=>locateInAtlas(active.path)}>{t("在图谱中定位")}</button>}
                {!active.readOnly&&<><button onClick={compareDisk}>{t("比较磁盘版本")}</button><button onClick={addContext}>{t("附到对话")}</button></>}
                <button
                  onClick={() =>
                    window.workbench
                      .openIDE(
                        active.workspaceId,
                        active.path,
                        active.line || 1,
                      )
                      .catch(fail)
                  }
                >
                  外部编辑器
                </button></div></details>
              </>
            )}
          </div>
          <div className="editor-content">
            {ui.navigation === "changes" ? (
              <WorkroomVersionReview workspace={initialWorkspaceId} review={versionReview} onHandoff={setHandoffPreview} />
            ) : active?.readOnly && active.workspaceId === ui.workspaceId ? (
              <WorkroomFileReader key={active.instance} workspace={active.workspaceId} path={active.path} visible={visible}
                conversationId={active.workspaceId === binding.workspaceId ? (context.conversationId || undefined) : undefined}
                resourceId={active.workspaceId === binding.workspaceId ? binding.resourceId : undefined}
                scopeRevision={active.workspaceId === binding.workspaceId ? binding.scopeRevision : undefined}/>
            ) : active && !active.readOnly && active.workspaceId === ui.workspaceId ? (
              <EditorView
                key={active.workspaceId+":"+active.path}
                language={language}
                position={positions[active.path]}
                onPosition={position=>rememberPosition(active.path,position)}
                editorRef={editor}
                toolsTarget={editTools}
                path={active.path}
                line={active.line}
                lineJump={lineJump}
                value={active.draft}
                theme={theme === "light" ? "light" : "dark"}
                codeSize={preferences.codeSize ?? 12}
                onChange={text=>editDraft(active,text)}
                onLine={setBreakLine}
              />
            ) : (
              <div className="welcome"><p>{t('从文件栏选择文件，或按')} <kbd>{bound('files',preferences.shortcuts)}</kbd> {t('快速打开。')}</p></div>
            )}
          </div>
          <WorkroomRunPanel runtime={runtime} visible={visible} w={w} git={git} activePath={active?.path}
            bottomOpen={bottomOpen} setBottomOpen={setBottomOpen} configOpen={configOpen} setConfigOpen={setConfigOpen}
            breakLine={breakLine} setBreakLine={setBreakLine} fail={fail} openFile={openFile} navigateStack={navigateStack}>
            {bottom === "jobs" && w && (
              <JobsPane key={w.id} workspaceId={w.id} />
            )}
            {bottom === "evidence" && <WorkroomLegacyEvidence tasks={legacyTasks}
              records={selectedChecks} revisionLabel={revisionLabel} onSelectRun={record => {
                setSelectedRun(record);
                setBottom(record.kind === "terminal" ? "terminal" : "checks");
              }} />}
          </WorkroomRunPanel>
        </main>
        <WorkroomConversation key={conversationId + ":" + binding.workspaceId} conversation={conversation}
          workspace={binding.workspaceId} visible={visible} matched={matched} legacyOpen={ui.rightVisible}
          chooseProject={followConversation} renderToggle={control => <WorkroomToolbar>{control}</WorkroomToolbar>}
          openConversation={onOpenConversation}
          attach={active && !active.readOnly ? () => attachToDock(fileReference()) : undefined}
          onOpen={() => { if (ui.rightVisible) dispatch({ type: "right" }); }} />
        {ui.rightVisible && <WorkroomLegacyHistory tasks={legacyTasks}
          defaultPolicy={defaultPolicy} onHandoff={setHandoffPreview} />}
      </div>
      <footer className="workroom-statusbar"><span title="当前 Git 分支"><UiIcon name="branch"/>{gitHead.data?.branch || (gitHead.isError ? t("Git 分支暂不可用") : t("本地目录"))}</span>
        {active&&!active.readOnly&&<><span className="workroom-cursor">行 {cursor.line}，列 {cursor.column}</span><span>{active.bom?'UTF-8 BOM':'UTF-8'}</span></>}
        {active&&<span>{documentLanguage(active.path).toUpperCase()}</span>}</footer>
      {dialog && <ToolHandoffDialog {...dialog} />}
      {creating&&<div className="modal-backdrop"><Dialog className="workroom-file-dialog" label="新建文件" onClose={cancelCreate}>
        <h3>新建文件</h3><p>在当前项目目录创建文件，路径使用相对目录。</p>
        <form onSubmit={event=>{event.preventDefault();void createFile();}}><label>文件相对路径<input aria-label="新文件相对路径" value={creating.path} disabled={creating.pending} onChange={event=>changeCreatePath(event.target.value)} onKeyDown={event=>{if((event.nativeEvent.isComposing||event.keyCode===229)&&event.key==='Enter')event.preventDefault();}}/></label>
          {creating.error&&<p role="alert">{creating.error}</p>}<button type="submit" disabled={creating.pending}>{creating.pending?'正在创建…':'创建文件'}</button><button type="button" disabled={creating.pending} onClick={cancelCreate}>{t("取消")}</button>
        </form></Dialog></div>}
      {pendingPreset&&<div className="modal-backdrop"><Dialog className="workroom-file-dialog" label="切换运行预设" onClose={()=>setPendingPreset(null)}>
        <h3>切换运行预设</h3><p>当前配置有未保存的编辑。切换到“{pendingPreset.name}”前请选择如何处理。</p>
        <button type="button" onClick={()=>applyPreset(pendingPreset)}>放弃编辑并切换</button><button type="button" onClick={()=>{setPendingPreset(null);setConfigOpen(true);showTool('checks');}}>继续编辑</button>
      </Dialog></div>}
      {closing&&<div className="modal-backdrop"><Dialog className="workroom-file-dialog" label="关闭未保存文件" onClose={cancelClose}>
        <h3>关闭未保存文件</h3><p>{closing.path}</p><p>选择如何处理这份文件的编辑。</p>
        {fileStates[closing.instance]?.message&&<p role={fileStates[closing.instance]?.failed?'alert':'status'}>{fileStates[closing.instance].message}</p>}
        <button type="button" disabled={!!fileStates[closing.instance]?.pending} onClick={()=>void saveAndClose()}>保存后关闭</button>
        <button type="button" disabled={!!fileStates[closing.instance]?.pending} onClick={discardAndClose}>丢弃并关闭</button>
        <button type="button" disabled={!!fileStates[closing.instance]?.pending} onClick={cancelClose}>取消关闭</button>
      </Dialog></div>}
      {conflict && (
        <div className="modal-backdrop">
          <Dialog
            className="conflict-dialog"
            label="文件版本冲突"
            onClose={closeConflict}
          >
            <h3>比较磁盘与编辑草稿，选择如何继续</h3>
            <div className="conflict-columns">
              <section>
                <h4>磁盘当前版本</h4>
                <pre>{conflict.disk.text}</pre>
              </section>
              <section>
                <h4>你的编辑草稿</h4>
                <pre>{conflict.draft}</pre>
              </section>
            </div>
            <button onClick={()=>resolveConflict(false)}>使用磁盘版本</button>
            <button onClick={()=>resolveConflict(true)}>保留草稿，以新版本为基线再审阅</button>
            <button onClick={closeConflict}>
              继续比较，稍后处理
            </button>
          </Dialog>
        </div>
      )}
      {commandOpen&&visible&&<WorkroomQuickOpen base={base} kind={commandKind} value={quickQuery} onChange={changeQuickQuery} commands={commands} onOpen={openFile} onClose={closeQuickOpen}/>}

    </div>
  );
}
