// 呈现会话消息正文、代码块及安全的 Markdown 链接。
// 主要引用方包括 `Panels.tsx`。
import { createContext, isValidElement, memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ComponentPropsWithoutRef, type ReactNode } from "react";
import { api, APIError } from "./client";
import { CodeBlock } from "./CodeBlock";
import { CopyActionButton } from "./CopyActionButton";
import { AnswerCitationLink } from "./AnswerCitation";
import { useUiLanguage } from "./UiLanguage";
import { FileTypeIcon } from "./FileTypeIcon";
import type { LinkedWorkroomFile } from "./generated";
import {
  isStreamableVideoPath,
  requestLinkedVideoTicket,
  type VideoStreamTicket,
} from "./mediaStream";
import { MessageArtifact } from "./MessageArtifact";
import { MarkdownBlock } from "./MarkdownBlock";
import { MermaidDiagram } from "./MermaidDiagram";
import { fileQuery, ResourceLinkOwner, useResourceLinks, type LinkedFileTarget } from "./ResourceLinks";
import { parseResourceLink, parseRetainedOutput, type ResourceLink } from "./resourceOpeners";
import {
  indexReplyFiles,
  isInlineVideoLinkEligible,
  replyFileHref,
  resolveReplyLink,
  type ReplyFile,
  type ReplyFileIndex,
} from "./replyFiles";
import { UiIcon } from "./UiIcon";
import { VideoPlayer } from "./VideoPlayer";
import Markdown, { type Components, type ExtraProps, type Options } from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Plugin } from "unified";
import type { Element, Root } from "hast";
import type { Parent, Text as MarkdownText } from "mdast";
import { appendMarkdown, remarkCjkAttention, type MarkdownStream, type MarkdownTree } from "./streamingMarkdown";
import { draftGlyphAge, proseFadeDuration, recordDraftPaint, type DraftPaint } from "./draftFade";
import './message-reading.css';

function textFragment(node: MarkdownText, start: number, end: number): MarkdownText {
  const fragment: MarkdownText = { type:"text", value:node.value.slice(start,end) };
  const source = node.position;
  const origin = source?.start.offset;
  if (!source || origin===undefined || source.end.offset!==origin+node.value.length) return fragment;
  const point = (index:number) => {
    const lines=node.value.slice(0,index).split(/\r\n|\r|\n/u);
    return {
      offset:origin+index,
      line:source.start.line+lines.length-1,
      column:lines.length===1?source.start.column+index:lines.at(-1)!.length+1,
    };
  };
  fragment.position={start:point(start),end:point(end)};
  return fragment;
}

/** Model output stays untrusted: no raw HTML, remote images, or executable links. */
function actionReferences() {
  return (tree: any) => {
    function walk(node: any) {
      if (!Array.isArray(node.children)) return;
      node.children = node.children.flatMap((child: any) => {
        if (child.type !== "text") {
          walk(child);
          return [child];
        }
        const parts: any[] = [];
        let last = 0;
        for (const match of child.value.matchAll(
          /\[\[action:([A-Za-z0-9_-]{1,128})\]\]/g,
        )) {
          if (match.index > last)
            parts.push(textFragment(child,last,match.index));
          parts.push({
            type: "link",
            url: "harness-action:" + match[1],
            children: [{ type: "text", value: "引用记录" }],
          });
          last = match.index + match[0].length;
        }
        // Ordinary prose still needs its parser offsets for the reveal clock.
        if (!last) return [child];
        if (last < child.value.length)
          parts.push(textFragment(child,last,child.value.length));
        return parts;
      });
    }
    walk(tree);
  };
}
const CodeStreaming=createContext(false);
export const EvidenceAction=createContext<((id: string) => void) | undefined>(undefined);
export const MarkdownEmbedDepth=createContext(0);
export const InsideTableCell=createContext(false);
export const MAX_MARKDOWN_EMBED_DEPTH=1;
export const MAX_MARKDOWN_BLOCK_CHARS=65536;
function MarkdownTable({children}:{children?:ReactNode}) {
  const ref=useRef<HTMLDivElement>(null);
  const [overflow,setOverflow]=useState(false);
  useLayoutEffect(()=>{
    const view=ref.current!;const measure=()=>setOverflow(view.scrollWidth>view.clientWidth+1);
    measure();const observer=new ResizeObserver(measure);observer.observe(view);
    if(view.firstElementChild)observer.observe(view.firstElementChild);
    return()=>observer.disconnect();
  },[children]);
  return <div ref={ref} className="message-table-scroll" role={overflow?'region':undefined} aria-label={overflow?'表格，可横向滚动':undefined} tabIndex={overflow?0:undefined}>
    <table>{children}</table>
  </div>;
}
function MarkdownTableCell({node: _node, ...props}:ComponentPropsWithoutRef<"td">&ExtraProps) {
  return <InsideTableCell.Provider value={true}><td {...props}/></InsideTableCell.Provider>;
}
function MarkdownTableHeaderCell({node: _node, ...props}:ComponentPropsWithoutRef<"th">&ExtraProps) {
  return <InsideTableCell.Provider value={true}><th {...props}/></InsideTableCell.Provider>;
}
function extractPreNodeText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractPreNodeText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) return extractPreNodeText(node.props.children);
  return "";
}

