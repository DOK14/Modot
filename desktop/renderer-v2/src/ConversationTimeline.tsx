// 将会话事件渲染为正文、工具过程、证据和轮次变更。
// 主要引用方包括 `AgentHome.tsx`。
import { useUiLanguage } from "./UiLanguage";
import { isUiMessage, type UiTranslator } from "./uiMessages";
import {batchSummary, batchTitle, groupConversationSteps, readableProcess, timelineToolStatus, toolTitle, type ToolStatus} from "./toolActivityGroups";
import {Fragment,memo,useContext,useCallback,useEffect,useLayoutEffect,useMemo,useRef,useState,type ReactNode} from "react";
import {createPortal} from "react-dom";
import {UiIcon} from "./UiIcon";
import {useToast} from "./ui";
import {useApplicationSettings} from "./ApplicationSettings";
import {StreamingMessage} from "./StreamingMessage";
import {AnswerCitations} from "./AnswerCitation";
import { Message } from "./Panels";
import { parentEvent, projectConversation, roleLabel, type ConversationItem } from "./conversationProjection";
import type { EventRow,ConversationScope,EvidenceOutput,MessageAttachment,SubtaskOverviewItem } from "./generated";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import type {RunChangeSummary} from "./generated";
import {ReplyFiles} from "./Message";
import { PanelVisible, usePanelQuery } from "./PanelVisibility";
import { api,queryString } from "./client";
import { InlineCodeChanges,type ReviewLocation } from "./InlineCodeChanges";
import { RunChangeCard, runChangesKey, runFileLocation } from "./RunChanges";
import type { ActionReview } from "./ActionFileReview";
import { ConversationImageCard } from "./ConversationImageCard";
import { MessageArtifacts, type OpenArtifact } from "./MessageArtifact";
import {StepDisclosure} from "./StepDisclosure";
import {LocalFileChips, MessageAttachments} from "./ComposerInputs";
import {ModotThinkingEye} from "./ModotThinkingEye";
import {QueuedFollowups} from "./QueuedFollowups";
import {InputBudgetDetails} from "./InputBudgetDetails";
import {ConversationSubtasks} from "./ConversationSideTabs";
import {AgentWaitingPresence, deriveWaitingState} from "./AgentWaitingPresence";
import {DesktopReceiptCard, hasInteractiveDesktopCard, isPureDesktopBatch} from "./DesktopActivityCards";

// 思考正文由运行投影传入；跟随其局部滚动，展开期间保留读者的位置。
const ThoughtBlock = memo(function ThoughtBlock({text,revealing,streaming,settle,onRevealed}:{text:string;revealing:boolean;streaming:boolean;settle:boolean;onRevealed?:()=>void}) {
  const { t } = useUiLanguage();
  const viewport=useRef<HTMLDivElement>(null), body=useRef<HTMLDivElement>(null);
  const follow=useRef(true);
  useEffect(()=>{
    const view=viewport.current, content=body.current;
    if(!revealing||!view||!content)return;
    const observer=new ResizeObserver(()=>{
      if(follow.current&&view.clientHeight)view.scrollTop=view.scrollHeight;
    });
    observer.observe(content);
    return ()=>observer.disconnect();
  },[revealing]);
  return <div ref={viewport} className="thought-block" role="region" tabIndex={0} aria-label={t("思考内容")}
    onScroll={e=>{const v=e.currentTarget;follow.current=v.scrollHeight-v.clientHeight-v.scrollTop<=16;}}>
    <div ref={body}><StreamingMessage text={text} streaming={streaming} reveal={revealing}
      immediate={!revealing} settle={settle} reasoning onRevealed={onRevealed}/></div>
  </div>;
});

// 正文只订阅本轮变更卡已有的数据，翻历史不会为每条回复再发请求。
function ReplyFileContext({conversationId,run,revision,children}:{
  conversationId:string;run:string;revision?:string;children:ReactNode;
}) {
  const changes=useQuery<RunChangeSummary>({
    queryKey:runChangesKey(conversationId,run,revision),enabled:false,
  });
  const summary=revision&&!changes.error?changes.data:undefined;
  const files=useMemo(()=>summary && summary.nextOffset==null
    ? summary.files.filter(f=>f.status!=="deleted").map(file=>({
        resourceId:file.resourceId,path:file.path,review:runFileLocation(conversationId,run,file),
      }))
    : [],[summary,conversationId,run]);
  return <ReplyFiles.Provider value={files}>{children}</ReplyFiles.Provider>;
}

function CopyMarkdownButton({ text }: { text: string }) {
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const [copied, setCopied] = useState(false);
  const timer = useRef<number>(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 1800);
      toast({ id: "copy-markdown", title: t("已复制 Markdown 原文"), tone: "success", durationMs: 2000 });
    } catch {
      toast({ id: "copy-markdown-fail", title: t("复制失败"), tone: "danger", durationMs: 2600 });
    }
  }
  const label = copied ? t("已复制") : t("复制 Markdown 原文");
  return (
    <button
      type="button"
      data-copied={copied || undefined}
      title={label}
      aria-label={label}
      onClick={() => void copy()}
    >
      <UiIcon name={copied ? "check" : "copy"} size="sm" />
    </button>
  );
}

function CallIcon({label, icon, activate, disabled}: {
  label: string; icon: "search" | "log-end" | "stop"; activate: () => void; disabled?: boolean;
}) {
  return <button type="button" title={label} aria-label={label} disabled={disabled}
    onKeyDown={event=>{
      if(event.key!=="Enter"&&event.key!==" ")return;
      event.preventDefault();
      event.stopPropagation();
      if(!event.repeat)activate();
    }}
    onClick={event=>{event.preventDefault();event.stopPropagation();activate();}}>
    <UiIcon name={icon}/>
  </button>;
}

function LiveElapsed({startedAt, prefix}: {startedAt?: number; prefix?: string}) {
  const [elapsed, setElapsed] = useState(() =>
    typeof startedAt === "number" ? Math.max(0, Math.floor(Date.now() / 1000 - startedAt)) : 0,
  );
  useEffect(() => {
    const origin = typeof startedAt === "number" ? startedAt : Date.now() / 1000;
    const update = () => setElapsed(Math.max(0, Math.floor(Date.now() / 1000 - origin)));
    update();
    const id = window.setInterval(update, 1000);
    return () => window.clearInterval(id);
  }, [startedAt]);
  const text = elapsed < 60 ? `${elapsed}s` : `${Math.floor(elapsed / 60)}m ${String(elapsed % 60).padStart(2, "0")}s`;
  return <span className="tool-call-elapsed">{prefix ? `${prefix} · ${text}` : text}</span>;
}

// 协调同一工具记录的展开和输出定位，把原证据跳转留给上层。
function CallDetails({open, onToggle, leading, title, status, liveTimer, running, evidence, onEvidence, control, logTail, children}: {
  open: boolean; onToggle: (open: boolean) => void; leading?: ReactNode; title: string; status: ToolStatus; liveTimer?: ReactNode; running: boolean;
  evidence?: string; onEvidence: () => void; control?:ReactNode;
  logTail: boolean;
  children: (tail: HTMLSpanElement | null, showThought:boolean) => ReactNode;
}) {
  const [tail, setTail] = useState<HTMLSpanElement | null>(null);
  return <StepDisclosure className="step-disclosure" open={open} onOpen={onToggle}
    summary={<summary aria-expanded={open}>
      {leading}
      <span className="tool-call-title" title={title}><span className="conversation-step-label" data-running={running||undefined}>{title}</span></span>
      <span className="tool-call-actions">
        <span ref={logTail ? setTail : undefined}/>
        {control}
        {evidence && <CallIcon label={evidence} icon="search" activate={onEvidence}/>}
      </span>
      {(status.label || liveTimer) && <small className="tool-call-status" data-tone={status.tone}>{status.label}{status.label && liveTimer ? " · " : ""}{liveTimer}</small>}
    </summary>}>
    {present=><div className="tool-call-body">{children(tail,present)}</div>}
  </StepDisclosure>;
}

