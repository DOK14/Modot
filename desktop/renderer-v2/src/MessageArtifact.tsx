import {createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode} from "react";
import {useQuery} from "@tanstack/react-query";
import {imageArtifact, useArtifactImage} from "./artifactImages";
import {api, queryString} from "./client";
import {FileTypeIcon} from "./FileTypeIcon";
import type {Artifact} from "./generated";
import {isArtifactVideo, resolveArtifactVideoSource, type ResolvedArtifactVideo} from "./mediaStream";
import type {RetainedOutputReference} from "./resourceOpeners";
import {useUiLanguage} from "./UiLanguage";
import {UiIcon} from "./UiIcon";
import {useToast} from "./ui";
import {VideoPlayer} from "./VideoPlayer";

type Owner = {
  conversationId:string;
  artifacts?:Artifact[];
  failed:boolean;
  load:()=>void;
  refresh:()=>void;
  open?:OpenArtifact;
};
export type OpenArtifact = (id:string, versionId:string, imageLabel?:string, artifactLabel?:string)=>void;
const MessageArtifactOwner = createContext<Owner | undefined>(undefined);

export function MessageArtifacts({conversationId, open, children}:{
  conversationId?:string; open?:Owner["open"]; children:ReactNode;
}) {
  const [polling, setPolling] = useState<string>();
  const load = useCallback(() => setPolling(conversationId), [conversationId]);
  const list = useQuery<{artifacts:Artifact[]}>({
    queryKey: ["artifacts", conversationId],
    queryFn: () => api("/api/v2/conversations/threads/" + queryString(conversationId ?? "") + "/artifacts"),
    enabled: !!conversationId,
    retry: false,
    staleTime: 10_000,
    refetchInterval: polling === conversationId ? 2000 : false,
  });
  const refetchRef = useRef(list.refetch);
  refetchRef.current = list.refetch;
  const refresh = useCallback(() => {
    if (conversationId) void refetchRef.current();
  }, [conversationId]);
  const artifacts = list.error ? undefined : list.data?.artifacts;
  const failed = !!list.error;
  const owner = useMemo(() => conversationId ? {conversationId, artifacts, failed, load, refresh, open} : undefined,
    [conversationId, artifacts, failed, load, refresh, open]);
  return <MessageArtifactOwner.Provider value={owner}>{children}</MessageArtifactOwner.Provider>;
}

type Props = {reference:RetainedOutputReference; label:ReactNode; alt?:string; interactive?:boolean};

export function MessageArtifact(props:Props) {
  const owner = useContext(MessageArtifactOwner);
  if (!owner) return <span>{props.label}</span>;
  const key = JSON.stringify([owner.conversationId, props.reference.id, props.reference.versionId]);
  return <RetainedOutput key={key} owner={owner} {...props}/>;
}