function isPlainTextNode(node: ReactNode): boolean {
  if (node == null || typeof node === "boolean" || typeof node === "string" || typeof node === "number") return true;
  if (Array.isArray(node)) return node.every(isPlainTextNode);
  return false;
}

function MarkdownPre({children}:{children?:ReactNode}) {
  const streaming=useContext(CodeStreaming);
  const embedDepth=useContext(MarkdownEmbedDepth);
  const {t}=useUiLanguage();
  const plainText=extractPreNodeText(children).replace(/\n$/,"");
  const latestPlainText=useRef(plainText);
  latestPlainText.current=plainText;
  const getLatestPlainText=useCallback(()=>latestPlainText.current,[]);
  if(isValidElement<{className?:string;children?:ReactNode}>(children)&&children.type==="code") {
    const language=/^language-([^\s]+)/.exec(children.props.className||"")?.[1]||"";
    const langLower=language.toLowerCase();
    // remark appends one newline for the HTML pre element.
    const text=extractPreNodeText(children.props.children).replace(/\n$/,"");
    if (!streaming && langLower==="mermaid") return <MermaidDiagram source={text}/>;
    if (
      (langLower==="markdown" || langLower==="md") &&
      embedDepth < MAX_MARKDOWN_EMBED_DEPTH &&
      text.length <= MAX_MARKDOWN_BLOCK_CHARS
    ) {
      return <MarkdownBlock source={text} streaming={streaming}/>;
    }
    return <CodeBlock text={text} language={language} streaming={streaming}/>;
  }
  if (isPlainTextNode(children)) {
    return <CodeBlock text={plainText} language="" streaming={streaming}/>;
  }
  return <div className="message-code-block" data-code-language="">
    <div className="message-code-toolbar">
      <span className="message-code-lang">{t("纯文本")}</span>
      <div className="message-code-actions">
        <CopyActionButton
          text={getLatestPlainText}
          label={t("复制代码")}
          toastTitle={t("已复制代码")}
          toastId="copy-code"
          className="message-code-copy-btn"
        />
      </div>
    </div>
    <div className="message-code-scroll" role="region" aria-label={t("代码内容")} tabIndex={0}>
      <pre>{children}</pre>
    </div>
  </div>;
}

const InsideLink = createContext(false);
const outsideReply:readonly ReplyFile[]=[];
export const ReplyFiles=createContext<readonly ReplyFile[]>(outsideReply);
const ReplyIndex=createContext<ReplyFileIndex | undefined>(undefined);

