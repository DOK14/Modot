import {useEffect,useMemo,useRef,useState} from "react";
import {useQuery,useQueryClient} from "@tanstack/react-query";
import {api} from "./client";
import type {Attachment, MessageAttachment} from "./generated";
import {DocumentPane} from "./DocumentPane";
import {FloatingImageDialog, FloatingImageFallback, ImageViewport} from "./ImageViewport";
import {Message} from "./Panels";
import {RetainedDialog} from "./RetainedDialog";
import {UiIcon} from "./UiIcon";
import {useUiLanguage} from "./UiLanguage";
import type {PendingUpload} from "./useConversationAttachments";

export function formatAttachmentSize(bytes?: number) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export const attachmentImageKey=(conversationId:string)=>["attachment-image",conversationId] as const;
export function attachmentNeedsReselection(item:MessageAttachment) {
  return item.storage==="local_reference" && (item.availability==="moved" || item.availability==="changed");
}

export function isAttachmentImage(mime: string) {
  return ["image/png", "image/jpeg", "image/webp", "image/gif"].includes(mime);
}
function useAttachmentImage(conversationId:string,id:string,thumbnail:boolean,enabled:boolean) {
  return useQuery({
    queryKey:[...attachmentImageKey(conversationId),id,thumbnail],
    queryFn:()=>api<{dataUrl:string}>("/api/v2/conversations/threads/"+encodeURIComponent(conversationId)+"/attachments",{
      preview:id, ...(thumbnail?{thumbnail:true}:{})
    }),
    enabled,retry:false,gcTime:0,
  });
}

function isTextPreviewable(item: Pick<MessageAttachment, "mime" | "name">) {
  return item.mime === "text/markdown" || item.mime === "text/plain" || /\.(md|txt)$/i.test(item.name);
}

function isDocumentAttachment(item: Pick<MessageAttachment, "mime" | "name">) {
  return /\.(pdf|docx|xlsx|csv|tsv)$/i.test(item.name) ||
    item.mime === "application/pdf" ||
    item.mime.includes("wordprocessingml") ||
    item.mime.includes("spreadsheetml") ||
    item.mime === "text/csv" ||
    item.mime === "text/tab-separated-values";
}

function AttachmentTile({conversationId,item,busy,localPreviewUrl,onRemove,onPreview}:{
  conversationId:string;item:MessageAttachment;busy?:boolean;localPreviewUrl?:string;onRemove?:(id:string)=>void;
  onPreview:(item:MessageAttachment)=>void;
}) {
  const {t}=useUiLanguage();
  const tile=useRef<HTMLDivElement>(null);
  const [seen,setSeen]=useState(!!onRemove);
  const [localFailed,setLocalFailed]=useState(false);
  useEffect(()=>{setLocalFailed(false);},[localPreviewUrl]);
  const needsReselection=attachmentNeedsReselection(item);
  const isImage=isAttachmentImage(item.mime) && !needsReselection;
  const canPreviewFile = !needsReselection;
  const effectiveLocal = localFailed ? undefined : localPreviewUrl;
  const thumbnail=useAttachmentImage(conversationId,item.id,true,seen&&isImage&&!effectiveLocal);
  useEffect(()=>{
    if(!isImage||seen||!tile.current)return;
    const observer=new IntersectionObserver(entries=>{
      if(entries.some(entry=>entry.isIntersecting)){setSeen(true);observer.disconnect();}
    });
    observer.observe(tile.current);
    return()=>observer.disconnect();
  },[isImage,seen]);
  const mimeTone = item.mime.startsWith("video/") ? "accent" : item.mime.startsWith("audio/") ? "warning" : isImage ? "info" : "success";
  const mimeIcon = item.mime.startsWith("video/") ? "video" : item.mime.startsWith("audio/") ? "audio" : "document";
  const extension = item.name.includes(".") ? item.name.split(".").pop()?.toUpperCase().slice(0, 6) : "";
  const sizeLabel = formatAttachmentSize(item.bytes);
  const thumbSrc = effectiveLocal || (thumbnail.data && !thumbnail.error ? thumbnail.data.dataUrl : undefined);
  return <div ref={tile} className="message-attachment" data-attachment-id={item.id} data-kind={isImage ? "image" : "file"}
    data-clickable={isImage || canPreviewFile || undefined}>
    {isImage
      ? <button type="button" className="attachment-thumbnail" title={item.name}
          aria-label={t("预览图片 {name}",{name:item.name})} onClick={()=>onPreview(item)}>
          {thumbSrc?<img src={thumbSrc} alt="" onError={()=>{if(effectiveLocal)setLocalFailed(true);}}/>:<UiIcon name="image" size="md"/>}
        </button>
      : canPreviewFile
      ? <button type="button" className="attachment-type-badge" data-tone={mimeTone} title={item.name}
          aria-label={t("预览附件 {name}",{name:item.name})} onClick={()=>onPreview(item)}>
          <UiIcon name={mimeIcon} size="md"/>
        </button>
      : <span className="attachment-type-badge" data-tone={mimeTone} aria-hidden="true"><UiIcon name={mimeIcon} size="md"/></span>}
    <div className="attachment-meta" onClick={isImage || canPreviewFile ? ()=>onPreview(item) : undefined}>
      <span className="attachment-name" title={item.name}>{item.name}</span>
      <div className="attachment-tags">
        {extension && <small className="attachment-ext">{extension}</small>}
        {sizeLabel && <small className="attachment-size">{sizeLabel}</small>}
        {needsReselection&&<small className="attachment-reference-state" data-warn="true"
          title={t("原文件已移动或发生变化，请重新选择原文件。")}>
          {t("请重新选择原文件")}
        </small>}
      </div>
    </div>
    {onRemove&&<button type="button" className="attachment-remove" disabled={busy}
      aria-label={t("移除附件 {name}",{name:item.name})} onClick={()=>onRemove(item.id)}><UiIcon name="close" size="sm"/></button>}
  </div>;
}