function InlineArtifactVideo({
  conversationId,
  artifactId,
  versionId,
  mime,
  title,
  fileName,
  sizeBytes,
  onDetails,
}: {
  conversationId: string;
  artifactId: string;
  versionId: string;
  mime: string;
  title: string;
  fileName: string;
  sizeBytes?: number;
  onDetails?: () => void;
}) {
  const {t} = useUiLanguage();
  const {toast} = useToast();
  const [source, setSource] = useState<ResolvedArtifactVideo>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [reloadNonce, setReloadNonce] = useState(0);
  const [exporting, setExporting] = useState(false);
  const wrapRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    let active = true;
    let revokeUrl: (() => void) | undefined;
    setLoading(true);
    setError("");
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
        setError(reason instanceof Error ? reason.message : String(reason));
        setLoading(false);
      });
    return () => {
      active = false;
      revokeUrl?.();
    };
  }, [conversationId, artifactId, versionId, mime, fileName, sizeBytes, reloadNonce]);

  async function handleExport() {
    const exporter = window.workbench?.exportOutput;
    if (!exporter || exporting) return;
    setExporting(true);
    try {
      const res = await exporter({conversationId, artifactId, versionId});
      if (res.cancelled) {
        toast({id: `export:${versionId}`, title: t("已取消导出"), tone: "info", durationMs: 2000});
      } else {
        toast({id: `export:${versionId}`, title: t("已导出到 {path}", {path: res.path || fileName}), tone: "success", durationMs: 3200});
      }
    } catch (reason) {
      toast({
        id: `export-err:${versionId}`,
        title: reason instanceof Error ? reason.message : String(reason),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setExporting(false);
    }
  }

  return (
    <span ref={wrapRef} className="message-artifact-video-wrap" data-inline-video="true">
      <VideoPlayer
        src={source?.src}
        title={title}
        fileName={source?.fileName || fileName}
        mime={source?.mime || mime}
        sizeBytes={source?.sizeBytes ?? sizeBytes}
        loading={loading}
        error={error}
        compact
        allowLightbox
        onReload={() => setReloadNonce(n => n + 1)}
        onExport={typeof window.workbench?.exportOutput === "function" ? () => void handleExport() : undefined}
        exporting={exporting}
      />
      <span className="message-artifact-video-bar">
        <span className="message-artifact-video-title" title={fileName}>
          <FileTypeIcon path={fileName} filled />
          <span>{title}</span>
        </span>
        <span className="message-artifact-video-actions">
          {typeof window.workbench?.exportOutput === "function" && (
            <button
              type="button"
              className="message-artifact-video-btn"
              disabled={exporting}
              onClick={() => void handleExport()}
            >
              <UiIcon name="save" size="sm" />
              <span>{t("下载")}</span>
            </button>
          )}
          {onDetails && (
            <button
              type="button"
              className="message-artifact-video-btn"
              onClick={() => {
                wrapRef.current?.querySelector("video")?.pause();
                onDetails();
              }}
            >
              <span>{t("成果详情")}</span>
            </button>
          )}
        </span>
      </span>
    </span>
  );
}

function RetainedOutput({owner, reference, label, alt, interactive=true}:Props & {owner:Owner}) {
  const {conversationId, artifacts, failed, load, open} = owner;
  const {t} = useUiLanguage();
  const host = useRef<HTMLSpanElement>(null);
  const [seen, setSeen] = useState(false);
  const [brokenImage, setBrokenImage] = useState<string>();
  useEffect(() => {
    if (seen || !host.current) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting) return;
      load();
      setSeen(true);
    }, {rootMargin:"160px"});
    observer.observe(host.current);
    return () => observer.disconnect();
  }, [seen, load]);

  const item = seen ? artifacts?.find(a => a.id === reference.id) : undefined;
  // Older retained-output links name only the artifact. Keep them on the
  // original file when a later correction appends another version.
  const candidate = reference.versionId
    ? item?.versions.find(v => v.id === reference.versionId)
    : item?.versions[0];
  const version = item?.permission === "read" && candidate?.state === "ready" ? candidate : undefined;
  const image = imageArtifact(version);
  const isVideo = isArtifactVideo(version?.mime, version?.extension);
  const wantImage = alt !== undefined && image;
  const preview = useArtifactImage(conversationId, reference.id, wantImage ? version : undefined);
  const src = preview.src !== brokenImage ? preview.src : undefined;
  const name = version?.title ?? item?.title ?? t("成果");
  const extension = version?.extension ?? "";
  const fileName = name.endsWith(extension) ? name : name + extension;
  const figure = src ? <img alt={alt || name} src={src} decoding="async"
    onError={() => setBrokenImage(src)}/> : undefined;

  let status: string | undefined;
  if (seen) {
    if (failed || artifacts && !version) status = t("成果不可用");
    else if (!artifacts) status = t("正在读取…");
    else if (wantImage && !src) status = preview.pending ? t("正在读取图片…") : t("图片预览不可用");
  }
  if (version && isVideo && interactive) {
    return (
      <span ref={host} className="message-artifact" data-video="true">
        <InlineArtifactVideo
          conversationId={conversationId}
          artifactId={reference.id}
          versionId={version.id}
          mime={version.mime}
          title={name}
          fileName={fileName}
          sizeBytes={version.bytes}
          onDetails={open && interactive ? () => open(reference.id, version.id, undefined, name) : undefined}
        />
      </span>
    );
  }
  return <span ref={host} className="message-artifact" data-picture={!!src || undefined}>
    {version && open && interactive ? <button type="button" className="message-artifact-open"
      aria-label={t(image ? "在右侧标签页查看 {name}" : "打开成果 {name}",{name:alt || name})}
      onClick={() => open(reference.id, version.id, image ? alt || name : undefined, name)}>
      {figure}
      <span className="message-artifact-label message-resource-link">
        <FileTypeIcon path={fileName} filled/>{label || name}
      </span>
    </button> : <>{figure}<span>{label || name}</span></>}
    {status && <small role="status">{status}</small>}
  </span>;
}

export type RunPublishedArtifactHint = {
  versionId: string;
  title?: string;
  format?: string;
};

function formatArtifactBytes(bytes: number | undefined): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatToExtension(format?: string): string {
  const f = (format || "").trim().toLowerCase();
  if (f === "markdown" || f === "md") return ".md";
  if (f === "html") return ".html";
  if (f === "json") return ".json";
  if (f === "csv") return ".csv";
  if (f === "svg") return ".svg";
  if (f === "text" || f === "txt") return ".txt";
  return ".md";
}