// Only assistant prose and whole inline literals become links. Keep code blocks,
// existing links, citations and the source used for copying or streaming intact.
const fileReferences:Plugin<[ReplyFileIndex],Parent> = files => tree => {
  function walk(parent:Parent) {
    const output:Parent["children"]=[];
    for(const child of parent.children){
      if(child.type==="inlineCode"){
        const url=replyFileHref(child.value,files,true);
        output.push(url?{type:"link",url,children:[child]}:child);
        continue;
      }
      if(child.type==="text" && (child.value.includes(".") || /[A-Za-z]:[\\/]/.test(child.value))){
        let last=0;
        for(const match of child.value.matchAll(/\$\$[\s\S]*?\$\$|\$[^$\n]*\$|[^$\s，。；：、！？（）【】《》“”‘’<>()[\]{},;]+/gu)){
          const start=match.index!;
          // Skip method/function calls like console.log("hi"), Math.log(x), response.json().
          if(child.value[start+match[0].length]==="(")continue;
          const path=match[0].replace(/[.:!?]+$/,"");
          if(!path.includes(".") && !/^[A-Za-z]:[\\/]/.test(path))continue;
          const url=replyFileHref(path,files);
          if(!url)continue;
          if(start>last)output.push(textFragment(child,last,start));
          last=start+path.length;
          output.push({type:"link",url,children:[textFragment(child,start,last)]});
        }
        if(last){
          if(last<child.value.length)output.push(textFragment(child,last,child.value.length));
          continue;
        }
      }
      if("children" in child && child.type!=="link" && child.type!=="linkReference")walk(child);
      output.push(child);
    }
    parent.children=output;
  }
  walk(tree);
};

type LocalFileLink = Extract<ResourceLink, { kind: "file" }>;

