// 查询待处理权限请求，呈现动作范围并记录用户的授权决定（支持「批准这一次 / 本会话允许 / 拒绝并附理由」）。
// 主要引用方包括 `AgentHome.tsx`、`Settings.tsx` 和 `WorkroomConversation.tsx`。
import type { UiMessage } from "./uiMessages";
import { useUiLanguage } from "./UiLanguage";
import {useState} from 'react';
import {createPortal} from 'react-dom';
import {useConversationDock} from './ConversationDock';
import {useQuery} from '@tanstack/react-query';
import {api, APIError} from './client';
import './repository-import.css';
import './desktop-activity.css';

// 后端权限队列返回原申请。
// `sessionId` 和 `runId` 定位申请的运行，`fingerprint` 将用户的决定绑定到看到的具体动作；
// `sessionScope` 标识该动作是否可按目录/命令类型授予「本会话允许」临时白名单。
type SessionScope = { kind: string; target: string; label?: string };
type Request = {
  id: string;
  fingerprint: string;
  sessionId: string;
  runId: string;
  state: string;
  reviewer: string;
  reason: string;
  action: unknown;
  sessionScope?: SessionScope;
};
const labels:Partial<Record<string,UiMessage>>={pending:'等待批准',reviewing:'安全审查中',consumed:'已批准并使用',denied:'已拒绝',expired:'已过期',revoked:'已撤销',approved:'已批准'};

function repositoryAction(action: unknown) {
  if (!action || typeof action !== "object") return;
  const value = action as { kind?: unknown; url?: unknown; destination?: unknown; sshFingerprint?: unknown };
  if (value.kind === "repository-import") return value;
}

function repositoryScope(action: unknown) {
  const value = repositoryAction(action);
  if (typeof value?.url !== "string" || typeof value.destination !== "string") return;
  return { url: value.url, destination: value.destination, ssh: /^(?:git@|ssh:\/\/git@)/.test(value.url),
    fingerprint: typeof value.sshFingerprint === "string" ? value.sshFingerprint : undefined };
}

function reviewerLabel(reviewer: string): UiMessage {
  if (reviewer === "safety-agent") return "安全审查";
  if (reviewer === "rule-engine") return "规则引擎";
  if (reviewer === "session-grant") return "本会话白名单";
  return "用户";
}

