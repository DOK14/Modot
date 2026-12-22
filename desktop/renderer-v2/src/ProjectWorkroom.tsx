// 提供项目工作间的文件树、源码区和运行区域布局。
// 主要引用方包括 `WorkroomPage.tsx`。
import { useUiLanguage } from "./UiLanguage";
import {createContext,useContext,useEffect,useRef,useState,type ReactNode} from 'react';
import {createPortal} from 'react-dom';
import {UiIcon} from './UiIcon';
import type {WorkroomContext,WorkroomOpened} from './generated';
import { FormattingScope } from './formattingScope';
import { useProjectWorkroomBinding, type WorkroomBindingRequest } from "./useProjectWorkroomBinding";
import './project-workroom.css';

const ToolbarTarget=createContext<HTMLElement|null>(null);
export function WorkroomToolbar({children}:{children:ReactNode}){
  const target=useContext(ToolbarTarget);return target?createPortal(children,target):null;
}

function WorkroomLoadingSkeleton({ label }: { label: string }) {
  return (
    <div className="workroom-loading-frame" role="status" aria-live="polite">
      <div className="workroom-loading-shell">
        <div className="workroom-loading-sidebar" aria-hidden="true">
          <div className="workroom-skeleton-row" style={{ width: "54%" }}/>
          <div className="workroom-skeleton-row" style={{ width: "78%" }}/>
          <div className="workroom-skeleton-row" style={{ width: "64%" }}/>
          <div className="workroom-skeleton-row" style={{ width: "86%" }}/>
          <div className="workroom-skeleton-row" style={{ width: "48%" }}/>
          <div className="workroom-skeleton-row" style={{ width: "70%" }}/>
        </div>
        <div className="workroom-loading-main">
          <span className="workroom-loading-pill"><i className="workroom-loading-dot" aria-hidden="true"/>{label}</span>
        </div>
      </div>
      <div className="workroom-loading-statusbar" aria-hidden="true"/>
    </div>
  );
}

// 解析当前工作间的检出目录，并保存各项目最近选择的代码根。
export function ProjectWorkroom({conversationId,visible,children,projectRequest=0,bindingRequest,onClearBindingRequest,onSelectBoundRoot,renderUnavailable,headerEnd}:{
  conversationId:string;visible:boolean;
  children:(opened:WorkroomOpened,context:WorkroomContext,followConversation:()=>void)=>ReactNode;
  projectRequest?:number;
  bindingRequest?:WorkroomBindingRequest;
  onClearBindingRequest:()=>void;
  onSelectBoundRoot?:(next:WorkroomBindingRequest)=>void;
  renderUnavailable?:(state:{context:WorkroomContext;createConversationFolder:()=>void;selectProject:(id:string)=>void;followConversation:()=>void})=>ReactNode;
  headerEnd?:ReactNode;
}){
  const { t } = useUiLanguage();
  const {
    selection, projects, context, root, readyBinding, locationUnavailable, bindingError,
    selectProject, selectRoot, followConversation, refreshBinding, attachRepository, createConversationFolder,
  } = useProjectWorkroomBinding(conversationId, visible, bindingRequest, onClearBindingRequest);
  const [toolbar,setToolbar]=useState<HTMLDivElement|null>(null);
  const picker=useRef<HTMLDetailsElement>(null);
  const projectHandled=useRef(0);
  useEffect(()=>{if(visible&&projectRequest>projectHandled.current){projectHandled.current=projectRequest;if(picker.current){picker.current.open=true;picker.current.querySelector('select')?.focus();}}},[visible,projectRequest]);
  useEffect(()=>{if(!visible)picker.current?.removeAttribute('open');},[visible]);
  useEffect(()=>{const outside=(event:PointerEvent)=>{if(!picker.current?.contains(event.target as Node))picker.current?.removeAttribute('open');};document.addEventListener('pointerdown',outside);return()=>document.removeEventListener('pointerdown',outside);},[]);
  return <ToolbarTarget.Provider value={toolbar}><section className="project-workroom" aria-label={t("项目工作间")}>
    <header className="project-workroom-binding">
      <details ref={picker} className="workroom-project-picker" onKeyDown={event=>{if(event.key==='Escape'){event.stopPropagation();picker.current?.removeAttribute('open');picker.current?.querySelector('summary')?.focus();}}}>
      <summary aria-label={t("选择项目和目录")} title={root?.path||t("选择项目")}><UiIcon name="folder-open"/><strong>{context?.project?.name||root?.name||t("工作间")}</strong></summary>
      <div className="workroom-project-options"><label>{t("项目范围")}
      <select aria-label={t("工作间项目")} value={bindingRequest ? (bindingRequest.conversationId ? 'follow' : (bindingRequest.projectId || 'follow')) : selection} onChange={e=>{selectProject(e.target.value);picker.current?.removeAttribute('open');}}>
        <option value="follow">{t("跟随当前会话")}{context?.conversationId&&context.project?' · '+context.project.name:''}</option>
        {projects?.map(project=><option key={project.id} value={project.id}>{project.name}</option>)}
      </select>
      </label>
      {context?.project&&context.roots.length>1&&<select aria-label={t("项目代码目录")} value={root?.originResourceId||''} onChange={e=>selectRoot(e.target.value,onSelectBoundRoot)}>
        {context.roots.map(item=><option key={item.resourceId} value={item.originResourceId}>{item.name}</option>)}</select>}
      {visible&&context?.status==="ready"&&context.project&&context.conversationId&&<button type="button" onClick={async()=>{
        if (await attachRepository(context.conversationId!, context.scopeRevision)) picker.current?.removeAttribute('open');
      }}>{t("关联已有仓库（只读）")}</button>}
      {root&&<p className="project-workroom-path" title={root.path}>{root.path}</p>}
      <button type="button" onClick={refreshBinding}>{t("刷新")}</button>
      </div></details>
      {root?.checkout==='worktree'&&<small className="workroom-checkout">{t("独立工作树")}</small>}
      <div className="workroom-toolbar" ref={setToolbar}/>
      {headerEnd}
    </header>
    {bindingError!==undefined?<p role="alert">{bindingError}</p>:
      !context?<WorkroomLoadingSkeleton label={t("正在读取项目范围…")}/>:
      locationUnavailable?<p role="alert">{bindingRequest?.kind==="conversation-record" ?
        t("此会话的记录目录暂不可用。") : t("目标检出目录已变化，请重新打开原链接或改动。")}<button type="button" onClick={onClearBindingRequest}>{t("返回工作间选择")}</button></p>:
      context.status!=='ready'?(renderUnavailable?renderUnavailable({context,createConversationFolder,selectProject,followConversation}):<p role="status">{context.notice}{context.status==='no_project'&&conversationId?<button onClick={createConversationFolder}>{t("创建会话工作文件夹")}</button>:t("可新建会话，或在上方选择已有项目。")}</p>):
      !readyBinding?<WorkroomLoadingSkeleton label={t("正在打开项目实际目录…")}/>:null}
    {readyBinding&&<FormattingScope.Provider value={{conversation:readyBinding.context.conversationId||'', project:readyBinding.opened.projectId||'', resource:readyBinding.opened.resourceId, scope:readyBinding.opened.scopeRevision}}>
      {children(readyBinding.opened,readyBinding.context,()=>{followConversation();picker.current?.removeAttribute('open');})}
    </FormattingScope.Provider>}
  </section></ToolbarTarget.Provider>;
}