function InlineLocalVideoCard({
  link,
  owner,
  onOpenInSidebar,
  onClose,
}: {
  link: LocalFileLink;
  owner: string;
  onOpenInSidebar: (resolvedTarget?: LinkedFileTarget) => void;
  onClose: () => void;
}) {
  const { t } = useUiLanguage();
  const actions = useResourceLinks();
  const displayName = link.path.split(/[\\/]/).at(-1) || link.path;
  const [resolvedFile, setResolvedFile] = useState<LinkedWorkroomFile>();
  const [ticket, setTicket] = useState<VideoStreamTicket>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [approvalRequired, setApprovalRequired] = useState(false);
  const [approving, setApproving] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);
  const mountedRef = useRef(true);
  const seqRef = useRef(0);
  const approvingRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    const seq = ++seqRef.current;
    setLoading(true);
    setError("");
    setApprovalRequired(false);
    setTicket(undefined);

    (async () => {
      const file = await api<LinkedWorkroomFile>(
        "/api/v2/workroom/linked-file?" + fileQuery(owner, link.path, link),
      );
      if (!active || !mountedRef.current || seqRef.current !== seq) return;
      setResolvedFile(file);
      if (file.mode === "directory") {
        setError(t("该路径是目录，无法作为视频播放"));
        setLoading(false);
        return;
      }
      const nextTicket = await requestLinkedVideoTicket({
        conversationId: file.conversationId,
        path: file.path,
        resourceId: file.resourceId,
        scopeRevision: file.scopeRevision,
        absolutePath: file.absolutePath,
      });
      if (!active || !mountedRef.current || seqRef.current !== seq) return;
      setTicket(nextTicket);
      setLoading(false);
    })().catch((reason: unknown) => {
      if (!active || !mountedRef.current || seqRef.current !== seq) return;
      if (reason instanceof APIError && reason.code === "local_file_approval_required") {
        setApprovalRequired(true);
        setLoading(false);
        return;
      }
      setError(reason instanceof Error ? reason.message : String(reason));
      setLoading(false);
    });

    return () => {
      active = false;
    };
  }, [owner, link.path, link.resourceId, reloadNonce, t]);

  async function approveAndPlay(scopeChoice: "once" | "session") {
    if (approvingRef.current || approving) return;
    approvingRef.current = true;
    const seq = ++seqRef.current;
    setApproving(true);
    setError("");
    try {
      const file = await api<LinkedWorkroomFile>("/api/v2/workroom/linked-file/authorize", {
        conversationId: owner,
        path: link.path,
        scope: scopeChoice,
      });
      if (!mountedRef.current || seqRef.current !== seq) return;
      setResolvedFile(file);
      setApprovalRequired(false);
      if (file.mode === "directory") {
        setError(t("该路径是目录，无法作为视频播放"));
        return;
      }
      setLoading(true);
      const nextTicket = await requestLinkedVideoTicket({
        conversationId: file.conversationId,
        path: file.path,
        resourceId: file.resourceId,
        scopeRevision: file.scopeRevision,
        absolutePath: file.absolutePath,
      });
      if (!mountedRef.current || seqRef.current !== seq) return;
      setTicket(nextTicket);
      setLoading(false);
    } catch (reason) {
      if (!mountedRef.current || seqRef.current !== seq) return;
      setError(reason instanceof Error ? reason.message : String(reason));
      setLoading(false);
    } finally {
      approvingRef.current = false;
      if (mountedRef.current) setApproving(false);
    }
  }

  const resolvedTarget: LinkedFileTarget | undefined = resolvedFile
    ? { ...link, conversationId: owner, label: displayName, file: resolvedFile }
    : undefined;

  return (
    <span className="message-inline-video-card" data-inline-local-video="true">
      {approvalRequired ? (
        <span className="message-inline-video-approval" role="region" aria-label={displayName}>
          <span className="message-inline-video-approval-text">
            {t("该本机路径不在当前项目目录内，确认后可访问或定位")}
          </span>
          <code className="message-inline-video-approval-path">{link.path}</code>
          <span className="message-inline-video-approval-actions">
            <button
              type="button"
              className="vp-btn vp-btn-primary"
              disabled={approving}
              onClick={() => void approveAndPlay("once")}
            >
              {t("仅允许本次播放")}
            </button>
            <button
              type="button"
              className="vp-btn"
              disabled={approving}
              onClick={() => void approveAndPlay("session")}
            >
              {t("本会话允许该目录")}
            </button>
            <button type="button" className="vp-btn" disabled={approving} onClick={onClose}>
              {t("取消")}
            </button>
          </span>
          {error && (
            <span className="message-inline-video-approval-err" role="alert">
              {error}
            </span>
          )}
        </span>
      ) : (
        <VideoPlayer
          src={ticket?.streamUrl}
          title={displayName}
          fileName={ticket?.fileName || displayName}
          mime={ticket?.mime || resolvedFile?.mimeType}
          sizeBytes={ticket?.sizeBytes}
          loading={loading}
          error={error}
          compact
          autoPlay
          allowLightbox
          onReload={() => setReloadNonce(n => n + 1)}
          onOpenInSidebar={() => onOpenInSidebar(resolvedTarget)}
          onOpenNative={
            resolvedTarget && resolvedFile
              ? event =>
                  actions?.nativeFile(
                    event,
                    resolvedTarget,
                    resolvedFile.defaultOpen ? "open" : "choose",
                  )
              : undefined
          }
          openNativeLabel={
            resolvedFile
              ? t(resolvedFile.defaultOpen ? "使用默认应用打开" : "选择应用打开…")
              : undefined
          }
          onReveal={
            resolvedTarget
              ? event => actions?.nativeFile(event, resolvedTarget, "reveal")
              : undefined
          }
          extraActions={
            <button
              type="button"
              className="vp-btn"
              title={t("收起内联播放器")}
              onClick={onClose}
            >
              <UiIcon name="close" size="sm" />
              <span>{t("收起")}</span>
            </button>
          }
        />
      )}
    </span>
  );
}

