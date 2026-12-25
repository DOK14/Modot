import { useUiLanguage } from "./UiLanguage";
import {createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode} from "react";
import {createPortal} from "react-dom";
import {api, APIError} from "./client";
import {FileTypeIcon} from "./FileTypeIcon";
import type {FileContent,LinkedWorkroomFile,WorkspaceTextPage} from "./generated";
import type {WorkroomFileTarget} from "./WorkroomChangeLink";
import type {ReviewLocation} from "./InlineCodeChanges";
import {resourceOpeners, type ResourceLink, type ResourceOpener, type ResourceTarget} from "./resourceOpeners";
import "./workroom-file-context-menu.css";

export type WebLinkPage = {kind:"web"; id:string; owner:string; url:string; label:string};
export type LinkedFileTarget = Extract<ResourceTarget,{kind:"file"}>&{file:LinkedWorkroomFile;agentRequestId?:string};
export type ImageArtifactPage = {kind:"artifact-image"; id:string; owner:string; label:string; artifactId:string; versionId:string};
export type ArtifactSidePage = {kind:"artifact"; id:string; owner:string; label:string; artifactId:string; versionId:string};
export type ResourceSidePage = WebLinkPage | ImageArtifactPage | ArtifactSidePage | {kind:"file"; id:string; owner:string; label:string; target:LinkedFileTarget};
export const ResourceLinkOwner = createContext<string | undefined>(undefined);

type LinkActions = {
  activate:(event:MouseEvent<HTMLAnchorElement>,link:ResourceLink,owner?:string,onOpened?:()=>void)=>void;
  openResolvedFile:(target:LinkedFileTarget)=>void;
  nativeFile:(event:MouseEvent<HTMLElement>,target:LinkedFileTarget,action:NativeAction)=>void;
  showMenu:(event:MouseEvent<HTMLAnchorElement>,link:ResourceLink,owner?:string)=>void;
  showFileMenu:(event:MouseEvent<HTMLElement>,target:LinkedFileTarget)=>void;
};
export const useResourceLinks = () => useContext(Actions);
const Actions = createContext<LinkActions | undefined>(undefined);

type Menu = {
  serial:number; scope:string; target:ResourceTarget; opener:HTMLElement;
  x:number; y:number; pending:boolean; error?:string;
  approvalRequired?:boolean; autoOpen?:boolean;
};

export type LinkedFileContentPage = FileContent | WorkspaceTextPage;

export function ConversationFileLink({conversationId,resourceId,path,children,onOpened,review}:{
  conversationId:string; resourceId:string; path:string; children?:ReactNode; onOpened?:()=>void; review?:ReviewLocation;
}) {
  const actions=useResourceLinks();
  const link:ResourceLink={kind:"file",href:path,path,resourceId,review};
  return <a className="conversation-file-link" href="#" title={path}
    onClick={event=>actions?.activate(event,link,conversationId,onOpened)}
    onContextMenu={event=>actions?.showMenu(event,link,conversationId)}>
    <FileTypeIcon path={path} filled/>{children??path}
  </a>;
}

export function fileQuery(
  conversationId:string,
  path:string,
  file?:{resourceId?:string;scopeRevision?:string},
  expectedPath?:string,
  page?:{after:number;revision:string},
) {
  return new URLSearchParams({
    conversationId,
    path,
    ...(file?.resourceId?{resourceId:file.resourceId}:{}),
    ...(file?.scopeRevision?{scopeRevision:file.scopeRevision}:{}),
    ...(expectedPath?{absolutePath:expectedPath}:{}),
    ...(page?{after:String(page.after),revision:page.revision}:{}),
  }).toString().replaceAll("..","%2E%2E");
}

export function readLinkedFile(file:LinkedWorkroomFile, page?:{after:number;revision:string}) {
  return api<LinkedFileContentPage>(
    "/api/v2/workroom/linked-file/content?"+fileQuery(file.conversationId,file.path,file,file.absolutePath,page),
  );
}