export function LocalFileChips({
  files,
  busy,
  onRemove,
}: {
  files: readonly { id: string; file: File }[];
  busy?: boolean;
  onRemove?: (id: string) => void;
}) {
  const { t } = useUiLanguage();
  const [preview, setPreview] = useState<{ id: string; file: File; text?: string }>();
  const objectUrls = useMemo(() => {
    const map: Record<string, string> = {};
    for (const entry of files) {
      const mime = entry.file.type || "";
      if (isAttachmentImage(mime) || /\.(png|jpe?g|webp|gif)$/i.test(entry.file.name)) {
        map[entry.id] = URL.createObjectURL(entry.file);
      }
    }
    return map;
  }, [files]);
  useEffect(() => {
    return () => {
      Object.values(objectUrls).forEach(url => { try { URL.revokeObjectURL(url); } catch {} });
    };
  }, [objectUrls]);

  if (!files.length) return null;

  async function openPreview(entry: { id: string; file: File }) {
    if (objectUrls[entry.id]) {
      setPreview(entry);
      return;
    }
    if (/\.(md|txt)$/i.test(entry.file.name) || entry.file.type.startsWith("text/")) {
      const text = await entry.file.text().catch(() => "");
      setPreview({ ...entry, text });
    }
  }

  return (
    <div className="message-attachments" aria-label={t("消息附件")}>
      {files.map(entry => {
        const mime = entry.file.type || (entry.file.name.toLowerCase().endsWith(".md") ? "text/markdown" : "");
        const isImage = !!objectUrls[entry.id];
        const canText = /\.(md|txt)$/i.test(entry.file.name) || mime.startsWith("text/");
        const mimeTone = mime.startsWith("video/") ? "accent" : isImage ? "info" : "success";
        const mimeIcon = mime.startsWith("video/") ? "video" : "document";
        const extension = entry.file.name.includes(".") ? entry.file.name.split(".").pop()?.toUpperCase().slice(0, 6) : "";
        const sizeLabel = formatAttachmentSize(entry.file.size);
        return (
          <div key={entry.id} className="message-attachment" data-kind={isImage ? "image" : "file"}
            data-clickable={isImage || canText || undefined}>
            {isImage ? (
              <button type="button" className="attachment-thumbnail" title={entry.file.name}
                aria-label={t("预览图片 {name}", { name: entry.file.name })} onClick={() => void openPreview(entry)}>
                <img src={objectUrls[entry.id]} alt="" />
              </button>
            ) : (
              <button type="button" className="attachment-type-badge" data-tone={mimeTone} title={entry.file.name}
                disabled={!canText} aria-label={t("预览附件 {name}", { name: entry.file.name })}
                onClick={() => void openPreview(entry)}>
                <UiIcon name={mimeIcon} size="md" />
              </button>
            )}
            <div className="attachment-meta" onClick={isImage || canText ? () => void openPreview(entry) : undefined}>
              <span className="attachment-name" title={entry.file.name}>{entry.file.name}</span>
              <div className="attachment-tags">
                {extension && <small className="attachment-ext">{extension}</small>}
                {sizeLabel && <small className="attachment-size">{sizeLabel}</small>}
              </div>
            </div>
            {onRemove && (
              <button type="button" className="attachment-remove" disabled={busy}
                aria-label={t("移除附件 {name}", { name: entry.file.name })} onClick={() => onRemove(entry.id)}>
                <UiIcon name="close" size="sm" />
              </button>
            )}
          </div>
        );
      })}
      {preview && (
        objectUrls[preview.id] ? (
          <FloatingImageDialog label={preview.file.name} onClose={() => setPreview(undefined)}>
            <ImageViewport
              key={preview.id}
              name={preview.file.name}
              src={objectUrls[preview.id]}
              variant="floating"
              allowPopout={false}
              onClose={() => setPreview(undefined)}
            />
          </FloatingImageDialog>
        ) : (
          <RetainedDialog label={preview.file.name} open={true} onClose={() => setPreview(undefined)}>
            <div className={"attachment-text-preview" + (preview.file.name.toLowerCase().endsWith(".md") ? " md" : "")}>
              {preview.file.name.toLowerCase().endsWith(".md")
                ? <Message text={preview.text ?? ""} />
                : <pre className="attachment-raw-preview">{preview.text ?? ""}</pre>}
            </div>
          </RetainedDialog>
        )
      )}
    </div>
  );
}