function InlineLocalVideoLink({
  link,
  owner,
  label,
  streaming,
}: {
  link: LocalFileLink;
  owner: string;
  label: ReactNode;
  streaming: boolean;
}) {
  const { t } = useUiLanguage();
  const actions = useResourceLinks();
  const linkRef = useRef<HTMLAnchorElement>(null);
  const [expanded, setExpanded] = useState(false);

  return (
    <span className="message-local-video-entry">
      <a
        ref={linkRef}
        className="message-resource-link"
        data-link-kind="file"
        href="#"
        onClick={event => {
          if (expanded) setExpanded(false);
          actions?.activate(event, link, owner);
        }}
        onContextMenu={actions ? event => actions.showMenu(event, link, owner) : undefined}
      >
        <FileTypeIcon path={link.path} filled />
        {label}
      </a>
      {!streaming && (
        <button
          type="button"
          className="message-inline-video-toggle"
          data-expanded={expanded || undefined}
          aria-expanded={expanded}
          title={t(expanded ? "收起内联播放器" : "在对话中播放视频")}
          onClick={() => setExpanded(v => !v)}
        >
          <UiIcon name={expanded ? "chevron-up" : "play"} size="sm" />
          <span>{t(expanded ? "收起" : "播放")}</span>
        </button>
      )}
      {expanded && (
        <InlineLocalVideoCard
          link={link}
          owner={owner}
          onOpenInSidebar={resolvedTarget => {
            setExpanded(false);
            if (resolvedTarget && actions?.openResolvedFile) {
              actions.openResolvedFile(resolvedTarget);
              return;
            }
            linkRef.current?.click();
          }}
          onClose={() => setExpanded(false)}
        />
      )}
    </span>
  );
}

