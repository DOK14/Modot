// 管理当前会话的草稿、独立的临时产物、已写回的版本与会话成果/视频任务。
import { useEffect, useState } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { ConversationFileLink } from "./ResourceLinks";
import { useUiLanguage } from "./UiLanguage";
import { api } from "./client";
import type { Artifact, ArtifactRead } from "./generated";
import { isArtifactVideo, resolveArtifactVideoSource, type ResolvedArtifactVideo } from "./mediaStream";
import { RetainedDialog } from "./RetainedDialog";
import { Badge, Button, InlineAlert, UiIcon } from "./ui";
import { VideoPlayer } from "./VideoPlayer";

type VideoJobRow = {
  operationId: string;
  title: string;
  state: "queued" | "submitting" | "polling" | "completed" | "failed" | "unknown";
  background?: boolean;
  params?: { duration?: number; aspect_ratio?: string; resolution?: string; generate_audio?: boolean };
  updatedAt?: number;
  prompt?: string;
  code?: string;
  detail?: string;
  artifact?: { id: string; versionId: string; bytes?: number; mime?: string; ref?: string };
};
type ArtifactsResponse = { artifacts: Artifact[]; videoJobs?: VideoJobRow[] };
type MediaFilter = "all" | "video" | "image" | "other";

type Change = {
  id: string; taskId: string; projectPath: string; branch?: string; paths: string[];
  pathCount: number; active: boolean; uncertain: boolean; reverted?: boolean; updated: number;
};
type Output = {
  id: string; taskId: string; directory: string; names: string[]; hasMore: boolean; updated: number;
};
type ProjectFiles = { drafts: Change[]; rollbacks: Change[]; outputs: Output[] };
type Action = { kind: keyof ProjectFiles; id: string; action: "writeback" | "discard" | "rollback" | "clear" };

const actionLabels = { writeback: "写回草稿", discard: "丢弃草稿", rollback: "回滚改动", clear: "清理临时产物" };
const confirmation = {
  writeback: "将这批草稿写回项目。写回前会保留可回滚的原版。",
  discard: "丢弃这批未写回的草稿？项目原文件不受影响。",
  rollback: "把这批改动恢复到写回前的版本？",
  clear: "清理这个任务的临时产物？已写回的文件和草稿不受影响。",
};
const done = { writeback: "已写回，可回滚。", discard: "草稿已丢弃。", rollback: "已回滚这批改动。", clear: "临时产物已清理。" };

type FileScope = { conversationId:string; scopeRevision?:string; runId?:string; active?:boolean };
type FilePage = {files:{resourceId:string;resourceName:string;path:string;runId:string;updated:number;changeId:string;fileIndex:number}[];hasMore:boolean};

function formatVideoParams(params?: VideoJobRow["params"]) {
  if (!params) return "";
  const parts: string[] = [];
  if (typeof params.duration === "number") parts.push(`${params.duration} 秒`);
  if (params.resolution) parts.push(params.resolution);
  if (params.aspect_ratio) parts.push(params.aspect_ratio);
  if (params.generate_audio === true) parts.push("含音频");
  else if (params.generate_audio === false) parts.push("静音");
  return parts.join(" · ");
}

