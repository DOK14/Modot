/**
 * 右侧栏「成果预览」新标签页组件（由 `AgentHome.tsx` 懒加载挂载）。
 *
 * 与 `LinkedFileReview.tsx` 共用同一套 `.linked-file-review` 头部与阅读视觉体系：
 * - Markdown 默认渲染阅读，支持一键切换只读源码视图；
 * - HTML / SVG 默认沙箱静态预览，支持一键切换源码视图；
 * - 图片走 `ImageViewport`（支持缩放/平移），视频走原生 `<video controls>` 宿主分块播放；
 * - JSON / 代码 / 纯文本走只读 CodeMirror 高亮编辑器；
 * - 顶部提供导出下载、就此追问与多版本切换，不再弹出旧版表单弹窗。
 */
import { memo, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { ReactCodeMirrorRef } from "@uiw/react-codemirror";
import { useApplicationSettings } from "./ApplicationSettings";
import { imageArtifact, useArtifactList } from "./artifactImages";
import { api } from "./client";
import { CopyActionButton } from "./CopyActionButton";
import { EditorView } from "./EditorView";
import type { ArtifactRead } from "./generated";
import { ImageViewport } from "./ImageViewport";
import { isArtifactVideo, resolveArtifactVideoSource, type ResolvedArtifactVideo } from "./mediaStream";
import { Message } from "./Panels";
import type { ArtifactSidePage } from "./ResourceLinks";
import { useUiLanguage } from "./UiLanguage";
import { useToast } from "./ui";
import { VideoPlayer } from "./VideoPlayer";
import "./linked-file-review.css";

const AUTO_LOAD_LIMIT_BYTES = 64 * 1024;

function formatBytes(bytes?: number): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

function inferExtension(mime?: string, extension?: string): string {
  if (extension && extension.startsWith(".")) return extension;
  if (!mime) return ".txt";
  const m = mime.toLowerCase();
  if (m === "text/markdown") return ".md";
  if (m === "text/html") return ".html";
  if (m === "image/svg+xml") return ".svg";
  if (m === "application/json") return ".json";
  if (m === "text/csv") return ".csv";
  if (m === "text/css") return ".css";
  if (m.includes("javascript")) return ".js";
  if (m.includes("typescript")) return ".ts";
  if (m.includes("python")) return ".py";
  if (m.includes("xml")) return ".xml";
  if (m.includes("yaml")) return ".yaml";
  return ".txt";
}

const ArtifactStaticPreview = memo(function ArtifactStaticPreview({
  text,
  name,
  svg,
}: {
  text: string;
  name: string;
  svg: boolean;
}) {
  if (svg) {
    return (
      <div className="linked-file-svg">
        <img alt={name} src={"data:image/svg+xml;charset=utf-8," + encodeURIComponent(text)} />
      </div>
    );
  }
  const policy =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'";
  const page = new DOMParser().parseFromString(
    `<!doctype html><meta http-equiv="Content-Security-Policy" content="${policy}">${text}`,
    "text/html",
  );
  for (const node of page.querySelectorAll('base,link,script,iframe,object,embed,meta[http-equiv="refresh" i]')) {
    node.remove();
  }
  for (const link of page.querySelectorAll("a,area")) {
    link.removeAttribute("href");
    link.removeAttribute("xlink:href");
    link.removeAttribute("ping");
  }
  return (
    <iframe
      className="linked-file-html"
      title={name}
      sandbox=""
      referrerPolicy="no-referrer"
      srcDoc={"<!doctype html>" + page.documentElement.outerHTML}
    />
  );
});

function ArtifactTabVideo({
  conversationId,
  artifactId,
  versionId,
  mime,
  title,
  fileName,
  sizeBytes,
  visible,
  exporting,
  onExport,
  onReveal,
}: {
  conversationId: string;
  artifactId: string;
  versionId: string;
  mime: string;
  title: string;
  fileName: string;
  sizeBytes?: number;
  visible: boolean;
  exporting?: boolean;
  onExport?: () => void;
  onReveal?: () => void;
}) {
  const [activated, setActivated] = useState(visible);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [source, setSource] = useState<ResolvedArtifactVideo>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (visible) setActivated(true);
  }, [visible]);

  useEffect(() => {
    setActivated(visible);
    setSource(undefined);
    setError("");
  }, [conversationId, artifactId, versionId]);

  useEffect(() => {
    if (!activated) return;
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
  }, [activated, reloadNonce, conversationId, artifactId, versionId, mime, fileName, sizeBytes]);

  return (
    <div className="linked-video-stage">
      <VideoPlayer
        src={source?.src}
        title={title}
        fileName={source?.fileName || fileName}
        mime={source?.mime || mime}
        sizeBytes={source?.sizeBytes ?? sizeBytes}
        loading={loading}
        error={error}
        visible={visible}
        allowLightbox
        onReload={() => setReloadNonce(n => n + 1)}
        onExport={onExport}
        exporting={exporting}
        onReveal={onReveal ? () => onReveal() : undefined}
      />
    </div>
  );
}