function PendingAttachmentTile({item,onCancel}:{item:PendingUpload;onCancel?:(id:string)=>void}) {
  const {t}=useUiLanguage();
  const isImage = !!item.previewUrl || isAttachmentImage(item.mime);
  const mimeTone = item.mime.startsWith("video/") ? "accent" : isImage ? "info" : "success";
  const mimeIcon = item.mime.startsWith("video/") ? "video" : "document";
  const extension = item.name.includes(".") ? item.name.split(".").pop()?.toUpperCase().slice(0, 6) : "";
  const sizeLabel = formatAttachmentSize(item.size);
  const statusLabel = item.status === "queued"
    ? t("排队中")
    : typeof item.progress === "number" ? `${item.progress}%` : t("上传中…");
  return <div className="message-attachment" data-pending="true" data-kind={isImage ? "image" : "file"}>
    {isImage
      ? <span className="attachment-thumbnail" aria-hidden="true">
          {item.previewUrl ? <img src={item.previewUrl} alt=""/> : <UiIcon name="image" size="md"/>}
          <span className="attachment-pending-veil"/>
        </span>
      : <span className="attachment-type-badge" data-tone={mimeTone} aria-hidden="true"><UiIcon name={mimeIcon} size="md"/></span>}
    <div className="attachment-meta">
      <span className="attachment-name" title={item.name}>{item.name}</span>
      <div className="attachment-tags">
        {extension && <small className="attachment-ext">{extension}</small>}
        {sizeLabel && <small className="attachment-size">{sizeLabel}</small>}
        <small className="attachment-pending-label">{statusLabel}</small>
      </div>
    </div>
    {onCancel&&<button type="button" className="attachment-remove"
      aria-label={t("取消上传 {name}",{name:item.name})} onClick={()=>onCancel(item.id)}><UiIcon name="close" size="sm"/></button>}
  </div>;
}