function InlineWorkVideo({
  conversationId,
  artifactId,
  versionId,
  title,
  fileName,
  mime,
  sizeBytes,
  visible,
  exporting,
  onExport,
  onReveal,
}: {
  conversationId: string;
  artifactId: string;
  versionId: string;
  title: string;
  fileName?: string;
  mime?: string;
  sizeBytes?: number;
  visible?: boolean;
  exporting?: boolean;
  onExport?: () => void;
  onReveal?: () => void;
}) {
  const [source, setSource] = useState<ResolvedArtifactVideo>();
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState("");
  const [reloadNonce, setReloadNonce] = useState(0);

  useEffect(() => {
    let active = true;
    let revokeUrl: (() => void) | undefined;
    setLoading(true);
    setErr("");
    resolveArtifactVideoSource({
      conversationId,
      artifactId,
      versionId,
      mime,
      fileName,
      sizeBytes,
    })
      .then(result => {
        if (!active) {
          result.revoke?.();
          return;
        }
        revokeUrl = result.revoke;
        setSource(result);
        setLoading(false);
      })
      .catch((reason: unknown) => {
        if (!active) return;
        setSource(undefined);
        setErr(reason instanceof Error ? reason.message : String(reason));
        setLoading(false);
      });
    return () => {
      active = false;
      revokeUrl?.();
    };
  }, [conversationId, artifactId, versionId, mime, fileName, sizeBytes, reloadNonce]);

  return (
    <div className="project-work-video">
      <VideoPlayer
        src={source?.src}
        title={title}
        fileName={source?.fileName || fileName}
        mime={source?.mime || mime}
        sizeBytes={source?.sizeBytes ?? sizeBytes}
        loading={loading}
        error={err}
        visible={visible}
        compact
        allowLightbox
        onReload={() => setReloadNonce(n => n + 1)}
        onExport={onExport}
        exporting={exporting}
        onReveal={onReveal ? () => onReveal() : undefined}
      />
    </div>
  );
}

function InlineWorkPreview({ conversationId, artifactId, versionId, title }: {
  conversationId: string;
  artifactId: string;
  versionId: string;
  title: string;
}) {
  const { t } = useUiLanguage();
  const preview = useQuery({
    queryKey: ["project-work-artifact-preview", conversationId, artifactId, versionId],
    queryFn: () => api<ArtifactRead>(
      `/api/v2/conversations/threads/${encodeURIComponent(conversationId)}/artifacts/${encodeURIComponent(artifactId)}/versions/${encodeURIComponent(versionId)}?offset=0`,
    ),
    retry: false,
  });
  if (preview.isPending) return <p className="project-panel-muted">{t("正在读取…")}</p>;
  if (preview.error) return <p className="project-panel-muted" role="alert">{preview.error.message}</p>;
  if (preview.data?.dataUrl) {
    return <img className="project-work-image" alt={title} src={preview.data.dataUrl} />;
  }
  return <pre className="project-work-text-preview">{preview.data?.text || ""}</pre>;
}