function StopProjectCommand({conversationId, operationId}: {conversationId:string;operationId:string}) {
  const {t} = useUiLanguage();
  const [stopping,setStopping] = useState(false);
  const [error,setError] = useState("");
  async function stop() {
    setStopping(true);
    setError("");
    try {
      const receipt = await api<{ok:boolean}>(`/api/v2/conversations/threads/${queryString(conversationId)}/project-processes/${queryString(operationId)}/stop`,{});
      if (!receipt.ok) throw new Error(t("待核对"));
    } catch (failure) {
      setStopping(false);
      setError(String(failure instanceof Error ? failure.message : failure));
    }
  }
  return <><CallIcon icon="stop" label={t(stopping?"正在停止命令":"停止此命令")} disabled={stopping} activate={()=>void stop()}/>
    {error&&<small role="alert">{error}</small>}</>;
}

function DokanInstall() {
  const { t } = useUiLanguage();
  const [state, setState] = useState<"idle" | "pending" | Awaited<ReturnType<typeof window.workbench.installDokan>>>("idle");
  const message = ({
    idle: "", pending: "正在检查或安装 Dokan 2…", ready: "驱动已就绪，可以重新运行项目命令。",
    cancelled: "已取消驱动安装。", restart: "请重新启动 Windows 后再运行项目命令。",
    busy: "Windows 正在安装其他软件，请稍后重试。", invalid: "驱动安装包校验失败，请重新安装 Modot。",
    failed: "驱动尚未就绪，请在 Windows 设置中检查 Dokan 2。",
    newer: "检测到较新的 Dokan，请在 Windows 设置中修复并启动驱动。",
    unavailable: "源码模式请安装官方 Dokan 2 x64 驱动。",
  } as const)[state];
  async function install() {
    setState("pending");
    try { setState(await window.workbench.installDokan()); }
    catch { setState("failed"); }
  }
  return <div>
    <button type="button" disabled={state === "pending" || state === "ready"} onClick={install}>{t("安装或检查 Dokan 2 驱动")}</button>
    {message && <small role="status">{t(message)}</small>}
  </div>;
}

// 按会话、动作和当前读取范围加载工具原输出；轮询及滚动跟随与实际运行态绑定。
function ToolCallLog({conversationId, actionId, accessVersion, running, tail}: {
  conversationId: string; actionId: string; accessVersion: string; running: boolean; tail: HTMLSpanElement | null;
}) {
  const { t } = useUiLanguage();
  const viewport = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  const [away, setAway] = useState(false);
  const evidencePath = `/api/v2/conversations/threads/${queryString(conversationId)}/evidence/${queryString(actionId)}`;
  // The action may depend on another conversation's live grant, which is
  // not represented in this conversation's own scope revision.
  const access = usePanelQuery<{ review: ActionReview }>({
    queryKey: ["tool-call-log-access", conversationId, actionId, accessVersion],
    queryFn: () => api(evidencePath),
    enabled: !running,
    refetchInterval: 3000,
    refetchIntervalInBackground: true,
    gcTime: 0,
  });
  const allowed = running || (!!access.data && !access.error && !access.data.review.restricted);
  const visible = useContext(PanelVisible);
  const output = useInfiniteQuery({
    queryKey: ["tool-call-log", conversationId, actionId, accessVersion, running],
    initialPageParam: 0,
    queryFn: ({pageParam}) => api<EvidenceOutput>(
      `${evidencePath}/output?format=readable&live=${running ? 1 : 0}&after=${pageParam}`
    ),
    getNextPageParam: page => page.hasMore ? page.next : undefined,
    refetchInterval: running ? 1500 : false,
    enabled: visible && allowed,
    gcTime: 0,
  });
  const pages = allowed && !output.error ? output.data?.pages : undefined;
  const page = pages?.at(-1);
  const text = pages?.map(part => part.text).join("");
  // 重新将本条工具输出的阅读锚点固定到最新内容。
  const toLatest = () => {
    const log = viewport.current;
    if (log) log.scrollTop = log.scrollHeight;
    follow.current = true;
    setAway(false);
  };
  // 记录用户是否仍位于工具流末尾，为续页后滚动行为提供依据。
  const updatePosition = () => {
    const log = viewport.current;
    if (!log) return;
    follow.current = log.scrollHeight - log.clientHeight - log.scrollTop < 12;
    setAway(!follow.current && log.scrollHeight > log.clientHeight);
  };
  useLayoutEffect(() => {
    if (running && follow.current) toLatest();
    updatePosition();
  }, [text, running]);
  useEffect(()=>{
    if (!viewport.current) return;
    const observer = new ResizeObserver(updatePosition);
    observer.observe(viewport.current);
    return ()=>observer.disconnect();
  },[!!text]);
  const terminal=page?.terminal;
  const endLabel = t(output.hasNextPage ? "到已加载末尾" : "回到日志末尾");
  return <section className={terminal ? "tool-call-log shell-transcript" : "tool-call-log"} aria-label={terminal ? "Shell" : t("调用日志")}>
    <h4>{terminal ? "Shell" : t("调用日志")}</h4>
    {terminal&&<pre className="shell-command" aria-label={t("实际命令")}>{terminal.command ? "$ "+terminal.command : t("这条旧记录没有保留命令。")}</pre>}
    {!running && access.error && <p role="alert">{access.error.message} <button onClick={() => access.refetch()}>{t("重试")}</button></p>}
    {!running && access.data?.review.restricted && <p role="alert">{access.data.review.reason || t("这次调用的资料已不在读取范围内。")}</p>}
    {(allowed ? output.isPending : access.isPending) && <small role="status">{t("正在读取工具输出…")}</small>}
    {allowed && output.error && <p role="alert">{output.error.message} <button onClick={() => output.refetch()}>{t("重试")}</button></p>}
    {text && <pre ref={viewport} tabIndex={0} aria-label={t("工具调用日志")}
      onScroll={updatePosition}>{text}</pre>}
    {page && !page.complete && <small>{running && !text ? t("执行中，等待可读取的输出。") : page.reason}</small>}
    {page?.complete && !text && <small>{t("工具没有文本输出。")}</small>}
    {page?.requiredComponent === "dokan2" && <DokanInstall/>}
    {terminal&&<footer><span>{terminal.timedOut ? t("已超时") : terminal.error}{terminal.pid ? ` · PID ${terminal.pid}` : ""}</span>
      <span>{typeof terminal.exitCode==="number" ? t("退出码 {n}",{n:terminal.exitCode}) : running ? t("执行中") : t("未记录退出码")}</span></footer>}
    {pages && output.hasNextPage && <button disabled={output.isFetchingNextPage} onClick={() => output.fetchNextPage()}>{t("加载更多输出")}</button>}
    {text && tail && away && createPortal(<CallIcon label={endLabel} icon="log-end" activate={toLatest}/>,tail)}
  </section>;
}

type StepGroup = ReturnType<typeof groupConversationSteps>[number];
const activityStep = ({event, role}:ConversationItem) => JSON.stringify([event.run_id,role,event.childId||event.agent_id,event.turn]);
const titleText = (text:string) => text.trim().replace(/[。.!！]$/, "");