async function readWholeLinkedFile(file:LinkedWorkroomFile, stillCurrent:()=>boolean) {
  const first=await readLinkedFile(file);
  if(!("hasMore" in first))return first.text;

  const {revision,sizeBytes}=first;
  const parts=[first.text];
  let page=first;
  while(page.hasMore){
    if(!stillCurrent())return;
    const after=page.nextOffset;
    const next=await readLinkedFile(file,{after,revision});
    if(!("hasMore" in next)||next.revision!==revision||next.sizeBytes!==sizeBytes||
      next.nextOffset<=after||next.nextOffset>sizeBytes)throw Error("文件分页已变化，请重新复制");
    parts.push(next.text);
    page=next;
  }
  if(page.nextOffset!==sizeBytes)throw Error("文件分页未读完，请重新复制");
  return parts.join("");
}

async function resolveFile(target:ResourceTarget):Promise<LinkedFileTarget> {
  if(target.kind!=="file"||!target.conversationId)throw Error("文件链接需要所属会话");
  const previous=target.file;
  const file=await api<LinkedWorkroomFile>("/api/v2/workroom/linked-file?"+fileQuery(target.conversationId,previous?.path??target.path,previous??target));
  if(previous&&(file.resourceId!==previous.resourceId||file.scopeRevision!==previous.scopeRevision||
    file.absolutePath!==previous.absolutePath))throw Error("文件所在的检出目录或位置已变化，请重新打开链接");
  return {...target,file};
}

function reviewable(target:ResourceTarget):target is LinkedFileTarget {
  return target.kind==="file"&&!!target.file&&target.file.mode!=="directory"&&(!!target.file.revision||target.file.mode==="binary");
}

type NativeAction = Parameters<Window["workbench"]["linkedFileAction"]>[0]["action"];