export function SessionArtifactsSection({ conversationId, open, onNotice, onFailure, onOpenArtifact }: {
  conversationId: string;
  open: boolean;
  onNotice: (text: string) => void;
  onFailure: (text: string) => void;
  onOpenArtifact?: (id: string, versionId: string, label: string, isImage: boolean) => void;
}) {
  const { t } = useUiLanguage();
  const [filter, setFilter] = useState<MediaFilter>("all");
  const [expandedId, setExpandedId] = useState<string>("");
  const [exporting, setExporting] = useState<string>("");
  const [locating, setLocating] = useState<string>("");
  const artifactsPath = "/api/v2/conversations/threads/" + encodeURIComponent(conversationId) + "/artifacts";
  const query = useQuery({
    queryKey: ["artifacts", conversationId],
    queryFn: () => api<ArtifactsResponse>(artifactsPath),
    enabled: open,
    refetchInterval: open ? 3000 : false,
    retry: false,
  });

  const artifacts = query.data?.artifacts ?? [];
  const videoJobs = query.data?.videoJobs ?? [];
  const jobByArtifactId = new Map<string, VideoJobRow>();
  const orphanJobs: VideoJobRow[] = [];
  const artifactIds = new Set(artifacts.map(a => a.id));
  for (const job of videoJobs) {
    if (job.state === "completed" && job.artifact?.id && artifactIds.has(job.artifact.id)) {
      jobByArtifactId.set(job.artifact.id, job);
    } else {
      orphanJobs.push(job);
    }
  }

  const classifyArtifact = (a: Artifact): Exclude<MediaFilter, "all"> => {
    const latest = a.versions.at(-1);
    const mime = latest?.mime || "";
    if (isArtifactVideo(mime, latest?.extension)) return "video";
    if (mime.startsWith("image/")) return "image";
    return "other";
  };

  const visibleJobs = filter === "all" || filter === "video" ? orphanJobs : [];
  const visibleArtifacts = artifacts.filter(a => filter === "all" || classifyArtifact(a) === filter);
  const totalCount = orphanJobs.length + artifacts.length;

  async function revealArtifact(artifactId: string) {
    const revealer = window.workbench?.revealLocation;
    if (!revealer || locating) return;
    setLocating(artifactId);
    onFailure("");
    onNotice("");
    try {
      await revealer({ target: "conversation-artifact", conversationId, artifactId });
    } catch (error) {
      onFailure(error instanceof Error ? error.message : String(error));
    } finally {
      setLocating("");
    }
  }

  async function downloadVersion(artifactId: string, versionId: string) {
    const key = artifactId + ":" + versionId;
    setExporting(key);
    onFailure("");
    onNotice("");
    try {
      const res = await window.workbench.exportOutput({ conversationId, artifactId, versionId });
      if (res.cancelled) onNotice(t("已取消导出"));
      else if (res.path) onNotice(t("已导出到 {path}", { path: res.path }));
    } catch (error) {
      onFailure(error instanceof Error ? error.message : String(error));
    } finally {
      setExporting("");
    }
  }

  const jobBadge = (state: VideoJobRow["state"]): { label: string; tone: "accent" | "warning" | "danger" | "neutral" | "success" } => {
    if (state === "queued" || state === "submitting" || state === "polling") return { label: "生成中", tone: "accent" };
    if (state === "completed") return { label: "已完成", tone: "success" };
    if (state === "unknown") return { label: "状态待核对", tone: "warning" };
    return { label: "生成失败", tone: "danger" };
  };

  return (
    <section aria-label={t("会话成果与视频任务")}>
      <div className="project-work-section-head">
        <h3>{t("会话成果与视频任务")}</h3>
        {totalCount > 1 && (
          <div className="project-work-filters" role="group" aria-label={t("按类型筛选")}>
            {(["all", "video", "image", "other"] as const).map(kind => (
              <button
                key={kind}
                type="button"
                className="project-work-filter"
                aria-pressed={filter === kind}
                onClick={() => setFilter(kind)}
              >
                {kind === "all" ? t("全部") : kind === "video" ? t("视频") : kind === "image" ? t("图片") : t("文档/其他")}
              </button>
            ))}
          </div>
        )}
      </div>
      {query.error && <InlineAlert tone="danger" title={query.error.message} />}
      {!totalCount && !query.error ? (
        <p className="project-panel-muted">{t(query.isPending ? "正在读取…" : "暂无会话成果或视频任务")}</p>
      ) : (
        <ul className="project-work-media-list">
          {visibleJobs.map(job => {
            const badge = jobBadge(job.state);
            const meta = formatVideoParams(job.params);
            return (
              <li key={"job:" + job.operationId}>
                <div className="project-work-head">
                  <div className="project-work-location" title={job.title}>{job.title}</div>
                  <Badge tone={badge.tone}>{badge.label}</Badge>
                </div>
                <small>
                  {[meta, `编号 ${job.operationId.slice(0, 8)}`, job.updatedAt ? new Date(job.updatedAt * 1000).toLocaleString() : ""]
                    .filter(Boolean)
                    .join(" · ")}
                </small>
                {job.prompt && <p className="project-work-media-note">{job.prompt}</p>}
                {job.detail && <p className="project-work-media-note">{job.detail}</p>}
              </li>
            );
          })}
          {visibleArtifacts.map(item => {
            const latest = item.versions.at(-1);
            if (!latest) return null;
            const linkedJob = jobByArtifactId.get(item.id);
            const mediaKind = classifyArtifact(item);
            const metaParts = [
              mediaKind === "video" ? formatVideoParams(linkedJob?.params) || "MP4 视频" : mediaKind === "image" ? "图片" : latest.mime,
              typeof latest.bytes === "number" ? `${(latest.bytes / 1024).toFixed(latest.bytes > 1024 * 1024 ? 0 : 1)} KB` : "",
              latest.created ? new Date(latest.created * 1000).toLocaleString() : "",
            ].filter(Boolean);
            const isExpanded = expandedId === item.id;
            const readable = item.permission === "read" && latest.state === "ready";
            const exportKey = item.id + ":" + latest.id;
            return (
              <li key={"artifact:" + item.id}>
                <div className="project-work-head">
                  <div className="project-work-location" title={item.title}>{item.title}</div>
                  <Badge tone={readable ? "success" : "warning"}>
                    {item.permission !== "read" ? "已撤权" : latest.state === "ready" ? "可用" : latest.state}
                  </Badge>
                </div>
                <small>{metaParts.join(" · ")}</small>
                {linkedJob?.prompt && <p className="project-work-media-note">{linkedJob.prompt}</p>}
                {readable && (
                  <div className="project-work-actions">
                    <Button
                      variant={onOpenArtifact ? "primary" : (isExpanded ? "secondary" : "primary")}
                      size="sm"
                      onClick={() => {
                        if (onOpenArtifact) {
                          onOpenArtifact(item.id, latest.id, item.title, mediaKind === "image");
                          return;
                        }
                        setExpandedId(old => (old === item.id ? "" : item.id));
                      }}
                    >
                      {onOpenArtifact
                        ? (mediaKind === "video" ? "播放视频" : "打开预览")
                        : (mediaKind === "video" ? (isExpanded ? "收起播放" : "播放视频") : (isExpanded ? "收起预览" : "预览"))}
                    </Button>
                    {typeof window.workbench?.revealLocation === "function" && (
                      <Button
                        variant="secondary"
                        size="sm"
                        loading={locating === item.id}
                        onClick={() => void revealArtifact(item.id)}
                      >
                        {t("定位文件")}
                      </Button>
                    )}
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={exporting === exportKey}
                      onClick={() => void downloadVersion(item.id, latest.id)}
                    >
                      {t("另存为")}
                    </Button>
                  </div>
                )}
                {isExpanded && readable && (
                  mediaKind === "video" ? (
                    <InlineWorkVideo
                      conversationId={conversationId}
                      artifactId={item.id}
                      versionId={latest.id}
                      title={item.title}
                      fileName={latest.extension && !item.title.endsWith(latest.extension) ? item.title + latest.extension : item.title}
                      mime={latest.mime}
                      sizeBytes={latest.bytes}
                      visible={open}
                      exporting={exporting === exportKey}
                      onExport={() => void downloadVersion(item.id, latest.id)}
                      onReveal={typeof window.workbench?.revealLocation === "function" ? () => void revealArtifact(item.id) : undefined}
                    />
                  ) : (
                    <InlineWorkPreview
                      conversationId={conversationId}
                      artifactId={item.id}
                      versionId={latest.id}
                      title={item.title}
                    />
                  )
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

// 只在打开面板时按页取文件。变更记录不属于临时产物，不提供清理动作。
function ConversationFiles({conversationId,scopeRevision,runId,active,url,onOpened}:FileScope & {url:string;onOpened:()=>void}) {
  const {t}=useUiLanguage();
  const query=useInfiniteQuery({
    queryKey:[url,scopeRevision,runId,active],
    initialPageParam:0,
    queryFn:({pageParam})=>api<FilePage>(url+"?offset="+pageParam),
    getNextPageParam:(last,_pages,offset)=>last.hasMore?offset+last.files.length:undefined,
    retry:false, gcTime:0,
  });
  const files=query.data?.pages.flatMap(page=>page.files)??[];
  const multiple=new Set(files.map(f=>f.resourceId)).size>1;
  return <section aria-label={t("会话文件")}><h3>{t("会话文件")}</h3>
    {query.error && <InlineAlert tone="danger" title={query.error.message}/>}
    {files.length>0 ? <ul>{files.map(file=><li key={file.resourceId+":"+file.path}>
      <ConversationFileLink conversationId={conversationId} resourceId={file.resourceId} path={file.path} onOpened={onOpened}
        review={{conversationId,resourceId:file.resourceId,changeId:file.changeId,fileIndex:file.fileIndex,runId:file.runId}}>
        <span>{multiple && <small>{file.resourceName} / </small>}{file.path}</span>
      </ConversationFileLink>
    </li>)}</ul> : !query.error && <p className="project-panel-muted">{t(query.isPending?"正在读取…":"暂无会话文件")}</p>}
    {query.hasNextPage && <Button size="sm" loading={query.isFetchingNextPage} onClick={()=>void query.fetchNextPage()}>{t("更多文件")}</Button>}
  </section>;
}

export function ProjectWork({ conversationId, open: controlledOpen, onOpenChange, onOpenArtifact, hasProject = true, scopeRevision, runId, active }: FileScope & {
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  onOpenArtifact?: (id: string, versionId: string, label: string, isImage: boolean) => void;
  hasProject?: boolean;
}) {
  const [localOpen, setLocalOpen] = useState(false);
  const client=useQueryClient();
  const open = controlledOpen ?? localOpen;
  const setOpen = (next: boolean) => {
    if (onOpenChange) onOpenChange(next);
    else setLocalOpen(next);
  };
  const [choice, setChoice] = useState<Action>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [failure, setFailure] = useState("");
  useEffect(() => {
    setChoice(undefined);
    setNotice("");
    setFailure("");
  }, [conversationId]);
  const path = "/api/v2/conversations/threads/" + encodeURIComponent(conversationId) + "/project-work";
  const query = useQuery({
    queryKey: [path], queryFn: () => api<ProjectFiles>(path),
    enabled: open && hasProject, refetchInterval: open && hasProject ? 3500 : false, retry: false,
  });

  async function execute(action: Action) {
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      await api(path + "/" + action.kind + "/" + action.id, {
        action: action.action, confirm: true,
      }, true);
      setNotice(done[action.action]);
    } catch (error) {
      setFailure((error as Error).message);
    } finally {
      setChoice(undefined);
      setBusy(false);
      void query.refetch();
      void client.invalidateQueries({queryKey:[path+"/files"]});
    }
  }

  async function openOutput(id: string) {
    setFailure("");
    try {
      await window.workbench.openProjectOutput({ conversationId, id });
    } catch (error) {
      setFailure((error as Error).message);
    }
  }

  function change(row: Change, kind: "drafts" | "rollbacks") {
    const details = row.branch ? row.projectPath + " · " + row.branch : row.projectPath;
    const disabled = busy || row.active || row.uncertain;
    return <li key={row.id}>
      <div className="project-work-head">
        <div className="project-work-location" title={details}>{details}</div>
        {row.active && <Badge tone="accent">运行中</Badge>}
        {row.uncertain && <Badge tone="warning">写回状态待核对</Badge>}
        {kind === "rollbacks" && row.reverted && <Badge tone="neutral">已回滚</Badge>}
      </div>
      <small>任务 {row.taskId.slice(0, 8)} · {new Date(row.updated * 1000).toLocaleString()}</small>
      <details><summary>{row.pathCount} 个文件或目录</summary>
        <ul>{row.paths.map(name => <li key={name}>{name}</li>)}</ul>
        {row.pathCount > row.paths.length && <small>还有 {row.pathCount - row.paths.length} 项</small>}
      </details>
      <div className="project-work-actions">
        {kind === "drafts" ? <>
          <Button variant="primary" size="sm" disabled={disabled} onClick={() => setChoice({kind, id: row.id, action: "writeback"})}>写回</Button>
          <Button variant="danger" size="sm" disabled={disabled} onClick={() => setChoice({kind, id: row.id, action: "discard"})}>丢弃草稿</Button>
        </> : row.reverted ? null :
          <Button variant="secondary" size="sm" disabled={disabled} onClick={() => setChoice({kind, id: row.id, action: "rollback"})}>回滚</Button>}
      </div>
    </li>;
  }

  return <>
    <button type="button" className="project-activity-trigger" aria-pressed={open} onClick={() => {
      if (open) { setOpen(false); setChoice(undefined); return; }
      setOpen(true); setFailure(""); setNotice("");
    }}>
      <UiIcon name="folder" size="sm" />
      <span>草稿与产物</span>
    </button>
    <RetainedDialog open={open} docked label="草稿与产物" onClose={() => { setOpen(false); setChoice(undefined); }}>
      <div className="project-work">
        {query.isPending && <p className="project-panel-muted" role="status">正在读取</p>}
        {(failure || query.error) && <InlineAlert tone="danger" title={failure || query.error?.message || ""} />}
        {notice && <InlineAlert tone="success" title={notice} />}
        {choice && <div className="project-work-confirm">
          <p>{confirmation[choice.action]}</p>
          <div className="project-work-actions">
            <Button variant="secondary" size="sm" disabled={busy} onClick={() => setChoice(undefined)}>取消</Button>
            <Button
              variant={choice.action === "discard" || choice.action === "clear" ? "danger" : "primary"}
              size="sm"
              disabled={busy}
              loading={busy}
              onClick={() => void execute(choice)}
            >
              {actionLabels[choice.action]}
            </Button>
          </div>
        </div>}
        {open && (
          <SessionArtifactsSection
            conversationId={conversationId}
            open={open}
            onNotice={setNotice}
            onFailure={setFailure}
            onOpenArtifact={onOpenArtifact ? (id, versionId, label, isImage) => {
              onOpenArtifact(id, versionId, label, isImage);
              setOpen(false);
              setChoice(undefined);
            } : undefined}
          />
        )}
        {open && hasProject && <ConversationFiles conversationId={conversationId} url={path+"/files"}
          scopeRevision={scopeRevision} runId={runId} active={active} onOpened={()=>{setOpen(false);setChoice(undefined);}}/>}
        {hasProject && query.data && <>
          <section aria-label="未写回的草稿"><h3>未写回的草稿</h3>
            {query.data.drafts.length ? <ul>{query.data.drafts.map(row => change(row, "drafts"))}</ul> : <p className="project-panel-muted">暂无草稿</p>}
          </section>
          <section aria-label="临时产物"><h3>临时产物</h3>
            {query.data.outputs.length ? <ul>{query.data.outputs.map(row => <li key={row.id}>
              <div className="project-work-location" title={row.directory}>{row.directory}</div>
              <small>任务 {row.taskId.slice(0, 8)} · {new Date(row.updated * 1000).toLocaleString()}</small>
              <details><summary>文件与目录</summary><ul>{row.names.map(name => <li key={name}>{name}</li>)}</ul>
                {row.hasMore && <small>打开文件夹查看其余项目</small>}
              </details>
              <div className="project-work-actions">
                <Button variant="secondary" size="sm" disabled={busy} onClick={() => void openOutput(row.id)}>打开文件夹</Button>
                <Button variant="danger" size="sm" disabled={busy} onClick={() => setChoice({kind: "outputs", id: row.id, action: "clear"})}>清理</Button>
              </div>
            </li>)}</ul> : <p className="project-panel-muted">暂无临时产物</p>}
          </section>
          <section aria-label="已写回的改动"><h3>已写回的改动</h3>
            {query.data.rollbacks.length ? <ul>{query.data.rollbacks.map(row => change(row, "rollbacks"))}</ul> : <p className="project-panel-muted">暂无可回滚的改动</p>}
          </section>
        </>}
      </div>
    </RetainedDialog>
  </>;
}
