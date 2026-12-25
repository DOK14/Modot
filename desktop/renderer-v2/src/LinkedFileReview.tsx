/**
 * 右侧栏「文件阅读 / 只读审查」标签页组件（由 `AgentHome.tsx` 懒加载挂载）。
 *
 * 支持项目检出目录与跨目录授权打开的本机文件：
 * - Markdown、HTML 和 SVG 默认展示预览，带行号的链接直接打开源码；
 * - 超过 2 MiB 的大文本/Markdown 文件自动进入 UTF-8 分页只读预览，支持按需「继续加载更多」；
 * - 其他源码/文本文件使用只读 CodeMirror 编辑器展示并支持跳行。
 */
import {memo,useEffect,useRef,useState} from "react";
import {useQuery} from "@tanstack/react-query";
import type {ReactCodeMirrorRef} from "@uiw/react-codemirror";
import {useApplicationSettings} from "./ApplicationSettings";
import {api,APIError} from "./client";
import {CopyActionButton} from "./CopyActionButton";
import {EditorView} from "./EditorView";
import {LinkedMedia} from "./LinkedMedia";
import {isStreamableVideoFile} from "./mediaStream";
import type {ReviewLocation} from "./InlineCodeChanges";
import {Message} from "./Panels";
import {readLinkedFile,useResourceLinks,type LinkedFileTarget} from "./ResourceLinks";
import {useUiLanguage} from "./UiLanguage";
import "./linked-file-review.css";