/** 自动挂在正文末尾的本轮已发布产物卡：同时合并当前事件页与后端 /artifacts 的 source.runId，翻看早期轮次也不漏卡片。 */
export function RunPublishedArtifacts({
  runId,
  items,
  replyText,
}: {
  runId?: string;
  items: readonly RunPublishedArtifactHint[];
  replyText?: string;
}) {
  const owner = useContext(MessageArtifactOwner);
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const [locatingId, setLocatingId] = useState<string>("");

  const mergedHints = useMemo(() => {
    const seen = new Set<string>();
    const combined: RunPublishedArtifactHint[] = [];
    for (const hint of items) {
      if (!hint.versionId || seen.has(hint.versionId)) continue;
      seen.add(hint.versionId);
      combined.push(hint);
    }
    if (runId && owner?.artifacts) {
      for (const art of owner.artifacts) {
        if (art.permission !== "read") continue;
        for (const ver of art.versions) {
          if (ver.state !== "ready" || ver.source?.runId !== runId || seen.has(ver.id)) continue;
          seen.add(ver.id);
          combined.push({ versionId: ver.id, title: ver.title || art.title });
        }
      }
    }
    return combined;
  }, [items, runId, owner?.artifacts]);

  const hasItems = mergedHints.length > 0;
  const missingVersionsKey = useMemo(() => {
    if (!items.length || !owner) return "";
    const known = new Set<string>();
    for (const art of owner.artifacts ?? []) {
      for (const ver of art.versions) known.add(ver.id);
    }
    return items.filter(hint => !known.has(hint.versionId)).map(hint => hint.versionId).join(",");
  }, [items, owner]);
  const lastRefetchedKey = useRef<string>("");
  useEffect(() => {
    if (!owner || !missingVersionsKey) return;
    if (owner.artifacts && lastRefetchedKey.current !== missingVersionsKey) {
      lastRefetchedKey.current = missingVersionsKey;
      owner.refresh();
    }
  }, [owner, missingVersionsKey]);

  if (!hasItems || !owner) return null;

  const resolved = mergedHints
    .map(hint => {
      let matchedArtifact: Artifact | undefined;
      let matchedVersion: Artifact["versions"][number] | undefined;
      for (const art of owner.artifacts ?? []) {
        const ver = art.versions.find(v => v.id === hint.versionId);
        if (ver) {
          matchedArtifact = art;
          matchedVersion = ver;
          break;
        }
      }
      if (matchedArtifact && matchedArtifact.permission !== "read") return null;
      if (matchedVersion && matchedVersion.state !== "ready") return null;
      // 若正文里已经通过内联 artifact: 链接渲染过同一产物，避免重复展示。
      if (replyText) {
        if (replyText.includes(hint.versionId)) return null;
        if (matchedArtifact && replyText.includes(matchedArtifact.id)) return null;
      }
      const title = matchedVersion?.title ?? matchedArtifact?.title ?? hint.title ?? t("成果");
      const ext = matchedVersion?.extension ?? formatToExtension(hint.format);
      const fileName = title.endsWith(ext) ? title : title + ext;
      const mime = matchedVersion?.mime;
      const bytes = matchedVersion?.bytes;
      const isImage = imageArtifact(matchedVersion);
      return {
        versionId: hint.versionId,
        artifactId: matchedArtifact?.id,
        title,
        fileName,
        meta: [mime || hint.format || "", formatArtifactBytes(bytes)].filter(Boolean).join(" · "),
        isImage,
      };
    })
    .filter((entry): entry is NonNullable<typeof entry> => entry !== null);

  if (!resolved.length) return null;

  async function handleReveal(artifactId: string, versionId: string) {
    const revealer = window.workbench?.revealLocation;
    if (!revealer || !owner || locatingId) return;
    setLocatingId(versionId);
    try {
      await revealer({
        target: "conversation-artifact",
        conversationId: owner.conversationId,
        artifactId,
      });
    } catch (reason) {
      toast({
        id: `reveal-err:${versionId}`,
        title: reason instanceof Error ? reason.message : String(reason),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setLocatingId("");
    }
  }

  return (
    <div className="run-published-artifacts" aria-label={t("已发布产物")}>
      {resolved.map(entry => (
        <div key={entry.versionId} className="run-published-artifact-card">
          <button
            type="button"
            className="run-published-artifact-main"
            disabled={!entry.artifactId || !owner.open}
            onClick={() => {
              if (!entry.artifactId || !owner.open) return;
              owner.open(
                entry.artifactId,
                entry.versionId,
                entry.isImage ? entry.title : undefined,
                entry.title,
              );
            }}
          >
            <span className="run-published-artifact-icon" aria-hidden="true">
              <FileTypeIcon path={entry.fileName} filled />
            </span>
            <span className="run-published-artifact-copy">
              <strong>{entry.title}</strong>
              {entry.meta && <small>{entry.meta}</small>}
            </span>
            <span className="run-published-artifact-cta">{t("打开预览")}</span>
          </button>
          {entry.artifactId && typeof window.workbench?.revealLocation === "function" && (
            <button
              type="button"
              className="run-published-artifact-export"
              disabled={locatingId === entry.versionId}
              title={t("定位文件")}
              aria-label={t("定位文件")}
              onClick={() => void handleReveal(entry.artifactId!, entry.versionId)}
            >
              <UiIcon name="folder" size="sm" />
            </button>
          )}
        </div>
      ))}
    </div>
  );
}