export function ResourceLinks({owner,scope,onWeb,onFile,onReview,children}:{
  owner:string; scope:string;
  onWeb:(target:ResourceTarget, place:"sidebar" | "workroom")=>void;
  onFile:(target:WorkroomFileTarget)=>void;
  onReview:(target:LinkedFileTarget)=>void;
  children:ReactNode;
}) {
  const { t } = useUiLanguage();
  const [menu,setMenu]=useState<Menu>();
  const [notice,setNotice]=useState("");
  const serial=useRef(0);
  const currentScope=useRef(scope);
  currentScope.current=scope;
  const panel=useRef<HTMLDivElement>(null);
  const inAppWeb=(t:ResourceTarget)=>t.kind==="web"&&!!owner;
  const localFile=(t:ResourceTarget):t is LinkedFileTarget=>t.kind==="file"&&!!t.file;
  const isDirectory=(t:ResourceTarget):t is LinkedFileTarget=>localFile(t)&&t.file.mode==="directory";
  const isRegularFile=(t:ResourceTarget):t is LinkedFileTarget=>localFile(t)&&t.file.mode!=="directory";
  const openFile=(target:ResourceTarget,readonly:boolean)=>{
    if(target.kind!=="file"||!target.file)return;
    const {conversationId,resourceId,path,scopeRevision,revision,absolutePath}=target.file;
    onFile({conversationId,resourceId,path,scopeRevision,revision,absolutePath,line:target.line,
      kind:readonly?"linked-file-readonly":undefined});
  };
  const native=(action:NativeAction)=>async(target:ResourceTarget)=>{
    if(target.kind!=="file"||!target.file)return;
    const {conversationId,resourceId,scopeRevision,path,absolutePath}=target.file;
    const result=await window.workbench.linkedFileAction({action,conversationId,resourceId,scopeRevision,path,absolutePath,line:target.line});
    if(action==="save"&&result.path)setNotice("文件副本已保存");
  };
  const copy=async(text:string,message:string)=>{
    await navigator.clipboard.writeText(text);
    setNotice(message);
  };
  const builtins:ResourceOpener[]=[
    {id:"right",label:t("在右栏新建标签页"),accepts:inAppWeb,open:t=>onWeb(t,"sidebar")},
    {id:"workroom-web",label:t("在工作间打开网页"),accepts:inAppWeb,open:t=>onWeb(t,"workroom")},
    {id:"dir-open",label:t("在资源管理器中打开"),accepts:isDirectory,open:native("open")},
    {id:"file-review",label:t("在右栏审查"),accepts:reviewable,open:t=>{if(reviewable(t))onReview(t);}},
    {id:"workroom-edit",label:t("在工作间编辑"),accepts:t=>t.file?.mode==="edit",open:t=>openFile(t,false)},
    {id:"workroom-read",label:t("在工作间只读查看"),accepts:t=>(t.file?.mode==="readonly"||t.file?.mode==="binary")&&t.file?.resourceId!=="local",open:t=>openFile(t,true)},
    {id:"file-open",label:t("使用默认应用打开"),accepts:t=>isRegularFile(t)&&!!t.file.defaultOpen,open:native("open")},
    {id:"file-choose",label:t("选择应用打开…"),accepts:isRegularFile,open:native("choose")},
    {id:"file-reveal",label:t("在资源管理器中定位"),accepts:localFile,open:native("reveal")},
    {id:"file-save",label:t("另存为…"),accepts:isRegularFile,open:native("save")},
    {id:"file-copy-path",label:t("复制路径"),accepts:localFile,open:t=>{if(localFile(t))return copy(t.file.absolutePath,isDirectory(t)?"目录路径已复制":"文件路径已复制");}},
    {id:"file-copy-content",label:t("复制文件内容"),accepts:t=>reviewable(t)&&t.file.mode!=="binary",open:async t=>{
      if(!reviewable(t)||t.file.mode==="binary")return;
      const openedFor={serial:serial.current,scope:currentScope.current};
      const stillCurrent=()=>serial.current===openedFor.serial&&currentScope.current===openedFor.scope;
      const text=await readWholeLinkedFile(t.file,stillCurrent);
      if(text!==undefined&&stillCurrent())await copy(text,"文件内容已复制");
    }},
    {id:"system",label:t("在系统浏览器中打开"),accepts:t=>t.kind==="web",open:t=>{window.open(t.href,"_blank");}},
    {id:"mail",label:t("使用系统邮件应用打开"),accepts:t=>t.kind==="mail",open:t=>{window.open(t.href,"_blank");}},
    {id:"copy",label:t("复制链接"),accepts:()=>true,open:t=>copy(t.href,"链接已复制")},
  ];
  const owns=(value:Menu)=>serial.current===value.serial&&currentScope.current===value.scope;
  function close() {
    serial.current++;
    setMenu(undefined);
  }
  useEffect(()=>{
    setMenu(value=>value?.scope===scope?value:undefined);
  },[scope]);
  useEffect(()=>{
    if(!notice)return;
    const timer=setTimeout(()=>setNotice(""),1800);
    return ()=>clearTimeout(timer);
  },[notice]);

  function linkTarget(event:MouseEvent<HTMLAnchorElement>,link:ResourceLink,source=owner):ResourceTarget {
    return {...link,conversationId:source,label:event.currentTarget.textContent?.trim()||link.href};
  }
  function menuAt(event:MouseEvent<HTMLElement>,target:ResourceTarget):Menu {
    event.preventDefault();
    event.stopPropagation();
    const opener=event.currentTarget;
    const rect=opener.getBoundingClientRect();
    const keyboard=event.type==="click"&&opener.tagName==="BUTTON"||event.clientX===0&&event.clientY===0;
    return {serial:++serial.current,scope,target,opener,pending:target.kind==="file",
      x:keyboard?rect.left:event.clientX,y:keyboard?rect.bottom:event.clientY};
  }
  function resolveMenuFile(next:Menu,onResolved:(resolved:LinkedFileTarget)=>void){
    void resolveFile(next.target).then(file=>{
      if(owns(next))onResolved(file);
    },error=>{
      if(!owns(next))return;
      if(error instanceof APIError && error.code==="local_file_approval_required" && next.target.kind==="file" && next.target.conversationId){
        setMenu({...next,target:{...next.target,file:undefined},pending:false,approvalRequired:true,error:undefined});
        return;
      }
      setMenu({...next,target:{...next.target,file:undefined},pending:false,approvalRequired:false,
        error:String(error instanceof Error?error.message:error)});
    });
  }
  async function approveExternalLink(origin:Menu, scopeChoice:"once"|"session", afterAction:"open"|"reveal"|"menu"="open") {
    if(origin.pending||!owns(origin)||origin.target.kind!=="file"||!origin.target.conversationId)return;
    setMenu({...origin,pending:true,error:undefined});
    try {
      const file=await api<LinkedWorkroomFile>("/api/v2/workroom/linked-file/authorize",{
        conversationId:origin.target.conversationId,
        path:origin.target.path,
        scope:scopeChoice,
      });
      if(!owns(origin))return;
      const resolved:LinkedFileTarget={...origin.target,file};
      if(afterAction==="reveal"){
        await native("reveal")(resolved);
        if(owns(origin))close();
        return;
      }
      if(afterAction==="open"){
        if(file.mode==="directory"){
          await native("open")(resolved);
          if(owns(origin))close();
          return;
        }
        if(origin.autoOpen && reviewable(resolved)){
          close();
          onReview(resolved);
          return;
        }
      }
      setMenu({...origin,target:resolved,pending:false,approvalRequired:false,error:undefined});
    }catch(error){
      if(owns(origin))setMenu({...origin,pending:false,error:String(error instanceof Error?error.message:error)});
    }
  }
  function showTargetMenu(event:MouseEvent<HTMLElement>,target:ResourceTarget) {
    const next=menuAt(event,target);
    setMenu(next);
    if(next.pending)resolveMenuFile(next,file=>setMenu({...next,target:file,pending:false}));
  }
  function showMenu(event:MouseEvent<HTMLAnchorElement>,link:ResourceLink,source?:string) {
    showTargetMenu(event,linkTarget(event,link,source));
  }
  function nativeFile(event:MouseEvent<HTMLElement>,target:LinkedFileTarget,action:NativeAction) {
    void choose("file-"+action,{...menuAt(event,target),pending:false});
  }
  function openResolvedFile(target:LinkedFileTarget) {
    if (reviewable(target)) onReview(target);
  }
  function activate(event:MouseEvent<HTMLAnchorElement>,link:ResourceLink,source?:string,onOpened?:()=>void) {
    event.preventDefault();
    const target=linkTarget(event,link,source);
    if(target.kind==="file"){
      const next={...menuAt(event,target),autoOpen:true};
      setMenu(undefined);
      resolveMenuFile(next,resolved=>{
        if(resolved.file.mode==="directory"){
          void native("open")(resolved).then(()=>{
            onOpened?.();
          },error=>{
            if(owns(next))setMenu({...next,target:resolved,pending:false,error:String(error instanceof Error?error.message:error)});
          });
          return;
        }
        if(reviewable(resolved)){onOpened?.();onReview(resolved);}
        else setMenu({...next,target:resolved,pending:false});
      });
      return;
    }
    if(inAppWeb(target)){
      onWeb(target,"sidebar");
      return;
    }
    window.open(link.href,"_blank");
  }

  const visible=menu?.scope===scope?menu:undefined;
  useLayoutEffect(()=>{
    const node=panel.current;
    if(!visible||!node)return;
    node.style.left=Math.max(8,Math.min(visible.x,innerWidth-node.offsetWidth-8))+"px";
    node.style.top=Math.max(8,Math.min(visible.y,innerHeight-node.offsetHeight-8))+"px";
    if(!node.contains(document.activeElement))(node.querySelector<HTMLElement>("button:enabled")||node).focus({preventScroll:true});
  },[visible]);
  useEffect(()=>{
    if(!visible)return;
    const outside=(event:PointerEvent)=>{if(!panel.current?.contains(event.target as Node))close();};
    const escape=(event:KeyboardEvent)=>{
      if(event.key!=="Escape")return;
      event.preventDefault();
      event.stopPropagation();
      close();
      if(visible.opener.isConnected)visible.opener.focus({preventScroll:true});
    };
    document.addEventListener("pointerdown",outside);
    document.addEventListener("keydown",escape,true);
    window.addEventListener("resize",close);
    return ()=>{
      document.removeEventListener("pointerdown",outside);
      document.removeEventListener("keydown",escape,true);
      window.removeEventListener("resize",close);
    };
  },[visible]);

  async function choose(id:string,origin:Menu) {
    if(origin.pending||!owns(origin))return;
    setMenu({...origin,pending:true,error:undefined});
    try {
      let target=origin.target;
      if(target.kind==="file"&&id!=="copy"){
        if(!target.file)throw Error("文件位置尚未核对");
        target=await resolveFile(target);
      }
      if(!owns(origin))return;
      const opener=resourceOpeners(target,builtins).find(item=>item.id===id);
      if(!opener)throw Error("此打开方式已不可用");
      await opener.open(target);
      if(owns(origin)){
        close();
        if((id==="copy"||id.startsWith("file-copy"))&&origin.opener.isConnected)origin.opener.focus({preventScroll:true});
      }
    }catch(error){
      if(owns(origin))setMenu({...origin,pending:false,error:String(error instanceof Error?error.message:error)});
    }
  }

  // 仅事件触发时读取最新的会话和打开方式。输入或滚动引起的父级刷新
  // 不再让历史消息中的所有文件链接重新解析、重画图标。
  const latest=useRef<LinkActions>({activate,openResolvedFile,showMenu,showFileMenu:showTargetMenu,nativeFile});
  useLayoutEffect(()=>{latest.current={activate,openResolvedFile,showMenu,showFileMenu:showTargetMenu,nativeFile};});
  const [actions]=useState<LinkActions>(()=>({
    activate:(...args)=>latest.current.activate(...args),
    openResolvedFile:(...args)=>latest.current.openResolvedFile(...args),
    showMenu:(...args)=>latest.current.showMenu(...args),
    showFileMenu:(...args)=>latest.current.showFileMenu(...args),
    nativeFile:(...args)=>latest.current.nativeFile(...args),
  }));
  return <Actions.Provider value={actions}>{children}
    {visible&&createPortal(<div className="workroom-file-context-menu resource-link-menu" aria-label={t("链接打开方式")}
      role="group" tabIndex={-1} ref={panel}>
      {visible.approvalRequired && visible.target.kind==="file" ? <div className="resource-link-approval">
        <p>{t("该本机路径不在当前项目目录内，确认后可访问或定位")}</p>
        <code className="resource-link-approval-path">{visible.target.path}</code>
        <button type="button" className="resource-link-approve-primary" disabled={visible.pending}
          onClick={()=>void approveExternalLink(visible,"once","open")}>{t("仅打开这一次")}</button>
        <button type="button" disabled={visible.pending}
          onClick={()=>void approveExternalLink(visible,"once","reveal")}>{t("在资源管理器中定位")}</button>
        <button type="button" disabled={visible.pending}
          onClick={()=>void approveExternalLink(visible,"session",visible.autoOpen?"open":"menu")}>{t("本会话允许该目录")}</button>
        <button type="button" disabled={visible.pending} onClick={close}>{t("取消")}</button>
      </div> : resourceOpeners(visible.target,builtins).map(opener=><button key={opener.id} type="button"
        disabled={visible.pending} onClick={()=>void choose(opener.id,visible)}>{opener.label}</button>)}
      {visible.pending&&<p role="status">正在处理链接…</p>}
      {visible.error&&<p role="alert">{visible.error}</p>}
    </div>,document.body)}
    {notice&&createPortal(<p className="resource-link-feedback" role="status">{notice}</p>,document.body)}
  </Actions.Provider>;
}
