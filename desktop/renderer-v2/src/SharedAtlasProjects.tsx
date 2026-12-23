import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  mountAtlasViewer, type AtlasGraphPayload, type AtlasSymbolsPayload, type AtlasViewerController,
} from "../../../atlas-ui/viewer.js";
import viewerCSS from "../../../atlas-ui/viewer.css?raw";
import { api, APIError } from "./client";
import type { AtlasSharedOpened, AtlasSharedProject, AtlasSharedProjects, AtlasSharedPruned } from "./generated";
import { useUiLanguage } from "./UiLanguage";
import { UiIcon } from "./UiIcon";
import { readSharedAtlasPage, searchSharedAtlas, sharedAtlasPath as library } from "./workroomAtlasData";

type FileSymbols = AtlasSymbolsPayload & { path?: string };
type PreviewPart = "overview" | "fileSymbols" | "search";

function parentFolder(fullPath: string): string {
  const parts = fullPath.replace(/\\/g, "/").replace(/\/+$/, "").split("/").filter(Boolean);
  return parts.length >= 2 ? parts[parts.length - 2] : "";
}

// 复用单一 ShadowDOM 画布实例，切换共享项目时直接通过 setGraph 替换图谱，避免整棵视图树销毁重建。
function SharedCanvas({ project, visible, onRefresh }: {
  project: AtlasSharedProject;
  visible: boolean;
  onRefresh: () => Promise<AtlasSharedProjects | undefined>;
}) {
  const { t, locale } = useUiLanguage();
  const language = useRef({ locale, t });
  language.current = { locale, t };
  const host = useRef<HTMLDivElement>(null);
  const viewer = useRef<AtlasViewerController>(undefined);
  const current = useRef(project);
  const refresh = useRef(onRefresh);
  refresh.current = onRefresh;
  const [reload, setReload] = useState(0);
  const retry = useRef<PreviewPart>(undefined);
  const active = useRef<AbortController>(undefined);
  const displayed = useRef<AbortSignal>(undefined);
  const paused = useRef<Promise<void>>(undefined);

  // IPC 发出的那一页仍会返回。切走后保留当前位置和画布，回来再续读或解析。
  useLayoutEffect(() => {
    if (visible) return;
    let resume: () => void;
    paused.current = new Promise<void>(resolve => { resume = resolve; });
    return () => {
      paused.current = undefined;
      resume();
    };
  }, [visible]);

  async function whenVisible() {
    while (paused.current) await paused.current;
  }

  async function reloadProject() {
    const request = active.current;
    const selected = current.current;
    const list = await refresh.current();
    const next = list?.projects.find(item => item.id === selected.id);
    if (request?.signal.aborted || !next) return;
    // 已排入重读时忽略这次冲突，不要提前清掉搜索词和视角。新版由 revision 变化加载。
    request?.abort();
    if (next.revision === selected.revision) setReload(n => n + 1);
  }

  async function readPart<T>(
    part: PreviewPart, signal: AbortSignal, read: (item: AtlasSharedProject, operation: AbortSignal) => Promise<T>,
  ) {
    // 新总览加载期间保留搜索词和视角。旧画布发起的操作仍归旧版，不能拿新版编号查详情。
    const operation = part === "overview" ? signal : AbortSignal.any([displayed.current!, signal]);
    const item = current.current;
    await whenVisible();
    operation.throwIfAborted();
    try {
      const result = await read(item, operation);
      await whenVisible();
      operation.throwIfAborted();
      if (retry.current === part) retry.current = undefined;
      return result;
    } catch (error) {
      await whenVisible();
      operation.throwIfAborted();
      // 同一次冲突只刷新一次，搜索或文件成功前不能由总览成功重置。
      if (!retry.current && error instanceof APIError && error.status === 409 && error.code === "atlas_changed") {
        retry.current = part;
        await reloadProject();
      }
      throw error;
    }
  }

  useLayoutEffect(() => {
    const node = host.current!;
    const theme = () => document.documentElement.dataset.theme === "light" ? "light" : "dark";
    const mounted = mountAtlasViewer({
      root: node.shadowRoot ?? node.attachShadow({ mode: "open" }),
      css: viewerCSS,
      theme: theme(),
      locale: language.current.locale,
      hideBrand: true,
      onRefresh: () => {
        retry.current = undefined;
        return reloadProject();
      },
      searchGraph: (query, filter, signal) => readPart("search", signal, item => searchSharedAtlas(item, query, filter)),
      loadFileSymbols: (path, signal) => readPart("fileSymbols", signal, (item, operation) =>
        readSharedAtlasPage<FileSymbols>(item, "fileSymbols", operation, { path }, whenVisible)),
    });
    viewer.current = mounted;
    const themeObserver = new MutationObserver(() => mounted.setTheme?.(theme(), { fromHost: true }));
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => {
      themeObserver.disconnect();
      viewer.current = undefined;
      mounted.destroy();
    };
  }, []);

  useLayoutEffect(() => {
    viewer.current?.setLocale?.(locale, { fromHost: true });
  }, [locale]);

  useLayoutEffect(() => {
    const mounted = viewer.current!;
    const abort = new AbortController();
    active.current = abort;
    const projectChanged = current.current.id !== project.id;
    current.current = project;
    if (projectChanged) {
      retry.current = undefined;
      // 切换共享项目时立即收起旧画布，避免加载中或版本冲突（409）时残留上一项目的节点与符号。
      mounted.setGraph(null);
    }
    mounted.setBusy(true);
    mounted.setStatus(language.current.t("正在读取图谱…"));
    void readPart("overview", abort.signal, (item, operation) =>
      readSharedAtlasPage<AtlasGraphPayload>(item, "overview", operation, {}, whenVisible)).then(graph => {
      if (abort.signal.aborted) return;
      displayed.current = abort.signal;
      mounted.setGraph(graph);
      mounted.setStatus("");
    }).catch((error: unknown) => {
      if (abort.signal.aborted) return;
      mounted.setGraph(null);
      mounted.setStatus(error instanceof Error ? error.message : String(error), "error");
    }).finally(() => {
      if (!abort.signal.aborted) mounted.setBusy(false);
    });
    return () => abort.abort();
  }, [project.id, project.revision, reload]);

  return <div ref={host} className="workroom-atlas-viewer" data-atlas-shared-preview />;
}