function formatBytes(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

// 只处理预览副本。沙箱隔离脚本和宿主，子文档只用内联样式和内嵌图像，
// 另去掉可让框架自身跳到外部页面的链接和自动刷新。
const StaticPreview = memo(function StaticPreview({text,name,svg}:{text:string;name:string;svg:boolean}) {
  if (svg) return <div className="linked-file-svg">
    <img alt={name} src={"data:image/svg+xml;charset=utf-8," + encodeURIComponent(text)}/>
  </div>;
  const policy = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'";
  const page = new DOMParser().parseFromString(
    `<!doctype html><meta http-equiv="Content-Security-Policy" content="${policy}">${text}`, "text/html",
  );
  for (const node of page.querySelectorAll('base,link,script,iframe,object,embed,meta[http-equiv="refresh" i]')) node.remove();
  for (const link of page.querySelectorAll("a,area")) {
    link.removeAttribute("href");
    link.removeAttribute("xlink:href");
    link.removeAttribute("ping");
  }
  return <iframe className="linked-file-html" title={name} sandbox="" referrerPolicy="no-referrer"
    srcDoc={"<!doctype html>" + page.documentElement.outerHTML}/>;
});

export default function LinkedFileReview({target,visible,onReview}:{
  target:LinkedFileTarget;visible:boolean;onReview?:(location:ReviewLocation)=>void;
}) {
  const {t}=useUiLanguage();
  const {theme,preferences}=useApplicationSettings();
  const actions=useResourceLinks();
  const editor=useRef<ReactCodeMirrorRef>(null);
  const responded=useRef(false);
  const [line,setLine]=useState(target.line??1);
  const file=target.file;
  const binary=file.mode==="binary";
  const isVideo=binary && isStreamableVideoFile(file.path, file.mimeType);
  const isMarkdown=/\.(md|markdown)$/i.test(file.path);
  const isSvg=/\.svg$/i.test(file.path);
  const canRender=!binary && (isMarkdown || isSvg || /\.html?$/i.test(file.path));
  const [sourceView,setSourceView]=useState(!canRender || !!target.line);
  useEffect(()=>setSourceView(!canRender || !!target.line),[canRender,target]);
  const displayName=file.path.split(/[\\/]/).at(-1) || file.path;
  const content=useQuery({
    queryKey:["linked-file-content",file.conversationId,file.scopeRevision,file.resourceId,file.path,file.absolutePath,file.revision],
    queryFn:()=>readLinkedFile(file),enabled:visible&&!binary,retry:false,refetchOnWindowFocus:true,
  });
  const [pagedExtra,setPagedExtra]=useState<{revision:string;text:string;nextOffset:number;hasMore:boolean}>();
  const [loadingMore,setLoadingMore]=useState(false);
  const [pageError,setPageError]=useState<{revision:string;message:string;reload:boolean}>();

  useEffect(() => {
    setPagedExtra(undefined);
    setPageError(undefined);
  }, [content.data?.revision, file.absolutePath, file.scopeRevision]);

  useEffect(() => {
    if (binary || !visible || !target.agentRequestId || responded.current || content.isPending) return;
    responded.current = true;
    void api("/api/v2/workroom/file-open-response", {
      conversationId: file.conversationId,
      id: target.agentRequestId,
      state: content.isSuccess ? "opened" : "failed",
    }).catch(() => {});
  }, [binary, content.isPending, content.isSuccess, file.conversationId, target.agentRequestId, visible]);

  const activeExtra = pagedExtra && pagedExtra.revision === content.data?.revision ? pagedExtra : undefined;
  const displayText = content.data ? (activeExtra ? content.data.text + activeExtra.text : content.data.text) : "";
  const pageData = content.data && "hasMore" in content.data ? content.data : undefined;
  const isPaged = !!pageData;
  const nextOffset = activeExtra ? activeExtra.nextOffset : (pageData?.nextOffset ?? 0);
  const hasMore = activeExtra ? activeExtra.hasMore : !!pageData?.hasMore;
  const totalBytes = pageData?.sizeBytes ?? 0;
  const activeError = pageError?.revision === pageData?.revision ? pageError : undefined;

  async function loadMorePage() {
    if (!pageData || !hasMore || loadingMore) return;
    setLoadingMore(true);
    setPageError(undefined);
    try {
      const next = await readLinkedFile(file, { after: nextOffset, revision: pageData.revision });
      if (!("hasMore" in next)) return;
      setPagedExtra(old => {
        const prefix = old && old.revision === pageData.revision ? old.text : "";
        return {
          revision: next.revision,
          text: prefix + next.text,
          nextOffset: next.nextOffset,
          hasMore: next.hasMore,
        };
      });
    } catch (error) {
      setPageError({
        revision: pageData.revision,
        message: error instanceof Error ? error.message : String(error),
        reload: error instanceof APIError && error.code === "revision_conflict",
      });
    } finally {
      setLoadingMore(false);
    }
  }

  async function reloadFirstPage() {
    const result = await content.refetch();
    if (result.isSuccess) {
      setPagedExtra(undefined);
      setPageError(undefined);
    }
  }

  return <section className="side-content linked-file-review" aria-label={t("文件审查")}>
    <header onContextMenu={event=>actions?.showFileMenu(event,target)}>
      <div>
        <h2 title={file.absolutePath}>{displayName}</h2>
        <small title={file.absolutePath}>
          {isVideo ? `${t("视频预览")} · ${file.absolutePath}` : binary || (isMarkdown && !sourceView) ? file.absolutePath : sourceView
            ? `${t("只读审查")} · ${t("第 {line} 行", {line})}`
            : `${t("静态预览")} · ${file.absolutePath}`}
        </small>
      </div>
      <div className="linked-file-header-actions">
        {!binary && content.data && !content.error && displayText.length > 0 && (
          <CopyActionButton
            text={displayText}
            label={t(hasMore ? "复制已加载部分" : "复制全文")}
            title={t(hasMore ? "仅复制当前已加载部分；加载全部内容后可复制完整文件" : "复制全文")}
            toastTitle={t(hasMore ? "已复制已加载内容" : "已复制全文")}
            toastId={`copy-file:${file.absolutePath}`}
            className="linked-file-copy-btn"
          />
        )}
        {canRender && <button type="button" onClick={()=>setSourceView(v=>!v)}>
          {t(sourceView ? (isMarkdown ? "渲染阅读" : "预览") : "查看源码")}
        </button>}
        {target.review && onReview && <button type="button" onClick={()=>onReview(target.review!)}>{t("查看变更")}</button>}
        <button type="button" onClick={event=>actions?.nativeFile(event,target,"reveal")}>{t("定位文件")}</button>
        <button type="button" aria-label={t("文件操作")} onClick={event=>actions?.showFileMenu(event,target)}>{t("文件操作")}</button>
      </div>
    </header>
    {binary ? <LinkedMedia target={target} visible={visible}/> : <>
    {content.isPending&&<p role="status">{t("正在读取文件…")}</p>}
    {content.error&&<p role="alert">{content.error.message} <button onClick={()=>void content.refetch()}>{t("重新读取")}</button></p>}
    {content.data&&!content.error&&(
      sourceView
        ? <EditorView key={content.data.revision} editorRef={editor} path={file.path}
            value={displayText} theme={theme==="light"?"light":"dark"} codeSize={preferences.codeSize??12}
            lineJump={visible&&target.line?{line:target.line,serial:1}:undefined} onLine={setLine} readOnly/>
        : isMarkdown ? <div className="linked-file-markdown md" data-select-scope="content" tabIndex={-1}><Message text={displayText}/></div>
        : <StaticPreview text={displayText} name={displayName} svg={isSvg}/>
    )}
    {content.data&&!content.error&&isPaged&&(
      <footer className="linked-file-paging" role="status">
        <span>
          {hasMore
            ? t("大文件分页预览 · 已加载 {loaded} / {total}", { loaded: formatBytes(nextOffset), total: formatBytes(totalBytes) })
            : t("已加载全部内容")}
        </span>
        {activeError && <span className="linked-file-paging-error" role="alert">{activeError.message}</span>}
        {activeError?.reload ? (
          <button type="button" disabled={content.isFetching} onClick={() => void reloadFirstPage()}>
            {t(content.isFetching ? "正在读取文件…" : "重新读取")}
          </button>
        ) : hasMore && (
          <button type="button" disabled={loadingMore || content.isFetching} onClick={() => void loadMorePage()}>
            {t(loadingMore ? "正在加载更多…" : "继续加载更多")}
          </button>
        )}
      </footer>
    )}
    </>}
  </section>;
}