export default function ArtifactPreviewTab({
  page,
  visible,
  onAsk,
}: {
  page: ArtifactSidePage;
  visible: boolean;
  onAsk?: (reference: string) => void;
}) {
  const { t } = useUiLanguage();
  const { theme, preferences } = useApplicationSettings();
  const { toast } = useToast();
  const editorRef = useRef<ReactCodeMirrorRef>(null);
  const [selectedVersion, setSelectedVersion] = useState(page.versionId);
  const [exporting, setExporting] = useState(false);
  const [locating, setLocating] = useState(false);

  useEffect(() => {
    setSelectedVersion(page.versionId);
  }, [page.versionId, page.artifactId]);

  const authority = useArtifactList(page.owner, visible);
  const item = !authority.error
    ? authority.data?.artifacts.find(a => a.id === page.artifactId)
    : undefined;
  const activeVersion =
    item?.versions.find(v => v.id === selectedVersion) ??
    item?.versions.find(v => v.id === page.versionId) ??
    item?.versions.at(-1);
  const readable = !!item && item.permission === "read" && activeVersion?.state === "ready";
  const mime = activeVersion?.mime || "";
  const isImage = imageArtifact(activeVersion);
  const isVideo = isArtifactVideo(mime, activeVersion?.extension);
  const isMarkdown = mime === "text/markdown" || /\.(md|markdown)$/i.test(activeVersion?.extension || "");
  const isSvg = mime === "image/svg+xml";
  const isHtml = mime === "text/html";
  const canRenderRich = !isImage && !isVideo && (isMarkdown || isHtml || isSvg);
  const [sourceView, setSourceView] = useState(false);

  useEffect(() => {
    setSourceView(!canRenderRich);
  }, [canRenderRich, page.artifactId, activeVersion?.id]);

  const versionBase =
    "/api/v2/conversations/threads/" +
    encodeURIComponent(page.owner) +
    "/artifacts/" +
    encodeURIComponent(page.artifactId) +
    "/versions/" +
    encodeURIComponent(activeVersion?.id || page.versionId);

  // 对常见 Markdown/文档成果自动顺序拼齐前 64 KB，打开即看完整排版；超大文本再交给底部「继续加载更多」。
  const content = useQuery({
    queryKey: ["artifact-tab-content", page.owner, page.artifactId, activeVersion?.id, activeVersion?.hash],
    enabled: visible && readable && !isVideo,
    retry: false,
    queryFn: async () => {
      const first = await api<ArtifactRead>(`${versionBase}?offset=0`);
      if (first.dataUrl || typeof first.text !== "string" || first.nextOffset == null) {
        return { first, text: first.text ?? "", nextOffset: first.nextOffset ?? null };
      }
      let combined = first.text;
      let cursor: number | null = first.nextOffset;
      while (cursor != null && combined.length < AUTO_LOAD_LIMIT_BYTES) {
        const chunk: ArtifactRead = await api<ArtifactRead>(`${versionBase}?offset=${cursor}`);
        if (typeof chunk.text === "string") combined += chunk.text;
        cursor = chunk.nextOffset ?? null;
        if (!chunk.text) break;
      }
      return { first, text: combined, nextOffset: cursor };
    },
  });

  const [extra, setExtra] = useState<{ versionId: string; text: string; nextOffset: number | null }>();
  const [loadingMore, setLoadingMore] = useState(false);

  useEffect(() => {
    setExtra(undefined);
  }, [activeVersion?.id, activeVersion?.hash]);

  const activeExtra = extra && extra.versionId === activeVersion?.id ? extra : undefined;
  const fullText = content.data ? content.data.text + (activeExtra?.text ?? "") : "";
  const nextOffset = activeExtra ? activeExtra.nextOffset : (content.data?.nextOffset ?? null);

  async function loadMore() {
    if (!activeVersion || nextOffset == null || loadingMore) return;
    setLoadingMore(true);
    try {
      const chunk = await api<ArtifactRead>(`${versionBase}?offset=${nextOffset}`);
      setExtra(old => ({
        versionId: activeVersion.id,
        text: (old && old.versionId === activeVersion.id ? old.text : "") + (chunk.text ?? ""),
        nextOffset: chunk.nextOffset ?? null,
      }));
    } catch (reason) {
      toast({
        id: `artifact-more:${activeVersion.id}`,
        title: reason instanceof Error ? reason.message : String(reason),
        tone: "danger",
        durationMs: 3200,
      });
    } finally {
      setLoadingMore(false);
    }
  }

  const displayTitle = activeVersion?.title || item?.title || page.label || t("成果");
  const ext = inferExtension(mime, activeVersion?.extension);
  const virtualPath = displayTitle.endsWith(ext) ? displayTitle : displayTitle + ext;
  const versionIndex = item && activeVersion ? item.versions.findIndex(v => v.id === activeVersion.id) + 1 : 1;
  const metaLine = [
    item && item.versions.length > 1 ? t("版本 {n}", { n: versionIndex }) : "",
    mime || "",
    formatBytes(activeVersion?.bytes),
    activeVersion?.created ? new Date(activeVersion.created * 1000).toLocaleString() : "",
  ]
    .filter(Boolean)
    .join(" · ");

  async function handleReveal() {
    const revealer = window.workbench?.revealLocation;
    if (!revealer || locating) return;
    setLocating(true);
    try {
      await revealer({
        target: "conversation-artifact",
        conversationId: page.owner,
        artifactId: page.artifactId,
      });
    } catch (reason) {
      toast({
        id: `reveal-err:${page.artifactId}`,
        title: reason instanceof Error ? reason.message : String(reason),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setLocating(false);
    }
  }

  async function handleExport() {
    const exporter = window.workbench?.exportOutput;
    if (!exporter || !activeVersion || exporting) return;
    setExporting(true);
    try {
      const res = await exporter({
        conversationId: page.owner,
        artifactId: page.artifactId,
        versionId: activeVersion.id,
      });
      if (res.cancelled) {
        toast({ id: `export:${activeVersion.id}`, title: t("已取消导出"), tone: "info", durationMs: 2000 });
      } else {
        toast({
          id: `export:${activeVersion.id}`,
          title: t("已导出到 {path}", { path: res.path || virtualPath }),
          tone: "success",
          durationMs: 3200,
        });
      }
    } catch (reason) {
      toast({
        id: `export-err:${activeVersion.id}`,
        title: reason instanceof Error ? reason.message : String(reason),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setExporting(false);
    }
  }

  return (
    <section className="side-content linked-file-review" aria-label={t("成果预览")}>
      <header>
        <div>
          <h2 title={displayTitle}>{displayTitle}</h2>
          {metaLine && <small title={metaLine}>{metaLine}</small>}
        </div>
        <div className="linked-file-header-actions">
          {item && item.versions.length > 1 && activeVersion && (
            <select
              className="artifact-tab-version-select"
              aria-label={t("版本 {n}", { n: versionIndex })}
              value={activeVersion.id}
              onChange={event => setSelectedVersion(event.target.value)}
            >
              {item.versions.map((ver, index) => (
                <option key={ver.id} value={ver.id}>
                  {t("版本 {n}", { n: index + 1 })}
                </option>
              ))}
            </select>
          )}
          {readable && !isVideo && !isImage && !content.data?.first.dataUrl && content.data && !content.error && fullText.length > 0 && (
            <CopyActionButton
              text={fullText}
              label={t(nextOffset != null ? "复制已加载部分" : "复制全文")}
              title={t(nextOffset != null ? "仅复制当前已加载部分；加载全部内容后可复制完整内容" : "复制全文")}
              toastTitle={t(nextOffset != null ? "已复制已加载内容" : "已复制全文")}
              toastId={`copy-artifact:${page.artifactId}:${activeVersion?.id ?? ""}`}
              className="linked-file-copy-btn"
            />
          )}
          {readable && canRenderRich && (
            <button type="button" onClick={() => setSourceView(v => !v)}>
              {t(sourceView ? (isMarkdown ? "渲染阅读" : "预览") : "查看源码")}
            </button>
          )}
          {readable && typeof window.workbench?.revealLocation === "function" && (
            <button type="button" disabled={locating} onClick={() => void handleReveal()}>
              {t("定位文件")}
            </button>
          )}
          {readable && typeof window.workbench?.exportOutput === "function" && (
            <button type="button" disabled={exporting} onClick={() => void handleExport()}>
              {t("另存为")}
            </button>
          )}
          {readable && onAsk && activeVersion && (
            <button
              type="button"
              onClick={() =>
                onAsk(
                  `成果「${displayTitle}」，artifact_id=${page.artifactId}，version_id=${activeVersion.id}。请用 read_artifact 读取这个版本后回答。我的问题：`,
                )
              }
            >
              {t("就此追问")}
            </button>
          )}
        </div>
      </header>

      {authority.error ? (
        <p role="alert">
          {t("成果不可用")}{" "}
          <button type="button" onClick={() => void authority.refetch()}>
            {t("重试")}
          </button>
        </p>
      ) : authority.isPending ? (
        <p role="status">{t("正在读取…")}</p>
      ) : !readable || !activeVersion ? (
        <p role="status">{t("成果不可用")}</p>
      ) : isVideo ? (
        <ArtifactTabVideo
          conversationId={page.owner}
          artifactId={page.artifactId}
          versionId={activeVersion.id}
          mime={mime}
          title={displayTitle}
          fileName={virtualPath}
          sizeBytes={activeVersion.bytes}
          visible={visible}
          exporting={exporting}
          onExport={typeof window.workbench?.exportOutput === "function" ? () => void handleExport() : undefined}
          onReveal={typeof window.workbench?.revealLocation === "function" ? () => void handleReveal() : undefined}
        />
      ) : content.isPending ? (
        <p role="status">{t("正在读取…")}</p>
      ) : content.error ? (
        <p role="alert">
          {content.error.message}{" "}
          <button type="button" onClick={() => void content.refetch()}>
            {t("重试")}
          </button>
        </p>
      ) : content.data?.first.dataUrl ? (
        <ImageViewport key={activeVersion.hash} src={content.data.first.dataUrl} name={displayTitle} />
      ) : sourceView || !canRenderRich ? (
        <EditorView
          key={activeVersion.id}
          editorRef={editorRef}
          path={virtualPath}
          value={fullText}
          theme={theme === "light" ? "light" : "dark"}
          codeSize={preferences.codeSize ?? 12}
          onLine={() => {}}
          readOnly
        />
      ) : isMarkdown ? (
        <div className="linked-file-markdown md" data-select-scope="content" tabIndex={-1}>
          <Message text={fullText} />
        </div>
      ) : (
        <ArtifactStaticPreview text={fullText} name={displayTitle} svg={isSvg} />
      )}

      {readable && !isVideo && !isImage && nextOffset != null && (
        <footer className="linked-file-paging">
          <span>{formatBytes(activeVersion?.bytes)}</span>
          <button type="button" disabled={loadingMore} onClick={() => void loadMore()}>
            {loadingMore ? t("正在读取…") : t("继续加载更多")}
          </button>
        </footer>
      )}
    </section>
  );
}
