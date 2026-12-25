import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import type { WorkspaceBytePage, WorkspaceImagePreview, WorkspaceTextPage } from "./generated";
import { fileQuery, useResourceLinks, type LinkedFileTarget } from "./ResourceLinks";
import { useUiLanguage } from "./UiLanguage";
import { FileTypeIcon } from "./FileTypeIcon";
import {
  isStreamableVideoFile,
  requestLinkedVideoTicket,
  type VideoStreamTicket,
} from "./mediaStream";
import { VideoPlayer } from "./VideoPlayer";

const IS_MAC =
  typeof navigator !== "undefined" &&
  /mac/i.test(navigator.platform || navigator.userAgent || "");

function LinkedVideo({ target, visible }: { target: LinkedFileTarget; visible: boolean }) {
  const { file } = target;
  const { t } = useUiLanguage();
  const actions = useResourceLinks();
  const displayName = file.path.split(/[\\/]/).at(-1) || file.path;
  const [activated, setActivated] = useState(visible);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [ticket, setTicket] = useState<VideoStreamTicket>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (visible) setActivated(true);
  }, [visible]);

  useEffect(() => {
    setActivated(visible);
    setTicket(undefined);
    setError("");
  }, [file.conversationId, file.path, file.resourceId, file.scopeRevision, file.absolutePath, file.revision]);

  useEffect(() => {
    if (!activated) return;
    let active = true;
    setLoading(true);
    setError("");
    requestLinkedVideoTicket({
      conversationId: file.conversationId,
      path: file.path,
      resourceId: file.resourceId,
      scopeRevision: file.scopeRevision,
      absolutePath: file.absolutePath,
    })
      .then(result => {
        if (!active) return;
        setTicket(result);
        setLoading(false);
      })
      .catch((reason: unknown) => {
        if (!active) return;
        setTicket(undefined);
        setError(reason instanceof Error ? reason.message : String(reason));
        setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [
    activated,
    reloadNonce,
    file.conversationId,
    file.path,
    file.resourceId,
    file.scopeRevision,
    file.absolutePath,
    file.revision,
  ]);

  const revealLabel = t(IS_MAC ? "在访达中显示" : "在资源管理器中定位");

  return (
    <div className="linked-video-shell">
      <div className="linked-video-stage">
        <VideoPlayer
          src={ticket?.streamUrl}
          title={displayName}
          fileName={ticket?.fileName || displayName}
          mime={ticket?.mime || file.mimeType}
          sizeBytes={ticket?.sizeBytes}
          loading={loading}
          error={error}
          visible={visible}
          allowLightbox
          onReload={() => setReloadNonce(n => n + 1)}
          onOpenNative={event => actions?.nativeFile(event, target, file.defaultOpen ? "open" : "choose")}
          openNativeLabel={t(file.defaultOpen ? "使用默认应用打开" : "选择应用打开…")}
          onReveal={event => actions?.nativeFile(event, target, "reveal")}
        />
      </div>
      <footer className="linked-video-footer">
        <code className="linked-video-path" title={file.absolutePath}>
          {file.absolutePath}
        </code>
        <div className="linked-video-footer-actions">
          <button
            type="button"
            className="linked-binary-primary"
            onClick={event => actions?.nativeFile(event, target, file.defaultOpen ? "open" : "choose")}
          >
            {t(file.defaultOpen ? "使用默认应用打开" : "选择应用打开…")}
          </button>
          <button type="button" onClick={event => actions?.nativeFile(event, target, "reveal")}>
            {revealLabel}
          </button>
          {file.defaultOpen && (
            <button type="button" onClick={event => actions?.nativeFile(event, target, "choose")}>
              {t("选择应用打开…")}
            </button>
          )}
        </div>
      </footer>
    </div>
  );
}

export function LinkedMedia({ target, visible }: { target: LinkedFileTarget; visible: boolean }) {
  const { file } = target;
  const { t } = useUiLanguage();
  const actions = useResourceLinks();
  const image =
    file.mimeType.startsWith("image/") ||
    /\.(png|jpe?g|gif|webp|bmp|ico|tiff?)$/i.test(file.path);
  const video = !image && isStreamableVideoFile(file.path, file.mimeType);
  const params = fileQuery(file.conversationId, file.path, file, file.absolutePath);
  const page = useQuery({
    queryKey: ["linked-image", params],
    enabled: visible && image,
    retry: false,
    gcTime: 0,
    queryFn: () =>
      api<WorkspaceImagePreview | WorkspaceBytePage | WorkspaceTextPage>(
        "/api/v2/workroom/linked-file/image?" + params,
      ),
  });

  if (video) {
    return <LinkedVideo target={target} visible={visible} />;
  }

  if (image && page.isPending) return <p role="status">{t("正在读取文件…")}</p>;
  if (!page.error && page.data && "png" in page.data) {
    const data = page.data;
    return (
      <>
        <div className="linked-image-preview">
          <img alt={file.path} src={"data:image/png;base64," + data.png} />
        </div>
        <footer className="linked-file-paging">
          {data.format} · {data.width} × {data.height}
          {data.firstFrame && " · " + t("首帧")}
        </footer>
      </>
    );
  }
  return (
    <div className="linked-binary">
      <FileTypeIcon path={file.path} filled />
      {page.error && <p role="alert">{page.error.message}</p>}
      <span>{t("此文件可用本机应用打开")}</span>
      <code className="linked-binary-path">{file.absolutePath}</code>
      <div className="linked-binary-actions">
        <button
          type="button"
          className="linked-binary-primary"
          onClick={event => actions?.nativeFile(event, target, file.defaultOpen ? "open" : "choose")}
        >
          {t(file.defaultOpen ? "使用默认应用打开" : "选择应用打开…")}
        </button>
        <button type="button" onClick={event => actions?.nativeFile(event, target, "reveal")}>
          {t(IS_MAC ? "在访达中显示" : "在资源管理器中定位")}
        </button>
        {file.defaultOpen && (
          <button type="button" onClick={event => actions?.nativeFile(event, target, "choose")}>
            {t("选择应用打开…")}
          </button>
        )}
      </div>
    </div>
  );
}