// The final message can own Markdown split by a later thought in the source
// events. Extract that thought as well, without crossing another visible row.
function completedProcess(groups: StepGroup[], ready: (item: ConversationItem) => boolean) {
  let reply = groups.length-1;
  while (reply>=0 && !groups[reply].items[0].roleSummary) reply--;
  if (reply < 0 || !ready(groups[reply].items[0])) return;
  let start = reply;
  while (start>0) {
    const item = groups[start-1].items[0];
    if (item.kind==="error" || item.event.act==="ask_human" || item.event.act==="needs_human") break;
    start--;
  }
  let end = reply+1;
  while (groups[end]?.items[0].thoughtOnly) end++;
  if (end>reply+1 || groups.slice(start,reply).some(group=>group.items.some(item=>
    item.kind==="activity" || item.event.toolPrelude===true)))
    return {start,reply,end};
}

function processDuration(start: EventRow | undefined, end: EventRow | undefined, t: UiTranslator) {
  if (typeof start?.at!=="number" || typeof end?.at!=="number") return;
  const seconds = Math.floor(end.at-start.at);
  if (!Number.isFinite(seconds) || seconds<0) return;
  const hours = Math.floor(seconds/3600);
  const minutes = Math.floor(seconds/60)%60;
  return [hours && t("{n} 小时",{n:hours}), minutes && t("{n} 分",{n:minutes}), t("{n} 秒",{n:seconds%60})].filter(Boolean).join(" ");
}

const SEND_MOTION_MS = 280;
const SEND_MOTION_EASE = "cubic-bezier(0.16, 1, 0.3, 1)";

/** 让刚发出的用户气泡从输入区顺滑浮入正文流；若在途中从暂态切到正式事件，按已过时间无缝接续不卡顿。 */
function animateUserBubbleLiftoff(node: HTMLElement | null, submittedAt: number | undefined, reducedMotion: boolean) {
  if (reducedMotion || !node || typeof submittedAt !== "number") return;
  const elapsed = Math.max(0, Date.now() - submittedAt);
  if (elapsed >= SEND_MOTION_MS) return;
  const animation = node.animate(
    [
      { transform: "translate3d(0, 18px, 0) scale(0.975)", opacity: 0 },
      { transform: "translate3d(0, 0, 0) scale(1)", opacity: 1 },
    ],
    { duration: SEND_MOTION_MS, easing: SEND_MOTION_EASE },
  );
  animation.currentTime = elapsed;
  return () => animation.cancel();
}

export type PendingUserMessage = {
  id: string;
  text: string;
  submittedAt: number;
  runId?: string;
  attachments?: readonly MessageAttachment[];
  localFiles?: readonly { id: string; file: File }[];
};

export function PendingMessageBubble({message,conversationId,localPreviews}: {
  message:PendingUserMessage; conversationId?:string; localPreviews?:Readonly<Record<string,string>>;
}) {
  const {t} = useUiLanguage();
  const {reducedMotion,preferences} = useApplicationSettings();
  const skipMotion=reducedMotion||preferences.interfaceMode==="minimal";
  const body = useRef<HTMLDivElement>(null);
  useLayoutEffect(
    () => animateUserBubbleLiftoff(body.current, message.submittedAt, skipMotion),
    [message.id, message.submittedAt, skipMotion],
  );
  return <article className="conversation-item message" data-role="user" data-pending-message>
    <div className="msg user">
      <span className="sr-only">{t("正在发送消息")}</span>
      <div className="body md" ref={body}>
        {conversationId && !!message.attachments?.length &&
          <MessageAttachments conversationId={conversationId} items={message.attachments} localPreviews={localPreviews}/>}
        {!!message.localFiles?.length &&
          <LocalFileChips files={message.localFiles}/>}
        <Message text={message.text}/>
      </div>
    </div>
  </article>;
}

/** 正式落盘的用户消息体：若承接自刚发出的暂态气泡且动效仍在途中，按剩余时间无缝续播，避免中途硬切。 */
function UserMessageBody({
  text,
  conversationId,
  attachments,
  localPreviews,
  handoffSubmittedAt,
  reducedMotion,
}: {
  text: string;
  conversationId?: string;
  attachments?: readonly MessageAttachment[];
  localPreviews?: Readonly<Record<string, string>>;
  handoffSubmittedAt?: number;
  reducedMotion: boolean;
}) {
  const body = useRef<HTMLDivElement>(null);
  useLayoutEffect(
    () => animateUserBubbleLiftoff(body.current, handoffSubmittedAt, reducedMotion),
    [handoffSubmittedAt, reducedMotion],
  );
  return (
    <div className="body md" ref={body}>
      {conversationId && !!attachments?.length && (
        <MessageAttachments conversationId={conversationId} items={attachments} localPreviews={localPreviews} />
      )}
      <Message text={text} />
    </div>
  );
}

type TimelineProps = {
  events: EventRow[];
  nativeRuns: ReadonlySet<string>;
  importRecovery?: {runId: string; actionId: string; panel: ReactNode};
  onEvidence: (actionId: string | null, runId?: string) => void;
  onDiscuss: (text: string) => void;
  onSendReply?: (text: string) => void;
  onForkAt?: (offset: number) => void;
  forkBusy?: boolean;
  active?: boolean;
  runId?: string;
  activeRunId?: string;
  runStatus?: string;
  awaitingApproval?: boolean;
  awaitingQuestion?: boolean;
  submitting?: boolean;
  conversationId?:string;
  onReview?:(location:ReviewLocation)=>void;
  onSummary?:(role:string|undefined,runId?:string)=>void;
  onSources?:(run:string)=>void;
  onArtifact?:OpenArtifact;
  pendingMessage?: PendingUserMessage;
  localPreviews?: Readonly<Record<string, string>>;
  showFollowups?: boolean;
  onMessageSettled?: (owner: string, messageId: string) => void;
  subtasks?: readonly SubtaskOverviewItem[];
  onSubtask?: (task: SubtaskOverviewItem) => void;
};

// 输入草稿时宿主会重建操作回调。保持按钮引用稳定，点击时仍读本次提交的会话和草稿。
function useAction<A extends unknown[]>(action: (...args: A) => void): (...args: A) => void;
function useAction<A extends unknown[]>(action?: (...args: A) => void): ((...args: A) => void) | undefined;
function useAction<A extends unknown[]>(action?: (...args: A) => void) {
  const latest = useRef(action);
  useLayoutEffect(() => { latest.current = action; }, [action]);
  const invoke = useCallback((...args: A) => latest.current?.(...args), []);
  return action && invoke;
}

export function ConversationTimeline(props: TimelineProps) {
  return <TimelineBody {...props}
    onEvidence={useAction(props.onEvidence)} onDiscuss={useAction(props.onDiscuss)}
    onSendReply={useAction(props.onSendReply)} onForkAt={useAction(props.onForkAt)}
    onReview={useAction(props.onReview)} onSources={useAction(props.onSources)}
    onArtifact={useAction(props.onArtifact)} onSubtask={useAction(props.onSubtask)} />;
}

