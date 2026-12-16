import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  mountAtlasViewer, type AtlasFile, type AtlasGraphPayload, type AtlasSymbolsPayload, type AtlasViewerController,
} from "../../../atlas-ui/viewer.js";
import viewerCSS from "../../../atlas-ui/viewer.css?raw";
import modeCSS from "./atlas-interface-mode.css?raw";
import { api, APIError } from "./client";
import { AtlasSidecar } from "./AtlasSidecar";
import { UiIcon } from "./UiIcon";
import type { AtlasSharedProject, NativeAtlasCheckReceipt, NativeAtlasCheckReceipts, NativeAtlasSearchResult, NativeAtlasSource } from "./generated";
import { useUiLanguage } from "./UiLanguage";
import type { WorkroomFileTarget } from "./WorkroomChangeLink";
import {
  ATLAS_SIDECAR_CHANGED_EVENT,
  atlasPreviewPath, atlasThreadPath, loadAtlasSection, pinAtlasBaseline, readAtlasSidecar, readSharedAtlasPage,
  updateAtlasSidecar, verifyAtlasCheckReceipt,
  type AtlasFocusRequest, type AtlasOwner,
} from "./workroomAtlasData";

const sha256 = /^[0-9a-f]{64}$/;

type GraphBinding = { scope: string; revision: string };
type FileSymbols = AtlasSymbolsPayload & { path?: string };
type AtlasDiff = { path: string; text: string };

async function readSource(owner: AtlasOwner, binding: GraphBinding, symbolId: string, signal: AbortSignal) {
  signal.throwIfAborted();
  const source = await api<NativeAtlasSource>(atlasPreviewPath(owner, { section: "source", ...binding, symbolId }));
  signal.throwIfAborted();
  if (!source.path || typeof source.path !== "string" || !sha256.test(source.sha256) ||
      !Number.isSafeInteger(source.startLine) || source.startLine < 1 ||
      !Number.isSafeInteger(source.endLine) || source.endLine < source.startLine ||
      typeof source.text !== "string" || typeof source.historical !== "boolean") {
    throw new APIError(502, "protocol", "图谱源码回执不完整，请重新读取。");
  }
  return source;
}