function MarkdownLink({ href, children }: { href?: string; children?: ReactNode }) {
  const onEvidence=useContext(EvidenceAction);
  const files=useContext(ReplyIndex);
  const owner=useContext(ResourceLinkOwner);
  const actions=useResourceLinks();
  const streaming=useContext(CodeStreaming);
  const insideLink=useContext(InsideLink);
  const insideTableCell=useContext(InsideTableCell);
  if (!href) return <span>{children}</span>;
  if(href.startsWith("harness-action:"))return <AnswerCitationLink id={href.slice(15)} fallback={onEvidence}/>;
  const label = <InsideLink.Provider value={true}>{children}</InsideLink.Provider>;
  const reference=parseRetainedOutput(href);
  if(reference)return <MessageArtifact reference={reference} label={label}/>;
  const link=resolveReplyLink(parseResourceLink(href),files);
  if(!link||link.kind==="file"&&!actions)return <span>{children}</span>;
  if(
    link.kind==="file" &&
    actions &&
    owner &&
    !insideLink &&
    !insideTableCell &&
    isStreamableVideoPath(link.path) &&
    isInlineVideoLinkEligible(link)
  ){
    return <InlineLocalVideoLink link={link} owner={owner} label={label} streaming={streaming}/>;
  }
  return <a className="message-resource-link" data-link-kind={link.kind} href={link.kind==="file"?"#":link.href} onClick={event=>{
    if(actions)actions.activate(event,link,owner);
    else {event.preventDefault();window.open(link.href,"_blank");}
  }} onContextMenu={actions?event=>actions.showMenu(event,link,owner):undefined}>
    {link.kind==="file"&&<FileTypeIcon path={link.path} filled/>}{label}
    {link.kind==="web"&&<svg className="message-web-link-icon" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M9.5 2.5H13.5V6.5"/><path d="M7 9L13.5 2.5"/><path d="M12 9.5V12.5A1 1 0 0 1 11 13.5H3.5A1 1 0 0 1 2.5 12.5V5A1 1 0 0 1 3.5 4H6.5"/></svg>}
  </a>;
}

function MarkdownImage({src, alt}:{src?:string; alt?:string}) {
  const insideLink = useContext(InsideLink);
  const reference = parseRetainedOutput(src);
  if (reference) return <MessageArtifact reference={reference} label={alt} alt={alt ?? ""} interactive={!insideLink}/>;
  if (src && !insideLink) return <MarkdownLink href={src}>{alt || src}</MarkdownLink>;
  return <span>[图片：{alt || "未加载"}]</span>;
}

const graphemes = new Intl.Segmenter();
const literalBlocks = new Set(["a","code","pre","table"]);
export const ProsePaint = createContext<DraftPaint | undefined>(undefined);

// Limit animation to a short, mutable prose tail. Code, tables and link
// controls retain the exact children their renderers expect.
const fadeDraftTail: Plugin<[number], Root> = origin => tree => {
  let remaining=16;
  function visit(parent:Root|Element) {
    // Keep the same text slots even after earlier text leaves the fade window.
    // React Markdown numbers siblings by tag, so removing an older slot can
    // remount an unrelated, still-fading text run later in the paragraph.
    for(let index=parent.children.length-1;index>=0;index--){
      const node=parent.children[index];
      if(node.type==="element"){
        if(literalBlocks.has(node.tagName)){
          remaining=0;
        } else {
          visit(node);
        }
      } else if(node.type==="text"){
        const offset=node.position?.start.offset;
        const length=node.value.length;
        parent.children[index]={
          type:"element",tagName:"span",
          properties:{
            dataFadeFrom:offset===undefined||!node.value.trim()?length:Math.max(0,length-remaining),
            ...(offset===undefined?{}:{dataPaintOffset:origin+offset}),
          },
          children:[node],
        };
        remaining=Math.max(0,remaining-length);
      }
    }
  }
  visit(tree);
};

function DraftGlyph({character, age}:{character:string;age:number}) {
  // Keep the initial delay for a mounted run. If a Markdown partition has
  // to remount it, the new instance resumes the same logical reveal clock.
  const [initialAge]=useState(age);
  if(initialAge>=proseFadeDuration)return character;
  return <span className="message-stream-fade" style={{animationDelay:-initialAge+"ms"}}>{character}</span>;
}

function MarkdownSpan({children,node,...props}:ComponentPropsWithoutRef<"span">&ExtraProps) {
  const paint=useContext(ProsePaint);
  const from=node?.properties.dataFadeFrom;
  if(typeof from!=="number"||typeof children!=="string")return <span {...props}>{children}</span>;
  const offset=node?.properties.dataPaintOffset;
  if(typeof offset!=="number"||from>=children.length)return children;
  const start=graphemes.segment(children).containing(from)?.index??from;
  return <>{children.slice(0,start)}
    {Array.from(graphemes.segment(children.slice(start)),({segment,index})=>
      <DraftGlyph key={start+index} character={segment} age={draftGlyphAge(paint,offset+start+index)}/>)}
  </>;
}

const components: Components = {
  pre: MarkdownPre,
  table: MarkdownTable,
  td: MarkdownTableCell,
  th: MarkdownTableHeaderCell,
  a: MarkdownLink,
  span: MarkdownSpan,
  img: MarkdownImage,
};
const gfmPlugin: [typeof remarkGfm, { singleTilde: false }] = [remarkGfm, { singleTilde: false }];
const ordinaryPlugins: NonNullable<Options["remarkPlugins"]> = [gfmPlugin, remarkCjkAttention];
const evidencePlugins: NonNullable<Options["remarkPlugins"]> = [gfmPlugin, remarkCjkAttention, actionReferences];
const softBreaksToHardBreaks: Plugin<[], MarkdownTree> = () => (tree) => {
  function visit(node: { type?: string; value?: string; children?: unknown[] }) {
    if (!Array.isArray(node.children)) return;
    if (node.type === "code" || node.type === "inlineCode" || node.type === "html") return;
    for (let i = 0; i < node.children.length; i += 1) {
      const child = node.children[i] as { type?: string; value?: string; children?: unknown[] };
      if (child.type === "text" && typeof child.value === "string" && /\r?\n/.test(child.value)) {
        const parts = child.value.split(/\r?\n/);
        const replacement: Array<{ type: string; value?: string }> = [];
        for (let j = 0; j < parts.length; j += 1) {
          if (parts[j]) replacement.push({ type: "text", value: parts[j] });
          if (j < parts.length - 1) replacement.push({ type: "break" });
        }
        node.children.splice(i, 1, ...replacement);
        i += replacement.length - 1;
      } else {
        visit(child);
      }
    }
  }
  visit(tree as unknown as { type?: string; value?: string; children?: unknown[] });
};
const useParsedTree: Plugin<[MarkdownTree], MarkdownTree> = function (tree) {
  // Keep the stored tree intact when remark plugins transform its nodes.
  this.parser = () => structuredClone(tree);
};

export const MarkdownBody = memo(function MarkdownBody({ text, tree, streaming, evidence, preserveLineBreaks = false, fadeOrigin }: {
  text?: string; tree?: MarkdownTree; streaming: boolean; evidence: boolean; preserveLineBreaks?: boolean; fadeOrigin?:number;
}) {
  const plugins = evidence ? evidencePlugins : ordinaryPlugins;
  const files=useContext(ReplyIndex);
  const remarkPlugins: Options["remarkPlugins"] = [...plugins];
  if(tree)remarkPlugins.push([useParsedTree,tree]);
  if(preserveLineBreaks)remarkPlugins.push(softBreaksToHardBreaks);
  if(files)remarkPlugins.push([fileReferences,files]);
  return <CodeStreaming.Provider value={streaming}><Markdown
    remarkPlugins={remarkPlugins}
    rehypePlugins={fadeOrigin===undefined?undefined:[[fadeDraftTail,fadeOrigin]]}
    urlTransform={(url,key) => {
      if (parseRetainedOutput(url)) return url;
      if (key==="src") return parseResourceLink(url)?.kind==="file" ? url : "";
      if (key==="href" && (parseResourceLink(url) ||
          evidence && /^harness-action:[A-Za-z0-9_-]{1,128}$/.test(url))) return url;
      return "";
    }}
    components={components}
  >{text}</Markdown></CodeStreaming.Provider>;
});

export function Message({
  text,
  markdownSuffix="",
  onEvidence,
  streaming=false,
  fade=false,
  liveCaret=false,
  preserveLineBreaks=false,
}: {
  text: string;
  markdownSuffix?:string;
  streaming?:boolean;
  fade?:boolean;
  liveCaret?:boolean;
  preserveLineBreaks?:boolean;
  onEvidence?: (id: string) => void;
}) {
  const files=useContext(ReplyFiles);
  const index=useMemo(()=>files===outsideReply?undefined:indexReplyFiles(files),[files]);
  const committed = useRef<MarkdownStream>(undefined);
  const committedPaint = useRef<DraftPaint>({source:"",ranges:[],now:0});
  const wasStreamed = useRef(false);
  if (streaming) wasStreamed.current = true;
  // Keep block partition array shape intact across streaming -> settled transition so
  // completed CodeBlocks, headings and text selection never remount or flash.
  const keepPartitions = streaming || (wasStreamed.current && !!committed.current);
  const live = keepPartitions ? appendMarkdown(committed.current, text, streaming ? markdownSuffix : "", streaming) : undefined;
  const paint = recordDraftPaint(committedPaint.current,text,fade,fade?performance.now():0);
  useLayoutEffect(() => {
    committed.current = live;
    committedPaint.current = paint;
  }, [live,paint]);
  const evidence = !!onEvidence;
  const stable = live?.stable;
  const stableBodies = useMemo(() => stable?.map(part =>
    <MarkdownBody key={part.start} tree={part.tree} streaming={false} evidence={evidence} preserveLineBreaks={preserveLineBreaks}/>
  ) ?? [], [stable, evidence, preserveLineBreaks]);
  return <ReplyIndex.Provider value={index}><EvidenceAction.Provider value={onEvidence}><ProsePaint.Provider value={fade?paint:undefined}><div className="message-reading" data-streaming={liveCaret || undefined}>
    {live ? [...stableBodies,
      <MarkdownBody key={live.tail.start} tree={live.tail.tree} streaming={streaming} evidence={evidence}
        preserveLineBreaks={preserveLineBreaks}
        fadeOrigin={streaming && fade ? live.tail.origin : undefined}/>
    ] : <MarkdownBody key={0} text={text} streaming={false} evidence={evidence} preserveLineBreaks={preserveLineBreaks}/>}
  </div></ProsePaint.Provider></EvidenceAction.Provider></ReplyIndex.Provider>;
}