const TimelineBody = memo(function TimelineBody({ events, nativeRuns, importRecovery, onEvidence, onDiscuss, onSendReply, onForkAt, forkBusy, active,runId,activeRunId,runStatus,awaitingApproval,awaitingQuestion,submitting,conversationId,onReview,onSummary,onSources,onArtifact,pendingMessage,localPreviews,onMessageSettled,showFollowups,subtasks,onSubtask }: TimelineProps) {
  const { t } = useUiLanguage();
  const scope=usePanelQuery<ConversationScope>({queryKey:["scope",conversationId],enabled:!!conversationId,
    queryFn:()=>api(`/api/v2/conversations/threads/${queryString(conversationId!)}/scope`),
    refetchInterval:3000,refetchIntervalInBackground:true});
  const {display:look,reducedMotion,preferences}=useApplicationSettings();
  const openedAt=useRef(Date.now());
  const [revealed,setRevealed]=useState<Map<string,string>>(()=>new Map());
  const [details,setDetails]=useState<{defaultLook:string;values:Map<string,boolean>}>(()=>({defaultLook:look.think,values:new Map()}));
  const [openBatches, setOpenBatches] = useState(() => new Set<string>());
  const shown=useRef(new Set<string>());
  const folded=useRef(new Map<string,string>());
  const settledRendered=useRef(new Map<string,string>());
  const wasOffTail=useRef(false);
  const items=useMemo(()=>projectConversation(events),[events]);
  const queryClient = useQueryClient();
  const newestVideo = useMemo(() => {
    for (let i = items.length - 1; i >= 0; i--)
      if (items[i].event.act === "video_generation_result") return items[i].id;
  }, [items]);
  useEffect(() => {
    if (conversationId && newestVideo)
      void queryClient.invalidateQueries({queryKey: ["artifacts", conversationId]});
  }, [conversationId, newestVideo, queryClient]);
  const subtasksByRun = useMemo(() => {
    const grouped = new Map<string, SubtaskOverviewItem[]>();
    for (const task of subtasks ?? []) {
      const existing = grouped.get(task.runId);
      if (existing) existing.push(task);
      else grouped.set(task.runId, [task]);
    }
    return grouped;
  }, [subtasks]);
  const historicalCrews=useMemo(()=>new Set(events.filter(e=>parentEvent(e)&&
    (e.role==="planner"||e.role==="reviewer")).map(e=>e.run_id)),[events]);
  const isLive=(item:ConversationItem)=>!!runId && item.event.run_id === runId && parentEvent(item.event) &&
    typeof item.event.at==="number"&&item.event.at*1000>=openedAt.current;
  const isNative = (item:ConversationItem) => parentEvent(item.event) && !!item.event.run_id &&
    nativeRuns.has(item.event.run_id) && ["user","executor"].includes(item.role);
  const disclosureOpen=(id:string,defaultOpen:boolean)=>
    (details.defaultLook===look.think?details.values.get(id):undefined)??defaultOpen;
  const setDisclosure=(id:string,open:boolean)=>setDetails(old=>({
    defaultLook:look.think,values:new Map(old.defaultLook===look.think?old.values:[]).set(id,open),
  }));
  const detailOpen=(item:ConversationItem)=>disclosureOpen(item.id,
    !!item.thoughtOnly && look.think==="expand");
  const candidate=(item:typeof items[number])=>item.event.act === "video_generation_result" ? undefined : item.kind==="activity"
    ? look.think!=="hide"&&detailOpen(item)?item.explanation:undefined
    : item.kind==="message"&&item.role!=="user"&&look.output==="type"?item.text:undefined;
  const itemAlias = (item: ConversationItem) => {
    const run = item.event.run_id;
    const offset = item.event.sourceOffset;
    if (!run || offset === undefined) return undefined;
    return `${run}:${item.kind}:${item.role}:${offset}`;
  };
  const markSettled = (item: ConversationItem, value: string) => {
    settledRendered.current.set(item.id, value);
    const alias = itemAlias(item);
    if (alias) settledRendered.current.set(alias, value);
  };
  // 刚从上方历史切片滑回实时尾部时，已完结的旧思考和旧正文直接定格展示，避免滚动回来整段重播打字机。
  if (runId && wasOffTail.current) {
    for (const item of items) {
      if (item.event.run_id !== runId || !parentEvent(item.event)) continue;
      if (item.kind === "message" && !item.streaming && item.text) {
        markSettled(item, item.text);
      }
      if (item.explanation && !item.pendingExplanation) {
        markSettled(item, item.explanation);
        if (look.think !== "expand") folded.current.set(item.id, item.explanation);
      }
    }
  }
  wasOffTail.current = !runId && !!activeRunId;
  const isAlreadyShown = (item: ConversationItem, value: string) => {
    if (revealed.get(item.id) === value || folded.current.get(item.id) === value || settledRendered.current.get(item.id) === value) {
      return true;
    }
    const alias = itemAlias(item);
    return !!alias && settledRendered.current.get(alias) === value;
  };
  // Preserve the playback order of recorded multi-role runs.
  const barrier=reducedMotion ? -1 : items.findIndex(item=>{
    const text=candidate(item);
    return !isNative(item)&&isLive(item)&&!!text&&!isAlreadyShown(item,text);
  });
  const head=items[barrier];
  const headId=head?.id,headText=head&&candidate(head);
  const rememberRevealed = useCallback((id: string, text: string, alias?: string) => {
    settledRendered.current.set(id, text);
    if (alias) settledRendered.current.set(alias, text);
    setRevealed(old => old.get(id) === text ? old : new Map(old).set(id, text));
  }, []);
  const finish=useCallback(()=>{
    if(headId&&headText!==undefined) rememberRevealed(headId, headText, head ? itemAlias(head) : undefined);
  },[head,headId,headText,rememberRevealed]);
  const visibleThrough = items.reduce((last, item, index) =>
    shown.current.has(item.id) && !isNative(item) ? Math.max(last, index) : last, barrier);
  const unfinishedThoughts = new Set<string>();
  if (!reducedMotion) {
    for (const item of items) {
      if (item.thoughtOnly && isNative(item) && isLive(item) && candidate(item) &&
          !isAlreadyShown(item, item.explanation!))
        unfinishedThoughts.add(item.id);
    }
  }
  const waitingRuns = new Set<string>();
  const bodyLimits = new Map<string, number>();
  if (unfinishedThoughts.size) {
    for (const item of items) {
      const run = item.event.run_id;
      if (!run || !isNative(item) || !isLive(item)) continue;
      if (unfinishedThoughts.has(item.id)) waitingRuns.add(run);
      if (item.kind !== "message" || item.role === "user" ||
          item.event.act === "video_generation_result" ||
          item.event.act === "ask_human" || item.event.act === "needs_human") continue;
      const boundary = item.thoughtBoundaries?.find(part => unfinishedThoughts.has(part.thoughtId));
      if (waitingRuns.has(run)) bodyLimits.set(item.id, 0);
      else if (boundary && boundary.offset < item.text.length) bodyLimits.set(item.id, boundary.offset);
    }
  }
  const visible = items.filter((item, index) => bodyLimits.get(item.id) !== 0 &&
    (barrier < 0 || item.event.act === "video_generation_result" || isNative(item) || index <= visibleThrough));
  const lastActiveRun=useRef<string>(undefined);
  // 记住最近一次刚提交的暂态消息，用于：①正式气泡接续未播完的入场动效；②等待计时器在切到 runId 时不归零。
  const recentSubmission = useRef<{ id: string; text: string; runId?: string; submittedAt: number } | null>(null);
  const runWaitAnchors = useRef(new Map<string, number>());
  if (pendingMessage) {
    recentSubmission.current = {
      id: pendingMessage.id,
      text: pendingMessage.text,
      runId: pendingMessage.runId,
      submittedAt: pendingMessage.submittedAt,
    };
    if (pendingMessage.runId && !runWaitAnchors.current.has(pendingMessage.runId)) {
      runWaitAnchors.current.set(pendingMessage.runId, pendingMessage.submittedAt);
    }
  }
  if (runId && recentSubmission.current) {
    if (
      recentSubmission.current.runId === runId ||
      (!recentSubmission.current.runId && Date.now() - recentSubmission.current.submittedAt < 10_000)
    ) {
      if (!runWaitAnchors.current.has(runId)) {
        runWaitAnchors.current.set(runId, recentSubmission.current.submittedAt);
      }
    }
  }
  useLayoutEffect(()=>{
    if(active&&runId)lastActiveRun.current=runId;
  },[active,runId]);
  const published = pendingMessage && visible.some(item => item.role==="user" && parentEvent(item.event) &&
    (pendingMessage.runId ? item.event.run_id===pendingMessage.runId :
      typeof item.event.at==="number" && item.event.at*1000>=pendingMessage.submittedAt &&
      item.text===pendingMessage.text));
  const settled = pendingMessage?.runId && pendingMessage.runId===runId && !active &&
    ["failed","interrupted","cancelled","stopped"].includes(runStatus??"");
  useLayoutEffect(()=>{
    if (pendingMessage && conversationId && (settled || pendingMessage.runId && published))
      onMessageSettled?.(conversationId,pendingMessage.id);
  },[pendingMessage,conversationId,published,settled,onMessageSettled]);
  const handoff=head&&(head.roleSummary||items.slice(barrier+1).some(item=>item.role!=="user"&&
    !isNative(item)&&(item.role!==head.role||item.event.run_id!==head.event.run_id)))?head:undefined;
  useLayoutEffect(()=>{
    onSummary?.(handoff?.role,handoff?.event.run_id??undefined);
  },[onSummary,handoff?.role,handoff?.event.run_id]);
  useLayoutEffect(()=>{
    const liveVisible=visible.filter(isLive);
    shown.current=new Set(liveVisible.filter(item=>!isNative(item)).map(item=>item.id));
    for(const item of visible){
      if(item.explanation&&(look.think==="hide"||!detailOpen(item)))folded.current.set(item.id,item.explanation);
      // 已在视口中完整渲染且非流式状态的条目保留记录，防止翻页/滑回实时尾部时再次重播打字动效。
      if(!isLive(item)){
        if(item.kind==="message"&&!item.streaming&&item.text)markSettled(item,item.text);
        if(item.explanation&&!item.pendingExplanation)markSettled(item,item.explanation);
      }
    }
  },[items,barrier,look.think,details,nativeRuns,runId]);
  let latestThought:string|undefined;
  if(active&&runId){
    for(let i=items.length-1;i>=0;i--){
      const item=items[i];
      if(item.event.run_id!==runId||!parentEvent(item.event))continue;
      if(item.thoughtOnly&&item.pendingExplanation)latestThought=item.id;
      break;
    }
  }
  const progressTitles = new Map(visible.filter(item => item.event.toolPrelude === true &&
    item.event.toolPreludeFallback !== true && typeof item.event.turn === "number")
    .map(item => [activityStep(item),titleText(item.text)]));
  function renderItem(item: ConversationItem, detailsVisible = true) {
    const e = item.event;
    if(item.thoughtOnly && look.think==='hide')return null;
    const inActiveRun = !!active && !!runId && e.run_id === runId;
    const streaming = !!item.streaming && inActiveRun;
    const action = typeof e.action_id === "string" ? e.action_id : null;
    const role = roleLabel(item.role);
    const label = parentEvent(e) && item.role === "executor" && !historicalCrews.has(e.run_id) ? "" : item.role === "user" ? t("你") : role === "执行者" || role === "规划者" || role === "测试者" ? t(role) : role;
    const open = detailOpen(item);
    const legacyRevealing = item.id === headId;
    const text = candidate(item);
    const nativeRevealing = !reducedMotion && isNative(item) && isLive(item) &&
      !!text && !isAlreadyShown(item, text);
    const revealing = detailsVisible && (legacyRevealing || nativeRevealing);
    const settle = revealing && (!item.pendingExplanation && !item.streaming || legacyRevealing && barrier < items.length - 1);
    const onRevealed = legacyRevealing ? finish : nativeRevealing && text ? () => rememberRevealed(item.id, text, itemAlias(item)) : undefined;
    const command = e.tool==="run_project_shell" && e.backgroundPending===true && e.state==="running" &&
      typeof e.operationId==="string" ? e.operationId : undefined;
    const running = !!command || inActiveRun && item.kind==="activity" && (item.thoughtOnly ? item.id===latestThought :
      e.state==="running" || e.act==="context_compaction" && e.state==="preparing" ||
      e.act==="background_wait" && e.state==="waiting" ||
      e.act==="provider_recovery" && e.state==="waiting");
    const network = e.observedNetwork as {kind?:string; host:string; state?:string; operation?:string;
      httpStatus?:number; bytes?:number} | undefined;
    const networkStatus = network ? [
      network.state === "received" ? typeof network.bytes === "number"
        ? t("已接收 {n} 字节",{n:network.bytes.toLocaleString()}) : t("已收到远端数据") :
        network.state === "failed" ? t("联网动作未完成") : network.state === "interrupted" ? t("传输已中断") :
        network.state === "response" ? t("已收到响应") : t("正在连接"),
      typeof network.httpStatus === "number" ? `HTTP ${network.httpStatus}` : null,
    ].filter(Boolean).join(" · ") : undefined;
    if (e.eventCard) {
      const title = t(e.eventCard === "network" ? network?.kind === "download" ? "联网下载" : "网络操作" :
        e.eventCard === "imageArtifact" ? "图片成果" : e.eventCard === "search" ? "网页搜索" : "查看图片");
      const toolStatus = network ? timelineToolStatus(e) : undefined;
      return <article key={item.id} data-conversation-item-id={item.id} data-history-run={e.run_id} data-history-offset={e.sourceOffset}
        className="conversation-event-card" data-event-card={String(e.eventCard)}
        data-activity-kind={network ? network.kind === "download" ? "download" : "network" : undefined}
        data-network-state={network?.state}>
        <header><span><UiIcon name={network || e.eventCard === "search" ? "browser" : "image"}/>
          <span className="conversation-step-label" data-running={running||undefined}>{title}</span></span><small>{label}</small>
          {toolStatus && <small className="tool-batch-status" data-tone={toolStatus.tone}>{t(toolStatus.label)}</small>}
          {action && <CallIcon label={t("审查这次调用")} icon="search" activate={()=>onEvidence(action,e.run_id??undefined)}/>}
        </header>
        {network && <small className="conversation-network-receipt" title={network.operation}>
          <span>{network.host}</span><span>{networkStatus}</span>
        </small>}
        {item.explanation && look.think!=="hide" && <StepDisclosure className="event-explanation" open={open} onOpen={next=>{
          setDisclosure(item.id,next);
          if (item.explanation) rememberRevealed(item.id, item.explanation, itemAlias(item));
        }} summary={<summary aria-expanded={open}>{t("此前梳理")}</summary>}>
          {present=><div>{detailsVisible && present && <ThoughtBlock text={item.explanation!} revealing={revealing}
            streaming={false} settle={settle} onRevealed={onRevealed}/>}</div>}
        </StepDisclosure>}
        {e.eventCard === "imageHistory" ? <small>{t("原图未关联，历史预览不可用。")}</small> : e.eventCard === "search" ?
          e.run_id && onSources && <button onClick={()=>onSources(e.run_id!)}>{t("查看本轮来源")}</button> :
          e.eventCard !== "network" && detailsVisible && action && conversationId && <ConversationImageCard conversation={conversationId} action={action}
            version={scope.error ? undefined : scope.data?.revision} title={title} state={e.state} queued={e.imageQueued === true} onArtifact={onArtifact}/>}
      </article>;
    }
    const toolStatus = item.kind === "activity" ? timelineToolStatus(e) : undefined;
    const isProviderNotice = e.act === "provider_recovery" || e.act === "provider_stream_interrupted";
    const providerModel = isProviderNotice && typeof e.modelName === "string" && e.modelName ? e.modelName : undefined;
    const providerAttempt = isProviderNotice && typeof e.attempt === "number" && e.attempt > 0 ? Math.floor(e.attempt) : undefined;
    const providerStartedAt = e.act === "provider_recovery"
      ? (typeof e.recoveryStartedAt === "number" ? e.recoveryStartedAt : typeof e.at === "number" ? e.at : undefined)
      : typeof e.at === "number" ? e.at : undefined;
    const providerStageHint = (() => {
      if (e.act !== "provider_recovery") return undefined;
      if (e.heartbeatOnly === true || e.errorKind === "heartbeat_timeout") return t("仅收到保活或空帧，未产生有效模型进展");
      if (e.stage === "awaiting_first_chunk" || e.errorKind === "no_first_chunk") return t("已发送请求体，等待上游首段有效输出");
      if (e.stage === "streaming" || e.errorKind === "incomplete_stream") return t("已收到部分输出后中途停顿");
      if (e.stage === "connecting" || e.requestSent === false) return t("尚未完成请求体发送（建立连接阶段）");
      return undefined;
    })();
    const isLiveMessage = item.kind === "message" && !!item.streaming && inActiveRun;
    const canStartChat = item.kind === "message" && item.role !== "user" &&
      !isLiveMessage && e.toolPreludeFallback !== true;
    const canForkHere = canStartChat && !!onForkAt && typeof e.sourceOffset === "number";
    return <article key={item.id} data-conversation-item-id={item.id} data-role={item.role} data-history-run={e.run_id} data-history-offset={e.sourceOffset}
      data-tool-prelude={e.toolPrelude===true||undefined}
      data-generated-tool-prelude={e.toolPreludeFallback===true||undefined}
      data-activity-kind={e.tool==="download_project_file"?"download":e.tool==="run_project_shell"?"command":undefined}
      data-live-step={isLive(item)||undefined}
      data-role-summary={item.roleSummary||undefined} aria-label={streaming ? t("正在生成") : undefined} className={`conversation-item ${item.kind}`}>
      {item.kind === "activity" ? <CallDetails open={open} running={running} logTail={!item.thoughtOnly && !!action}
        leading={running && item.thoughtOnly ? <ModotThinkingEye /> : undefined}
        title={e.act==="tool_prepare" ? t("正在准备工具 · {tool}", {tool: t(toolTitle(String(e.tool || "")) as Parameters<UiTranslator>[0])}) :
          (e.act==="background_wait" || isProviderNotice) && isUiMessage(item.text) ? t(item.text) :
          item.thoughtOnly && item.text==="梳理当前步骤" ? t("思考详情") :
          typeof e.tool === "string" && titleText(item.text)===progressTitles.get(activityStep(item))
            ? t(toolTitle(e.tool) as Parameters<UiTranslator>[0]) : item.text}
        control={command&&conversationId?<StopProjectCommand conversationId={conversationId} operationId={command}/>:undefined}
        status={{
          label: [
            label,
            providerModel,
            providerAttempt && providerAttempt > 1
              ? (e.state === "exhausted" || e.state === "failed"
                ? t("共 {n} 次", { n: providerAttempt })
                : t("第 {n} 次", { n: providerAttempt }))
              : undefined,
            toolStatus && t(toolStatus.label),
          ].filter(Boolean).join(" · "),
          tone: toolStatus?.tone ?? (e.act === "provider_recovery" && e.state === "exhausted" ? "failed" : undefined),
        }}
        liveTimer={running && (item.thoughtOnly || e.act === "tool_prepare" || e.act === "provider_recovery")
          ? <LiveElapsed startedAt={providerStartedAt} /> : undefined}
        evidence={!item.thoughtOnly && e.act !== "tool_prepare" ? action ? t("审查这次调用") : e.run_id ? t("查看本轮证据") : undefined : undefined}
        onEvidence={()=>onEvidence(action,e.run_id??undefined)} onToggle={next=>{
        if(next===open)return;
        setDisclosure(item.id,next);
        if(item.explanation)rememberRevealed(item.id,item.explanation,itemAlias(item));
      }}>
        {(tail,showThought)=><>
        {detailsVisible && showThought && item.explanation && look.think!=='hide' && <ThoughtBlock text={item.explanation}
          revealing={revealing} streaming={!!item.pendingExplanation&&inActiveRun} settle={settle} onRevealed={onRevealed}/>}
        {detailsVisible && !item.thoughtOnly && action && <>
          {open && typeof e.error === "string" && <p className="tool-call-error">{e.error}</p>}
          {open && conversationId && scope.data && !scope.error && <ToolCallLog key={scope.data.revision}
            conversationId={conversationId} actionId={action} accessVersion={scope.data.revision}
            running={e.state === "running" || (!!active && e.state === "waiting_approval")} tail={tail}/>}
        </>}
        {e.act === "tool_prepare" && <p>{t("模型正在流式构建参数，完成后将立即执行。")}</p>}
        {e.act === "provider_recovery" && <div className="provider-recovery-details">
          {providerModel && <p>{t("当前模型：{model}", { model: providerModel })}</p>}
          {providerStageHint && <p>{t("请求阶段：{stage}", { stage: providerStageHint })}</p>}
          {providerAttempt && <p>{t("已尝试 {n} 次", { n: providerAttempt })}</p>}
          {e.state === "waiting" && typeof e.retryAfterSeconds === "number" && e.retryAfterSeconds > 0 &&
            <p>{t("下次重试等待 {n} 秒", { n: Math.round(e.retryAfterSeconds) })}</p>}
          {typeof e.httpStatus === "number" && e.httpStatus > 0 && <p>HTTP {e.httpStatus}</p>}
          {typeof e.detail === "string" && e.detail && <p>{e.detail}</p>}
        </div>}
        {e.act === "provider_stream_interrupted" && <p>{t("上次中断的残缺输出与未完成工具调用已丢弃，不会执行。")}</p>}
        {!item.thoughtOnly && e.act !== "tool_prepare" && !isProviderNotice && !action && <p>{t("旧记录没有精确动作引用，可从本轮证据核对。")}</p>}
        {detailsVisible&&open&&action&&conversationId&&onReview&&scope.data&&!scope.error&&<InlineCodeChanges key={scope.data.revision} accessVersion={scope.data.revision} conversationId={conversationId} actionId={action} active={active} onReview={onReview}/>}
        </>}
      </CallDetails> : <>
        {item.role==='user'?<div className="msg user">
          <span className="sr-only">{label}</span>
          <UserMessageBody
            text={item.text}
            conversationId={conversationId}
            attachments={e.attachments}
            localPreviews={localPreviews}
            reducedMotion={reducedMotion||preferences.interfaceMode==="minimal"}
            handoffSubmittedAt={
              recentSubmission.current &&
              parentEvent(e) &&
              (recentSubmission.current.runId
                ? e.run_id === recentSubmission.current.runId
                : item.text === recentSubmission.current.text &&
                  typeof e.at === "number" &&
                  e.at * 1000 >= recentSubmission.current.submittedAt - 5000)
                ? recentSubmission.current.submittedAt
                : undefined
            }
          />
        </div>:
          <div className="turn" data-role={item.role}><div className="msg agent">
            {item.role==='executor' ? <span className="sr-only">Agent</span> :
              <div className="mhead"><span className="mname">{label}{item.roleSummary?' · '+t('总结'):''}{typeof e.model==='string'?' · '+e.model:''}</span></div>}
            <div className="body md"><StreamingMessage text={item.text} streaming={streaming}
              reveal={revealing} immediate={!revealing} settle={settle} visibleUntil={bodyLimits.get(item.id)} onRevealed={onRevealed}
              onEvidence={onEvidence}/></div>
          </div></div>}
        {item.streaming && !active && e.run_id===runId && ["failed","interrupted","cancelled","stopped"].includes(runStatus??"") &&
          <small>{t("执行已停止，保留已收到的内容。")}</small>}
        {e.act === "say" && e.truncated === true && <small>{t("原记录只保留了部分正文。")}</small>}
        {item.kind === "error" && (e.act === "context_blocked" && e.inputBudget
          ? <InputBudgetDetails budget={e.inputBudget}/>
          : <p>{t("这一步遇到问题，后续结果请继续核对。")}</p>)}
        {((item.role !== "user" && typeof e.t === "string") || canStartChat || action) && (
          <div className="conversation-message-meta-row">
            <div className="conversation-message-footer">
              {item.role !== "user" && typeof e.t === "string" && <span className="ts">{e.t}</span>}
            </div>
            {(canStartChat || action) && <div className="conversation-message-side">
              {canStartChat && item.text.trim() && <CopyMarkdownButton text={item.text}/>}
              {canForkHere && <button type="button" disabled={forkBusy}
                title={t("从此处分支，沿用到此处的问答和分叉时的工作进度")} aria-label={t("从此处分支")}
                onClick={() => onForkAt(e.sourceOffset!)}><UiIcon name="branch" size="sm"/></button>}
              {canStartChat && <button type="button" title={t("引用到新会话（仅带入这段回复）")} aria-label={t("用这段回复开新会话")}
                onClick={() => onDiscuss(item.text)}><UiIcon name="compose" size="sm"/></button>}
              {action && <CallIcon label={t("查看这一步的证据")} icon="search" activate={() => onEvidence(action,e.run_id??undefined)}/>}
            </div>}
          </div>
        )}
        {look.think!=="hide" && item.progressThought?.explanation && <StepDisclosure
          className="progress-thought" open={disclosureOpen(item.progressThought.id, look.think==="expand")}
          onOpen={value=>setDisclosure(item.progressThought!.id,value)}
          summary={<summary>{t("思考详情")}</summary>}>
          {present=>present&&<ThoughtBlock text={item.progressThought!.explanation!}
            revealing={false} streaming={false} settle={true}/>}
        </StepDisclosure>}
      </>}
    </article>;
  }
  const groups = groupConversationSteps(readableProcess(visible).filter(item=>!item.thoughtOnly||look.think!=="hide"),
    item=>look.think!=="expand"&&isNative(item));
  const outcomes = new Map<string,string>();
  const starts = new Map<string,EventRow>();
  const ends = new Map<string,EventRow>();
  for(const event of events) {
    if(!event.run_id || !parentEvent(event))continue;
    if((event.act==="run_config" || event.act==="execution_config" || event.act==="user") && !starts.has(event.run_id))
      starts.set(event.run_id,event);
    if(event.act==="end" && (!event.role||event.role==="executor") &&
      (nativeRuns.has(event.run_id) || !(active && event.run_id===runId))) {
      outcomes.set(event.run_id,String(event.status||"completed"));
      ends.set(event.run_id,event);
    }
  }
  if(!active&&runId&&runStatus&&(["failed","interrupted"].includes(runStatus)||runStatus==="completed"&&!outcomes.has(runId)))
    outcomes.set(runId,runStatus);
  const cardAnchors = new Map<string,{fallback:string;summary?:string}>();
  for(const group of groups) {
    const item=group.items.at(-1)!;
    const run=item.event.run_id;
    if(!run||!outcomes.has(run)||item.event.act==="video_generation_result")continue;
    const previous=cardAnchors.get(run);
    cardAnchors.set(run,{fallback:group.items[0].id,summary:item.role==="executor"&&item.roleSummary?group.items[0].id:previous?.summary});
  }
  const cards=new Map([...cardAnchors].map(([run,anchor])=>[anchor.summary||anchor.fallback,run]));
  const segments: {scope?:string; role?:string; groups:typeof groups; key:string}[] = [];
  for(const group of groups){
    const first = group.items[0], event = first.event;
    // The projection also supplies the role for older executor records.
    const role = event.act !== "video_generation_result" && ["planner","executor","reviewer"].includes(first.role)
      ? first.role : undefined;
    const scope = role ? JSON.stringify([event.run_id??null,role,event.childId||event.agent_id]) : undefined;
    const previous = segments.at(-1);
    if(scope && previous?.scope===scope) previous.groups.push(group);
    else segments.push({scope,role:scope?role:undefined,groups:[group],key:scope ?? first.id});
  }
  // Prepending a page can change the first event of a run. Keep its rail and
  // disclosure mounted. A following boundary distinguishes earlier segments
  // when a user message or a different role interrupts the same run.
  const laterScopes = new Set<string>();
  const subtaskAnchors = new Map<string,string>();
  for (let i=segments.length-1;i>=0;i--) {
    const segment=segments[i];
    if (!segment.scope) continue;
    if (laterScopes.has(segment.scope)) segment.key += ":"+segments[i+1].groups[0].items[0].id;
    laterScopes.add(segment.scope);
    const event = segment.groups[0].items[0].event;
    const run = event.run_id;
    if (run && segment.role === "executor" && parentEvent(event) && subtasksByRun.has(run) && !subtaskAnchors.has(run))
      subtaskAnchors.set(run, segment.key);
  }
  // 共用同一批次的过程容器，并在可核对的轮次位置附上变更卡。
  function ownsImportRecovery(group: StepGroup) {
    return importRecovery && group.items.some(({event}) => event.run_id === importRecovery.runId &&
      event.action_id === importRecovery.actionId && event.tool === "import_private_repository" &&
      event.state === "failed" && parentEvent(event));
  }
  function renderCard(group: StepGroup) {
    const run=cards.get(group.items[0].id);
    return run&&conversationId&&onReview?<RunChangeCard key={run} conversationId={conversationId} runId={run} status={outcomes.get(run)!}
      accessVersion={scope.error?undefined:scope.data?.revision} onReview={onReview}/>:null;
  }
  const desktopTitlesByTarget = useMemo(() => {
    const map = new Map<string, string>();
    for (const e of events) {
      const meta = e.desktopMeta as { targetId?: string; title?: string; ambiguousTargets?: { targetId?: string; title?: string }[] } | undefined;
      if (meta?.targetId && meta.title) map.set(meta.targetId, meta.title);
      for (const t of meta?.ambiguousTargets ?? []) {
        if (t?.targetId && t.title) map.set(t.targetId, t.title);
      }
    }
    return map;
  }, [events]);
  function renderGroup(group: StepGroup, detailsVisible = true, withCard = true) {
    const first = group.items[0];
    const card=withCard?renderCard(group):null;
    if (isPureDesktopBatch(group.items)) {
      return <Fragment key={group.id}>
        <DesktopReceiptCard
          items={group.items}
          conversationId={conversationId}
          active={!!active && first.event.run_id === runId}
          targetTitles={desktopTitlesByTarget}
          renderThought={item => renderItem(item, detailsVisible)}
          onEvidence={onEvidence}
          onSendReply={onSendReply}
        />
        {card}
      </Fragment>;
    }
    if (!group.batch) return <Fragment key={first.id}>{renderItem(first,detailsVisible)}{card}</Fragment>;
    const calls=group.items.filter(item=>item.kind==="activity");
    if (calls.length<=1) return <Fragment key={group.id}>{renderItem(calls[0]??first,detailsVisible)}{card}</Fragment>;
    const open = openBatches.has(group.id);
    const summary = batchSummary(calls, !!active && first.event.run_id === runId,t);
    const title = batchTitle(calls,t);
    const count = t("{n} 步", {n:calls.length});
    const block=<StepDisclosure className="tool-activity-group tool-step-batch" key={group.id} open={open} live={isLive(first)}
      onOpen={expanded=>{
        setOpenBatches(old=>{const next=new Set(old); if(expanded)next.add(group.id);else next.delete(group.id);return next;});
      }}
      summary={<summary aria-expanded={open} data-conversation-item-id={group.id+":summary"} data-history-run={first.event.run_id} data-history-offset={first.event.sourceOffset}><span><UiIcon name="activity"/><span className="conversation-step-label" data-running={!!summary.running&&!open||undefined}>{title}</span>
        {count && <span className="tool-batch-status">{" · "}{count}</span>}
        {summary.statuses.map(status => <span key={status.label} className="tool-batch-status" data-tone={status.tone}>{" · "}{status.label}</span>)}
      </span></summary>}>
      {present=><ol>{calls.map(item => <li key={item.id}>
        {renderItem(item, detailsVisible && present)}
      </li>)}</ol>}
    </StepDisclosure>;
    return <Fragment key={group.id}>{block}{card}</Fragment>;
  }
  function renderSegment(segment: typeof segments[number]) {
    const first = segment.groups[0].items[0];
    if (!segment.role) return renderGroup(segment.groups[0]);
    const run = first.event.run_id;
    const success = !!run && ["success","completed"].includes(outcomes.get(run) ?? "");
    const process = success && !waitingRuns.has(run!) && !(active&&run===runId) && run!==activeRunId && first.role==="executor" && parentEvent(first.event)
      ? completedProcess(segment.groups,item=>!item.streaming &&
        (look.output!=="type" || reducedMotion || !isLive(item) || isAlreadyShown(item, item.text)))
      : undefined;
    const renderProcess = (steps: StepGroup[], id: string, duration: string | undefined, completed: boolean) => {
      const readingStep=steps.some(group=>openBatches.has(group.id)||group.items.some(item=>disclosureOpen(item.id,false)));
      const open = disclosureOpen(id,!completed&&(look.think==="expand"||readingStep));
      const failed=steps.flatMap(group=>group.items).filter(item=>
        item.event.state==="failed" && item.event.checkState!=="cancelled").length;
      const networking = steps.flatMap(group=>group.items).filter(item=>item.event.observedNetwork).length;
      return <Fragment key={id}><StepDisclosure className="conversation-process" open={open} foldOnMount={run===runId&&lastActiveRun.current===run}
          onOpen={value=>setDisclosure(id,value)} summary={<summary aria-expanded={open} data-conversation-item-id={id} data-history-run={run} data-history-offset={steps[0].items[0].event.sourceOffset}><span>{t("执行过程")}</span>
            {duration && <span className="conversation-process-duration">· {t("用时 {duration}",{duration})}</span>}
            {failed>0 && <span className="tool-batch-status" data-tone="failed">· {t("{n} 步失败",{n:failed})}</span>}
            {networking>0 && <span className="tool-batch-status">· {t("{n} 项联网动作",{n:networking})}</span>}
            <UiIcon name="chevron-right" size="sm" className="conversation-process-chevron" />
          </summary>}>
          {present=><div className="conversation-process-steps">{present ? steps.map(group=>renderGroup(group,true,false)) :
            steps.flatMap(group=>group.items.filter(item=>item.kind==="activity").map(item=>
              <span hidden key={item.id} data-conversation-item-id={item.id} data-event-card={item.event.eventCard || undefined}/>))}</div>}
        </StepDisclosure>{steps.map(renderCard)}</Fragment>;
    };
    const processKey = segment.key+":process";
    function renderProcessRows(groups: StepGroup[], hasCompleteRun = false) {
      // 完成答复发布后，把已标记的中途进度和工具步骤收进同一个过程。
      const blocks: {steps:StepGroup[]; following?:StepGroup}[] = [];
      let steps: StepGroup[] = [];
      for (const group of groups) {
        const canFold = !hasInteractiveDesktopCard(group.items) && group.items.every(item =>
          (item.kind==="activity" || item.event.toolPreludeFallback===true ||
            hasCompleteRun && item.event.toolPrelude===true) &&
          item.event.state!=="waiting_approval" &&
          !(item.event.tool==="run_project_shell" && item.event.backgroundPending===true && item.event.state==="running"));
        if (canFold) steps.push(group);
        else {
          blocks.push({steps,following:group});
          steps=[];
        }
      }
      if (steps.length) blocks.push({steps});
      const foldedBlocks = blocks.filter(block=>block.steps.length);
      const lastSteps = foldedBlocks.at(-1);
      const duration = hasCompleteRun && foldedBlocks.length===1 && run
        ? processDuration(starts.get(run),ends.get(run),t) : undefined;
      const rows: ReactNode[] = [];
      for (const block of blocks) {
        if (block.steps.length) {
          const id = block===lastSteps ? processKey : processKey+":"+block.following!.id;
          rows.push(renderProcess(block.steps,id,duration,hasCompleteRun));
        }
        if (block.following) rows.push(renderGroup(block.following));
      }
      return rows;
    }
    let rows;
    if (process) {
      const {start,reply,end} = process;
      const steps = [...segment.groups.slice(start,reply),...segment.groups.slice(reply+1,end)];
      rows = [
        ...segment.groups.slice(0,start).map(group=>renderGroup(group)),
        ...renderProcessRows(steps,true),
        renderGroup(segment.groups[reply]),
        ...segment.groups.slice(end).map(group=>renderGroup(group)),
      ];
    } else if (run && segment.role==="executor" && parentEvent(first.event) && !(active && (!runId || run===runId)) && run!==activeRunId && !waitingRuns.has(run)) {
      // The final say/end can be outside the reading window. Fold known
      // execution steps in place without treating the slice as a successful run.
      rows = renderProcessRows(segment.groups);
    } else rows = segment.groups.map(group=>renderGroup(group));
    // A child's status belongs to the dispatching round and stays outside the foldout.
    const delegated = run && subtaskAnchors.get(run) === segment.key ? subtasksByRun.get(run) : undefined;
    // Keep the original receipt mounted when the completed run folds its tool steps.
    return <div key={segment.key} className="role-rail" data-rail-role={segment.role}>
      {segment.role==="executor" && parentEvent(first.event) && conversationId
        ? <ReplyFileContext conversationId={conversationId} run={run||""} revision={scope.error?undefined:scope.data?.revision}>{rows}</ReplyFileContext>
        : rows}
      {importRecovery && segment.groups.some(ownsImportRecovery) && importRecovery.panel}
      {delegated && onSubtask && <ConversationSubtasks tasks={delegated} onOpen={onSubtask}/>}
    </div>;
  }
  const recentPendingRun =
    !!submitting &&
    !!recentSubmission.current?.runId &&
    !outcomes.has(recentSubmission.current.runId);
  const waitingState = deriveWaitingState({
    events,
    items: visible,
    active,
    runId,
    runStatus,
    hasOutcome: !!runId && outcomes.has(runId),
    awaitingApproval,
    awaitingQuestion,
    pendingSubmittedAt: pendingMessage?.submittedAt ?? (recentPendingRun ? recentSubmission.current?.submittedAt : undefined),
    pendingActive: (!!pendingMessage && !settled) || recentPendingRun,
    anchorStartedAt: (runId ? runWaitAnchors.current.get(runId) : undefined) ?? pendingMessage?.submittedAt ?? (recentPendingRun ? recentSubmission.current?.submittedAt : undefined),
  });
  return <AnswerCitations conversationId={conversationId} accessVersion={scope.error?undefined:scope.data?.revision}>
    <MessageArtifacts conversationId={conversationId} open={onArtifact}><div className="conversation-timeline">
    {segments.map(renderSegment)}
    {showFollowups && conversationId && <QueuedFollowups key={conversationId} owner={conversationId} items={visible}/>}
    {pendingMessage && !published && !settled &&
      <PendingMessageBubble key={pendingMessage.id} message={pendingMessage} conversationId={conversationId} localPreviews={localPreviews}/>}
    {waitingState && <AgentWaitingPresence {...waitingState}/>}
  </div></MessageArtifacts></AnswerCitations>;
});