export function MessageAttachments({conversationId,items,pending,localPreviews,busy,onRemove,onCancelPending}:{
  conversationId:string;items:readonly MessageAttachment[];pending?:readonly PendingUpload[];
  localPreviews?:Readonly<Record<string,string>>;busy?:boolean;
  onRemove?:(id:string)=>void;onCancelPending?:(id:string)=>void;
}) {
  const {t}=useUiLanguage();
  const queryClient=useQueryClient();
  const [preview,setPreview]=useState<MessageAttachment>();
  const [rawMode,setRawMode]=useState(false);
  const [copied,setCopied]=useState(false);
  const [exportNote,setExportNote]=useState("");
  const [previewAction,setPreviewAction]=useState(false);
  const [localOriginalFailed,setLocalOriginalFailed]=useState(false);
  const attachmentRoute = "/api/v2/conversations/threads/"+encodeURIComponent(conversationId)+"/attachments";
  // The historical card keeps its original identity while availability is checked live.
  const sources=useQuery<{attachments:Attachment[]}>({
    queryKey:["attachments",conversationId],
    queryFn:()=>api(attachmentRoute),
    enabled:(!onRemove && items.some(item=>item.storage==="local_reference")) || (!!preview && isDocumentAttachment(preview)),
  });
  const viewItems=items.map(item=>item.storage==="local_reference"
    ? {...item,availability:sources.data?.attachments.find(source=>source.id===item.id)?.availability ?? item.availability}
    : item);
  const selected=preview&&viewItems.find(item=>item.id===preview.id&&!attachmentNeedsReselection(item));
  const selectedFull=selected ? sources.data?.attachments.find(source=>source.id===selected.id) : undefined;
  const selectedIsImage = !!selected && isAttachmentImage(selected.mime);
  const selectedIsText = !!selected && isTextPreviewable(selected);
  const selectedIsDoc = !!selected && isDocumentAttachment(selected);
  const localOriginal = selectedIsImage && selected && !localOriginalFailed ? localPreviews?.[selected.id] : undefined;
  const original=useAttachmentImage(conversationId,selected?.id??"",false,selectedIsImage&&!localOriginal);
  type TextPage = {text:string;nextOffset:number | null};
  const textPreview=useQuery<TextPage>({
    queryKey:["attachment-text",conversationId,selected?.id],
    queryFn:async ()=>{
      // 预览弹窗最多连续拉取 4 页（通常足以覆盖完整 Markdown 文档），避免超长文件被截断在第一页。
      const pages: string[] = [];
      let offset: number | null = 0;
      for (let i = 0; i < 4 && offset !== null; i++) {
        const page: TextPage = await api<TextPage>(attachmentRoute,{preview:selected!.id, offset});
        pages.push(page.text);
        offset = page.nextOffset;
      }
      return { text: pages.join(""), nextOffset: offset };
    },
    enabled:selectedIsText,
    retry:false,
    gcTime:0,
  });
  useEffect(()=>{
    setRawMode(false);
    setCopied(false);
    setExportNote("");
    setLocalOriginalFailed(false);
  },[selected?.id]);
  if(!items.length && !pending?.length)return null;
  const originalSrc = localOriginal || original.data?.dataUrl;
  const textContent = textPreview.data?.text ?? "";
  const isMarkdown = !!selected && (selected.mime === "text/markdown" || selected.name.toLowerCase().endsWith(".md"));

  async function copyPreviewText(id: string) {
    setPreviewAction(true);
    setExportNote("");
    try {
      const pages: string[] = [];
      let offset: number | null = 0;
      while (offset !== null) {
        const page: TextPage = await api(attachmentRoute, {preview: id, offset});
        pages.push(page.text);
        offset = page.nextOffset;
      }
      await navigator.clipboard.writeText(pages.join(""));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch (error) {
      setExportNote(error instanceof Error ? error.message : String(error));
    } finally {
      setPreviewAction(false);
    }
  }

  async function saveSessionCopy(id: string) {
    setPreviewAction(true);
    setExportNote(t("正在保存会话副本…"));
    try {
      await api<Attachment>(attachmentRoute, {saveCopy: id});
      await Promise.all([
        queryClient.invalidateQueries({queryKey:["attachments",conversationId],exact:true}),
        queryClient.invalidateQueries({queryKey:["scope",conversationId],exact:true}),
      ]);
      setExportNote(t("已保存会话副本"));
    } catch (error) {
      setExportNote(error instanceof Error ? error.message : String(error));
    } finally {
      setPreviewAction(false);
    }
  }

  async function saveOriginal(id: string) {
    try {
      const result = await window.workbench.exportOutput({ conversationId, attachmentId: id });
      setExportNote(result.cancelled ? "" : t("已另存到 {path}", { path: result.path ?? "" }));
    } catch (error) {
      setExportNote(error instanceof Error ? error.message : String(error));
    }
  }

  return <div className="message-attachments" aria-label={t("消息附件")}>
    {viewItems.map(item=><AttachmentTile key={item.id} conversationId={conversationId} item={item}
      busy={busy} localPreviewUrl={localPreviews?.[item.id]} onRemove={onRemove} onPreview={setPreview}/>)}
    {pending?.map(item=><PendingAttachmentTile key={item.id} item={item} onCancel={onCancelPending}/>)}
    {selected && selectedIsImage && (
      <FloatingImageDialog label={selected.name} onClose={() => setPreview(undefined)}>
        {original.error && !originalSrc ? (
          <FloatingImageFallback
            message={t("图片原件不可用。")}
            tone="alert"
            onClose={() => setPreview(undefined)}
          />
        ) : originalSrc ? (
          <ImageViewport
            key={selected.id}
            name={selected.name}
            src={originalSrc}
            variant="floating"
            allowPopout={false}
            statusNote={exportNote || undefined}
            extraActions={selected.storage === "local_reference" ? (
              <button type="button" disabled={previewAction} onClick={() => void saveSessionCopy(selected.id)}>
                {t("保存会话副本")}
              </button>
            ) : (
              <button type="button" onClick={() => void saveOriginal(selected.id)}>
                {t("另存原件")}
              </button>
            )}
            onClose={() => setPreview(undefined)}
            onError={localOriginal ? () => setLocalOriginalFailed(true) : undefined}
          />
        ) : (
          <FloatingImageFallback
            message={t("正在读取图片…")}
            tone="status"
            onClose={() => setPreview(undefined)}
          />
        )}
      </FloatingImageDialog>
    )}
    {selected && !selectedIsImage && <RetainedDialog label={selected.name} open={true} onClose={()=>setPreview(undefined)}>
      <div className="attachment-preview-bar">
        <span className="attachment-preview-meta">
          {formatAttachmentSize(selected.bytes)}
          {selected.width && selected.height ? ` · ${selected.width}×${selected.height}` : ""}
        </span>
        <div className="attachment-preview-actions">
          {selectedIsText && isMarkdown && (
            <button type="button" onClick={()=>setRawMode(v=>!v)}>
              {t(rawMode ? "渲染预览" : "查看原文")}
            </button>
          )}
          {selectedIsText && textContent && (
            <button type="button" disabled={previewAction} onClick={()=>void copyPreviewText(selected.id)}>
              {t(copied ? "已复制" : "复制全文")}
            </button>
          )}
          {selected.storage === "local_reference" ? (
            <button type="button" disabled={previewAction} onClick={()=>void saveSessionCopy(selected.id)}>
              {t("保存会话副本")}
            </button>
          ) : (
            <button type="button" onClick={()=>void saveOriginal(selected.id)}>
              {t("另存原件")}
            </button>
          )}
        </div>
      </div>
      {exportNote && <p className="attachment-preview-note" role="status">{exportNote}</p>}
      {selectedIsText ? (
        textPreview.error ? <p role="alert">{textPreview.error.message}</p>
        : textPreview.isPending ? <p role="status">{t("正在读取文件…")}</p>
        : <div className={"attachment-text-preview" + (isMarkdown && !rawMode ? " md" : "")}>
            {isMarkdown && !rawMode
              ? <Message text={textContent}/>
              : <pre className="attachment-raw-preview">{textContent}</pre>}
          </div>
      ) : selectedIsDoc && selectedFull?.document ? (
        <DocumentPane item={selectedFull} url={attachmentRoute}
          onRefresh={async ()=>{ await sources.refetch(); }}
          onError={error=>setExportNote(error instanceof Error ? error.message : String(error))}/>
      ) : selectedIsDoc && sources.isPending ? (
        <p role="status">{t("正在读取文件…")}</p>
      ) : null}
    </RetainedDialog>}
  </div>;
}