export function permissionPath(owner = "") {
 return owner ? "/api/v2/conversations/threads/" + encodeURIComponent(owner) + "/permissions" : "/api/v2/permissions";
}
export function usePermissionProfile(owner:string){
 return useQuery<{mode:string;sandboxMode:string;sandboxDraft?:boolean;revision:number}>({
   queryKey:['permission-profile',owner],queryFn:()=>api(permissionPath(owner)+"?view=profile"),
   retry:false,refetchOnWindowFocus:true,
   refetchInterval:query=>query.state.status==="error"?5000:false});
}
export function usePermissionRequests(watch=true, owner=""){
 return useQuery<{requests:Request[]}>({
   queryKey:['permission-requests',owner],queryFn:()=>api(permissionPath(owner)+"?view=requests"),
   enabled:watch,retry:false,refetchInterval:query=>query.state.status==="error"?5000:750,
   refetchIntervalInBackground:true});
}
function usePermissionDecision(refetch:()=>Promise<unknown>){
 const { t } = useUiLanguage();
 const [busy,setBusy]=useState(''),[error,setError]=useState('');
 async function decide(row:Request,decision:string,note?:string){
  setBusy(row.id);setError('');
  try{
    const payload: Record<string, unknown> = { decision, fingerprint: row.fingerprint };
    if (decision === 'deny' && note?.trim()) payload.note = note.trim();
    await api(`/api/v2/permissions/${row.id}`, payload);
  }
  catch(e){
    setError(repositoryAction(row.action) && e instanceof APIError && e.status === 409
      ? t("这次导入批准已失效，请发起新的导入请求。") : String(e));
  }
  finally{await refetch();setBusy('');}
 }
 return {busy,error,decide};
}
function RequestAction({row,enabled,busy,onDecide,composer=false}:{row:Request;enabled:boolean;busy:boolean;onDecide:(row:Request,decision:string,note?:string)=>void;composer?:boolean}){
  const { t } = useUiLanguage();
 const [denyNote, setDenyNote] = useState("");
 const detail=useQuery<Request>({queryKey:['permission-request',row.id],queryFn:()=>api(`/api/v2/permissions/${row.id}`),enabled});
 // 详情查询独立于列表轮询，三项身份都匹配后才开放批准，以免列表已经更新而用户确认了旧动作。
 const checked=detail.data?.fingerprint===row.fingerprint && detail.data?.sessionId===row.sessionId && detail.data?.runId===row.runId;
 const action = checked ? detail.data?.action as Record<string, unknown> | undefined : undefined;
 const kind = typeof action?.kind === "string" ? action.kind : "";
 const scope = checked ? repositoryScope(detail.data?.action) : undefined;
 const download = checked ? detail.data?.action as {kind?:string;url?:string;destination?:string;replaceExisting?:boolean} | undefined : undefined;
 const media = kind === 'generate-image' || kind === 'generate-video'
   ? detail.data?.action as {kind:string; model?:string; prompt?:string; duration?:number; resolution?:string} : undefined;
 const hostShell = kind === "host-shell"
   ? detail.data?.action as { kind: string; argv?: string[]; cwd?: string } : undefined;
 const localFile = (kind === "open-local-file" || kind === "local-read" || kind === "local-search" || kind === "local-edit" || kind === "local-write")
   ? detail.data?.action as { kind: string; path?: string; directory?: string } : undefined;
 const desktopAction = (
   kind === "desktop-host-input" ||
   kind === "desktop-inplace-save" ||
   kind === "desktop-elevated-uac" ||
   kind === "desktop-act" ||
   kind === "desktop-read"
 )
   ? detail.data?.action as {
       kind: string;
       target?: string;
       label?: string;
       action?: string;
       stepCount?: number;
       isolatedInput?: boolean;
       destination?: string;
       mayWriteDisk?: boolean;
       reason?: string;
       query?: string;
       capture?: string;
       note?: string;
     }
   : undefined;
 const conversationAction = (kind === "conversation-create" || kind === "conversation-relay")
   ? detail.data?.action as {
       kind: string;
       handoffMode?: string;
       crossProject?: boolean;
       sourceTitle?: string;
       sourceProjectName?: string | null;
       targetTitle?: string;
       targetProjectName?: string | null;
       deliveryMode?: string;
       taskPreview?: string;
       messagePreview?: string;
     }
   : undefined;
 const sessionScope = checked ? detail.data?.sessionScope : undefined;
 const heading: UiMessage = media
   ? (media.kind === 'generate-image' ? "批准这次 Grok 图片生成" : "批准这次 Grok 视频生成")
   : kind === 'account-balance' ? "查询 DeepSeek 账户余额"
   : kind === 'project-download' ? "批准这次文件下载"
   : kind === 'open-local-file' ? "批准在新标签页打开本机文件"
   : kind === 'local-read' || kind === 'local-search' ? "批准读取项目外本机文件"
   : kind === 'local-edit' || kind === 'local-write' ? "批准修改项目外本机文件"
   : kind === 'desktop-host-input' ? "批准接管主桌面鼠标键盘"
   : kind === 'desktop-inplace-save' ? "沙箱草稿冲突 · 外部应用将直写原件"
   : kind === 'desktop-elevated-uac' ? "批准通过 Windows UAC 临时提权"
   : kind === 'desktop-act' ? "批准操作桌面窗口或内置浏览器"
   : kind === 'desktop-read' ? "批准读取桌面窗口与控件信息"
   : conversationAction ? (
       kind === 'conversation-create'
         ? (conversationAction.crossProject ? "批准跨项目新建协同会话" : "批准新建协同会话")
         : (conversationAction.crossProject ? "批准跨项目发送协同消息" : "批准向其他会话发送协同消息")
     )
   : hostShell ? "批准在宿主终端运行命令"
   : scope?.ssh ? "核对这次私库导入"
   : "等待你的安全批准";
 const canApprove = !busy && checked && !detail.error && detail.data?.state === 'pending';
 return <>
  {composer && <>
    <strong>{t(heading)}</strong>
    <small>{t(scope?.ssh ? "本机 SSH 身份会读取此仓库。批准仅用于这次导入和下方目标文件夹。"
      : sessionScope ? "当前动作已等待你的决定。可仅批准这一次，或允许本会话同类操作。"
      : "当前动作已等待你的决定。批准只对这一次操作有效。")}</small>
  </>}
  {!(composer && ((scope?.ssh && row.reason === "等待批准") || desktopAction)) &&
    <p>{row.reviewer === "human" && (row.reason === "等待批准" || row.reason === "用户批准一次" || row.reason === "用户拒绝") ? t(row.reason) : row.reason}</p>}
  {detail.error&&<p role="alert">{t("具体动作暂不可读取，不能批准")}</p>}
  {hostShell && <p>{t("这条命令将以当前 Windows 用户身份运行，可访问项目外文件和网络。")}</p>}
  {kind === "desktop-host-input" && <p>{t("执行期间请保持双手离开键鼠；移动鼠标或按 Esc 可随时立即刹车并收回控制权。")}</p>}
  {kind === "desktop-inplace-save" && <p>{t("外部应用直写将绕过沙箱草稿，无法由 Modot 回滚。如只需测试，可点拒绝并让它另存到测试目录。")}</p>}
  {kind === "desktop-elevated-uac" && <p>{t("将通过 Windows 原生 UAC 临时拉起高权限操作助手，仅作用于本轮任务，结束后自动退出。")}</p>}
  {conversationAction?.crossProject && <p>{t("此操作将跨项目创建或驱动另一个项目的会话。即使当前处于完全访问权限，跨项目协同仍需你亲自确认。")}</p>}
  {media ? <dl className="repository-approval-scope">
    <dt>{t("发送给 Grok 的提示词")}</dt><dd style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',maxHeight:220,overflow:'auto'}}>{media.prompt}</dd>
    <dd>{[media.model, media.resolution, media.duration && t("{count} 秒", {count:media.duration})].filter(Boolean).join(" · ")}</dd>
    <dd>{t("生成会消耗当前 Grok 账户额度。")}</dd>
  </dl> : kind === 'account-balance' ? <p>{t("仅向 DeepSeek 查询本轮账户的总余额和币种。")}</p>
  : kind === 'project-download' && download ? <dl className="repository-approval-scope">
    <dt>{t("文件网址")}</dt><dd><code>{download.url}</code></dd>
    <dt>{t("本轮暂存文件")}</dt><dd><code>{download.destination}</code></dd>
    <dd>{t(download.replaceExisting ? "允许替换该文件，验证后写回。" : "新建文件，验证后写回。")}</dd>
  </dl> : scope ? <dl className="repository-approval-scope">
    <dt>{t("仓库地址")}</dt><dd><code>{scope.url}</code></dd>
    <dt>{t("目标文件夹")}</dt><dd><code>{scope.destination}</code></dd>
    {scope.fingerprint && <><dt>{t("公钥指纹")}</dt><dd><code>{scope.fingerprint}</code></dd></>}
  </dl> : localFile ? <dl className="repository-approval-scope">
    <dt>{t(kind === "open-local-file" ? "文件路径" : "目标路径")}</dt>
    <dd><code>{localFile.path || localFile.directory}</code></dd>
    {sessionScope?.label && <><dt>{t("批准范围")}</dt><dd>{sessionScope.label}</dd></>}
  </dl> : hostShell ? <dl className="repository-approval-scope">
    <dt>{t("执行命令")}</dt><dd><code>{(hostShell.argv ?? []).join(" ")}</code></dd>
    {hostShell.cwd && <><dt>{t("工作目录")}</dt><dd><code>{hostShell.cwd}</code></dd></>}
    {sessionScope?.label && <><dt>{t("批准范围")}</dt><dd>{sessionScope.label}</dd></>}
  </dl> : desktopAction ? <dl className="desktop-approval-scope">
    {desktopAction.target && <><dt>{t("操作目标")}</dt><dd><code>{desktopAction.target}</code></dd></>}
    <dt>{t("执行通道")}</dt>
    <dd>{t(
      kind === "desktop-host-input"
        ? "主桌面真实键鼠（可随时动鼠/Esc 收回）"
        : desktopAction.isolatedInput
          ? "独立键鼠（不抢主桌面输入）"
          : "原窗口语义接口（不占键鼠）",
    )}</dd>
    {(desktopAction.label || desktopAction.action || desktopAction.query) && <>
      <dt>{t("动作内容")}</dt>
      <dd>
        {desktopAction.label || desktopAction.action || desktopAction.query}
        {typeof desktopAction.stepCount === "number" && desktopAction.stepCount > 0 ? ` · ${t("共 {n} 步", { n: desktopAction.stepCount })}` : ""}
      </dd>
    </>}
    {desktopAction.destination && <>
      <dt>{t("拟写入路径")}</dt><dd><code>{desktopAction.destination}</code></dd>
    </>}
    {desktopAction.reason && <>
      <dt>{t("提权原因")}</dt><dd>{desktopAction.reason}</dd>
    </>}
  </dl> : conversationAction ? <dl className="repository-approval-scope">
    <dt>{t("目标项目")}</dt>
    <dd>{conversationAction.targetProjectName || t("普通会话（无项目）")}</dd>
    {conversationAction.targetTitle && <>
      <dt>{t("目标会话")}</dt><dd>{conversationAction.targetTitle}</dd>
    </>}
    <dt>{t("协同方式")}</dt>
    <dd>{t(
      kind === "conversation-relay"
        ? "跨会话跟进消息"
        : conversationAction.handoffMode === "fork"
          ? "同项目冻结分支"
          : "轻量交接（干净上下文）",
    )}</dd>
    {(conversationAction.taskPreview || conversationAction.messagePreview) && <>
      <dt>{t(kind === "conversation-relay" ? "发送消息内容" : "交接任务内容")}</dt>
      <dd style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',maxHeight:180,overflow:'auto'}}>
        {conversationAction.taskPreview || conversationAction.messagePreview}
      </dd>
    </>}
  </dl> : detail.data && <pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',maxHeight:220,overflow:'auto'}}>{JSON.stringify(detail.data.action,null,2)}</pre>}
  {row.state==='pending' && <>
    <input
      type="text"
      className="composer-approval-note"
      value={denyNote}
      maxLength={400}
      disabled={busy}
      placeholder={t("拒绝原因（可选，模型将据此调整方案）")}
      aria-label={t("拒绝原因（可选，模型将据此调整方案）")}
      onChange={e => setDenyNote(e.target.value)}
    />
    <div className="composer-approval-actions">
      <button type="button" disabled={!canApprove} onClick={()=>onDecide(row,'allow')}>{t("批准这一次")}</button>
      {sessionScope && (
        <button
          type="button"
          className="approval-allow-session"
          disabled={!canApprove}
          title={sessionScope.label || sessionScope.target}
          onClick={()=>onDecide(row,'allow_session')}
        >
          {t("本会话允许")}
        </button>
      )}
      <button type="button" disabled={busy} onClick={()=>onDecide(row,'deny',denyNote)}>{t("拒绝")}</button>
    </div>
  </>}
 </>;
}
function RequestDetails({row,busy,onDecide}:{row:Request;busy:boolean;onDecide:(row:Request,decision:string,note?:string)=>void}){
  const { t } = useUiLanguage();
 const [open,setOpen]=useState(row.state==='pending'||row.state==='reviewing');
 if(row.state==="unavailable")return <p role="status">{t("此会话权限暂不可读取")} · {row.sessionId}</p>;
 return <details open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
  <summary>{labels[row.state] ? t(labels[row.state]!) : row.state} · {row.sessionId.slice(0,10)} · {t(reviewerLabel(row.reviewer))}</summary>
  <RequestAction row={row} enabled={open} busy={busy} onDecide={onDecide}/>
 </details>;
}
export function ComposerApproval({row,refetch}:{row:Request;refetch:()=>Promise<unknown>}){
  const { t } = useUiLanguage();
 const {busy,error,decide}=usePermissionDecision(refetch);
 const dock=useConversationDock();
 const content=<section className="composer-question composer-approval" role="group" aria-label={t("安全批准请求")} aria-live="polite">
  <RequestAction row={row} enabled busy={!!busy} onDecide={decide} composer/>
  {error&&<p role="alert">{error}</p>}
 </section>;
 return dock?.owner===row.sessionId ? createPortal(content,dock.approval) : content;
}
export function PermissionReview({visible}:{visible:boolean}){
  const { t } = useUiLanguage();
 const data=usePermissionRequests(visible);
 const {busy,error,decide}=usePermissionDecision(data.refetch);
 return <div className="permission-review">
  {data.error&&<p role="alert">{t("批准记录暂不可读取")}</p>}{error&&<p role="alert">{error}</p>}
  {!data.isPending&&data.data?.requests?.length===0&&<p>{t("暂无批准请求")}</p>}
  {data.data?.requests?.map((row:Request)=><RequestDetails key={row.id} row={row} busy={!!busy} onDecide={(r,d,n)=>void decide(r,d,n)}/>)}
 </div>;
}