function appTheme() {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

type CheckRun = { id: string; label: string; revision?: string };

function PreviewChecks({ owner, run, binding, onOpenCheck }: {
  owner: AtlasOwner; run: CheckRun; binding?: GraphBinding;
  onOpenCheck: (runId: string, operationId: string) => void;
}) {
  const { t } = useUiLanguage();
  const reading = useRef<AbortController | undefined>(undefined);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  useLayoutEffect(() => () => reading.current?.abort(), []);
  const checks = useQuery({
    queryKey: ["atlas-preview-checks", owner.conversationId, owner.resourceId, owner.scopeRevision, run.id, run.revision, binding],
    queryFn: async ({ signal }) => {
      if (!binding) throw Error(t("图谱范围已变化，请重新读取。"));
      const result = await api<NativeAtlasCheckReceipts>(
        atlasPreviewPath(owner, { section: "receipts", runId: run.id, ...binding }),
      );
      signal.throwIfAborted();
      if (result.runId !== run.id) throw Error(t("检查回执与所选运行不一致。"));
      return result.receipts;
    },
    enabled: !!binding,
    retry: false,
  });

  async function openCheck(receipt: NativeAtlasCheckReceipt) {
    if (reading.current) return;
    const request = new AbortController();
    reading.current = request;
    setPending(true);
    setError("");
    try {
      const checkedRun = await verifyAtlasCheckReceipt(
        owner.conversationId, receipt.evidenceRef, receipt.operationId, run.id, request.signal,
      );
      onOpenCheck(checkedRun, receipt.operationId);
    } catch (error) {
      if (!request.signal.aborted) setError(error instanceof Error ? error.message : String(error));
    } finally {
      if (!request.signal.aborted) {
        reading.current = undefined;
        setPending(false);
      }
    }
  }

  const failure = error || checks.error?.message;
  return <>
    {checks.isPending && <p role="status">{t("正在读取检查回执…")}</p>}
    {failure && <p role="alert">{failure}</p>}
    {checks.isSuccess && !checks.data.length && <p>{t("所选运行没有保留的检查回执。")}</p>}
    {checks.isSuccess && checks.data.length > 0 && <ul>
      {checks.data.map(receipt => <li key={receipt.stepId}>
        <button type="button" disabled={pending} data-atlas-preview-check-receipt={receipt.evidenceRef}
          onClick={() => void openCheck(receipt)}>
          {receipt.title}
        </button>
        <span>{t(receipt.outcome === "passed" ? "检查通过" : "检查失败")}
          {receipt.status === "stale" && " · " + t("未核对当前版本")}
        </span>
      </li>)}
    </ul>}
  </>;
}

function SummaryEditor({ owner, revision, files, onSaved, onClose }: {
  owner: AtlasOwner; revision: string; files: readonly AtlasFile[]; onSaved: () => void; onClose: () => void;
}) {
  const { t } = useUiLanguage();
  const [path, setPath] = useState("");
  const [summary, setSummary] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  async function save() {
    setSaving(true);
    setError("");
    try {
      await api(atlasThreadPath(owner.conversationId) + "/atlas-preview/annotation", {
        resourceId: owner.resourceId, scopeRevision: owner.scopeRevision, path, summary, revision,
      });
      onSaved();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setSaving(false);
    }
  }
  return <form className="workroom-atlas-controls atlas-summary-editor" onSubmit={event => {event.preventDefault(); void save();}}>
    <select aria-label={t("文件")} data-atlas-summary-target disabled={saving} value={path}
      onChange={event => {
        const selected = files.find(file => file.path === event.target.value);
        setPath(event.target.value);
        setSummary(selected?.annotationSource === "ai" ? selected.summary : "");
      }}>
      <option value="">{t("选择文件")}</option>
      {files.map(file => <option key={file.path} value={file.path}>{file.path}</option>)}
    </select>
    <textarea aria-label={t("白话说明")} data-atlas-summary-text value={summary}
      disabled={saving} onChange={event => setSummary(event.target.value)} />
    <button type="submit" data-atlas-save-summary disabled={saving || !revision || !path || !summary.trim()}>{t("保存")}</button>
    <button type="button" disabled={saving} onClick={onClose}>{t("关闭")}</button>
    {error && <p role="alert">{error}</p>}
  </form>;
}

export default function AtlasCanvas({ owner, fileRevision, onOpenFile, runs, onOpenCheck, focusRequest, onFocusApplied }: {
  owner: AtlasOwner; fileRevision: number | string; onOpenFile: (target: WorkroomFileTarget) => void;
  runs: readonly CheckRun[];
  onOpenCheck: (runId: string, operationId: string) => void;
  focusRequest?: AtlasFocusRequest;
  onFocusApplied?: (serial: number) => void;
}) {
  const { locale, t } = useUiLanguage();
  const language = useRef({ locale, t });
  language.current = { locale, t };
  const { conversationId, resourceId, scopeRevision } = owner;
  const ownerKey = JSON.stringify([conversationId, resourceId, scopeRevision]);
  const host = useRef<HTMLDivElement>(null);
  const dockRef = useRef<HTMLDivElement>(null);
  const viewer = useRef<AtlasViewerController | undefined>(undefined);
  const binding = useRef<GraphBinding | undefined>(undefined);
  const sharedProject = useRef<AtlasSharedProject | undefined>(undefined);
  const canOpenSaved = useRef(true);
  const openFile = useRef(onOpenFile);
  openFile.current = onOpenFile;
  const [refresh, setRefresh] = useState(0);
  const [selection, setSelection] = useState({ ownerKey, scope: "working" });
  const scope = selection.ownerKey === ownerKey ? selection.scope : "working";
  const [graphBinding, setGraphBinding] = useState<GraphBinding>();
  const [files, setFiles] = useState<AtlasFile[]>([]);
  const [editingSummary, setEditingSummary] = useState(false);
  const [summarySaved, setSummarySaved] = useState(false);
  const [showChecks, setShowChecks] = useState(false);
  const [showSidecar, setShowSidecar] = useState(false);
  const [fileSelection, setFileSelection] = useState({ ownerKey, path: "" });
  const [sidecarIssue, setSidecarIssue] = useState("");
  const sidecarOpen = showSidecar && scope === "working";
  const sidecarToggle = useRef<HTMLButtonElement>(null);
  const [runChoice, setRunChoice] = useState("");
  const [inspectorOffset, setInspectorOffset] = useState({ right: 0, bottom: 0 });
  const [dockClearance, setDockClearance] = useState(0);
  // Check receipts belong to the open conversation, not another checkout's snapshot.
  const selectedRun = scope.startsWith("repo:") ? undefined : runs.find(run => run.id === runChoice) ?? runs[0];
  const queryClient = useQueryClient();
  const sidecar = useQuery({
    queryKey: ["atlas-sidecar", ownerKey],
    queryFn: () => readAtlasSidecar(owner, sidecarOpen),
    refetchInterval: query => {
      const state = query.state.data?.state;
      return state === "queued" || state === "running" ||
        query.state.data?.details?.questions.some(q => q.state === "running") ? 650 : false;
    },
    retry: false,
  });
  const lastSidecarUpdate = useRef<{ ownerKey: string; updatedAt: number | null; state?: string } | undefined>(undefined);
  useEffect(() => {
    const result = sidecar.data;
    if (!result) return;
    const previous = lastSidecarUpdate.current;
    lastSidecarUpdate.current = { ownerKey, updatedAt: result.updatedAt, state: result.state };
    if (previous?.state !== result.state) {
      window.dispatchEvent(new Event(ATLAS_SIDECAR_CHANGED_EVENT));
    }
    if ((result.state === "ready" || result.partial) &&
        previous?.ownerKey === ownerKey && previous.updatedAt !== result.updatedAt) {
      setRefresh(value => value + 1);
    }
  }, [ownerKey, sidecar.data]);

  useLayoutEffect(() => {
    const node = host.current;
    if (!node) return;
    const mounted = new AbortController();
    setFiles([]);
    setSidecarIssue("");
    const owner = { conversationId, resourceId, scopeRevision };
    const root = node.shadowRoot ?? node.attachShadow({ mode: "open" });

    async function readGraphPart<T>(signal: AbortSignal,
      read: (active: GraphBinding, operation: AbortSignal) => Promise<T>) {
      const operation = signal ? AbortSignal.any([mounted.signal, signal]) : mounted.signal;
      const active = binding.current;
      if (!active) {
        throw Error(language.current.t(sharedProject.current ? "已打开共享图谱，正在核对当前检出目录…" : "图谱范围已变化，请重新读取。"));
      }
      const result = await read(active, operation);
      operation.throwIfAborted();
      if (binding.current !== active) throw Error(language.current.t("图谱范围已变化，请重新读取。"));
      return result;
    }

    const loadSection = <T,>(section: string, signal: AbortSignal, query: Record<string, string> = {}) =>
      readGraphPart(signal, (active, operation) => loadAtlasSection<T>(owner, { section, ...active, ...query }, operation));

    const instance = mountAtlasViewer({
      root, css: viewerCSS + modeCSS, theme: appTheme(), locale: language.current.locale,
      hideBrand: true,
      onSelectFile: path => setFileSelection({ ownerKey, path }),
      onLayoutChange: layout => {
        setInspectorOffset(old => {
          const right = layout.inspectorOpen && layout.dock === "right" ? layout.width : 0;
          const bottom = layout.inspectorOpen && layout.dock === "bottom" ? layout.height : 0;
          return old.right === right && old.bottom === bottom ? old : { right, bottom };
        });
      },
      onRefresh: () => {
        setRefresh(value => value + 1);
        void queryClient.invalidateQueries({ queryKey: ["atlas-sidecar", ownerKey] });
      },
      onSelectScope: nextScope => {
        binding.current = undefined;
        sharedProject.current = undefined;
        setEditingSummary(false);
        setSummarySaved(false);
        setSelection({ ownerKey, scope: nextScope });
      },
      onPinBaseline: async title => {
        try {
          await pinAtlasBaseline(owner, title);
          if (mounted.signal.aborted) return;
          setRefresh(value => value + 1);
        } catch (error) {
          if (!mounted.signal.aborted) instance.setStatus(error instanceof Error ? error.message : String(error), "error");
        }
      },
      onAnnotate: async target => {
        setShowSidecar(true);
        setSidecarIssue("");
        try {
          const result = await updateAtlasSidecar(owner, { action: "annotate", target });
          if (mounted.signal.aborted) return { ok: false };
          void queryClient.invalidateQueries({ queryKey: ["atlas-sidecar", ownerKey] });
          return result.state === "error" || result.state === "unavailable"
            ? { ok: false, error: result.message }
            : { ok: true };
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          if (!mounted.signal.aborted) setSidecarIssue(message);
          return { ok: false, error: message };
        }
      },
      loadSymbols: signal => sharedProject.current
        ? readSharedAtlasPage<AtlasSymbolsPayload>(sharedProject.current, "symbols",
          signal ? AbortSignal.any([mounted.signal, signal]) : mounted.signal)
        : loadSection<AtlasSymbolsPayload>("symbols", signal),
      loadFileSymbols: (path, signal) => loadSection<FileSymbols>("fileSymbols", signal, { path }),
      searchGraph: (query, filter, signal) => readGraphPart(signal, (active) =>
        api<NativeAtlasSearchResult>(atlasPreviewPath(owner, { section: "search", ...active, query, filter }))),
      loadDiff: (path, signal) => loadSection<AtlasDiff>("diff", signal, { path }),
      loadSymbolDiff: (symbolId, signal) => loadSection<AtlasDiff>("symbolDiff", signal, { symbolId }),
      loadSource: (symbolId, signal) => readGraphPart(signal,
        (active, operation) => readSource(owner, active, symbolId, operation)),
      onOpenExternalSource: (symbolId, displayed, signal) => readGraphPart(signal, async (active, operation) => {
        const checked = await readSource(owner, active, symbolId, operation);
        if (binding.current !== active || checked.historical || displayed.historical ||
            checked.path !== displayed.path || checked.startLine !== displayed.startLine ||
            checked.sha256 !== displayed.sha256) {
          throw Error(language.current.t("源码定位已变化，请重新读取图谱。"));
        }
        openFile.current({ ...owner, path: checked.path, line: checked.startLine, revision: checked.sha256 });
      }),
    });
    viewer.current = instance;
    const theme = new MutationObserver(() => instance.setTheme?.(appTheme(), { fromHost: true }));
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => {
      mounted.abort();
      theme.disconnect();
      binding.current = undefined;
      sharedProject.current = undefined;
      canOpenSaved.current = true;
      viewer.current = undefined;
      instance.destroy();
    };
  }, [conversationId, resourceId, scopeRevision, ownerKey, queryClient]);

  useLayoutEffect(() => {
    viewer.current?.setLocale?.(locale, { fromHost: true });
  }, [locale]);

  // 旁问的文件变化标记来自新图的文件指纹。等读图完成后再取详情，避免沿用刷新前的判断。
  const sidecarRevision = sidecarOpen ? graphBinding?.revision : fileRevision;
  useEffect(() => {
    if (sidecarRevision !== undefined) {
      void queryClient.invalidateQueries({ queryKey: ["atlas-sidecar", ownerKey] });
    }
  }, [sidecarRevision, ownerKey, queryClient, sidecarOpen]);

  useEffect(() => {
    const instance = viewer.current;
    if (!instance) return;
    const request = new AbortController();
    setGraphBinding(undefined);
    instance.setBusy(true);
    instance.setStatus(language.current.t("正在读取图谱…"));
    const owner = { conversationId, resourceId, scopeRevision };
    const loadGraph = async () => {
      if (canOpenSaved.current && scope === "working") {
        canOpenSaved.current = false;
        try {
          const shared = await api<AtlasSharedProject | null>(atlasPreviewPath(owner, { section: "shared" }));
          if (shared) {
            const saved = await readSharedAtlasPage<AtlasGraphPayload>(shared, "overview", request.signal);
            request.signal.throwIfAborted();
            sharedProject.current = shared;
            instance.setGraph({ ...saved, runId: conversationId, activeScope: "working", timelinePending: true });
            instance.setStatus(language.current.t("已打开共享图谱，正在核对当前检出目录…"));
            instance.setBusy(false);
          }
        } catch (error) {
          if (request.signal.aborted) throw error;
        }
      }
      request.signal.throwIfAborted();
      return loadAtlasSection<AtlasGraphPayload>(owner, { section: "overview", scope }, request.signal);
    };
    void loadGraph()
      .then(graph => {
        if (request.signal.aborted) return;
        if (graph.runId !== conversationId || graph.activeScope !== scope || !sha256.test(graph.revision)) {
          throw new APIError(409, "atlas_changed", language.current.t("图谱范围已变化，请重新读取。"));
        }
        const active = { scope, revision: graph.revision };
        binding.current = active;
        sharedProject.current = undefined;
        instance.setGraph(graph);
        instance.setStatus("");
        setGraphBinding(active);
        setFiles((graph.overview?.files ?? []).filter(file => file.change !== "removed"));
      })
      .catch((error: unknown) => {
        if (request.signal.aborted) return;
        binding.current = undefined;
        if (!sharedProject.current) instance.setGraph(null, "", scope);
        instance.setStatus(error instanceof Error ? error.message : String(error), "error");
      })
      .finally(() => { if (!request.signal.aborted) instance.setBusy(false); });
    return () => request.abort();
  }, [conversationId, resourceId, scopeRevision, fileRevision, refresh, scope]);

  useEffect(() => {
    if (!graphBinding || !viewer.current || !focusRequest?.path) return;
    viewer.current.focusFile(focusRequest.path);
    onFocusApplied?.(focusRequest.serial);
  }, [graphBinding, focusRequest, onFocusApplied]);

  const sidecarRunning = sidecar.data?.state === "queued" || sidecar.data?.state === "running";
  const sidecarLabels = {
    idle: "",
    queued: sidecar.data?.message || t("等待解读代码"),
    running: sidecar.data?.message || t("正在解读代码…"),
    ready: sidecar.data?.message || t("白话已更新"),
    error: sidecar.data?.message || t("图谱副核心未能完成解读"),
    unavailable: sidecar.data?.message || t("没有可用的图谱模型连接"),
  };
  const sidecarStatusText = sidecarIssue || sidecar.error?.message || (sidecar.data ? sidecarLabels[sidecar.data.state] : "");
  async function changeSidecar(action: "refresh" | "cancel") {
    if (action === "refresh") setShowSidecar(true);
    setSidecarIssue("");
    try {
      // 更新接口只回摘要，避免用它覆盖旁问中仍在显示的步骤和提问。
      await updateAtlasSidecar(owner, { action });
      void queryClient.invalidateQueries({ queryKey: ["atlas-sidecar", ownerKey] });
    } catch (reason) {
      setSidecarIssue(reason instanceof Error ? reason.message : String(reason));
    }
  }

  const hasFloatingControls = Boolean(
    selectedRun
    || (scope === "working" && graphBinding)
    || summarySaved
    || sidecarStatusText
    || (sidecar.data && sidecar.data.state !== "idle"),
  );
  // 动态量测底部悬浮工具坞高度，经 CSS 变量透传进 ShadowDOM，确保浮层详情面板绝不遮挡工具坞按钮。
  useLayoutEffect(() => {
    const node = dockRef.current;
    const stage = node?.parentElement;
    if (!hasFloatingControls || !node || !stage) {
      setDockClearance(0);
      return;
    }
    const sync = () => {
      const { height, width } = node.getBoundingClientRect();
      // 两侧留给缩放和图层按钮。长错误提示或收窄画布时把工具坞上移一行。
      const room = (stage.clientWidth - inspectorOffset.right - width) / 2;
      const lift = room < 170 ? 44 : 0;
      node.style.setProperty("--atlas-dock-lift", lift + "px");
      const next = height > 0 ? Math.ceil(height) + 26 + lift : 64;
      setDockClearance(old => (old === next ? old : next));
    };
    sync();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(sync);
    observer.observe(node);
    observer.observe(stage);
    return () => observer.disconnect();
  }, [hasFloatingControls, inspectorOffset.right]);
  const stageStyle = {
    "--atlas-inspector-right": `${inspectorOffset.right}px`,
    "--atlas-inspector-bottom": `${inspectorOffset.bottom}px`,
    "--av-float-bottom-inset": `${dockClearance}px`,
  } as CSSProperties;

  return <div className="atlas-split">
  <div className="atlas-canvas-stage" style={stageStyle}>
    <div className="workroom-atlas-viewer" data-modot-atlas-preview ref={host} />
    {scope === "working" && editingSummary && (
      <div className="atlas-floating-popover" role="region" aria-label={t("编辑白话")}>
        <div className="atlas-floating-popover-head">
          <strong>{t("编辑白话")}</strong>
          <button type="button" className="atlas-floating-popover-close" aria-label={t("关闭")} onClick={() => setEditingSummary(false)}>×</button>
        </div>
        <SummaryEditor owner={owner} files={files} revision={graphBinding?.revision ?? ""}
          onSaved={() => {setEditingSummary(false); setSummarySaved(true); setRefresh(value => value + 1);}}
          onClose={() => setEditingSummary(false)} />
      </div>
    )}
    {showChecks && selectedRun && (
      <section className="atlas-floating-popover workroom-atlas-preview-checks" aria-label={t("检查回执")}>
        <div className="atlas-floating-popover-head">
          <strong>{t("检查回执")}</strong>
          <button type="button" className="atlas-floating-popover-close" aria-label={t("关闭")} onClick={() => setShowChecks(false)}>×</button>
        </div>
        <nav className="workroom-atlas-controls workroom-atlas-history" aria-label={t("运行时间轴")}>
          {runs.map(run => <button key={run.id} type="button" data-atlas-preview-check-run={run.id}
            title={run.id} aria-pressed={selectedRun.id === run.id} onClick={() => setRunChoice(run.id)}>
            {run.label}
          </button>)}
        </nav>
        <PreviewChecks key={JSON.stringify([graphBinding, selectedRun.id])} owner={owner} run={selectedRun}
          binding={graphBinding} onOpenCheck={onOpenCheck} />
      </section>
    )}
    {hasFloatingControls && (
      <div ref={dockRef} className="workroom-atlas-controls atlas-floating-dock" data-atlas-floating-dock>
        {scope === "working" && <button type="button" data-atlas-sidecar-open ref={sidecarToggle}
          aria-expanded={sidecarOpen} title={t("图谱副核心")}
          onClick={() => setShowSidecar(value => !value)}><UiIcon name="sparkles" size="sm" />{t("旁问")}</button>}
        {selectedRun && <button type="button" data-atlas-preview-checks aria-expanded={showChecks}
          onClick={() => { setShowChecks(value => !value); setEditingSummary(false); }}>{t("检查回执")}</button>}
        {scope === "working" && !!graphBinding && files.length > 0 && <button type="button" data-atlas-edit-summary aria-expanded={editingSummary}
          onClick={() => { setEditingSummary(value => !value); setShowChecks(false); setSummarySaved(false); }}>{t("编辑白话")}</button>}
        {summarySaved && <span className="atlas-floating-saved" role="status">{t("白话已保存")}</span>}
        {scope === "working" && !!graphBinding && <button type="button" data-atlas-sidecar-action={sidecarRunning ? "cancel" : "refresh"}
          onClick={() => void changeSidecar(sidecarRunning ? "cancel" : "refresh")}>{t(sidecarRunning ? "停止解读" : "更新白话")}</button>}
        {scope === "working" && sidecarStatusText &&
          <button type="button" className="workroom-atlas-sidecar-status"
            data-atlas-sidecar-state={sidecarIssue || sidecar.error ? "error" : sidecar.data?.state}
            title={sidecarStatusText} onClick={() => setShowSidecar(true)}>
            {sidecarRunning && !sidecarIssue && <span className="workroom-atlas-sidecar-spinner" aria-hidden="true" />}
            <span className="workroom-atlas-sidecar-text">{sidecarStatusText}</span>
          </button>}
      </div>
    )}
  </div>
  <AtlasSidecar key={ownerKey} owner={owner} open={sidecarOpen} status={sidecar.data}
    issue={sidecarIssue || sidecar.error?.message} files={files}
    revision={graphBinding?.scope === "working" ? graphBinding.revision : undefined}
    path={fileSelection.ownerKey === ownerKey ? fileSelection.path : ""}
    onSelect={path => setFileSelection({ ownerKey, path })}
    onLocate={path => viewer.current?.focusFile(path)}
    onUpdate={changeSidecar}
    onStatus={result => {
      queryClient.setQueryData(["atlas-sidecar", ownerKey], result);
      void queryClient.invalidateQueries({ queryKey: ["atlas-sidecar", ownerKey] });
    }}
    onClose={() => { setShowSidecar(false); sidecarToggle.current?.focus(); }} />
  </div>;
}
