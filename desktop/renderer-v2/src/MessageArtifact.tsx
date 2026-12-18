import {createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode} from "react";
import {imageArtifact, useArtifactImage, useArtifactList} from "./artifactImages";
import {FileTypeIcon} from "./FileTypeIcon";
import type {Artifact} from "./generated";
import type {RetainedOutputReference} from "./resourceOpeners";
import {useUiLanguage} from "./UiLanguage";
import {UiIcon} from "./UiIcon";
import {useToast} from "./ui";

type Owner = {
  conversationId:string;
  artifacts?:Artifact[];
  failed:boolean;
  load:()=>void;
  open?:OpenArtifact;
};
export type OpenArtifact = (id:string, versionId:string, imageLabel?:string, artifactLabel?:string)=>void;
const MessageArtifactOwner = createContext<Owner | undefined>(undefined);

export function MessageArtifacts({conversationId, open, children}:{
  conversationId?:string; open?:Owner["open"]; children:ReactNode;
}) {
  const [requested, setRequested] = useState<string>();
  const load = useCallback(() => setRequested(conversationId), [conversationId]);
  const enabled = !!conversationId && requested === conversationId;
  const list = useArtifactList(conversationId, enabled);
  const artifacts = list.error ? undefined : list.data?.artifacts;
  const failed = !!list.error;
  const owner = useMemo(() => conversationId ? {conversationId, artifacts, failed, load, open} : undefined,
    [conversationId, artifacts, failed, load, open]);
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
  onDetails,
}: {
  conversationId: string;
  artifactId: string;
  versionId: string;
  mime: string;
  title: string;
  fileName: string;
  onDetails?: () => void;
}) {
  const {t} = useUiLanguage();
  const {toast} = useToast();
  const [url, setUrl] = useState<string>();
  const [error, setError] = useState("");
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [exporting, setExporting] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    let active = true;
    let objectUrl: string | undefined;
    setUrl(undefined);
    setError("");
    const loader = window.workbench?.artifactVideo;
    if (!loader) {
      setError(t("视频无法播放，可导出此版本查看。"));
      return;
    }
    loader({conversationId, artifactId, versionId})
      .then(bytes => {
        if (!active) return;
        objectUrl = URL.createObjectURL(new Blob([bytes], {type: mime || "video/mp4"}));
        setUrl(objectUrl);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : String(reason));
      });
    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [conversationId, artifactId, versionId, mime, t]);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (lightboxOpen) {
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [lightboxOpen]);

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
    <span className="message-artifact-video-wrap" data-inline-video="true">
      {error ? (
        <span className="message-artifact-video-status" role="alert">{error}</span>
      ) : !url ? (
        <span className="message-artifact-video-status" role="status">{t("正在加载视频…")}</span>
      ) : (
        <video
          className="message-artifact-video"
          aria-label={title}
          src={url}
          controls
          playsInline
          preload="metadata"
          onError={() => setError(t("视频无法播放，可导出此版本查看。"))}
        />
      )}
      <span className="message-artifact-video-bar">
        <span className="message-artifact-video-title" title={fileName}>
          <FileTypeIcon path={fileName} filled />
          <span>{title}</span>
        </span>
        <span className="message-artifact-video-actions">
          {url && (
            <button
              type="button"
              className="message-artifact-video-btn"
              onClick={() => setLightboxOpen(true)}
            >
              <UiIcon name="open" size="sm" />
              <span>{t("放大查看")}</span>
            </button>
          )}
          <button
            type="button"
            className="message-artifact-video-btn"
            disabled={exporting}
            onClick={() => void handleExport()}
          >
            <UiIcon name="save" size="sm" />
            <span>{t("下载")}</span>
          </button>
          {onDetails && (
            <button
              type="button"
              className="message-artifact-video-btn"
              onClick={onDetails}
            >
              <span>{t("成果详情")}</span>
            </button>
          )}
        </span>
      </span>
      <dialog
        ref={dialogRef}
        className="artifact-video-lightbox"
        aria-label={title}
        onCancel={() => setLightboxOpen(false)}
        onClick={event => {
          if (event.target === dialogRef.current) setLightboxOpen(false);
        }}
      >
        {lightboxOpen && url && (
          <div className="artifact-video-lightbox-body">
            <video
              className="artifact-video-lightbox-player"
              aria-label={title}
              src={url}
              controls
              playsInline
              autoPlay
            />
            <div className="artifact-video-lightbox-dock">
              <span className="artifact-video-lightbox-name">{title}</span>
              <button
                type="button"
                className="artifact-video-lightbox-btn"
                disabled={exporting}
                onClick={() => void handleExport()}
              >
                <UiIcon name="save" size="sm" />
                <span>{t("下载")}</span>
              </button>
              <button
                type="button"
                className="artifact-video-lightbox-btn"
                aria-label={t("关闭视频预览")}
                onClick={() => setLightboxOpen(false)}
              >
                <UiIcon name="close" size="sm" />
              </button>
            </div>
          </div>
        )}
      </dialog>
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
  const isVideo = typeof version?.mime === "string" && version.mime.startsWith("video/");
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
  if (version && isVideo) {
    return (
      <span ref={host} className="message-artifact" data-video="true">
        <InlineArtifactVideo
          conversationId={conversationId}
          artifactId={reference.id}
          versionId={version.id}
          mime={version.mime}
          title={name}
          fileName={fileName}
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