export function SharedAtlasProjects({ visible, onOpen, onClose }: {
  visible: boolean;
  onOpen: (target: AtlasSharedOpened) => void;
  onClose?: () => void;
}) {
  const { t, locale } = useUiLanguage();
  const client = useQueryClient();
  const pickerRef = useRef<HTMLDetailsElement>(null);
  const [selected, setSelected] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [filterText, setFilterText] = useState("");
  const [opening, setOpening] = useState(false);
  const [pruning, setPruning] = useState(false);
  const [showUnavailable, setShowUnavailable] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const query = useQuery<AtlasSharedProjects>({
    queryKey: ["atlas-shared-projects"],
    queryFn: () => api(library),
    enabled: visible,
    // 放宽共享库后台轮询到 15s，减少无谓磁盘元数据扫描；手动清理/刷新仍会立即重拉。
    refetchInterval: visible ? 15000 : false,
    staleTime: 8000,
  });

  useEffect(() => {
    const onOutside = (event: PointerEvent) => {
      if (!pickerRef.current?.contains(event.target as Node)) {
        pickerRef.current?.removeAttribute("open");
        setPickerOpen(false);
      }
    };
    document.addEventListener("pointerdown", onOutside);
    return () => document.removeEventListener("pointerdown", onOutside);
  }, []);

  const allProjects = query.data?.projects ?? [];
  const nameCounts = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of allProjects) {
      map.set(item.name, (map.get(item.name) ?? 0) + 1);
    }
    return map;
  }, [allProjects]);

  const keyword = filterText.trim().toLowerCase();
  const matchesFilter = (item: AtlasSharedProject) => {
    if (!keyword) return true;
    return item.name.toLowerCase().includes(keyword)
      || item.branch.toLowerCase().includes(keyword)
      || item.path.toLowerCase().includes(keyword);
  };
  const availableProjects = allProjects.filter(item => item.available && matchesFilter(item));
  const unavailableProjects = allProjects.filter(item => !item.available && matchesFilter(item));
  const totalUnavailableCount = allProjects.filter(item => !item.available).length;
  const project = allProjects.find(item => item.id === selected);
  const time = project && new Date(project.updatedAt);
  const unavailableExpanded = showUnavailable || availableProjects.length === 0;

  async function openProject(item: AtlasSharedProject) {
    setOpening(true);
    setError("");
    setNotice("");
    try {
      const result = await api<AtlasSharedOpened>(library + "/" + item.id + "/open", { confirm: true });
      for (const key of ["workroom-projects", "conversation-projects", "atlas-project-threads", "threads"]) {
        void client.invalidateQueries({ queryKey: [key] });
      }
      onOpen(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setOpening(false);
    }
  }

  async function pruneUnavailable() {
    if (pruning || !totalUnavailableCount) return;
    setPruning(true);
    setError("");
    setNotice("");
    try {
      const result = await api<AtlasSharedPruned>(library + "/prune", { confirm: true }, true);
      if (project && !project.available) setSelected("");
      setShowUnavailable(false);
      setNotice(t("已清理 {count} 条失效共享记录。", { count: result.removed }));
      await query.refetch();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPruning(false);
    }
  }

  function pickSharedProject(item: AtlasSharedProject) {
    setSelected(item.id);
    setError("");
    setNotice("");
    pickerRef.current?.removeAttribute("open");
    setPickerOpen(false);
  }

  const renderChip = (item: AtlasSharedProject) => {
    const duplicate = (nameCounts.get(item.name) ?? 0) > 1;
    const parent = duplicate ? parentFolder(item.path) : "";
    return (
      <button
        type="button"
        key={item.id}
        className={"atlas-shared-chip" + (item.available ? "" : " is-unavailable")}
        data-atlas-shared-project={item.id}
        aria-pressed={item.id === selected}
        disabled={opening || pruning}
        title={item.path}
        onClick={() => pickSharedProject(item)}
      >
        <span className="atlas-shared-chip-name">{item.name}</span>
        {parent && <small className="atlas-shared-chip-parent">{parent}</small>}
        {item.branch && <small className="atlas-shared-chip-branch">{item.branch}</small>}
      </button>
    );
  };

  const renderProjectDirectory = () => (
    <>
      {allProjects.length > 4 && (
        <div className="atlas-shared-search-row">
          <input
            type="search"
            className="atlas-shared-search"
            value={filterText}
            placeholder={t("筛选共享仓库、分支或路径…")}
            onChange={event => setFilterText(event.target.value)}
          />
        </div>
      )}
      <nav className="atlas-shared-chip-grid" aria-label={t("共享仓库")}>
        {availableProjects.map(renderChip)}
        {!availableProjects.length && keyword && (
          <span className="atlas-shared-notice">{t("没有匹配的可用共享仓库。")}</span>
        )}
      </nav>
      {totalUnavailableCount > 0 && (
        <div className="atlas-shared-unavailable-bar">
          {availableProjects.length > 0 && (
            <button
              type="button"
              className="atlas-shared-toggle"
              data-atlas-shared-unavailable-toggle
              aria-expanded={unavailableExpanded}
              disabled={opening || pruning}
              onClick={() => setShowUnavailable(open => !open)}
            >
              {t("已移动或失效目录 ({count})", { count: totalUnavailableCount })}
            </button>
          )}
          <button
            type="button"
            className="atlas-shared-prune"
            data-atlas-shared-prune
            disabled={opening || pruning}
            onClick={() => void pruneUnavailable()}
          >
            {pruning ? t("清理中…") : t("清理失效记录")}
          </button>
        </div>
      )}
      {unavailableProjects.length > 0 && unavailableExpanded && (
        <div className="atlas-shared-chip-grid atlas-shared-unavailable-list" aria-label={t("已移动或失效目录")}>
          {unavailableProjects.map(renderChip)}
        </div>
      )}
    </>
  );

  return <section className="atlas-shared-library" aria-label={t("共享仓库")}>
    <header className="atlas-shared-bar">
      {onClose && (
        <button type="button" className="atlas-shared-back-btn" data-atlas-shared-projects aria-pressed="true"
          onClick={onClose}>
          ← {t("返回图谱")}
        </button>
      )}
      <details
        ref={pickerRef}
        className="atlas-shared-picker"
        onToggle={event => setPickerOpen(event.currentTarget.open)}
      >
        <summary className="atlas-shared-picker-trigger" title={project?.path || t("选择共享仓库")}>
          <UiIcon name="folder-open" size="sm" />
          <strong>{project ? project.name : t("共享仓库 ({count})", { count: allProjects.length })}</strong>
          {project?.branch && <span className="atlas-shared-picker-branch">{project.branch}</span>}
          <span className="atlas-shared-picker-caret" aria-hidden="true">▾</span>
        </summary>
        {pickerOpen && (
          <div className="atlas-shared-picker-popover">
            {renderProjectDirectory()}
          </div>
        )}
      </details>
      {project && (
        <div className="atlas-shared-bar-meta">
          <code className="atlas-shared-bar-path" data-atlas-shared-path title={project.path}>{project.path}</code>
          <span className="atlas-shared-bar-time" title={query.data?.cachePath}>
            {project.host}{time && " · " + time.toLocaleString(locale)}
          </span>
          {project.available
            ? <button type="button" className="atlas-shared-open-btn" data-atlas-open-shared-project disabled={opening}
                onClick={() => void openProject(project)}>{t("在 Modot 打开")}</button>
            : <span className="atlas-shared-moved-tag">{t("原目录已移动")}</span>}
        </div>
      )}
      {!project && totalUnavailableCount > 0 && (
        <button type="button" className="atlas-shared-prune" data-atlas-shared-prune disabled={opening || pruning}
          onClick={() => void pruneUnavailable()}>
          {pruning ? t("清理中…") : t("清理失效记录 ({count})", { count: totalUnavailableCount })}
        </button>
      )}
    </header>
    {notice && <p role="status" className="atlas-shared-banner">{notice}</p>}
    {(error || query.error) && <p role="alert" className="atlas-shared-banner is-error">{error || query.error?.message}</p>}
    {project ? (
      <SharedCanvas project={project} visible={visible}
        onRefresh={async () => (await query.refetch({ cancelRefetch: false })).data} />
    ) : (
      <div className="atlas-shared-empty-stage">
        <div className="atlas-empty-card atlas-shared-landing-card">
          <div className="atlas-shared-landing-head">
            <h2>{t("共享仓库图谱库")}</h2>
            <p>{t("仅收纳已绑定 Git 的仓库并按仓库名统一归档；点选即可秒开预览，选中后顶部自动收拢释放全部画布空间。")}</p>
          </div>
          {query.isPending && <p role="status">{t("正在读取共享仓库…")}</p>}
          {query.isSuccess && !allProjects.length && <p>{t("共享目录里还没有绑定 Git 的仓库图谱。")}</p>}
          {query.isSuccess && allProjects.length > 0 && renderProjectDirectory()}
        </div>
      </div>
    )}
  </section>;
}
