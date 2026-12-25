// 将会话事件渲染为正文、工具过程、证据和轮次变更。
import { useUiLanguage } from "./UiLanguage";
import { isUiMessage, type UiMessage, type UiTranslator } from "./uiMessages";
import {batchSummary, groupConversationSteps, readableProcess, timelineToolStatus, toolTitle, type ToolStatus} from "./toolActivityGroups";
import {
  deriveLiveCoreActivity,
  extractThoughtHeadline,
  formatShellCommandLabel,
  isProvisionalPreludeMessage,
  partitionActiveStageTrail,
  partitionExplorationTrail,
  summarizeExplorationCluster,
  summarizeToolBatch,
} from "./timelineSummaries";
import {
  LiveThoughtTicker,
  ModotLiveAnchor,
  SmoothRunStage,
  ThoughtHeadlineLabel,
  type LiveAnchorMode,
  type SmoothStageExitSnapshot,
} from "./ModotLiveCore";
import type { EyeChoreographyPhase } from "./ModotThinkingEye";
import {Fragment,memo,useContext,useCallback,useEffect,useLayoutEffect,useMemo,useRef,useState,type ReactNode} from "react";
import {createPortal} from "react-dom";
import {UiIcon} from "./UiIcon";
import {CopyActionButton, markdownToPlainText} from "./CopyActionButton";
import {useApplicationSettings} from "./ApplicationSettings";
import {StreamingMessage} from "./StreamingMessage";
import {AnswerCitations} from "./AnswerCitation";
import { Message } from "./Panels";
import { parentEvent, projectConversation, roleLabel, type ConversationItem } from "./conversationProjection";
import type { Conversation, EventRow,ConversationScope,EvidenceOutput,MessageAttachment,RelayedFrom,SubtaskOverviewItem } from "./generated";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import type {RunChangeSummary} from "./generated";
import {ReplyFiles} from "./Message";
import { PanelVisible, usePanelQuery } from "./PanelVisibility";
import { api, queryString, trackFollowup } from "./client";
import type { RunningSendMode } from "./useComposerRequests";
import { InlineCodeChanges,type ReviewLocation } from "./InlineCodeChanges";
import { RunChangeCard, runChangesKey, runFileLocation } from "./RunChanges";
import type { ActionReview } from "./ActionFileReview";
import { ConversationImageCard } from "./ConversationImageCard";
import { MessageArtifacts, RunPublishedArtifacts, type OpenArtifact, type RunPublishedArtifactHint } from "./MessageArtifact";
import {StepDisclosure} from "./StepDisclosure";
import {LocalFileChips, MessageAttachments} from "./ComposerInputs";
import {ModotThinkingEye} from "./ModotThinkingEye";
import {QueuedFollowups, type BlockedFollowupStatus} from "./QueuedFollowups";
import {InputBudgetDetails} from "./InputBudgetDetails";
import {ConversationSubtasks} from "./ConversationSideTabs";
import {deriveWaitingState, formatWaitingPrimaryCopy, formatWaitingSlowHint, isSlowWaitingPhase} from "./AgentWaitingPresence";
import {DesktopReceiptCard, hasInteractiveDesktopCard, isPureDesktopBatch} from "./DesktopActivityCards";
import "./cross-conversation.css";
import "./conversation-record.css";

// 思考正文由运行投影传入；跟随其局部滚动，展开期间保留读者的位置。
interface RunTokenUsage {
  calls: number;
  promptTokens: number;
  completionTokens: number;
  reasoningTokens: number;
  cacheHitTokens: number;
  totalTokens: number;
  missingUsageCalls: number;
  subtaskCount: number;
  subtaskCalls: number;
  subtaskPromptTokens: number;
  subtaskCompletionTokens: number;
  subtaskReasoningTokens: number;
  subtaskCacheHitTokens: number;
  subtaskTokens: number;
  subtaskMissingUsageCalls: number;
  grandTotalTokens: number;
}

function formatCompactTokens(tokens: number): string {
  if (tokens >= 1_000_000) {
    return `${(tokens / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
  }
  if (tokens >= 1_000) {
    return `${(tokens / 1_000).toFixed(1).replace(/\.0$/, "")}k`;
  }
  return tokens.toLocaleString();
}

function normalizeRunUsage(raw: unknown): RunTokenUsage | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const num = (k: string) =>
    typeof r[k] === "number" && Number.isFinite(r[k]) ? Math.max(0, Math.floor(r[k] as number)) : 0;
  const totalTokens = num("totalTokens");
  const subtaskTokens = num("subtaskTokens");
  const calls = num("calls");
  const subtaskCalls = num("subtaskCalls");
  if (calls === 0 && subtaskCalls === 0 && totalTokens === 0 && subtaskTokens === 0) return null;
  return {
    calls,
    promptTokens: num("promptTokens"),
    completionTokens: num("completionTokens"),
    reasoningTokens: num("reasoningTokens"),
    cacheHitTokens: num("cacheHitTokens"),
    totalTokens,
    missingUsageCalls: num("missingUsageCalls"),
    subtaskCount: num("subtaskCount"),
    subtaskCalls,
    subtaskPromptTokens: num("subtaskPromptTokens"),
    subtaskCompletionTokens: num("subtaskCompletionTokens"),
    subtaskReasoningTokens: num("subtaskReasoningTokens"),
    subtaskCacheHitTokens: num("subtaskCacheHitTokens"),
    subtaskTokens,
    subtaskMissingUsageCalls: num("subtaskMissingUsageCalls"),
    grandTotalTokens: Math.max(num("grandTotalTokens"), totalTokens + subtaskTokens),
  };
}

function formatRunUsageTooltip(u: RunTokenUsage): string {
  const lines: string[] = [];
  if (u.subtaskTokens > 0) {
    lines.push(
      `本轮共消耗 ${u.grandTotalTokens.toLocaleString()} tokens（主对话 ${u.totalTokens.toLocaleString()} + ${Math.max(1, u.subtaskCount)} 个子任务 ${u.subtaskTokens.toLocaleString()}）`,
    );
  } else {
    lines.push(`本轮共消耗 ${u.grandTotalTokens.toLocaleString()} tokens（${u.calls} 次模型调用）`);
  }
  const mainParts = [
    `输入 ${u.promptTokens.toLocaleString()}`,
    `输出 ${u.completionTokens.toLocaleString()}`,
  ];
  if (u.reasoningTokens > 0) mainParts.push(`思考 ${u.reasoningTokens.toLocaleString()}`);
  if (u.cacheHitTokens > 0) mainParts.push(`缓存命中 ${u.cacheHitTokens.toLocaleString()}`);
  lines.push(u.subtaskTokens > 0 ? `主对话（${u.calls} 次调用）：${mainParts.join(" · ")}` : mainParts.join(" · "));
  if (u.subtaskTokens > 0) {
    const subParts = [
      `输入 ${u.subtaskPromptTokens.toLocaleString()}`,
      `输出 ${u.subtaskCompletionTokens.toLocaleString()}`,
    ];
    if (u.subtaskReasoningTokens > 0) subParts.push(`思考 ${u.subtaskReasoningTokens.toLocaleString()}`);
    if (u.subtaskCacheHitTokens > 0) subParts.push(`缓存命中 ${u.subtaskCacheHitTokens.toLocaleString()}`);
    lines.push(`子任务（${u.subtaskCalls} 次调用）：${subParts.join(" · ")}`);
  }
  const missing = u.missingUsageCalls + u.subtaskMissingUsageCalls;
  if (missing > 0) {
    lines.push(`另有 ${missing} 次模型调用未返回 usage，未按 0 计入`);
  }
  return lines.join("\n");
}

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

function UserMessageInlineEditor({
  initialText,
  running,
  busy,
  error,
  hasAttachments,
  onCancel,
  onSubmit,
}: {
  initialText: string;
  running: boolean;
  busy: boolean;
  error: string;
  hasAttachments: boolean;
  onCancel: () => void;
  onSubmit: (text: string) => void;
}) {
  const { t } = useUiLanguage();
  const [draft, setDraft] = useState(initialText);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const composingRef = useRef(false);

  const resize = useCallback(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(260, Math.max(64, el.scrollHeight))}px`;
  }, []);

  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    resize();
    el.focus({ preventScroll: true });
    el.setSelectionRange(el.value.length, el.value.length);
  }, [resize]);

  const prevBusyRef = useRef(busy);
  useEffect(() => {
    if (prevBusyRef.current && !busy) {
      const el = textareaRef.current;
      if (el) {
        el.focus({ preventScroll: true });
        el.setSelectionRange(el.value.length, el.value.length);
      }
    }
    prevBusyRef.current = busy;
  }, [busy]);

  const canSubmit = !busy && (!!draft.trim() || hasAttachments);

  function submitNow() {
    if (!canSubmit) return;
    onSubmit(draft.trim());
  }

  return (
    <div className="user-inline-editor">
      <textarea
        ref={textareaRef}
        aria-label={t("编辑消息内容")}
        value={draft}
        disabled={busy}
        onCompositionStart={() => { composingRef.current = true; }}
        onCompositionEnd={() => { composingRef.current = false; }}
        onChange={event => {
          setDraft(event.target.value);
          requestAnimationFrame(resize);
        }}
        onKeyDown={event => {
          if (composingRef.current || event.nativeEvent.isComposing || event.keyCode === 229) {
            return;
          }
          if (event.key === "Escape" && !busy) {
            event.preventDefault();
            event.stopPropagation();
            onCancel();
            return;
          }
          if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
            event.preventDefault();
            submitNow();
          }
        }}
      />
      {error && (
        <p className="user-inline-editor-error" role="alert">
          {error}
        </p>
      )}
      <div className="user-inline-editor-footer">
        <small className="user-inline-editor-hint">{t("Ctrl/Cmd + Enter 发送 · Esc 取消")}</small>
        <div className="user-inline-editor-actions">
          <button
            type="button"
            className="user-inline-editor-cancel"
            disabled={busy}
            onClick={onCancel}
          >
            {t("取消")}
          </button>
          <button
            type="button"
            className="user-inline-editor-submit"
            disabled={!canSubmit}
            onClick={submitNow}
          >
            {t(busy ? (running ? "正在停止并重发…" : "正在重发…") : "重发")}
          </button>
        </div>
      </div>
    </div>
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
function CallDetails({open, onToggle, leading, title, titleContent, summaryExtra, status, liveTimer, running, evidence, onEvidence, control, logTail, children}: {
  open: boolean; onToggle: (open: boolean) => void; leading?: ReactNode; title: string; titleContent?: ReactNode; summaryExtra?: ReactNode; status: ToolStatus; liveTimer?: ReactNode; running: boolean;
  evidence?: string; onEvidence: () => void; control?:ReactNode;
  logTail: boolean;
  children: (tail: HTMLSpanElement | null, showThought:boolean) => ReactNode;
}) {
  const [tail, setTail] = useState<HTMLSpanElement | null>(null);
  return <StepDisclosure className="step-disclosure" open={open} onOpen={onToggle}
    summary={<summary aria-expanded={open}>
      {leading}
      <span className="tool-call-title" title={title}>{titleContent ?? <span className="conversation-step-label" data-running={running||undefined}>{title}</span>}</span>
      <span className="tool-call-actions">
        <span ref={logTail ? setTail : undefined}/>
        {control}
        {evidence && <CallIcon label={evidence} icon="search" activate={onEvidence}/>}
      </span>
      {(status.label || liveTimer) && <small className="tool-call-status" data-tone={status.tone}>{status.label}{status.label && liveTimer ? " · " : ""}{liveTimer}</small>}
      {summaryExtra}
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

function FuseGuide({component}: {component: "macfuse" | "fuse3"}) {
  const { t } = useUiLanguage();
  const isMac = component === "macfuse";
  return <div>
    <small role="status">{t(
      isMac
        ? "沙箱草稿需要 macFUSE 与 Python mfusepy。请先安装 macFUSE 并重启系统后重试；也可在输入框权限菜单中关闭「沙箱草稿」以直接作用于项目目录。"
        : "沙箱草稿需要 FUSE 3（/dev/fuse）与 Python mfusepy。请安装系统 libfuse3 与 mfusepy 后重试；也可在输入框权限菜单中关闭「沙箱草稿」以直接作用于项目目录。",
    )}</small>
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
    {(page?.requiredComponent === "macfuse" || page?.requiredComponent === "fuse3") && (
      <FuseGuide component={page.requiredComponent}/>
    )}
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
    item.kind==="activity" || item.event.toolPrelude===true || item.event.toolPreludeFallback===true)))
    return {start,reply,end};
}

function classifyTimelineError(event: EventRow, text: string): {
  title: UiMessage;
  hint: UiMessage;
  tone: "danger" | "warning";
} {
  if (event.act === "context_blocked") {
    return {
      title: "上下文容量超出上限",
      hint: "原始记录已保留，本次请求未发送；可先精简范围或开启新会话。",
      tone: "warning",
    };
  }
  const combined = `${text} ${typeof event.detail === "string" ? event.detail : ""}`;
  if (/insufficient_user_quota|insufficient_quota|not enough quota|credit balance is too low|exceeded your current quota|余额不足|配额不足/i.test(combined)) {
    return {
      title: "模型余额或配额不足",
      hint: "请检查当前模型接口的余额或配额，也可直接切换其他模型继续。",
      tone: "danger",
    };
  }
  if (/HTTP\s*429|rate[_ -]?limit|RESOURCE_EXHAUSTED|too many requests|限流/i.test(combined)) {
    return {
      title: "模型触发限流或配额上限",
      hint: "任务进度已保留，可稍后继续或切换其他模型。",
      tone: "warning",
    };
  }
  if (/HTTP\s*40[13]|invalid[_ -]?api[_ -]?key|unauthorized|authentication|permission[_ -]?denied|鉴权/i.test(combined)) {
    return {
      title: "模型接口鉴权或权限被拒",
      hint: "请核对模型设置中的 API 密钥与接口权限，或切换可用模型。",
      tone: "danger",
    };
  }
  if (/^ProviderError:|模型接口\s*HTTP|连接中断|超时|timeout/i.test(combined)) {
    return {
      title: "模型请求异常",
      hint: "任务进度已保留，可查看下方详情后重试或切换模型。",
      tone: "danger",
    };
  }
  return {
    title: "这一步遇到问题",
    hint: "这一步遇到问题，后续结果请继续核对。",
    tone: "danger",
  };
}

function formatDurationSeconds(startAt: unknown, endAt: unknown, t: UiTranslator) {
  if (typeof startAt !== "number" || typeof endAt !== "number") return;
  const raw = endAt - startAt;
  if (!Number.isFinite(raw) || raw < 0.4) return;
  const seconds = Math.max(1, Math.round(raw));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const rem = seconds % 60;
  return [hours && t("{n} 小时", { n: hours }), minutes && t("{n} 分", { n: minutes }), (rem || (!hours && !minutes)) && t("{n} 秒", { n: rem })].filter(Boolean).join(" ");
}

function processDuration(start: EventRow | undefined, end: EventRow | undefined, t: UiTranslator, fallbackEndAt?: number) {
  const endAt = typeof fallbackEndAt === "number" ? fallbackEndAt : typeof end?.at === "number" ? end.at : undefined;
  return formatDurationSeconds(start?.at, endAt, t);
}

const SEND_MOTION_MS = 340;
const STAGE_ENTRANCE_DELAY_MS = SEND_MOTION_MS + 520;
const STAGE_EXIT_FALLBACK_MS = 1040;
const TRANSIENT_BRIDGE_HOLD_MS = 480;
const TAIL_PROSE_PAUSE_EYE_DELAY_MS = 1800;
const SEND_MOTION_EASE = "cubic-bezier(0.22, 1, 0.36, 1)";
const INGEST_BEAT_MS = 760;
const DIGEST_BEAT_MS = 1240;
const EXPEL_STEPS_MS = 560;
const EXPEL_BUBBLE_MS = 560;
const EXPEL_BUBBLE_DELAY_MS = 0;
const EXPEL_TOTAL_MS = EXPEL_BUBBLE_MS + EXPEL_BUBBLE_DELAY_MS;

/** 让刚发出的用户气泡从输入区顺滑浮入正文流；若在途中从暂态切到正式事件，按已过时间无缝接续不卡顿。 */
function animateUserBubbleLiftoff(node: HTMLElement | null, submittedAt: number | undefined, reducedMotion: boolean) {
  if (reducedMotion || !node || typeof submittedAt !== "number") return;
  const elapsed = Math.max(0, Date.now() - submittedAt);
  if (elapsed >= SEND_MOTION_MS) return;
  const animation = node.animate(
    [
      { transform: "translate3d(0, 28px, 0) scale(0.98)", opacity: 0 },
      { transform: "translate3d(0, 0, 0) scale(1)", opacity: 1 },
    ],
    { duration: SEND_MOTION_MS, easing: SEND_MOTION_EASE },
  );
  animation.currentTime = elapsed;
  return () => animation.cancel();
}

/** 排出拍：用户插话气泡从光学眼上方柔和浮出定锚，跨暂态→正式落盘按已过时间无缝续播。 */
function animateInterjectionEmerge(node: HTMLElement | null, expelledAt: number | undefined, reducedMotion: boolean) {
  if (reducedMotion || !node || typeof expelledAt !== "number") return;
  const elapsed = Math.max(0, Date.now() - expelledAt);
  if (elapsed >= EXPEL_TOTAL_MS) return;
  const animation = node.animate(
    [
      { transform: "translate3d(0, 20px, 0) scale(0.93)", opacity: 0 },
      { transform: "translate3d(0, 0, 0) scale(1)", opacity: 1 },
    ],
    { duration: EXPEL_BUBBLE_MS, delay: EXPEL_BUBBLE_DELAY_MS, easing: SEND_MOTION_EASE, fill: "backwards" },
  );
  animation.currentTime = elapsed;
  return () => animation.cancel();
}

/** 排出拍：插话前步骤从光学眼顶部向上吐出并落位，跨活跃轨→历史段按已过时间无缝续播。 */
function ExpelledStepsSlot({
  expelledAt,
  reducedMotion,
  className,
  railRole,
  preInterjection,
  children,
}: {
  expelledAt?: number;
  reducedMotion: boolean;
  className: string;
  railRole?: string;
  preInterjection?: boolean;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const node = ref.current;
    if (reducedMotion || !node || typeof expelledAt !== "number") return;
    const elapsed = Math.max(0, Date.now() - expelledAt);
    if (elapsed >= EXPEL_STEPS_MS) return;
    const anim = node.animate(
      [
        { transform: "translate3d(0, 22px, 0) scale(0.965)", opacity: 0 },
        { transform: "translate3d(0, 0, 0) scale(1)", opacity: 1 },
      ],
      { duration: EXPEL_STEPS_MS, easing: SEND_MOTION_EASE, fill: "backwards" },
    );
    anim.currentTime = elapsed;
    return () => anim.cancel();
  }, [expelledAt, reducedMotion]);
  return (
    <div
      ref={ref}
      className={className}
      data-rail-role={railRole}
      data-pre-interjection-rail={preInterjection ? "true" : undefined}
      data-interjection-expelled={typeof expelledAt === "number" ? "true" : undefined}
    >
      {children}
    </div>
  );
}

type ActiveInterjectionChoreography = {
  token: string;
  phase: EyeChoreographyPhase;
  text: string;
  mode: "interrupt_now" | "steer";
  submittedAt: number;
  originRunId?: string;
  preFirstItemId?: string;
  expelledAt?: number;
};

export type PendingUserMessage = {
  id: string;
  text: string;
  submittedAt: number;
  runId?: string;
  mode?: RunningSendMode;
  followupId?: string;
  attachments?: readonly MessageAttachment[];
  localFiles?: readonly { id: string; file: File }[];
};

export function PendingMessageBubble({message,conversationId,localPreviews,expelAt}: {
  message:PendingUserMessage; conversationId?:string; localPreviews?:Readonly<Record<string,string>>; expelAt?:number;
}) {
  const {t} = useUiLanguage();
  const {reducedMotion,preferences} = useApplicationSettings();
  const skipMotion=reducedMotion||preferences.interfaceMode==="minimal";
  const body = useRef<HTMLDivElement>(null);
  useLayoutEffect(
    () =>
      typeof expelAt === "number"
        ? animateInterjectionEmerge(body.current, expelAt, skipMotion)
        : animateUserBubbleLiftoff(body.current, message.submittedAt, skipMotion),
    [message.id, message.submittedAt, expelAt, skipMotion],
  );
  return <article className="conversation-item message" data-role="user" data-pending-message
    data-interjection-emerge={typeof expelAt === "number" ? "true" : undefined}>
    <div className="msg user">
      <span className="sr-only">{t("正在发送消息")}</span>
      <div className="body md" ref={body}>
        {conversationId && !!message.attachments?.length &&
          <MessageAttachments conversationId={conversationId} items={message.attachments} localPreviews={localPreviews}/>}
        {!!message.localFiles?.length &&
          <LocalFileChips files={message.localFiles}/>}
        {message.text.trim() && <Message text={message.text} preserveLineBreaks />}
      </div>
    </div>
  </article>;
}

type CrossConversationCardInfo = {
  kind: string;
  conversationId: string;
  title: string;
  projectId?: string | null;
  projectName?: string | null;
  mode?: string;
  crossProject?: boolean;
  started?: boolean;
  queued?: boolean;
  rework?: boolean;
  runId?: string | null;
  preview?: string;
};

function parseCrossConversationCard(raw: unknown): CrossConversationCardInfo | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.conversationId !== "string" || !r.conversationId.trim() || typeof r.title !== "string" || !r.title.trim()) {
    return null;
  }
  return {
    kind: typeof r.kind === "string" ? r.kind : "create",
    conversationId: r.conversationId,
    title: r.title,
    projectId: typeof r.projectId === "string" ? r.projectId : null,
    projectName: typeof r.projectName === "string" ? r.projectName : null,
    mode: typeof r.mode === "string" ? r.mode : undefined,
    crossProject: r.crossProject === true,
    started: r.started === true,
    queued: r.queued === true,
    rework: r.rework === true,
    runId: typeof r.runId === "string" ? r.runId : null,
    preview: typeof r.preview === "string" ? r.preview : "",
  };
}

function compactCardPreview(raw: unknown, maxLen = 180): string {
  if (typeof raw !== "string") return "";
  const cleaned = raw.replace(/\s+/g, " ").trim();
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen - 1)}…` : cleaned;
}

/** 从外部 CLI（AGY/Codex/WorkBuddy）的 Modot MCP 工具回执中解析独立子会话卡片，清晰区分父会话正文与子会话派单/回执。 */
function extractCliCrossConversationCards(ev: EventRow): CrossConversationCardInfo[] {
  if (ev.act !== "tool" || ev.ok === false || typeof ev.out !== "string" || !ev.out.trim().startsWith("{")) {
    return [];
  }
  const rawArgs = (ev.args && typeof ev.args === "object" ? ev.args : {}) as Record<string, unknown>;
  let toolName = String(ev.tool || "").trim().toLowerCase();
  let innerArgs = rawArgs;
  if (toolName === "call_mcp_tool") {
    const tn = String(rawArgs.ToolName || rawArgs.tool_name || "").trim().toLowerCase();
    if (tn) toolName = tn;
    if (rawArgs.Arguments && typeof rawArgs.Arguments === "object") {
      innerArgs = rawArgs.Arguments as Record<string, unknown>;
    }
  }
  const supported = new Set([
    "modot_fork_conversation",
    "modot_send_to_conversation",
    "modot_wait_for_conversations",
    "modot_read_conversation",
    "modot_inspect_conversation_diff",
  ]);
  if (!supported.has(toolName)) return [];

  let out: Record<string, unknown>;
  try {
    const parsed = JSON.parse(ev.out);
    if (!parsed || typeof parsed !== "object") return [];
    out = parsed as Record<string, unknown>;
  } catch {
    return [];
  }
  if (out.ok === false) return [];

  if (toolName === "modot_fork_conversation" || toolName === "modot_send_to_conversation") {
    const cid = typeof out.conversationId === "string" ? out.conversationId : "";
    const title = typeof out.title === "string" ? out.title : "";
    if (!cid || !title) return [];
    const isRework = innerArgs.rework === true || out.rework === true;
    const preview = compactCardPreview(
      out.preview ?? innerArgs.task ?? innerArgs.message ?? "",
    );
    return [{
      kind: toolName === "modot_send_to_conversation" ? "relay" : "create",
      conversationId: cid,
      title,
      projectId: typeof out.projectId === "string" ? out.projectId : null,
      projectName: typeof out.projectName === "string" ? out.projectName : null,
      mode: typeof out.mode === "string" ? out.mode : undefined,
      crossProject: out.crossProject === true,
      started: out.started === true,
      queued: out.queued === true,
      rework: isRework,
      runId: typeof out.runId === "string" ? out.runId : null,
      preview,
    }];
  }

  if (toolName === "modot_wait_for_conversations" && Array.isArray(out.statuses)) {
    const cards: CrossConversationCardInfo[] = [];
    for (const item of out.statuses) {
      if (!item || typeof item !== "object") continue;
      const r = item as Record<string, unknown>;
      const cid = typeof r.conversationId === "string" ? r.conversationId : "";
      const title = typeof r.title === "string" ? r.title : "";
      if (!cid || !title) continue;
      const preview = compactCardPreview(r.latestReplyPreview ?? r.summary ?? r.error ?? "");
      cards.push({
        kind: "receipt",
        conversationId: cid,
        title,
        projectId: typeof r.projectId === "string" ? r.projectId : null,
        projectName: typeof r.projectName === "string" ? r.projectName : null,
        started: true,
        preview,
      });
    }
    return cards;
  }

  if (toolName === "modot_read_conversation") {
    const src = (out.source && typeof out.source === "object" ? out.source : {}) as Record<string, unknown>;
    const cid = typeof src.id === "string" ? src.id : (typeof innerArgs.conversation_id === "string" ? innerArgs.conversation_id : "");
    const title = typeof src.title === "string" ? src.title : "";
    if (!cid || !title) return [];
    let latestText = "";
    if (Array.isArray(out.messages)) {
      for (let i = out.messages.length - 1; i >= 0; i--) {
        const m = out.messages[i] as Record<string, unknown> | undefined;
        if (m && m.role !== "user" && typeof m.text === "string" && m.text.trim()) {
          latestText = m.text;
          break;
        }
      }
    }
    if (!latestText && out.progress && typeof out.progress === "object") {
      latestText = String((out.progress as Record<string, unknown>).latestReplyPreview || "");
    }
    return [{
      kind: "receipt",
      conversationId: cid,
      title,
      projectId: typeof src.projectId === "string" ? src.projectId : null,
      projectName: typeof src.projectName === "string" ? src.projectName : null,
      started: true,
      preview: compactCardPreview(latestText),
    }];
  }

  if (toolName === "modot_inspect_conversation_diff") {
    const cid = typeof out.conversationId === "string" ? out.conversationId : (typeof innerArgs.conversation_id === "string" ? innerArgs.conversation_id : "");
    const title = typeof out.title === "string" ? out.title : cid;
    if (!cid || !title) return [];
    const diffObj = (out.diff && typeof out.diff === "object" ? out.diff : out) as Record<string, unknown>;
    const filesChanged = Number(diffObj.filesChanged || 0);
    const added = Number(diffObj.added || 0);
    const removed = Number(diffObj.removed || 0);
    const preview = filesChanged > 0 || added > 0 || removed > 0
      ? `只读验货：改动 ${filesChanged} 个文件（+${added} -${removed}）`
      : "只读验货：工作区当前无未提交代码改动";
    return [{
      kind: "diff",
      conversationId: cid,
      title,
      projectId: typeof out.projectId === "string" ? out.projectId : null,
      projectName: typeof out.projectName === "string" ? out.projectName : null,
      started: true,
      preview,
    }];
  }

  return [];
}

function CrossConversationCards({
  cards,
  conversations,
  onOpen,
}: {
  cards: readonly CrossConversationCardInfo[];
  conversations?: readonly Conversation[];
  onOpen: (id: string) => void;
}) {
  const { t } = useUiLanguage();
  const byId = useMemo(() => {
    const map = new Map<string, Conversation>();
    for (const row of conversations ?? []) map.set(row.id, row);
    return map;
  }, [conversations]);
  return (
    <div className="cross-conversation-cards" role="group" aria-label={t("打开协同会话")}>
      <div className="cross-conversation-cards-eyebrow">
        <UiIcon name="agents" size="sm" />
        <span>{t("子会话协同与结果回执 · {n} 个子会话", { n: cards.length })}</span>
      </div>
      {cards.map(card => {
        const live = byId.get(card.conversationId);
        const title = live?.title || card.title;
        const projectName = live?.projectName ?? card.projectName ?? null;
        const active = !!live?.runtime?.active;
        const state = live?.runtime?.state;
        const dotState = active
          ? state === "waiting_approval" || state === "needs_human"
            ? "waiting"
            : "running"
          : state === "failed" || state === "error" || state === "stuck"
            ? "failed"
            : state === "paused" || state === "interrupted" || live?.supervisorPaused
              ? "paused"
              : "idle";
        const statusText: UiMessage = active
          ? state === "waiting_approval"
            ? "等待批准"
            : "进行中"
          : state === "needs_human"
            ? "等待回复"
            : state === "completed" || state === "success"
              ? "已完成"
              : state === "failed"
                ? "失败"
                : state === "paused"
                  ? "已暂停"
                  : card.queued
                    ? "排队中"
                    : card.started
                      ? "已完成"
                      : "未启动";
        const kindLabel: UiMessage =
          card.rework
            ? "打回返工"
            : card.kind === "receipt"
              ? "子会话回执"
              : card.kind === "diff"
                ? "只读验货"
                : card.kind === "relay"
                  ? "协同跟进"
                  : card.mode === "fork"
                    ? "分支会话"
                    : "子会话派单";
        return (
          <button
            key={`${card.conversationId}`}
            type="button"
            className="cross-conversation-card"
            data-live={active ? "true" : undefined}
            data-kind={card.kind}
            data-state={dotState}
            onClick={() => onOpen(card.conversationId)}
            title={title}
          >
            <div className="cross-conversation-card-main">
              <div className="cross-conversation-card-head">
                <UiIcon name={card.mode === "fork" ? "branch" : card.kind === "diff" ? "code" : "compose"} size="sm" />
                <span className="cross-conversation-card-badge" data-role-kind={card.kind}>
                  {t(kindLabel)}
                </span>
                <span className="cross-conversation-card-title">{title}</span>
                {projectName && (
                  <span className="cross-conversation-card-badge" data-cross={card.crossProject ? "true" : undefined}>
                    {projectName}
                  </span>
                )}
              </div>
              {card.preview && <span className="cross-conversation-card-preview">{card.preview}</span>}
            </div>
            <span className="cross-conversation-card-side">
              <span className="cross-conversation-card-dot" data-state={dotState} aria-hidden="true" />
              <span className="cross-conversation-card-status">{t(statusText)}</span>
              <UiIcon name="chevron-right" size="sm" />
            </span>
          </button>
        );
      })}
    </div>
  );
}

/** 正式落盘的用户消息体：若承接自刚发出的暂态气泡或光学眼排出拍且动效仍在途中，按剩余时间无缝续播。 */
function UserMessageBody({
  text,
  conversationId,
  attachments,
  localPreviews,
  handoffSubmittedAt,
  expelAt,
  reducedMotion,
  collapsible,
}: {
  text: string;
  conversationId?: string;
  attachments?: readonly MessageAttachment[];
  localPreviews?: Readonly<Record<string, string>>;
  handoffSubmittedAt?: number;
  expelAt?: number;
  reducedMotion: boolean;
  collapsible?: boolean;
}) {
  const { t } = useUiLanguage();
  const body = useRef<HTMLDivElement>(null);
  const longRelayed = !!collapsible && (text.length > 220 || text.split("\n").length > 4);
  const [expanded, setExpanded] = useState(false);
  useLayoutEffect(
    () =>
      typeof expelAt === "number"
        ? animateInterjectionEmerge(body.current, expelAt, reducedMotion)
        : animateUserBubbleLiftoff(body.current, handoffSubmittedAt, reducedMotion),
    [handoffSubmittedAt, expelAt, reducedMotion],
  );
  return (
    <div className="body md" ref={body}>
      {conversationId && !!attachments?.length && (
        <MessageAttachments conversationId={conversationId} items={attachments} localPreviews={localPreviews} />
      )}
      {text.trim() && (
        <div className={longRelayed && !expanded ? "user-bubble-collapsible is-collapsed" : "user-bubble-collapsible"}>
          <Message text={text} preserveLineBreaks />
        </div>
      )}
      {longRelayed && (
        <button
          type="button"
          className="user-bubble-expand-btn"
          onClick={() => setExpanded(prev => !prev)}
        >
          {t(expanded ? "收起" : "显示更多")}
        </button>
      )}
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
  historyLoading?: boolean;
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
  onMessageSettled?: (owner: string, messageId: string, runId?: string, followupId?: string) => void;
  onRestoreFollowup?: (followupId: string, text: string) => void;
  onRewindQueued?: (followupId: string, text: string) => Promise<void> | void;
  onRewindLastTurn?: (meta?: { expectedRunId?: string; fallbackText?: string }) => Promise<void> | void;
  onEditResendLastTurn?: (
    text: string,
    meta?: { expectedRunId?: string; fallbackText?: string },
  ) => Promise<{ ok: boolean; error?: string }>;
  rewinding?: boolean;
  onFailedFollowupsChange?: (owner: string, failed: BlockedFollowupStatus[]) => void;
  subtasks?: readonly SubtaskOverviewItem[];
  onSubtask?: (task: SubtaskOverviewItem) => void;
  conversations?: readonly Conversation[];
  onOpenConversation?: (id: string) => void;
};

// 输入草稿时宿主会重建操作回调。保持按钮引用稳定，点击时仍读本次提交的会话和草稿。
function useAction<A extends unknown[], R>(action: (...args: A) => R): (...args: A) => R;
function useAction<A extends unknown[], R>(action?: (...args: A) => R): ((...args: A) => R) | undefined;
function useAction<A extends unknown[], R>(action?: (...args: A) => R) {
  const latest = useRef(action);
  useLayoutEffect(() => { latest.current = action; }, [action]);
  const invoke = useCallback((...args: A) => latest.current!(...args), []);
  return action && invoke;
}

export function ConversationTimeline(props: TimelineProps) {
  return <TimelineBody {...props}
    onEvidence={useAction(props.onEvidence)} onDiscuss={useAction(props.onDiscuss)}
    onSendReply={useAction(props.onSendReply)} onForkAt={useAction(props.onForkAt)}
    onReview={useAction(props.onReview)} onSources={useAction(props.onSources)}
    onArtifact={useAction(props.onArtifact)} onSubtask={useAction(props.onSubtask)}
    onOpenConversation={useAction(props.onOpenConversation)}
    onRestoreFollowup={useAction(props.onRestoreFollowup)}
    onRewindQueued={useAction(props.onRewindQueued)}
    onRewindLastTurn={useAction(props.onRewindLastTurn)}
    onEditResendLastTurn={useAction(props.onEditResendLastTurn)}
    onFailedFollowupsChange={useAction(props.onFailedFollowupsChange)} />;
}

// 切换会话后再切回时，保留最近 16 条会话的已呈现记录、折叠状态与运行计时锚点，
// 避免光学眼重置、计时归零或已输出正文重播打字机动画。
type TimelineSessionCache = {
  settledRendered: Map<string, string>;
  foldedRuns: Set<string>;
  workingEndAt: Map<string, number>;
  runWaitAnchors: Map<string, number>;
  interjectionFoldedIds: Set<string>;
  startedChoreographies: Set<string>;
  details: { defaultLook: string; values: Map<string, boolean> };
  openBatches: Set<string>;
  openExplorations: Set<string>;
  lastActiveRun?: string;
};
const timelineSessionCache = new Map<string, TimelineSessionCache>();

export function clearTimelineSessionCache(conversationId: string) {
  if (!conversationId) return;
  timelineSessionCache.delete(conversationId);
}

function getTimelineSessionCache(conversationId: string | undefined, defaultLook: string): TimelineSessionCache | null {
  if (!conversationId) return null;
  const existing = timelineSessionCache.get(conversationId);
  if (existing) {
    timelineSessionCache.delete(conversationId);
    timelineSessionCache.set(conversationId, existing);
    return existing;
  }
  const fresh: TimelineSessionCache = {
    settledRendered: new Map(),
    foldedRuns: new Set(),
    workingEndAt: new Map(),
    runWaitAnchors: new Map(),
    interjectionFoldedIds: new Set(),
    startedChoreographies: new Set(),
    details: { defaultLook, values: new Map() },
    openBatches: new Set(),
    openExplorations: new Set(),
  };
  timelineSessionCache.set(conversationId, fresh);
  while (timelineSessionCache.size > 16) {
    const oldest = timelineSessionCache.keys().next().value;
    if (oldest !== undefined) timelineSessionCache.delete(oldest);
    else break;
  }
  return fresh;
}

const TimelineBody = memo(function TimelineBody({ events, nativeRuns, importRecovery, onEvidence, onDiscuss, onSendReply, onForkAt, forkBusy, active,runId,activeRunId,runStatus,historyLoading,awaitingApproval,awaitingQuestion,submitting,conversationId,onReview,onSummary,onSources,onArtifact,pendingMessage,localPreviews,onMessageSettled,onRestoreFollowup,onRewindQueued,onRewindLastTurn,onEditResendLastTurn,rewinding,onFailedFollowupsChange,showFollowups,subtasks,onSubtask,conversations,onOpenConversation }: TimelineProps) {
  const { t } = useUiLanguage();
  const scope=usePanelQuery<ConversationScope>({queryKey:["scope",conversationId],enabled:!!conversationId,
    queryFn:()=>api(`/api/v2/conversations/threads/${queryString(conversationId!)}/scope`),
    staleTime:2500,gcTime:5*60_000,refetchInterval:3000,refetchIntervalInBackground:true});
  const {display:look,reducedMotion,preferences}=useApplicationSettings();
  const minimalMode = reducedMotion || preferences.interfaceMode === "minimal";
  const sessionCacheRef = useRef<TimelineSessionCache | null>(null);
  if (sessionCacheRef.current === null && conversationId) {
    sessionCacheRef.current = getTimelineSessionCache(conversationId, look.think);
  }
  const sessionCache = sessionCacheRef.current;
  const openedAt=useRef(Date.now());
  const mountedRunId = useRef<string | undefined>(active && runId && events.length > 0 && !pendingMessage ? runId : undefined);
  const [revealed,setRevealed]=useState<Map<string,string>>(()=>new Map());
  const [details,setDetails]=useState<{defaultLook:string;values:Map<string,boolean>}>(()=>
    sessionCache ? { defaultLook: sessionCache.details.defaultLook, values: new Map(sessionCache.details.values) } : {defaultLook:look.think,values:new Map()});
  const [openBatches, setOpenBatches] = useState(() => new Set<string>(sessionCache?.openBatches));
  const [openExplorations, setOpenExplorations] = useState(() => new Set<string>(sessionCache?.openExplorations));
  const [pinnedTopIds, setPinnedTopIds] = useState(() => new Set<string>());
  const [editingState, setEditingState] = useState<{ itemId: string; busy: boolean; error: string } | null>(null);
  const restoreEditFocusRef = useRef<{ itemId: string; mode: "cancel" | "submit" } | null>(null);
  useEffect(() => {
    restoreEditFocusRef.current = null;
    setEditingState(null);
  }, [conversationId]);
  useEffect(() => {
    if (editingState !== null || !restoreEditFocusRef.current) return;
    const { itemId, mode } = restoreEditFocusRef.current;
    restoreEditFocusRef.current = null;
    requestAnimationFrame(() => {
      if (mode === "cancel") {
        const trigger = document.querySelector<HTMLButtonElement>(
          `button[data-edit-resend-trigger="${CSS.escape(itemId)}"]`,
        );
        if (trigger && trigger.getClientRects().length) {
          trigger.focus({ preventScroll: true });
          return;
        }
      }
      if (!document.activeElement || document.activeElement === document.body) {
        const composer = document.querySelector<HTMLTextAreaElement>("#agent-composer");
        if (composer && !composer.disabled && composer.getClientRects().length) {
          composer.focus({ preventScroll: true });
        }
      }
    });
  }, [editingState]);
  const shown=useRef(new Set<string>());
  const folded=useRef(new Map<string,string>());
  const settledRendered=useRef(sessionCache?.settledRendered ?? new Map<string,string>());
  useEffect(() => {
    if (!sessionCache) return;
    sessionCache.details = { defaultLook: details.defaultLook, values: new Map(details.values) };
  }, [sessionCache, details]);
  useEffect(() => {
    if (!sessionCache) return;
    sessionCache.openBatches = new Set(openBatches);
  }, [sessionCache, openBatches]);
  useEffect(() => {
    if (!sessionCache) return;
    sessionCache.openExplorations = new Set(openExplorations);
  }, [sessionCache, openExplorations]);
  const wasOffTail=useRef(false);
  const items=useMemo(()=>projectConversation(events),[events]);
  const lastUserItemId = useMemo(() => {
    for (let i = items.length - 1; i >= 0; i--) {
      const item = items[i];
      if (item.kind === "message" && item.role === "user" && parentEvent(item.event)) {
        return item.id;
      }
    }
    return undefined;
  }, [items]);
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
  const conversationCardsByRun = useMemo(() => {
    const grouped = new Map<string, CrossConversationCardInfo[]>();
    const upsert = (runKey: string, card: CrossConversationCardInfo) => {
      const list = grouped.get(runKey) ?? [];
      const existingIdx = list.findIndex(item => item.conversationId === card.conversationId);
      if (existingIdx >= 0) {
        const prev = list[existingIdx];
        list[existingIdx] = {
          ...prev,
          ...card,
          projectId: card.projectId ?? prev.projectId,
          projectName: card.projectName ?? prev.projectName,
          crossProject: card.crossProject || prev.crossProject,
          mode: card.mode ?? prev.mode,
          preview: card.preview || prev.preview,
        };
      } else {
        list.push(card);
      }
      grouped.set(runKey, list);
    };
    for (const ev of events) {
      if (!ev.run_id || !parentEvent(ev)) continue;
      if (ev.act === "action") {
        const impact = ev.impact as Record<string, unknown> | undefined;
        const card = parseCrossConversationCard(impact?.conversationCard);
        if (card) upsert(ev.run_id, card);
      } else if (ev.act === "tool") {
        for (const card of extractCliCrossConversationCards(ev)) {
          upsert(ev.run_id, card);
        }
      }
    }
    return grouped;
  }, [events]);
  const historicalCrews=useMemo(()=>new Set(events.filter(e=>parentEvent(e)&&
    (e.role==="planner"||e.role==="reviewer")).map(e=>e.run_id)),[events]);
  const isLive=(item:ConversationItem)=>!!runId && item.event.run_id === runId && parentEvent(item.event) &&
    typeof item.event.at==="number"&&item.event.at*1000>=openedAt.current;
  const isNative = (item:ConversationItem) => parentEvent(item.event) && !!item.event.run_id &&
    nativeRuns.has(item.event.run_id) && ["user","executor"].includes(item.role);
  const disclosureOpen=(id:string,defaultOpen:boolean)=>
    (details.defaultLook===look.think?details.values.get(id):undefined)??defaultOpen;
  const setDisclosure=(id:string,open:boolean,pinTop=false)=>{
    setDetails(old=>({
      defaultLook:look.think,values:new Map(old.defaultLook===look.think?old.values:[]).set(id,open),
    }));
    if (pinTop || !open) {
      setPinnedTopIds(old => {
        const has = old.has(id);
        if (open && pinTop && !has) return new Set(old).add(id);
        if (!open && has) { const next = new Set(old); next.delete(id); return next; }
        return old;
      });
    }
  };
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
    while (settledRendered.current.size > 600) {
      const oldest = settledRendered.current.keys().next().value;
      if (oldest !== undefined) settledRendered.current.delete(oldest);
      else break;
    }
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
  const lastActiveRun=useRef<string | undefined>(sessionCache?.lastActiveRun);
  // 记录已在正式总结正文冒头时完成原地折叠的 runId 与工作截止时间，避免 end 落盘时二次重折或时长跳变。
  const foldedRuns = useRef(sessionCache?.foldedRuns ?? new Set<string>());
  const workingEndAt = useRef(sessionCache?.workingEndAt ?? new Map<string, number>());
  // 记录用户运行中插话时已完成收拢的前序片段首项 ID 与已触发过丝滑下移的插话标记，存进 sessionCache 避免切会话丢失或二次重播。
  const interjectionFoldedIds = useRef(sessionCache?.interjectionFoldedIds ?? new Set<string>());
  const seenInterjectionTokens = useRef(new Set<string>());
  const interjectionSeqRef = useRef(0);
  // 活体插话三拍编排状态：吞入（ingesting）→ 消化（digesting）→ 排出旧段与插话气泡（expelling）。
  const [choreography, setChoreography] = useState<ActiveInterjectionChoreography | null>(null);
  const startedChoreographies = useRef(sessionCache?.startedChoreographies ?? new Set<string>());
  const choreographyTimers = useRef<number[]>([]);
  const expelledStepAnchors = useRef(new Map<string, number>());
  const expelledBubbleAnchors = useRef(new Map<string, { text: string; submittedAt: number; expelledAt: number }>());
  const clearChoreographyTimers = useCallback(() => {
    for (const id of choreographyTimers.current) window.clearTimeout(id);
    choreographyTimers.current = [];
  }, []);
  useEffect(() => clearChoreographyTimers, [clearChoreographyTimers]);
  useEffect(() => {
    clearChoreographyTimers();
    setChoreography(null);
  }, [conversationId, clearChoreographyTimers]);
  // 记住最近一次刚提交的暂态消息，用于：①正式气泡接续未播完的入场动效；②等待计时器在切到 runId 时不归零；③跨轮插话衔接文案。
  const recentSubmission = useRef<{ id: string; text: string; runId?: string; mode?: RunningSendMode; submittedAt: number } | null>(null);
  const runWaitAnchors = useRef(sessionCache?.runWaitAnchors ?? new Map<string, number>());
  if (pendingMessage) {
    recentSubmission.current = {
      id: pendingMessage.id,
      text: pendingMessage.text,
      runId: pendingMessage.runId,
      mode: pendingMessage.mode,
      submittedAt: pendingMessage.submittedAt,
    };
    if (pendingMessage.runId && !runWaitAnchors.current.has(pendingMessage.runId)) {
      runWaitAnchors.current.set(pendingMessage.runId, pendingMessage.submittedAt);
    }
  }
  if (runId && recentSubmission.current) {
    const isInterjectionSub =
      recentSubmission.current.mode === "interrupt_now" || recentSubmission.current.mode === "steer";
    if (
      recentSubmission.current.runId === runId ||
      (!recentSubmission.current.runId &&
        Date.now() - recentSubmission.current.submittedAt < (isInterjectionSub ? 45_000 : 10_000))
    ) {
      if (!runWaitAnchors.current.has(runId)) {
        runWaitAnchors.current.set(runId, recentSubmission.current.submittedAt);
      }
    }
  }
  useLayoutEffect(()=>{
    if(active&&runId){
      lastActiveRun.current=runId;
      if (sessionCache) sessionCache.lastActiveRun = runId;
    }
  },[active,runId,sessionCache]);
  const publishedUserItem = pendingMessage
    ? visible.find(item => item.role==="user" && parentEvent(item.event) &&
        (pendingMessage.runId ? item.event.run_id===pendingMessage.runId :
          typeof item.event.at==="number" && item.event.at*1000>=pendingMessage.submittedAt &&
          item.text===pendingMessage.text))
    : undefined;
  const published = !!publishedUserItem;
  if (publishedUserItem?.event.run_id && recentSubmission.current && !recentSubmission.current.runId) {
    recentSubmission.current.runId = publishedUserItem.event.run_id;
    if (!runWaitAnchors.current.has(publishedUserItem.event.run_id)) {
      runWaitAnchors.current.set(publishedUserItem.event.run_id, recentSubmission.current.submittedAt);
    }
  }
  const settled = pendingMessage?.runId && pendingMessage.runId===runId && !active &&
    ["failed","interrupted","cancelled","stopped","error","stuck","paused","unknown","completed","success"].includes(runStatus??"");
  const hasPendingBubble = !!pendingMessage && !published && !settled;
  // 只有「立即打断重审 / 步边界调整」属于运行中插话；「排队下一轮 (queued)」留在当前轮次末尾静候，不打断原光学眼。
  const isPendingInterjection =
    hasPendingBubble && (pendingMessage.mode === "interrupt_now" || pendingMessage.mode === "steer");
  useLayoutEffect(()=>{
    if (pendingMessage && conversationId && (settled || (pendingMessage.runId || pendingMessage.followupId) && published)) {
      if (pendingMessage.followupId && published) {
        trackFollowup(conversationId, pendingMessage.followupId, false);
      }
      onMessageSettled?.(conversationId,pendingMessage.id);
    }
  },[pendingMessage,conversationId,published,settled,onMessageSettled]);
  const handleFollowupRunId = useCallback(
    (followupId: string, nextRunId: string) => {
      if (conversationId && pendingMessage && pendingMessage.followupId === followupId && pendingMessage.runId !== nextRunId) {
        onMessageSettled?.(conversationId, pendingMessage.id, nextRunId, followupId);
      }
    },
    [conversationId, pendingMessage, onMessageSettled],
  );
  const handleReleasePendingFollowup = useCallback(
    (followupId: string) => {
      if (conversationId && pendingMessage && pendingMessage.followupId === followupId) {
        onMessageSettled?.(conversationId, pendingMessage.id);
      }
    },
    [conversationId, pendingMessage, onMessageSettled],
  );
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
  function renderItem(
    item: ConversationItem,
    detailsVisible = true,
    itemOptions?: { suppressProgressThought?: boolean; insideDrawer?: boolean },
  ) {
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
    const interruptedDraft =
      item.kind === "message" &&
      ((!item.streaming &&
        (e.act === "agent_message_chunk" ||
          (!active && e.run_id === runId && ["paused", "failed", "interrupted", "cancelled", "stopped"].includes(runStatus ?? "")))) ||
        (isPendingInterjection && inActiveRun));
    const nativeRevealing = !reducedMotion && !interruptedDraft && isNative(item) && isLive(item) &&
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
    const isToolPrelude = e.toolPrelude === true || e.toolPreludeFallback === true;
    const canStartChat = item.kind === "message" && item.role !== "user" &&
      !isLiveMessage && !isToolPrelude;
    const canForkHere = canStartChat && !!onForkAt && typeof e.sourceOffset === "number";
    // 流式输出或打字机补播尚未落定时不提前挂时间戳与操作栏，避免半句话下面悬着时间戳与 token。
    const showMessageMeta = !isToolPrelude && !isLiveMessage && !revealing &&
      ((item.role !== "user" && typeof e.t === "string") || canStartChat || action);
    const isLiveThoughtCore = running && !!item.thoughtOnly;
    const thoughtBaseLabel = item.thoughtOnly && item.text === "梳理当前步骤"
      ? t("思考详情")
      : item.thoughtOnly && isUiMessage(item.text)
        ? t(item.text)
        : item.text;
    const thoughtTitleAttr = item.thoughtOnly
      ? extractThoughtHeadline(item.explanation, { live: running, maxChars: 64 }) || thoughtBaseLabel
      : "";
    const shellCmd = e.tool === "run_project_shell" ? formatShellCommandLabel(item) : "";
    const resolvedTitle = e.act==="tool_prepare" ? t("正在准备工具 · {tool}", {tool: t(toolTitle(String(e.tool || "")) as Parameters<UiTranslator>[0])}) :
      (e.act==="background_wait" || isProviderNotice) && isUiMessage(item.text) ? t(item.text) :
      item.thoughtOnly ? thoughtTitleAttr :
      shellCmd ? t("运行命令：{cmd}", { cmd: shellCmd }) :
      typeof e.tool === "string" && titleText(item.text)===progressTitles.get(activityStep(item))
        ? t(toolTitle(e.tool) as Parameters<UiTranslator>[0]) : item.text;
    return <article key={item.id} data-conversation-item-id={item.id} data-role={item.role} data-history-run={e.run_id} data-history-offset={e.sourceOffset}
      data-tool-prelude={e.toolPrelude===true||undefined}
      data-generated-tool-prelude={e.toolPreludeFallback===true||undefined}
      data-activity-kind={e.tool==="download_project_file"?"download":e.tool==="run_project_shell"?"command":undefined}
      data-live-step={isLive(item)||undefined}
      data-live-thought-core={isLiveThoughtCore||undefined}
      data-role-summary={item.roleSummary||undefined} aria-label={streaming ? t("正在生成") : undefined} className={`conversation-item ${item.kind}`}>
      {item.kind === "activity" ? <CallDetails open={open} running={running} logTail={!item.thoughtOnly && !!action}
        leading={isLiveThoughtCore
          ? <ModotThinkingEye size="lg" mode="thinking" />
          : item.thoughtOnly
            ? <UiIcon name="sparkles" size="sm" className="step-thought-icon" />
            : e.tool === "run_project_shell"
              ? <UiIcon name="terminal" size="sm" className="step-command-icon" />
              : undefined}
        title={resolvedTitle}
        titleContent={item.thoughtOnly
          ? <ThoughtHeadlineLabel baseLabel={thoughtBaseLabel} explanation={item.explanation} running={running} prefix={running ? t("正在思考") : undefined} />
          : undefined}
        summaryExtra={isLiveThoughtCore && !open && !minimalMode && item.explanation
          ? <LiveThoughtTicker explanation={item.explanation} enabled={true} />
          : undefined}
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
        setDisclosure(item.id,next,!itemOptions?.insideDrawer);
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
        {item.role==='user'?(() => {
          const isLastUserTurn = !hasPendingBubble && item.id === lastUserItemId && parentEvent(e);
          const canRewindHere = isLastUserTurn && !!onRewindLastTurn;
          const canEditResendHere = isLastUserTurn && !!onEditResendLastTurn;
          const isEditingThis = canEditResendHere && editingState?.itemId === item.id;
          const hasUserText = !!item.text.trim();
          const hasUserAttachments = !!e.attachments?.length;
          return <div className="msg user" data-editing={isEditingThis ? "true" : undefined}>
          <span className="sr-only">{label}</span>
          {(() => {
            const relayed = e.relayedFrom as RelayedFrom | undefined;
            if (!relayed?.conversationId || !relayed.title) return null;
            const isRelay = relayed.mode === "relay";
            const suffix = t(isRelay ? "发来" : "发起");
            return (
              <div className="relayed-origin-banner">
                <UiIcon name={relayed.mode === "fork" ? "branch" : "compose"} size="sm" />
                <span>{t(isRelay ? "由 Modot 从" : "由 Modot 交接自")}</span>
                <button
                  type="button"
                  className="relayed-origin-link"
                  onClick={() => onOpenConversation?.(relayed.conversationId)}
                  title={relayed.title}
                >
                  {relayed.title}
                </button>
                {relayed.projectName && <span className="relayed-origin-project">{relayed.projectName}</span>}
                {suffix && <span>{suffix}</span>}
              </div>
            );
          })()}
          {isEditingThis ? (
            <>
              {conversationId && hasUserAttachments && (
                <MessageAttachments conversationId={conversationId} items={e.attachments!} localPreviews={localPreviews} />
              )}
              <UserMessageInlineEditor
                initialText={item.text}
                running={!!active}
                busy={!!editingState.busy || !!rewinding}
                error={editingState.error}
                hasAttachments={hasUserAttachments}
                onCancel={() => {
                  restoreEditFocusRef.current = { itemId: item.id, mode: "cancel" };
                  setEditingState(null);
                }}
                onSubmit={async nextText => {
                  setEditingState({ itemId: item.id, busy: true, error: "" });
                  try {
                    const res = await onEditResendLastTurn!(nextText, {
                      expectedRunId: e.run_id ?? undefined,
                      fallbackText: item.text,
                    });
                    if (res?.ok) {
                      restoreEditFocusRef.current = { itemId: item.id, mode: "submit" };
                      setEditingState(null);
                    } else {
                      setEditingState({
                        itemId: item.id,
                        busy: false,
                        error: res?.error || t("撤回失败"),
                      });
                    }
                  } catch (err) {
                    setEditingState({
                      itemId: item.id,
                      busy: false,
                      error: err instanceof Error ? err.message : String(err),
                    });
                  }
                }}
              />
            </>
          ) : (
            <>
              <UserMessageBody
                text={item.text}
                conversationId={conversationId}
                attachments={e.attachments}
                localPreviews={localPreviews}
                collapsible={!!(e.relayedFrom as RelayedFrom | undefined)?.conversationId}
                reducedMotion={reducedMotion||preferences.interfaceMode==="minimal"}
                expelAt={(() => {
                  if (!parentEvent(e) || typeof e.at !== "number") return undefined;
                  if (choreography?.phase === "expelling" && typeof choreography.expelledAt === "number" &&
                    item.text === choreography.text && e.at * 1000 >= choreography.submittedAt - 1000) {
                    return choreography.expelledAt;
                  }
                  for (const rec of expelledBubbleAnchors.current.values()) {
                    if (item.text === rec.text && e.at * 1000 >= rec.submittedAt - 1000 &&
                      Date.now() - rec.expelledAt < EXPEL_TOTAL_MS) {
                      return rec.expelledAt;
                    }
                  }
                  return undefined;
                })()}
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
              {(hasUserText || canEditResendHere || canRewindHere) && (
                <div
                  className="user-message-actions"
                  data-active={canRewindHere && rewinding ? "true" : undefined}
                >
                  {hasUserText && (
                    <CopyActionButton
                      text={item.text}
                      label={t("复制")}
                      toastTitle={t("已复制消息内容")}
                      toastId={`copy-user:${item.id}`}
                      className="user-msg-action-btn"
                    />
                  )}
                  {canEditResendHere && (
                    <button
                      type="button"
                      className="user-msg-action-btn"
                      data-edit-resend-trigger={item.id}
                      disabled={!!rewinding}
                      title={t("编辑这条消息并重新发送")}
                      aria-label={t("编辑重发")}
                      onClick={() => setEditingState({ itemId: item.id, busy: false, error: "" })}
                    >
                      <UiIcon name="edit" size="sm" />
                      <span>{t("编辑重发")}</span>
                    </button>
                  )}
                  {canRewindHere && (
                    <button
                      type="button"
                      className="user-msg-action-btn user-msg-rewind-btn"
                      disabled={!!rewinding}
                      data-busy={rewinding ? "true" : undefined}
                      title={t("撤回最后一条消息并回填到输入框")}
                      aria-label={t(rewinding ? (active ? "正在停止并撤回…" : "正在撤回…") : "撤回")}
                      onClick={() =>
                        void onRewindLastTurn!({
                          expectedRunId: e.run_id ?? undefined,
                          fallbackText: item.text,
                        })
                      }
                    >
                      <UiIcon name="undo" size="sm" />
                      <span>{t(rewinding ? (active ? "正在停止并撤回…" : "正在撤回…") : "撤回")}</span>
                    </button>
                  )}
                </div>
              )}
            </>
          )}
        </div>;
        })(): item.kind === "error" ? (() => {
          const errInfo = classifyTimelineError(e, item.text);
          const cleanDetail = item.text.replace(/^ProviderError:\s*/, "").trim();
          const errModel = typeof e.modelName === "string" && e.modelName
            ? e.modelName
            : typeof e.model === "string" && e.model
              ? e.model
              : (e.run_id ? modelByRun.get(e.run_id) || "" : "");
          return (
            <div className="conversation-error-card" data-tone={errInfo.tone} role="alert">
              <div className="conversation-error-head">
                <span className="conversation-error-title">
                  <UiIcon name="alert" size="sm" />
                  <span>{t(errInfo.title)}</span>
                </span>
                <span className="conversation-error-meta">
                  {errModel && <span className="conversation-error-model">{errModel}</span>}
                  {typeof e.t === "string" && <span className="ts">{e.t}</span>}
                  {e.run_id && tokenAnchorByRun.get(e.run_id) === item.id && (() => {
                    const runUsage = usageByRun.get(e.run_id);
                    if (!runUsage || runUsage.grandTotalTokens <= 0) return null;
                    return (
                      <span
                        className="conversation-message-tokens"
                        data-run-tokens={runUsage.grandTotalTokens}
                        title={formatRunUsageTooltip(runUsage)}
                      >
                        {formatCompactTokens(runUsage.grandTotalTokens)} tokens
                      </span>
                    );
                  })()}
                </span>
              </div>
              <p className="conversation-error-hint">{t(errInfo.hint)}</p>
              {e.act === "context_blocked" && e.inputBudget ? (
                <InputBudgetDetails budget={e.inputBudget} />
              ) : cleanDetail ? (
                <div className="conversation-error-detail-wrap">
                  <pre className="conversation-error-detail">{cleanDetail}</pre>
                  <div className="conversation-error-detail-actions">
                    <CopyActionButton
                      text={cleanDetail}
                      label={t("复制报错")}
                      toastTitle={t("已复制报错详情")}
                      toastId={`copy-error:${item.id}`}
                      className="conversation-error-copy-btn"
                    />
                  </div>
                </div>
              ) : null}
            </div>
          );
        })() :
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
        {item.kind !== "error" && item.role !== "user" && e.run_id && tokenAnchorByRun.get(e.run_id) === item.id && (
          <RunPublishedArtifacts runId={e.run_id} items={publishedArtifactsByRun.get(e.run_id) ?? []} replyText={item.text} />
        )}
        {item.kind !== "error" && showMessageMeta && (
          <div className="conversation-message-meta-row">
            <div className="conversation-message-footer">
              {item.role !== "user" && typeof e.t === "string" && <span className="ts">{e.t}</span>}
              {item.role !== "user" && e.run_id && tokenAnchorByRun.get(e.run_id) === item.id && (() => {
                const runUsage = usageByRun.get(e.run_id);
                if (!runUsage || runUsage.grandTotalTokens <= 0) return null;
                return (
                  <span
                    className="conversation-message-tokens"
                    data-run-tokens={runUsage.grandTotalTokens}
                    title={formatRunUsageTooltip(runUsage)}
                  >
                    {formatCompactTokens(runUsage.grandTotalTokens)} tokens
                    {runUsage.subtaskTokens > 0 ? " (含子任务)" : ""}
                  </span>
                );
              })()}
              {item.role !== "user" && (() => {
                const replyModel = (typeof e.model === "string" && e.model.trim())
                  || (e.run_id ? modelByRun.get(e.run_id) : "");
                return replyModel ? <span className="conversation-message-model">{replyModel}</span> : null;
              })()}
            </div>
            {(canStartChat || action) && <div className="conversation-message-side">
              {canStartChat && item.text.trim() && (
                <>
                  <CopyActionButton
                    text={item.text}
                    label={t("复制 Markdown")}
                    toastTitle={t("已复制 Markdown 原文")}
                    toastId={`copy-markdown:${item.id}`}
                    icon="copy"
                    className="message-side-copy-btn"
                  />
                  <CopyActionButton
                    text={() => markdownToPlainText(item.text)}
                    label={t("复制纯文本")}
                    toastTitle={t("已复制纯文本")}
                    toastId={`copy-plain:${item.id}`}
                    icon="plain-text"
                    className="message-side-copy-btn"
                  />
                </>
              )}
              {canForkHere && <button type="button" disabled={forkBusy}
                title={t("从此处分支，沿用到此处的问答和分叉时的工作进度")} aria-label={t("从此处分支")}
                onClick={() => onForkAt(e.sourceOffset!)}><UiIcon name="branch" size="sm"/></button>}
              {canStartChat && <button type="button" title={t("引用到新会话（仅带入这段回复）")} aria-label={t("用这段回复开新会话")}
                onClick={() => onDiscuss(item.text)}><UiIcon name="compose" size="sm"/></button>}
              {action && <CallIcon label={t("查看这一步的证据")} icon="search" activate={() => onEvidence(action,e.run_id??undefined)}/>}
            </div>}
          </div>
        )}
        {!itemOptions?.suppressProgressThought && look.think!=="hide" && item.progressThought?.explanation && <StepDisclosure
          className="progress-thought" open={disclosureOpen(item.progressThought.id, look.think==="expand")}
          onOpen={value=>setDisclosure(item.progressThought!.id,value,!itemOptions?.insideDrawer)}
          summary={<summary aria-expanded={disclosureOpen(item.progressThought.id, look.think==="expand")}>
            <UiIcon name="sparkles" size="sm" className="step-thought-icon" />
            <ThoughtHeadlineLabel baseLabel={t("思考详情")} explanation={item.progressThought.explanation} running={false} />
          </summary>}>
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
  const conversationCardAnchors = new Map<string,string>();
  const preInterjectionSegmentKeys = new Set<string>();
  let seenLaterUserMessage = false;
  for (let i=segments.length-1;i>=0;i--) {
    const segment=segments[i];
    const firstItem = segment.groups[0].items[0];
    const event = firstItem.event;
    if (!segment.scope) {
      if (firstItem.role === "user" && parentEvent(event)) seenLaterUserMessage = true;
      continue;
    }
    if (laterScopes.has(segment.scope)) segment.key += ":"+segments[i+1].groups[0].items[0].id;
    laterScopes.add(segment.scope);
    const run = event.run_id;
    if (run && segment.role === "executor" && parentEvent(event)) {
      if (seenLaterUserMessage && run === activeRunId) preInterjectionSegmentKeys.add(segment.key);
      if (subtasksByRun.has(run) && !subtaskAnchors.has(run))
        subtaskAnchors.set(run, segment.key);
      if (conversationCardsByRun.has(run) && !conversationCardAnchors.has(run))
        conversationCardAnchors.set(run, segment.key);
    }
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
  const modelByRun = useMemo(() => {
    const map = new Map<string, string>();
    for (const ev of events) {
      if (!ev.run_id || !parentEvent(ev)) continue;
      if (ev.act === "say" && typeof ev.model === "string" && ev.model.trim()) {
        map.set(ev.run_id, ev.model.trim());
      } else if (ev.act === "llm" && typeof ev.model === "string" && ev.model.trim()) {
        map.set(ev.run_id, ev.model.trim());
      } else if (ev.act === "model_request_sent" && typeof ev.modelName === "string" && ev.modelName.trim() && !map.has(ev.run_id)) {
        map.set(ev.run_id, ev.modelName.trim());
      } else if (ev.act === "provider_recovery" && typeof ev.modelName === "string" && ev.modelName.trim() && !map.has(ev.run_id)) {
        map.set(ev.run_id, ev.modelName.trim());
      }
    }
    return map;
  }, [events]);
  const completedEndSeq = useMemo(() => {
    let latest = 0;
    for (const ev of events) {
      if (ev.act === "end" && parentEvent(ev) && typeof ev.seq === "number" && ev.seq > latest) {
        latest = ev.seq;
      }
    }
    return latest;
  }, [events]);
  const runUsageQuery = useQuery<{ byRun?: Record<string, unknown> }>({
    queryKey: ["session-usage-breakdown", conversationId, completedEndSeq],
    enabled: !!conversationId,
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    placeholderData: (previous, query) =>
      query?.queryKey[1] === conversationId ? previous : undefined,
    queryFn: () =>
      api<{ byRun?: Record<string, unknown> }>(
        `/api/v2/conversations/threads/${queryString(conversationId!)}/usage`,
      ),
  });
  const usageByRun = useMemo(() => {
    const map = new Map<string, RunTokenUsage>();
    // 1. 先按当前已加载的 llm 事件实时聚合（兼容旧历史与进行中的轮次）
    for (const ev of events) {
      if (!ev.run_id || !parentEvent(ev) || ev.act !== "llm") continue;
      const pinRaw = ev.prompt_tokens;
      const poutRaw = ev.completion_tokens;
      const hitRaw = ev.prompt_cache_hit_tokens;
      const totRaw = ev.total_tokens;
      const hasAny =
        (pinRaw !== undefined && pinRaw !== null) ||
        (poutRaw !== undefined && poutRaw !== null) ||
        (totRaw !== undefined && totRaw !== null);
      const pi = typeof pinRaw === "number" && Number.isFinite(pinRaw) ? Math.max(0, Math.floor(pinRaw)) : 0;
      const co = typeof poutRaw === "number" && Number.isFinite(poutRaw) ? Math.max(0, Math.floor(poutRaw)) : 0;
      const hit = typeof hitRaw === "number" && Number.isFinite(hitRaw) ? Math.max(0, Math.floor(hitRaw)) : 0;
      const totParsed =
        typeof totRaw === "number" && Number.isFinite(totRaw) ? Math.max(0, Math.floor(totRaw)) : pi + co;
      const tot = Math.max(totParsed, pi + co);
      const reas = Math.max(0, tot - (pi + co));
      const reported = hasAny && !(pi === 0 && co === 0 && tot === 0);
      const slot = map.get(ev.run_id) ?? {
        calls: 0,
        promptTokens: 0,
        completionTokens: 0,
        reasoningTokens: 0,
        cacheHitTokens: 0,
        totalTokens: 0,
        missingUsageCalls: 0,
        subtaskCount: 0,
        subtaskCalls: 0,
        subtaskPromptTokens: 0,
        subtaskCompletionTokens: 0,
        subtaskReasoningTokens: 0,
        subtaskCacheHitTokens: 0,
        subtaskTokens: 0,
        subtaskMissingUsageCalls: 0,
        grandTotalTokens: 0,
      };
      slot.calls += 1;
      if (!reported) {
        slot.missingUsageCalls += 1;
      } else {
        slot.promptTokens += pi;
        slot.completionTokens += co;
        slot.reasoningTokens += reas;
        slot.cacheHitTokens += hit;
        slot.totalTokens += tot;
        slot.grandTotalTokens = slot.totalTokens + slot.subtaskTokens;
      }
      map.set(ev.run_id, slot);
    }
    // 2. 用 end 事件落盘的 runUsage 覆盖（新轮次结束即刻精确到位，含子任务）
    for (const ev of events) {
      if (!ev.run_id || !parentEvent(ev) || ev.act !== "end") continue;
      const persisted = normalizeRunUsage(ev.runUsage);
      if (persisted) map.set(ev.run_id, persisted);
    }
    // 3. 用服务端全量按轮统计补齐早期分页外轮次及异步结束的子任务
    const serverByRun = runUsageQuery.data?.byRun;
    if (serverByRun && typeof serverByRun === "object") {
      for (const [rid, raw] of Object.entries(serverByRun)) {
        const parsed = normalizeRunUsage(raw);
        if (!parsed) continue;
        const prev = map.get(rid);
        if (!prev || parsed.grandTotalTokens >= prev.grandTotalTokens || parsed.subtaskCalls > prev.subtaskCalls) {
          map.set(rid, parsed);
        }
      }
    }
    return map;
  }, [events, runUsageQuery.data]);
  const publishedArtifactsByRun = useMemo(() => {
    const metaByAction = new Map<string, { title?: string; format?: string }>();
    const map = new Map<string, RunPublishedArtifactHint[]>();
    const seenByRun = new Map<string, Set<string>>();
    for (const ev of events) {
      if (!ev.run_id || !parentEvent(ev)) continue;
      if (ev.tool !== "publish_artifact") continue;
      const aid = typeof ev.action_id === "string" ? ev.action_id : "";
      if (aid && ev.args && typeof ev.args === "object") {
        const args = ev.args as Record<string, unknown>;
        const title = typeof args.title === "string" && args.title.trim() ? args.title.trim() : undefined;
        const format = typeof args.format === "string" && args.format.trim() ? args.format.trim() : undefined;
        if (title || format) metaByAction.set(aid, { title, format });
      }
      if (ev.act === "action" && ev.state === "completed") {
        const impact = ev.impact && typeof ev.impact === "object" ? (ev.impact as Record<string, unknown>) : undefined;
        const ver = impact?.version && typeof impact.version === "object"
          ? (impact.version as Record<string, unknown>)
          : undefined;
        const versionId = typeof ver?.id === "string" ? ver.id.trim() : "";
        if (!versionId) continue;
        let seen = seenByRun.get(ev.run_id);
        if (!seen) {
          seen = new Set();
          seenByRun.set(ev.run_id, seen);
        }
        if (seen.has(versionId)) continue;
        seen.add(versionId);
        const meta = aid ? metaByAction.get(aid) : undefined;
        const list = map.get(ev.run_id) ?? [];
        list.push({ versionId, title: meta?.title, format: meta?.format });
        map.set(ev.run_id, list);
      }
    }
    return map;
  }, [events]);
  const tokenAnchorByRun = useMemo(() => {
    const replyAnchor = new Map<string, string>();
    const errorAnchor = new Map<string, string>();
    for (const item of visible) {
      const ev = item.event;
      if (!ev.run_id || !parentEvent(ev)) continue;
      const inAct = !!active && ev.run_id === runId;
      if (
        item.kind === "message" &&
        item.role !== "user" &&
        !(item.streaming && inAct) &&
        ev.toolPrelude !== true &&
        ev.toolPreludeFallback !== true &&
        ev.act !== "video_generation_result"
      ) {
        replyAnchor.set(ev.run_id, item.id);
      } else if (item.kind === "error") {
        errorAnchor.set(ev.run_id, item.id);
      }
    }
    const merged = new Map<string, string>(errorAnchor);
    for (const [rid, id] of replyAnchor) merged.set(rid, id);
    return merged;
  }, [visible, active, runId]);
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
  // 仅当同名目标列表仍是当前最新未推进的桌面步骤（后面没有新的桌面观测/操作、正式答复或用户新消息）时才允许点选，
  // 一旦模型已自行继续或本轮已结束，历史卡片立即收起交互按钮，杜绝误触重发指令。
  const actionableDesktopPickerGroupId = useMemo(() => {
    let candidateId: string | undefined;
    for (let i = groups.length - 1; i >= 0; i--) {
      const g = groups[i];
      const hasUserOrFinalReply = g.items.some(
        item =>
          item.role === "user" ||
          (item.kind === "message" &&
            !item.streaming &&
            !item.thoughtOnly &&
            item.event.toolPrelude !== true &&
            item.event.toolPreludeFallback !== true &&
            item.event.act !== "video_generation_result" &&
            item.event.act !== "ask_human" &&
            item.event.act !== "needs_human"),
      );
      if (hasUserOrFinalReply) return undefined;
      const hasFollowupDesktopAction = g.items.some(
        item =>
          item.kind === "activity" &&
          typeof item.event.tool === "string" &&
          item.event.tool.startsWith("desktop_") &&
          item.event.tool !== "desktop_list_targets",
      );
      if (hasFollowupDesktopAction) return undefined;
      const hasAmbiguous = g.items.some(item => {
        const meta = item.event.desktopMeta as { ambiguousTargets?: unknown[] } | undefined;
        return Array.isArray(meta?.ambiguousTargets) && meta.ambiguousTargets.length > 1;
      });
      if (hasAmbiguous) {
        const firstRun = g.items[0]?.event.run_id;
        const isCurrentActiveRun = !!active && firstRun === runId;
        const isWaitingOnHuman =
          !active && (awaitingQuestion || runStatus === "needs_human" || runStatus === "paused");
        if (isCurrentActiveRun || isWaitingOnHuman) {
          candidateId = g.id;
        }
        return candidateId;
      }
    }
    return candidateId;
  }, [groups, active, runId, awaitingQuestion, runStatus]);
  function renderGroup(
    group: StepGroup,
    detailsVisible = true,
    withCard = true,
    groupOptions?: { foldedProgressThoughtOwners?: ReadonlySet<string>; insideDrawer?: boolean },
  ) {
    const first = group.items[0];
    const card=withCard?renderCard(group):null;
    const itemOpts = (item: ConversationItem) => ({
      suppressProgressThought: !!groupOptions?.foldedProgressThoughtOwners?.has(item.id),
      insideDrawer: groupOptions?.insideDrawer,
    });
    if (isPureDesktopBatch(group.items)) {
      return <Fragment key={group.id}>
        <DesktopReceiptCard
          items={group.items}
          conversationId={conversationId}
          active={!!active && first.event.run_id === runId}
          pickerActionable={!groupOptions?.insideDrawer && group.id === actionableDesktopPickerGroupId}
          targetTitles={desktopTitlesByTarget}
          renderThought={item => renderItem(item, detailsVisible, itemOpts(item))}
          onEvidence={onEvidence}
          onSendReply={onSendReply}
        />
        {card}
      </Fragment>;
    }
    if (!group.batch) return <Fragment key={first.id}>{renderItem(first,detailsVisible,itemOpts(first))}{card}</Fragment>;
    const calls=group.items.filter(item=>item.kind==="activity");
    if (calls.length<=1) {
      const only = calls[0] ?? first;
      return <Fragment key={group.id}>{renderItem(only,detailsVisible,itemOpts(only))}{card}</Fragment>;
    }
    const open = openBatches.has(group.id);
    const summary = batchSummary(calls, !!active && first.event.run_id === runId,t);
    const batchInfo = summarizeToolBatch(calls, t);
    const count = t("{n} 步", {n:calls.length});
    const block=<StepDisclosure className="tool-activity-group tool-step-batch" key={group.id} open={open} live={isLive(first)}
      onOpen={expanded=>{
        setOpenBatches(old=>{const next=new Set(old); if(expanded)next.add(group.id);else next.delete(group.id);return next;});
        if (!groupOptions?.insideDrawer || !expanded) {
          setPinnedTopIds(old => {
            const has = old.has(group.id);
            if (expanded && !groupOptions?.insideDrawer && !has) return new Set(old).add(group.id);
            if (!expanded && has) { const next = new Set(old); next.delete(group.id); return next; }
            return old;
          });
        }
      }}
      summary={<summary aria-expanded={open} data-tool-category={batchInfo.category} data-conversation-item-id={group.id+":summary"} data-history-run={first.event.run_id} data-history-offset={first.event.sourceOffset}><span><UiIcon name={batchInfo.icon} size="sm"/><span className="conversation-step-label" data-running={!!summary.running&&!open||undefined}>{batchInfo.title}</span>
        {batchInfo.targetPreview && <span className="step-target-preview">{batchInfo.targetPreview}</span>}
        {count && <span className="tool-batch-status">{" · "}{count}</span>}
        {summary.statuses.map(status => <span key={status.label} className="tool-batch-status" data-tone={status.tone}>{" · "}{status.label}</span>)}
      </span></summary>}>
      {present=><ol>{calls.map(item => <li key={item.id}>
        {renderItem(item, detailsVisible && present, { insideDrawer: groupOptions?.insideDrawer })}
      </li>)}</ol>}
    </StepDisclosure>;
    return <Fragment key={group.id}>{block}{card}</Fragment>;
  }
  function renderGroupList(
    groupList: StepGroup[],
    detailsVisible = true,
    withCard = true,
    options?: { compactActive?: boolean },
  ) {
    const activeStagePartition = options?.compactActive
      ? partitionActiveStageTrail(groupList, {
          maxVisibleActions: 2,
          expandAllThoughts: look.think === "expand",
          keepOpenIds: pinnedTopIds,
          actionablePickerGroupId: actionableDesktopPickerGroupId,
        })
      : null;
    const entries = activeStagePartition
      ? activeStagePartition.entries
      : partitionExplorationTrail(groupList, {
          allowThoughtFold: look.think !== "expand",
          keepRecent: 3,
          minFoldCount: 2,
        });
    const foldedProgressThoughtOwners = activeStagePartition?.foldedProgressThoughtOwners;
    return entries.map(entry => {
      if (entry.kind === "group") {
        return renderGroup(entry.group, detailsVisible, withCard, { foldedProgressThoughtOwners });
      }
      const cluster = summarizeExplorationCluster(entry.groups, t, {
        showStepCountTitle: options?.compactActive === true,
      });
      const readingInner = entry.groups.some(
        group => openBatches.has(group.id) || group.items.some(item => disclosureOpen(item.id, false)),
      );
      const open = openExplorations.has(entry.id) || readingInner;
      const first = entry.groups[0].items[0];
      return <Fragment key={entry.id}>
        <StepDisclosure
          className="exploration-trail-group"
          open={open}
          onOpen={expanded => {
            setOpenExplorations(old => {
              const next = new Set(old);
              if (expanded) next.add(entry.id);
              else next.delete(entry.id);
              return next;
            });
          }}
          summary={
            <summary
              aria-expanded={open}
              data-exploration-trail
              data-conversation-item-id={entry.id}
              data-history-run={first.event.run_id}
              data-history-offset={first.event.sourceOffset}
            >
              <span>
                <UiIcon name="overview" size="sm" />
                <span>{cluster.title}</span>
                {cluster.targetPreview && <span className="step-target-preview">{cluster.targetPreview}</span>}
                {cluster.meta && <span className="tool-batch-status">{" · "}{cluster.meta}</span>}
              </span>
            </summary>
          }
        >
          {present => (
            <div className="exploration-trail-body">
              {present
                ? entry.groups.map(group => renderGroup(group, detailsVisible && present, false, { insideDrawer: true }))
                : entry.groups.flatMap(group =>
                    group.items
                      .filter(item => item.kind === "activity")
                      .map(item => (
                        <span
                          hidden
                          key={item.id}
                          data-conversation-item-id={item.id}
                          data-event-card={item.event.eventCard || undefined}
                        />
                      )),
                  )}
            </div>
          )}
        </StepDisclosure>
        {withCard && entry.groups.map(renderCard)}
      </Fragment>;
    });
  }
  // 单轮任务总折叠器（风格 A：`已执行 26 秒 >` / `执行过程 >` / `插话前步骤 >`），以一轮任务为单位收拢该轮思考、工具与过渡说明。
  function renderProcess(steps: StepGroup[], id: string, run: string | null | undefined, duration?: string, shouldFoldOnMount = false, customHeading?: string) {
    const cleanSteps = steps.filter(group => !isTransientToolPrepareGroup(group));
    if (!cleanSteps.length) return null;
    const readingStep = cleanSteps.some(group => openBatches.has(group.id) || group.items.some(item => disclosureOpen(item.id, false)));
    const open = disclosureOpen(id, look.think === "expand" || readingStep);
    const actionItems = cleanSteps.flatMap(group => group.items).filter(item =>
      item.kind === "activity" && item.event.act === "action");
    const succeeded = actionItems.filter(item =>
      item.event.state === "completed" || item.event.state === "done" || item.event.state === "success").length;
    const failed = actionItems.filter(item =>
      item.event.state === "failed" && item.event.checkState !== "cancelled").length;
    const heading = customHeading ?? (duration ? t("已执行 {duration}", { duration }) : t("执行过程"));
    return <Fragment key={id}><StepDisclosure className="conversation-process" open={open} foldOnMount={shouldFoldOnMount}
        onOpen={value => setDisclosure(id, value)} summary={<summary aria-expanded={open} data-conversation-item-id={id} data-history-run={run ?? undefined} data-history-offset={cleanSteps[0].items[0].event.sourceOffset}>
          <span className="conversation-process-heading">{heading}</span>
          {succeeded > 0 && <span className="tool-batch-status" data-tone="completed">· {t("{n} 步成功", { n: succeeded })}</span>}
          {failed > 0 && <span className="tool-batch-status" data-tone="failed">· {t("{n} 步失败", { n: failed })}</span>}
          <UiIcon name="chevron-right" size="sm" className="conversation-process-chevron" />
        </summary>}>
        {present => <div className="conversation-process-steps">{present ? renderGroupList(cleanSteps, true, false) :
          cleanSteps.flatMap(group => group.items.filter(item => item.kind === "activity").map(item =>
            <span hidden key={item.id} data-conversation-item-id={item.id} data-event-card={item.event.eventCard || undefined}/>))}</div>}
      </StepDisclosure>{cleanSteps.map(renderCard)}</Fragment>;
  }
  function renderProcessRows(
    stepGroups: StepGroup[],
    options: { processKey: string; run?: string | null; duration?: string; foldOnMount: boolean; heading?: string },
  ) {
    // 单轮任务内，正式总结正文前的思考、工具调用、图片/搜索卡与阶段性过渡说明统一收拢到本轮总折叠器；
    // 待审批、交互式桌面操作、运行中命令及非过渡正文保持外露。
    const blocks: { steps: StepGroup[]; following?: StepGroup }[] = [];
    let steps: StepGroup[] = [];
    for (const group of stepGroups) {
      const canFold = !hasInteractiveDesktopCard(group.items) && group.items.every(item =>
        (item.kind === "activity" || item.event.toolPrelude === true || item.event.toolPreludeFallback === true) &&
        item.event.state !== "waiting_approval" &&
        !(item.event.tool === "run_project_shell" && item.event.backgroundPending === true && item.event.state === "running"));
      if (canFold) steps.push(group);
      else {
        blocks.push({ steps, following: group });
        steps = [];
      }
    }
    if (steps.length) blocks.push({ steps });
    const foldedBlocks = blocks.filter(block => block.steps.length);
    const lastSteps = foldedBlocks.at(-1);
    const duration = foldedBlocks.length === 1 ? options.duration : undefined;
    const rows: ReactNode[] = [];
    for (const block of blocks) {
      if (block.steps.length) {
        const id = block === lastSteps ? options.processKey : options.processKey + ":" + block.following!.id;
        rows.push(renderProcess(block.steps, id, options.run, duration, options.foldOnMount, options.heading));
      }
      if (block.following) rows.push(renderGroup(block.following));
    }
    return rows;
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
    const processKey = segment.key+":process";
    const foldOnComplete = !!run && run === runId && lastActiveRun.current === run && !foldedRuns.current.has(run);
    let rows;
    if (process) {
      const {start,reply,end} = process;
      const steps = [...segment.groups.slice(start,reply),...segment.groups.slice(reply+1,end)];
      const replyAt = segment.groups[reply]?.items[0]?.event.at;
      const duration = run
        ? processDuration(starts.get(run), ends.get(run), t, workingEndAt.current.get(run) ?? (typeof replyAt === "number" ? replyAt : undefined))
        : undefined;
      rows = [
        ...segment.groups.slice(0,start).map(group=>renderGroup(group)),
        ...renderProcessRows(steps, { processKey, run, duration, foldOnMount: foldOnComplete }),
        renderGroup(segment.groups[reply]),
        ...segment.groups.slice(end).map(group=>renderGroup(group)),
      ];
    } else if (run && segment.role==="executor" && parentEvent(first.event) && !(active && (!runId || run===runId)) && run!==activeRunId && !waitingRuns.has(run)) {
      // The final say/end can be outside the reading window. Fold known
      // execution steps in place without treating the slice as a successful run.
      // 若此前已在插话瞬间原地折成「插话前步骤」，旧轮 end:paused 落盘时沿用同一键与已折态，绝不弹开再重折。
      const wasInterjectionFolded = interjectionFoldedIds.current.has(first.id);
      rows = renderProcessRows(segment.groups, {
        processKey: wasInterjectionFolded ? first.id + ":interjection-process" : processKey,
        run,
        duration: undefined,
        foldOnMount: wasInterjectionFolded ? false : foldOnComplete,
        heading: wasInterjectionFolded ? t("插话前步骤") : undefined,
      });
    } else if (run && segment.role === "executor" && parentEvent(first.event) && run === activeRunId) {
      // 上滑进入历史切片（historyBefore != 0）或运行中穿插其他片段时，正在执行的轮次仍保持统一收揽舞台，绝不退化回松散旧样式。
      const segGroups = segment.groups;
      const hasWorking = segGroups.some(isStageWorkingGroup);
      const belongs = (group: StepGroup) =>
        isStageWorkingGroup(group) || (hasWorking && isProvisionalStageMessage(group));
      let tailStart = segGroups.length;
      while (tailStart > 0 && !belongs(segGroups[tailStart - 1])) tailStart--;
      let stageStart = tailStart;
      while (stageStart > 0 && belongs(segGroups[stageStart - 1])) stageStart--;
      const before = segGroups.slice(0, stageStart);
      const inStage = segGroups
        .slice(stageStart, tailStart)
        .filter(group => !isOrphanGeneratedFallback(group) && !isTransientToolPrepareGroup(group));
      const after = segGroups.slice(tailStart);
      const sliceHasFormalReply = after.some(group =>
        group.items.some(
          item =>
            item.kind === "message" &&
            item.event.toolPrelude !== true &&
            !(hasWorking && isProvisionalPreludeMessage(item)),
        ),
      );
      const isPreInterjectionSlice = preInterjectionSegmentKeys.has(segment.key);
      rows = [
        ...renderGroupList(before),
        ...(inStage.length > 0
          ? sliceHasFormalReply
            ? renderProcessRows(inStage, { processKey, run, duration: undefined, foldOnMount: false })
            : isPreInterjectionSlice
              ? renderProcessRows(inStage, {
                  processKey: first.id + ":interjection-process",
                  run,
                  duration: undefined,
                  foldOnMount: !interjectionFoldedIds.current.has(first.id),
                  heading: t("插话前步骤"),
                })
            : [
                <section
                  key={segment.key + ":active-slice-stage"}
                  className="modot-run-stage"
                  data-modot-run-stage
                  data-has-trail
                >
                  <div className="modot-run-stage-trail">
                    {renderGroupList(inStage, true, true, { compactActive: true })}
                  </div>
                </section>,
              ]
          : []),
        ...renderGroupList(after),
      ];
    } else rows = renderGroupList(segment.groups);
    // A child's status belongs to the dispatching round and stays outside the foldout.
    const delegated = run && subtaskAnchors.get(run) === segment.key ? subtasksByRun.get(run) : undefined;
    const crossCards = run && conversationCardAnchors.get(run) === segment.key ? conversationCardsByRun.get(run) : undefined;
    // Keep the original receipt mounted when the completed run folds its tool steps.
    const expelledAtForSeg =
      segment.role === "executor" && parentEvent(first.event)
        ? (choreography?.phase === "expelling" && choreography.preFirstItemId === first.id
            ? choreography.expelledAt
            : expelledStepAnchors.current.get(first.id))
        : undefined;
    const activeExpelledAt =
      typeof expelledAtForSeg === "number" && Date.now() - expelledAtForSeg < EXPEL_STEPS_MS
        ? expelledAtForSeg
        : undefined;
    return <ExpelledStepsSlot key={segment.key} className="role-rail" railRole={segment.role}
      expelledAt={activeExpelledAt} reducedMotion={minimalMode}>
      {segment.role==="executor" && parentEvent(first.event) && conversationId
        ? <ReplyFileContext conversationId={conversationId} run={run||""} revision={scope.error?undefined:scope.data?.revision}>{rows}</ReplyFileContext>
        : rows}
      {importRecovery && segment.groups.some(ownsImportRecovery) && importRecovery.panel}
      {delegated && onSubtask && <ConversationSubtasks tasks={delegated} onOpen={onSubtask}/>}
      {crossCards && onOpenConversation && <CrossConversationCards cards={crossCards} conversations={conversations} onOpen={onOpenConversation}/>}
    </ExpelledStepsSlot>;
  }
  // 活跃轮次内全部中间活动（含查看图片/网页搜索/联网/桌面操作/待审批卡片与过渡说明）均统一收拢在单一容器内，
  // 绝不被图片卡或桌面卡劈成上下两段、把前序步骤甩出容器外。
  const isStageWorkingGroup = (group: StepGroup) =>
    group.items.every(item => {
      const e = item.event;
      if (item.kind === "error") return false;
      if (item.kind === "message") {
        return e.toolPrelude === true || e.toolPreludeFallback === true;
      }
      return item.kind === "activity";
    });
  const isOrphanGeneratedFallback = (group: StepGroup) =>
    group.items.every(item => item.kind === "message" && item.event.toolPreludeFallback === true);
  // `tool_prepare` 已由底部常驻 MOSS 活体锚点实时承载，不在上方轨迹里多塞一条旋即消失的瞬态行导致跳动。
  const isTransientToolPrepareGroup = (group: StepGroup) =>
    group.items.every(item => item.kind === "activity" && item.event.act === "tool_prepare");
  const isProvisionalStageMessage = (group: StepGroup) =>
    group.items.length === 1 && isProvisionalPreludeMessage(group.items[0]);

  // 当 history 轮询比 conversations.runtime.active 先一步收到新轮次的 user 事件时，
  // 用已落盘但尚未 end 的新 runId 桥接活跃态，杜绝光学眼在「暂态气泡交接 -> 新轮 active 同步」的 500ms 缝隙里提前溶出。
  const [bridgeExpiryTick, setBridgeExpiryTick] = useState(0);
  void bridgeExpiryTick;
  const recentPublishedRunId = recentSubmission.current?.runId;
  const recentSubmittedAt = recentSubmission.current?.submittedAt;
  const bridgedStartingRunId =
    !(!!active && !!runId && !outcomes.has(runId)) &&
    !!recentPublishedRunId &&
    !outcomes.has(recentPublishedRunId) &&
    Date.now() - (recentSubmittedAt ?? 0) < 45_000 &&
    visible.some(item => item.event.run_id === recentPublishedRunId && parentEvent(item.event))
      ? recentPublishedRunId
      : undefined;
  useEffect(() => {
    if (!bridgedStartingRunId || recentSubmittedAt === undefined) return;
    const remaining = 45_000 - (Date.now() - recentSubmittedAt);
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => setBridgeExpiryTick(n => n + 1), remaining + 50);
    return () => window.clearTimeout(timer);
  }, [bridgedStartingRunId, recentSubmittedAt]);
  const effectiveActive = !!active || !!bridgedStartingRunId;
  const effectiveRunId = (!!active && !!runId && !outcomes.has(runId)) ? runId : (bridgedStartingRunId ?? runId);
  const isActiveRun = effectiveActive && !!effectiveRunId && !outcomes.has(effectiveRunId);
  const suppressPreloadStage = !!historyLoading && !pendingMessage && !submitting;
  if (isActiveRun && effectiveRunId && !runWaitAnchors.current.has(effectiveRunId)) {
    const startedAtSec = starts.get(effectiveRunId)?.at;
    if (typeof startedAtSec === "number" && Number.isFinite(startedAtSec)) {
      runWaitAnchors.current.set(effectiveRunId, Math.round(startedAtSec * 1000));
    }
  }
  const lastSegment = segments.at(-1);
  const activeExecutorSegment =
    isActiveRun &&
    lastSegment &&
    lastSegment.role === "executor" &&
    parentEvent(lastSegment.groups[0].items[0].event) &&
    lastSegment.groups[0].items[0].event.run_id === effectiveRunId
      ? lastSegment
      : undefined;

  let beforeStageGroups: StepGroup[] = [];
  let stageGroups: StepGroup[] = [];
  let afterStageGroups: StepGroup[] = [];
  let liveThoughtItem: ConversationItem | undefined;
  let hasPriorWorkingSteps = false;

  if (activeExecutorSegment) {
    const segGroups = activeExecutorSegment.groups;
    hasPriorWorkingSteps = segGroups.some(isStageWorkingGroup);
    const belongsInStage = (group: StepGroup) =>
      isStageWorkingGroup(group) || (hasPriorWorkingSteps && isProvisionalStageMessage(group));
    let tailStart = segGroups.length;
    while (tailStart > 0 && !belongsInStage(segGroups[tailStart - 1])) tailStart--;
    let stageStart = tailStart;
    while (stageStart > 0 && belongsInStage(segGroups[stageStart - 1])) stageStart--;
    beforeStageGroups = segGroups.slice(0, stageStart);
    const rawStage = segGroups.slice(stageStart, tailStart);
    afterStageGroups = segGroups.slice(tailStart);

    // 若末尾是正在流式生成的思考条，直接升格进底部唯一常驻的 MOSS 活体锚点，不在上方轨迹重复渲染；
    // 一旦用户插话进入吞入/消化/排出，该思考条立即并入轨迹随前置步骤一并收拢排出。
    if (look.think !== "hide" && latestThought && rawStage.length > 0 && !isPendingInterjection && !choreography) {
      const lastGroup = rawStage[rawStage.length - 1];
      if (lastGroup.items.length === 1 && lastGroup.items[0].thoughtOnly && lastGroup.items[0].id === latestThought) {
        liveThoughtItem = lastGroup.items[0];
        stageGroups = rawStage.slice(0, -1);
      } else {
        stageGroups = rawStage;
      }
    } else {
      stageGroups = rawStage;
    }
    // 剔除挂在命令前、不含工具调用的孤立生成过渡句以及已由底部锚点承接的瞬态 tool_prepare 行，避免高度反复跳动。
    stageGroups = stageGroups.filter(
      group => !isOrphanGeneratedFallback(group) && !isTransientToolPrepareGroup(group),
    );
  }

  const recentPendingRun =
    !!submitting &&
    !!recentSubmission.current?.runId &&
    !outcomes.has(recentSubmission.current.runId);
  const activeRunItems = useMemo(
    () => (isActiveRun ? visible.filter(item => item.event.run_id === effectiveRunId && parentEvent(item.event)) : []),
    [isActiveRun, effectiveRunId, visible],
  );
  const isFormalReplyMessage = (item: ConversationItem) =>
    item.kind === "message" &&
    item.role !== "user" &&
    item.event.toolPrelude !== true &&
    item.event.toolPreludeFallback !== true &&
    item.event.act !== "ask_human" &&
    item.event.act !== "needs_human" &&
    item.event.act !== "video_generation_result" &&
    !(item.streaming && hasPriorWorkingSteps && isProvisionalPreludeMessage(item));
  // 覆盖「流式吐出正式正文」到「say 定稿但 end 尚未落盘」的完整区间，
  // 避免 say 落定瞬间 item.streaming 变 false 后重新卡出已该退场的 MOSS 光学眼与过程展开。
  const hasFormalTailReply = afterStageGroups.some(group => group.items.some(isFormalReplyMessage));
  // 正式总结性正文刚吐出时，立即把本轮前置思考流与工具步骤收进单一总折叠器，不再等整轮结束后才二次塌陷。
  const foldStageIntoProcess =
    !!activeExecutorSegment &&
    hasFormalTailReply &&
    !awaitingApproval &&
    !awaitingQuestion &&
    stageGroups.length > 0;

  if (foldStageIntoProcess && runId && !workingEndAt.current.has(runId)) {
    const firstReplyAt = afterStageGroups[0]?.items[0]?.event.at;
    workingEndAt.current.set(
      runId,
      typeof firstReplyAt === "number" && Number.isFinite(firstReplyAt) ? firstReplyAt : Date.now() / 1000,
    );
  }
  useLayoutEffect(() => {
    if (!isActiveRun || !runId) return;
    if (foldStageIntoProcess) {
      foldedRuns.current.add(runId);
    } else if (!hasFormalTailReply) {
      foldedRuns.current.delete(runId);
      workingEndAt.current.delete(runId);
    }
  }, [isActiveRun, runId, foldStageIntoProcess, hasFormalTailReply]);

  const waitingState = suppressPreloadStage
    ? null
    : deriveWaitingState({
        events,
        items: visible,
        active: effectiveActive,
        runId: effectiveRunId,
        runStatus: bridgedStartingRunId ? "running" : runStatus,
        hasOutcome: !!effectiveRunId && outcomes.has(effectiveRunId),
        awaitingApproval,
        awaitingQuestion,
        pendingSubmittedAt: pendingMessage?.submittedAt ?? (recentPendingRun ? recentSubmission.current?.submittedAt : undefined),
        pendingActive: (!!pendingMessage && !settled) || recentPendingRun,
        anchorStartedAt: (effectiveRunId ? runWaitAnchors.current.get(effectiveRunId) : undefined) ?? pendingMessage?.submittedAt ?? (recentPendingRun ? recentSubmission.current?.submittedAt : undefined),
      });
  const liveCoreActivity = useMemo(() => {
    if (!isActiveRun || awaitingApproval || awaitingQuestion || waitingState || liveThoughtItem || hasFormalTailReply) {
      return null;
    }
    return deriveLiveCoreActivity(activeRunItems, t, runWaitAnchors.current.get(effectiveRunId!), {
      holdProvisionalPrelude: hasPriorWorkingSteps,
    });
  }, [isActiveRun, awaitingApproval, awaitingQuestion, waitingState, liveThoughtItem, hasFormalTailReply, activeRunItems, t, effectiveRunId, hasPriorWorkingSteps]);

  // 运行中且尚未吐出正式总结正文时，用户插话直接插在前序步骤与光学眼锚点之间，避免暂态气泡在底部闪现后再瞬移到上方。
  const pendingInterjectsStage =
    isPendingInterjection && !!activeExecutorSegment && !hasFormalTailReply;
  // 运行中且正式正文已经流出时，把旧正文段直接归入 leadingSegments，让插话气泡与光学眼稳稳落在旧正文下方，
  // 杜绝停止/衔接阶段光学眼重新挂载到长正文上方导致阅读位置偏移。
  const pendingInterjectsAfterReply =
    isPendingInterjection && !!activeExecutorSegment && hasFormalTailReply;
  const isMidRunInterjectionAtTail =
    isActiveRun &&
    !!lastSegment &&
    !lastSegment.role &&
    lastSegment.groups[0]?.items[0]?.role === "user" &&
    parentEvent(lastSegment.groups[0].items[0].event) &&
    lastSegment.groups[0].items[0].event.run_id === effectiveRunId &&
    segments.some(
      seg =>
        seg !== lastSegment &&
        seg.role === "executor" &&
        parentEvent(seg.groups[0].items[0].event) &&
        seg.groups[0].items[0].event.run_id === effectiveRunId,
    );
  // 跨轮插话刚切到新 run、尚未产出首个思考/工具前，继续保持柔和的「已收到插话」响应文案衔接。
  const isPostInterjectionNewRunAtTail = (() => {
    if (!isActiveRun || !!activeExecutorSegment || !lastSegment || !!lastSegment.role) return false;
    const userItem = lastSegment.groups[0]?.items[0];
    if (!userItem || userItem.role !== "user" || !parentEvent(userItem.event) || userItem.event.run_id !== effectiveRunId) {
      return false;
    }
    const recent = recentSubmission.current;
    if (!recent || (recent.mode !== "interrupt_now" && recent.mode !== "steer")) return false;
    return (
      recent.runId === effectiveRunId ||
      (userItem.text === recent.text &&
        typeof userItem.event.at === "number" &&
        userItem.event.at * 1000 >= recent.submittedAt - 15_000)
    );
  })();
  // 统一所有运行中插话（等待/思考/工具/正文流式阶段）进入同一套三拍活体编排：
  // 吞入（ingesting 320ms）→ 消化（digesting 380ms）→ 排出旧段与插话（expelling 385ms）。
  const canStartChoreography =
    !minimalMode &&
    isPendingInterjection &&
    !!pendingMessage &&
    isActiveRun &&
    !awaitingApproval &&
    !awaitingQuestion &&
    !startedChoreographies.current.has(pendingMessage.id);

  useLayoutEffect(() => {
    if (!canStartChoreography || !pendingMessage) return;
    const token = pendingMessage.id;
    startedChoreographies.current.add(token);
    // 若用户当前停留在上方阅读历史（未贴底），跳过编排以绝对锁定阅读位置。
    const feedEl = document.querySelector<HTMLElement>("#feed");
    if (feedEl && feedEl.scrollHeight - feedEl.clientHeight - feedEl.scrollTop > 160) return;
    const mode = pendingMessage.mode === "steer" ? "steer" : "interrupt_now";
    // 仅在尚未吐出正式正文时把前置步骤收拢并从光学眼排出；已流出的正文留在上方可读，插话气泡在正文下方被光学眼吞入消化并浮出。
    const preFirstItemId = !hasFormalTailReply ? activeExecutorSegment?.groups[0]?.items[0]?.id : undefined;
    clearChoreographyTimers();
    setChoreography({
      token,
      phase: "ingesting",
      text: pendingMessage.text,
      mode,
      submittedAt: pendingMessage.submittedAt,
      originRunId: effectiveRunId,
      preFirstItemId,
    });
    const t1 = window.setTimeout(() => {
      setChoreography(curr => (curr?.token === token ? { ...curr, phase: "digesting" } : curr));
    }, INGEST_BEAT_MS);
    const t2 = window.setTimeout(() => {
      const now = Date.now();
      if (preFirstItemId) expelledStepAnchors.current.set(preFirstItemId, now);
      expelledBubbleAnchors.current.set(token, { text: pendingMessage.text, submittedAt: pendingMessage.submittedAt, expelledAt: now });
      setChoreography(curr => (curr?.token === token ? { ...curr, phase: "expelling", expelledAt: now } : curr));
    }, INGEST_BEAT_MS + DIGEST_BEAT_MS);
    const t3 = window.setTimeout(() => {
      setChoreography(curr => (curr?.token === token ? null : curr));
    }, INGEST_BEAT_MS + DIGEST_BEAT_MS + EXPEL_TOTAL_MS);
    choreographyTimers.current = [t1, t2, t3];
  }, [canStartChoreography, pendingMessage, hasFormalTailReply, activeExecutorSegment, effectiveRunId, clearChoreographyTimers]);

  // 若新轮已提前产出正式答复，或插话请求失败被撤回输入栏，立即结束编排不拖延展示。
  useEffect(() => {
    if (!choreography) return;
    const newRunHasReply =
      hasFormalTailReply && !!effectiveRunId && effectiveRunId !== choreography.originRunId;
    const hasPublishedChoreoUser = visible.some(
      item =>
        item.role === "user" &&
        parentEvent(item.event) &&
        item.text === choreography.text &&
        typeof item.event.at === "number" &&
        item.event.at * 1000 >= choreography.submittedAt - 1000,
    );
    const pendingStillOwned = pendingMessage?.id === choreography.token;
    if (newRunHasReply || (!pendingStillOwned && !hasPublishedChoreoUser && !bridgedStartingRunId)) {
      clearChoreographyTimers();
      setChoreography(null);
    }
  }, [choreography, hasFormalTailReply, effectiveRunId, visible, pendingMessage?.id, bridgedStartingRunId, clearChoreographyTimers]);

  const choreoPhase = choreography?.phase;
  const isIngesting = choreoPhase === "ingesting";
  const isDigesting = choreoPhase === "digesting";
  const isHoldingInEye = isIngesting || isDigesting || canStartChoreography;
  const isExpelling = choreoPhase === "expelling";

  const justInterjected =
    !!choreography || isPendingInterjection || isMidRunInterjectionAtTail || isPostInterjectionNewRunAtTail;
  // 走三拍编排时，把舞台向下让位脉冲对齐到「排出拍（expelling）」——正好在旧步骤与插话气泡从光学眼上方吐出的那一拍触发。
  const interjectionToken = (() => {
    if (canStartChoreography) return null;
    if (choreography) {
      return isExpelling ? `expel:${choreography.token}` : null;
    }
    if (pendingInterjectsStage && pendingMessage) {
      return startedChoreographies.current.has(pendingMessage.id) ? null : `pending:${pendingMessage.id}`;
    }
    if (isPendingInterjection && pendingMessage) {
      return startedChoreographies.current.has(pendingMessage.id) ? null : `pending:${pendingMessage.id}`;
    }
    if (isMidRunInterjectionAtTail && lastSegment) {
      const userItem = lastSegment.groups[0].items[0];
      const recent = recentSubmission.current;
      if (
        recent &&
        (seenInterjectionTokens.current.has(`pending:${recent.id}`) ||
          seenInterjectionTokens.current.has(`expel:${recent.id}`)) &&
        (recent.runId === userItem.event.run_id ||
          (userItem.text === recent.text &&
            typeof userItem.event.at === "number" &&
            userItem.event.at * 1000 >= recent.submittedAt - 15_000))
      ) {
        return seenInterjectionTokens.current.has(`expel:${recent.id}`)
          ? `expel:${recent.id}`
          : `pending:${recent.id}`;
      }
      return `seg:${userItem.id}`;
    }
    return null;
  })();
  if (interjectionToken && !seenInterjectionTokens.current.has(interjectionToken)) {
    seenInterjectionTokens.current.add(interjectionToken);
    interjectionSeqRef.current += 1;
  }
  const interjectionSeq = interjectionSeqRef.current;

  // 仅在吞入拍把旧步骤留给光学眼吸收；进入消化拍即刻原位收拢成单行「插话前步骤 >」，绝不抽空文档流制造半屏黑洞。
  const isIngestPhase = isIngesting || canStartChoreography;
  const foldStageForInterjection =
    !isIngestPhase &&
    (pendingInterjectsStage ||
      ((isDigesting || isExpelling) &&
        !!activeExecutorSegment &&
        activeExecutorSegment.groups[0]?.items[0]?.id === choreography?.preFirstItemId)) &&
    !awaitingApproval &&
    !awaitingQuestion &&
    stageGroups.length > 0;
  const foldedPreInterjectionKey = (() => {
    const ids: string[] = [];
    for (const seg of segments) {
      if (!preInterjectionSegmentKeys.has(seg.key)) continue;
      const first = seg.groups[0]?.items[0];
      if (!first || seg.role !== "executor" || !parentEvent(first.event) || first.event.run_id !== activeRunId) continue;
      if (seg.groups.some(isStageWorkingGroup)) ids.push(first.id);
    }
    if ((foldStageForInterjection || isExpelling) && activeExecutorSegment) {
      const firstId = activeExecutorSegment.groups[0]?.items[0]?.id;
      if (firstId) ids.push(firstId);
    }
    return ids.join("\0");
  })();
  useLayoutEffect(() => {
    if (!foldedPreInterjectionKey) return;
    for (const id of foldedPreInterjectionKey.split("\0")) {
      if (id) interjectionFoldedIds.current.add(id);
    }
  }, [foldedPreInterjectionKey]);

  const digestSnippet = choreography
    ? (
        choreography.text.replace(/\s+/g, " ").trim() ||
        pendingMessage?.attachments?.[0]?.name ||
        pendingMessage?.localFiles?.[0]?.file.name ||
        ""
      ).slice(0, 48)
    : "";

  // 锁定每条思考的首次起始时间与兜底衔接锚点，杜绝流式 chunk 更新 `event.at` 把秒数反复归零，
  // 或兜底态误用整轮起始时间突然蹦出「41 秒」。
  const thoughtStartAnchorsRef = useRef(new Map<string, number>());
  const bridgeAnchorRef = useRef<{ runKey: string; startedAt: number } | null>(null);
  const lastSubstantiveAnchorRef = useRef<{
    runId: string;
    frozenActivity: { eyeMode: SmoothStageExitSnapshot["eyeMode"]; title: string; ticker?: string; startedAt: number };
    heldAt: number;
  } | null>(null);
  const [, setBridgeTick] = useState(0);

  let isFallbackBridgeAnchor = false;
  const rawLiveAnchor: LiveAnchorMode | null = (() => {
    if (suppressPreloadStage) return null;
    // 吞入拍与消化拍：光学眼始终留在舞台，吞入插话并在核心内做清晰消化反馈，绝不消失或跳切。
    if (isIngestPhase && (choreography || pendingMessage)) {
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title: t("正在接收插话…"),
          startedAt: choreography?.submittedAt ?? pendingMessage?.submittedAt ?? Date.now(),
        },
      };
    }
    if (isDigesting && choreography) {
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title: choreography.mode === "steer" ? t("正在消化插话，本步后调整…") : t("正在消化插话…"),
          ticker: digestSnippet ? `「${digestSnippet}」` : undefined,
          startedAt: choreography.submittedAt,
        },
      };
    }
    if (waitingState && waitingState.phase === "stopping" && (!hasFormalTailReply || pendingInterjectsAfterReply)) {
      return {
        kind: "waiting",
        waiting: justInterjected ? { ...waitingState, interjected: true } : waitingState,
      };
    }
    // 用户刚在活跃阶段（思考/工具阶段或正式正文流式输出阶段）插话时，光学眼切入沉稳的「已收到插话」响应态。
    if ((pendingInterjectsStage || pendingInterjectsAfterReply) && !awaitingApproval && !awaitingQuestion) {
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title:
            pendingMessage?.mode === "steer"
              ? t("已收到插话，当前步骤完成后立即调整…")
              : t("已收到插话，正在结合调整…"),
          startedAt: pendingMessage?.submittedAt ?? Date.now(),
        },
      };
    }
    if (liveThoughtItem && !awaitingApproval && !awaitingQuestion && !hasFormalTailReply) {
      const thought = liveThoughtItem;
      const open = detailOpen(thought);
      const legacyRevealing = thought.id === headId;
      const text = candidate(thought);
      const nativeRevealing = !reducedMotion && isNative(thought) && isLive(thought) &&
        !!text && !isAlreadyShown(thought, text);
      const revealing = legacyRevealing || nativeRevealing;
      const settle = revealing && (!thought.pendingExplanation && !thought.streaming || legacyRevealing && barrier < items.length - 1);
      const onRevealed = legacyRevealing
        ? finish
        : nativeRevealing && text
          ? () => rememberRevealed(thought.id, text, itemAlias(thought))
          : undefined;
      const baseLabel = thought.text === "梳理当前步骤"
        ? t("思考详情")
        : isUiMessage(thought.text)
          ? t(thought.text)
          : thought.text;
      const titleAttr = extractThoughtHeadline(thought.explanation, { live: true, maxChars: 64 }) || baseLabel;
      let startedAt = thoughtStartAnchorsRef.current.get(thought.id);
      if (startedAt === undefined) {
        startedAt = typeof thought.event.at === "number"
          ? Math.round(thought.event.at * 1000)
          : Date.now();
        thoughtStartAnchorsRef.current.set(thought.id, startedAt);
        while (thoughtStartAnchorsRef.current.size > 64) {
          const oldest = thoughtStartAnchorsRef.current.keys().next().value;
          if (oldest !== undefined) thoughtStartAnchorsRef.current.delete(oldest);
          else break;
        }
      }
      return {
        kind: "thought",
        item: thought,
        baseLabel,
        titleAttr,
        open,
        startedAt,
        onToggle: next => {
          if (next === open) return;
          setDisclosure(thought.id, next, true);
          if (thought.explanation) rememberRevealed(thought.id, thought.explanation, itemAlias(thought));
        },
        renderBody: showThought =>
          showThought && thought.explanation && look.think !== "hide" ? (
            <ThoughtBlock
              text={thought.explanation}
              revealing={revealing}
              streaming={!!thought.pendingExplanation}
              settle={settle}
              onRevealed={onRevealed}
            />
          ) : null,
      };
    }
    if (waitingState && (!hasFormalTailReply || pendingInterjectsAfterReply)) {
      return {
        kind: "waiting",
        waiting: justInterjected ? { ...waitingState, interjected: true } : waitingState,
      };
    }
    if (liveCoreActivity) return { kind: "activity", activity: liveCoreActivity };
    // 只要本轮仍在活跃运行且尚未进入最终正式正文/审批/提问，底部 MOSS 锚点永不断档或消失。
    if (isActiveRun && !awaitingApproval && !awaitingQuestion && !hasFormalTailReply) {
      isFallbackBridgeAnchor = true;
      const bridgeKey = `${effectiveRunId || ""}:bridge`;
      if (!bridgeAnchorRef.current || bridgeAnchorRef.current.runKey !== bridgeKey) {
        bridgeAnchorRef.current = { runKey: bridgeKey, startedAt: Date.now() };
      }
      return {
        kind: "activity",
        activity: {
          eyeMode: "thinking",
          title: justInterjected
            ? t("已收到插话，正在结合调整…")
            : look.think === "hide"
              ? t("正在执行本轮任务…")
              : t("正在衔接下一步操作…"),
          startedAt: bridgeAnchorRef.current.startedAt,
        },
      };
    }
    return null;
  })();

  if (!isFallbackBridgeAnchor) {
    bridgeAnchorRef.current = null;
  }

  // 对毫秒级瞬态过渡态（衔接下一步 / 步骤已完成 / 正在准备工具）做 480ms 防抖保持，
  // 彻底消除 1 秒内连闪 4 次文案与退场前 1 帧突然闪成「正在衔接下一步操作…」的问题。
  const toolPreparePrefix = t("正在准备工具 · {tool}", { tool: "" });
  const isTransientBridge =
    !!rawLiveAnchor &&
    (isFallbackBridgeAnchor ||
      (rawLiveAnchor.kind === "waiting" && rawLiveAnchor.waiting.phase === "continuing") ||
      (rawLiveAnchor.kind === "activity" &&
        (rawLiveAnchor.activity.title === t("正在衔接下一步操作…") ||
          rawLiveAnchor.activity.title === t("正在准备工具参数…") ||
          rawLiveAnchor.activity.title.startsWith(toolPreparePrefix))));

  if (rawLiveAnchor && !isTransientBridge) {
    const frozenActivity =
      rawLiveAnchor.kind === "thought"
        ? {
            eyeMode: "thinking" as const,
            title: t("正在思考"),
            ticker:
              extractThoughtHeadline(rawLiveAnchor.item.explanation, { live: true, maxChars: 72 }) ||
              rawLiveAnchor.titleAttr ||
              t("正在整理思路…"),
            startedAt: rawLiveAnchor.startedAt,
          }
        : rawLiveAnchor.kind === "waiting"
          ? {
              eyeMode: (rawLiveAnchor.waiting.phase === "stopping" ? "recovery" : "waiting") as SmoothStageExitSnapshot["eyeMode"],
              title: formatWaitingPrimaryCopy(rawLiveAnchor.waiting, t),
              ticker:
                isSlowWaitingPhase(rawLiveAnchor.waiting.phase) &&
                Math.max(0, Math.floor((Date.now() - rawLiveAnchor.waiting.startedAt) / 1000)) >= 6
                  ? formatWaitingSlowHint(rawLiveAnchor.waiting.phase, t)
                  : t("正在等待模型返回下一步…"),
              startedAt: rawLiveAnchor.waiting.startedAt,
            }
          : {
              eyeMode: rawLiveAnchor.activity.eyeMode,
              title: rawLiveAnchor.activity.title,
              ticker: rawLiveAnchor.activity.ticker,
              startedAt: rawLiveAnchor.activity.startedAt,
            };
    lastSubstantiveAnchorRef.current = {
      runId: effectiveRunId || "",
      frozenActivity,
      heldAt: Date.now(),
    };
  } else if (!rawLiveAnchor && !isActiveRun) {
    lastSubstantiveAnchorRef.current = null;
  }

  const heldSubstantive =
    isTransientBridge &&
    lastSubstantiveAnchorRef.current &&
    lastSubstantiveAnchorRef.current.runId === (effectiveRunId || "")
      ? lastSubstantiveAnchorRef.current
      : null;
  const bridgeHoldRemainingMs = heldSubstantive
    ? Math.max(0, heldSubstantive.heldAt + TRANSIENT_BRIDGE_HOLD_MS - Date.now())
    : 0;
  const holdingTransientBridge = bridgeHoldRemainingMs > 0;

  useEffect(() => {
    if (!holdingTransientBridge) return;
    const id = window.setTimeout(() => setBridgeTick(n => n + 1), bridgeHoldRemainingMs + 20);
    return () => window.clearTimeout(id);
  }, [holdingTransientBridge, bridgeHoldRemainingMs, heldSubstantive?.heldAt]);

  const liveAnchor: LiveAnchorMode | null =
    holdingTransientBridge && heldSubstantive
      ? { kind: "activity", activity: heldSubstantive.frozenActivity }
      : rawLiveAnchor;

  const wrapActiveReplyFiles = (content: ReactNode) =>
    conversationId && runId ? (
      <ReplyFileContext conversationId={conversationId} run={runId} revision={scope.error ? undefined : scope.data?.revision}>
        {content}
      </ReplyFileContext>
    ) : (
      content
    );
  const activeDelegated =
    activeExecutorSegment && runId && subtaskAnchors.get(runId) === activeExecutorSegment.key
      ? subtasksByRun.get(runId)
      : undefined;
  const activeCrossCards =
    activeExecutorSegment && runId && conversationCardAnchors.get(runId) === activeExecutorSegment.key
      ? conversationCardsByRun.get(runId)
      : undefined;
  const activeImportRecovery =
    activeExecutorSegment && importRecovery && activeExecutorSegment.groups.some(ownsImportRecovery)
      ? importRecovery.panel
      : null;
  const hasStageTrail =
    !isDigesting &&
    !foldStageIntoProcess &&
    !foldStageForInterjection &&
    !pendingInterjectsAfterReply &&
    stageGroups.length > 0;
  const isResumedRun = !!mountedRunId.current && effectiveRunId === mountedRunId.current;
  // 新一轮请求发出时，先等用户气泡完成离地并落地（340ms + 60ms 呼吸），再柔和浮现光学眼，避免气泡还在飞光学眼就抢先出来。
  const freshTurnSubmittedAt =
    !minimalMode &&
    !reducedMotion &&
    !choreography &&
    !isPendingInterjection &&
    !hasStageTrail &&
    !isResumedRun
      ? (pendingMessage?.submittedAt ??
         (recentSubmission.current &&
          recentSubmission.current.mode !== "interrupt_now" &&
          recentSubmission.current.mode !== "steer" &&
          Date.now() - recentSubmission.current.submittedAt < 1200
           ? recentSubmission.current.submittedAt
           : undefined))
      : undefined;
  const [, setEntranceTick] = useState(0);
  const stageEntranceRemainingMs =
    typeof freshTurnSubmittedAt === "number"
      ? Math.max(0, freshTurnSubmittedAt + STAGE_ENTRANCE_DELAY_MS - Date.now())
      : 0;
  const stageEntranceHeld = stageEntranceRemainingMs > 0;
  useEffect(() => {
    if (!stageEntranceHeld) return;
    const id = window.setTimeout(() => setEntranceTick(n => n + 1), stageEntranceRemainingMs + 16);
    return () => window.clearTimeout(id);
  }, [stageEntranceHeld, stageEntranceRemainingMs, freshTurnSubmittedAt]);

  const showActiveStage = !stageEntranceHeld && (hasStageTrail || liveAnchor !== null);
  const activeProcessDuration =
    foldStageIntoProcess && runId
      ? formatDurationSeconds(starts.get(runId)?.at, workingEndAt.current.get(runId), t)
      : undefined;

  const lastSegmentRun = lastSegment?.groups[0]?.items[0]?.event.run_id;
  // 光学眼退场衔接门禁：当活体舞台从可见切为退场溶出时，同步暂缓正式正文挂载，
  // 等光学眼彻底消散（onExitComplete）后再让正文柔和浮现并流式输出，杜绝残影与正文重叠抢戏。
  const stageLifecycleKey = effectiveRunId || lastSegmentRun || "";
  const lastShownStageKeyRef = useRef<string>("");
  const stageExitDoneKeyRef = useRef<string>("");
  const [, setStageExitEpoch] = useState(0);
  if (showActiveStage && stageLifecycleKey) {
    lastShownStageKeyRef.current = stageLifecycleKey;
    if (stageExitDoneKeyRef.current === stageLifecycleKey) {
      stageExitDoneKeyRef.current = "";
    }
  }
  const stageHoldingReply =
    !minimalMode &&
    !reducedMotion &&
    !showActiveStage &&
    !stageEntranceHeld &&
    !!stageLifecycleKey &&
    lastShownStageKeyRef.current === stageLifecycleKey &&
    stageExitDoneKeyRef.current !== stageLifecycleKey;
  const handleStageExitComplete = useCallback(() => {
    const key = lastShownStageKeyRef.current;
    if (!key || stageExitDoneKeyRef.current === key) return;
    stageExitDoneKeyRef.current = key;
    setStageExitEpoch(n => n + 1);
  }, []);
  useEffect(() => {
    if (!stageHoldingReply) return;
    const id = window.setTimeout(handleStageExitComplete, STAGE_EXIT_FALLBACK_MS);
    return () => window.clearTimeout(id);
  }, [stageHoldingReply, handleStageExitComplete]);

  // 活跃轮次中模型/外部 CLI 吐出阶段性说明正文后若停顿 >= 1.8s 尚未落盘结束（如正在构思下一批工具参数或收尾），
  // 在正文下方自然接回光学眼，避免长达数十秒出现「只剩闪烁光标、光学眼消失」的空窗期。
  let tailReplyTextLen = 0;
  let tailReplyStreaming = false;
  if (isActiveRun && hasFormalTailReply) {
    for (const group of afterStageGroups) {
      for (const item of group.items) {
        if (isFormalReplyMessage(item)) {
          tailReplyTextLen += item.text?.length ?? 0;
          if (item.streaming) tailReplyStreaming = true;
        }
      }
    }
  }
  const canShowTailPausedEye =
    isActiveRun &&
    hasFormalTailReply &&
    !showActiveStage &&
    !stageHoldingReply &&
    !awaitingApproval &&
    !awaitingQuestion &&
    !pendingInterjectsAfterReply &&
    !choreography &&
    !suppressPreloadStage;
  const tailProseActivityRef = useRef<{ runId: string; len: number; at: number } | null>(null);
  const [, setTailPauseTick] = useState(0);
  if (canShowTailPausedEye) {
    const runKey = effectiveRunId || "";
    const prev = tailProseActivityRef.current;
    if (!prev || prev.runId !== runKey || prev.len !== tailReplyTextLen) {
      tailProseActivityRef.current = { runId: runKey, len: tailReplyTextLen, at: Date.now() };
    }
  } else {
    tailProseActivityRef.current = null;
  }
  const tailProsePauseRemainingMs =
    canShowTailPausedEye && tailProseActivityRef.current
      ? Math.max(0, tailProseActivityRef.current.at + TAIL_PROSE_PAUSE_EYE_DELAY_MS - Date.now())
      : 0;
  useEffect(() => {
    if (!canShowTailPausedEye || tailProsePauseRemainingMs <= 0) return;
    const id = window.setTimeout(() => setTailPauseTick(n => n + 1), tailProsePauseRemainingMs + 24);
    return () => window.clearTimeout(id);
  }, [canShowTailPausedEye, tailProsePauseRemainingMs, tailReplyTextLen, effectiveRunId]);
  const showTailPausedEye = canShowTailPausedEye && tailProsePauseRemainingMs === 0;
  const tailPausedAnchor: LiveAnchorMode | null = showTailPausedEye
    ? {
        kind: "activity",
        activity: {
          eyeMode: tailReplyStreaming ? "thinking" : "waiting",
          title: tailReplyStreaming ? t("正在构思下一步操作…") : t("正在同步并收尾本轮结果…"),
          ticker: tailReplyStreaming
            ? t("正在等待模型继续输出或发起工具调用…")
            : t("正在整理工作区变更与轮次记录…"),
          startedAt: tailProseActivityRef.current?.at ?? Date.now(),
        },
      }
    : null;

  // 保留活跃舞台在插话跨轮瞬间最近一次有效 token 计数，避免新轮首次回报前 22px 行高突然塌掉再弹起。
  const lastLiveUsageRef = useRef<{ convId: string; usage: RunTokenUsage } | null>(null);
  if (!showActiveStage && !stageHoldingReply && !showTailPausedEye) {
    lastLiveUsageRef.current = null;
  } else if (lastLiveUsageRef.current && lastLiveUsageRef.current.convId !== (conversationId || "")) {
    lastLiveUsageRef.current = null;
  }
  const currentRunUsage = (effectiveRunId || activeRunId) ? usageByRun.get((effectiveRunId || activeRunId)!) : undefined;
  if ((showActiveStage || showTailPausedEye) && currentRunUsage && currentRunUsage.grandTotalTokens > 0) {
    lastLiveUsageRef.current = { convId: conversationId || "", usage: currentRunUsage };
  }
  const displayedLiveUsage =
    currentRunUsage && currentRunUsage.grandTotalTokens > 0
      ? currentRunUsage
      : justInterjected && lastLiveUsageRef.current?.convId === (conversationId || "")
        ? lastLiveUsageRef.current.usage
        : undefined;

  // 正在运行或刚在本会话落盘的末尾执行段，与 SmoothRunStage 共享固定三段槽位：
  // 上段「前序步骤与单轮总折叠器」→ 中段「SmoothRunStage（活跃或 880ms 原位呼气收束溶出）」→ 下段「正式总结正文与变更卡」。
  // 这样正式正文出现或本轮结束时，光学眼就在原地优雅溶出，等退场完全结束后再一并浮现折叠条与正文。
  const tailExecutorSegment =
    !pendingInterjectsAfterReply &&
    lastSegment &&
    lastSegment.role === "executor" &&
    parentEvent(lastSegment.groups[0].items[0].event) &&
    !!lastSegmentRun &&
    (lastSegment === activeExecutorSegment ||
      (!hasPendingBubble && lastSegmentRun === runId && lastActiveRun.current === lastSegmentRun))
      ? lastSegment
      : undefined;

  const rawLeadingSegments = tailExecutorSegment ? segments.slice(0, -1) : segments;
  // 吞入拍与消化拍期间仅暂由光学眼持有刚提交的插话气泡，保留前序「插话前步骤 >」在原位可见，绝不抽空历史造成半屏黑洞。
  const leadingSegments =
    isHoldingInEye && choreography
      ? rawLeadingSegments.filter(seg => {
          const first = seg.groups[0]?.items[0];
          if (!first) return true;
          if (
            !seg.role &&
            first.role === "user" &&
            parentEvent(first.event) &&
            first.text === choreography.text &&
            typeof first.event.at === "number" &&
            first.event.at * 1000 >= choreography.submittedAt - 1000
          ) {
            return false;
          }
          return true;
        })
      : rawLeadingSegments;

  let tailHeadRows: ReactNode[] = [];
  let tailReplyRows: ReactNode[] = [];
  let tailImportRecovery: ReactNode = null;
  let tailDelegated: SubtaskOverviewItem[] | undefined;
  let tailCrossCards: CrossConversationCardInfo[] | undefined;

  if (tailExecutorSegment) {
    if (tailExecutorSegment === activeExecutorSegment) {
      if (beforeStageGroups.length > 0) {
        tailHeadRows.push(...renderGroupList(beforeStageGroups));
      }
      if (foldStageIntoProcess) {
        tailHeadRows.push(
          ...renderProcessRows(stageGroups, {
            processKey: tailExecutorSegment.key + ":process",
            run: runId,
            duration: activeProcessDuration,
            foldOnMount: false,
          }),
        );
      } else if (foldStageForInterjection) {
        const activeFirstId = tailExecutorSegment.groups[0].items[0].id;
        const alreadyFoldedByChoreo = isExpelling || interjectionFoldedIds.current.has(activeFirstId);
        tailHeadRows.push(
          ...renderProcessRows(stageGroups, {
            processKey: activeFirstId + ":interjection-process",
            run: runId,
            duration: undefined,
            foldOnMount: !alreadyFoldedByChoreo,
            heading: t("插话前步骤"),
          }),
        );
      }
      if (afterStageGroups.length > 0) {
        tailReplyRows.push(...renderGroupList(afterStageGroups));
      }
      tailImportRecovery = activeImportRecovery;
      tailDelegated = activeDelegated;
      tailCrossCards = activeCrossCards;
    } else {
      const seg = tailExecutorSegment;
      const run = lastSegmentRun!;
      const processKey = seg.key + ":process";
      const success = ["success", "completed"].includes(outcomes.get(run) ?? "");
      const processReady = success && !waitingRuns.has(run) && run !== activeRunId
        ? completedProcess(seg.groups, item => !item.streaming &&
            (look.output !== "type" || reducedMotion || !isLive(item) || isAlreadyShown(item, item.text)))
        : undefined;
      const processAny = !waitingRuns.has(run) && run !== activeRunId
        ? completedProcess(seg.groups, () => true)
        : undefined;
      const foldNow = processReady ?? (foldedRuns.current.has(run) ? processAny : undefined);
      // 无论正文是否仍在平滑流完、也无论本轮是否包含工具步骤，正式正文始终固定留在 modot-tail-reply 槽位，
      // 绝不在 end 落盘与 onRevealed 之间在 tailHeadRows / tailReplyRows 之间来回搬家导致卸载重挂闪屏。
      let trailingFormalIdx = -1;
      for (let gi = seg.groups.length - 1; gi >= 0; gi--) {
        if (seg.groups[gi].items.some(isFormalReplyMessage)) {
          trailingFormalIdx = gi;
          break;
        }
      }
      if (foldNow) {
        const { start, reply, end } = foldNow;
        const steps = [...seg.groups.slice(start, reply), ...seg.groups.slice(reply + 1, end)];
        const replyAt = seg.groups[reply]?.items[0]?.event.at;
        const duration = processDuration(
          starts.get(run),
          ends.get(run),
          t,
          workingEndAt.current.get(run) ?? (typeof replyAt === "number" ? replyAt : undefined),
        );
        tailHeadRows = [
          ...seg.groups.slice(0, start).map(group => renderGroup(group)),
          ...renderProcessRows(steps, { processKey, run, duration, foldOnMount: false }),
        ];
        tailReplyRows = [
          renderGroup(seg.groups[reply]),
          ...seg.groups.slice(end).map(group => renderGroup(group)),
        ];
      } else if (processAny) {
        const { reply, end } = processAny;
        tailHeadRows = renderGroupList(seg.groups.slice(0, reply));
        tailReplyRows = [
          renderGroup(seg.groups[reply]),
          ...seg.groups.slice(end).map(group => renderGroup(group)),
        ];
      } else if (trailingFormalIdx >= 0) {
        if (trailingFormalIdx > 0) {
          tailHeadRows = run !== activeRunId && !waitingRuns.has(run)
            ? renderProcessRows(seg.groups.slice(0, trailingFormalIdx), { processKey, run, duration: undefined, foldOnMount: false })
            : renderGroupList(seg.groups.slice(0, trailingFormalIdx));
        }
        tailReplyRows = seg.groups.slice(trailingFormalIdx).map(group => renderGroup(group));
      } else if (run !== activeRunId && !waitingRuns.has(run)) {
        tailHeadRows = renderProcessRows(seg.groups, { processKey, run, duration: undefined, foldOnMount: false });
      } else {
        tailReplyRows = renderGroupList(seg.groups);
      }
      tailImportRecovery = importRecovery && seg.groups.some(ownsImportRecovery) ? importRecovery.panel : null;
      tailDelegated = subtaskAnchors.get(run) === seg.key ? subtasksByRun.get(run) : undefined;
      tailCrossCards = conversationCardAnchors.get(run) === seg.key ? conversationCardsByRun.get(run) : undefined;
    }
  }

  const stageExitSnapshot: SmoothStageExitSnapshot | undefined = liveAnchor
    ? liveAnchor.kind === "thought"
      ? {
          eyeMode: "thinking",
          title: t("正在思考"),
          detail:
            extractThoughtHeadline(liveAnchor.item.explanation, { live: true, maxChars: 72 }) ||
            liveAnchor.titleAttr ||
            t("正在整理思路…"),
          showDetail: !liveAnchor.open,
        }
      : liveAnchor.kind === "waiting"
        ? {
            eyeMode: liveAnchor.waiting.phase === "stopping" ? "recovery" : "waiting",
            title: formatWaitingPrimaryCopy(liveAnchor.waiting, t),
            detail:
              isSlowWaitingPhase(liveAnchor.waiting.phase) &&
              Math.max(0, Math.floor((Date.now() - liveAnchor.waiting.startedAt) / 1000)) >= 6
                ? formatWaitingSlowHint(liveAnchor.waiting.phase, t)
                : t("正在等待模型返回下一步…"),
            showDetail: true,
          }
        : {
            eyeMode: liveAnchor.activity.eyeMode,
            title: liveAnchor.activity.title,
            detail: liveAnchor.activity.ticker || t("正在执行当前步骤并等待返回…"),
            showDetail: true,
          }
    : undefined;

  const preInterjectionExpelledAt =
    isExpelling && typeof choreography?.expelledAt === "number" ? choreography.expelledAt : undefined;
  const showPreInterjectionRail =
    !isIngestPhase &&
    (pendingInterjectsStage || foldStageForInterjection) &&
    !!tailExecutorSegment &&
    tailHeadRows.length > 0;
  const showPendingAboveStage =
    !isHoldingInEye && hasPendingBubble && (!tailExecutorSegment || pendingInterjectsStage);
  const holdTailHeadForExit = stageHoldingReply && beforeStageGroups.length === 0;

  return <AnswerCitations conversationId={conversationId} accessVersion={scope.error?undefined:scope.data?.revision}>
    <MessageArtifacts conversationId={conversationId} open={onArtifact}><div className="conversation-timeline" data-select-scope="content" tabIndex={-1}>
    {leadingSegments.map(renderSegment)}
    {showPreInterjectionRail && (
      <ExpelledStepsSlot
        className="role-rail"
        railRole="executor"
        preInterjection={true}
        expelledAt={preInterjectionExpelledAt}
        reducedMotion={minimalMode}
      >
        <div className="modot-tail-head" data-tail-head="true">
          {wrapActiveReplyFiles(tailHeadRows)}
        </div>
      </ExpelledStepsSlot>
    )}
    {showPendingAboveStage &&
      <PendingMessageBubble key={pendingMessage.id} message={pendingMessage} conversationId={conversationId} localPreviews={localPreviews}
        expelAt={isExpelling && choreography?.token === pendingMessage.id ? choreography.expelledAt : undefined}/>}
    <div className="role-rail" data-rail-role="executor" data-live-turn-rail="true"
      data-history-run={activeRunId || lastSegmentRun || undefined}>
      {!showPreInterjectionRail && !isIngestPhase && !holdTailHeadForExit && tailExecutorSegment && tailHeadRows.length > 0 && (
        <div className="modot-tail-head" data-tail-head="true">
          {wrapActiveReplyFiles(tailHeadRows)}
        </div>
      )}
      <SmoothRunStage
        visible={showActiveStage}
        hasTrail={hasStageTrail}
        hasAnchor={liveAnchor !== null}
        minimal={minimalMode}
        glideSeq={interjectionSeq}
        interjectionAck={justInterjected}
        interjectionPhase={choreoPhase}
        freshEnter={
          typeof freshTurnSubmittedAt === "number" &&
          Date.now() - freshTurnSubmittedAt < STAGE_ENTRANCE_DELAY_MS + 680
        }
        resumedMount={isResumedRun}
        exitSnapshot={stageExitSnapshot}
        onExitComplete={handleStageExitComplete}
      >
        {hasStageTrail && (
          <div
            className="modot-run-stage-trail"
            data-stage-trail-phase={isIngesting ? "ingesting" : undefined}
          >
            {wrapActiveReplyFiles(renderGroupList(stageGroups, true, true, { compactActive: true }))}
          </div>
        )}
        {liveAnchor && (
          <ModotLiveAnchor
            mode={liveAnchor}
            minimal={minimalMode}
            pulseKey={interjectionSeq}
            choreographyPhase={choreoPhase}
          />
        )}
      </SmoothRunStage>
      {showActiveStage && displayedLiveUsage && (
        <div
          className="modot-live-usage"
          data-live-run-tokens={displayedLiveUsage.grandTotalTokens}
          title={formatRunUsageTooltip(displayedLiveUsage)}
          aria-live="off"
        >
          <span className="modot-live-usage-dot" aria-hidden="true" />
          <span className="modot-live-usage-value">
            {formatCompactTokens(displayedLiveUsage.grandTotalTokens)} tokens
          </span>
          {displayedLiveUsage.calls > 0 && (
            <span className="modot-live-usage-calls">
              · {t("{n} 次调用", { n: displayedLiveUsage.calls })}
            </span>
          )}
        </div>
      )}
      {isIngesting && choreography && (
        <div className="modot-ingest-portal" aria-hidden="true">
          <div className="modot-ingest-bubble" data-interjection-ingest="true">
            {choreography.text}
          </div>
        </div>
      )}
      {!stageHoldingReply && tailExecutorSegment && (tailReplyRows.length > 0 || !!tailImportRecovery || !!(tailDelegated && onSubtask) || !!(tailCrossCards && onOpenConversation)) && (
        <div className="modot-tail-reply" data-tail-reply="true">
          {wrapActiveReplyFiles(tailReplyRows)}
          {tailImportRecovery}
          {tailDelegated && onSubtask && <ConversationSubtasks tasks={tailDelegated} onOpen={onSubtask}/>}
          {tailCrossCards && onOpenConversation && <CrossConversationCards cards={tailCrossCards} conversations={conversations} onOpen={onOpenConversation}/>}
        </div>
      )}
      {tailPausedAnchor && (
        <section className="modot-run-stage" data-modot-run-stage="" data-has-anchor="true">
          <div className="modot-run-stage-inner">
            <ModotLiveAnchor
              mode={tailPausedAnchor}
              minimal={minimalMode}
              pulseKey={interjectionSeq}
              choreographyPhase={choreoPhase}
            />
          </div>
        </section>
      )}
      {tailPausedAnchor && displayedLiveUsage && (
        <div
          className="modot-live-usage"
          data-live-run-tokens={displayedLiveUsage.grandTotalTokens}
          title={formatRunUsageTooltip(displayedLiveUsage)}
          aria-live="off"
        >
          <span className="modot-live-usage-dot" aria-hidden="true" />
          <span className="modot-live-usage-value">
            {formatCompactTokens(displayedLiveUsage.grandTotalTokens)} tokens
          </span>
          {displayedLiveUsage.calls > 0 && (
            <span className="modot-live-usage-calls">
              · {t("{n} 次调用", { n: displayedLiveUsage.calls })}
            </span>
          )}
        </div>
      )}
    </div>
    {!isHoldingInEye && hasPendingBubble && !!tailExecutorSegment && !pendingInterjectsStage &&
      <PendingMessageBubble key={pendingMessage.id} message={pendingMessage} conversationId={conversationId} localPreviews={localPreviews}/>}
    {showFollowups && conversationId && (
      <QueuedFollowups
        key={conversationId}
        owner={conversationId}
        items={visible}
        ownedFollowupId={hasPendingBubble ? pendingMessage?.followupId : undefined}
        ownedFollowupText={hasPendingBubble ? pendingMessage?.text : undefined}
        onFollowupRunId={handleFollowupRunId}
        onReleasePending={handleReleasePendingFollowup}
        onRestoreToDraft={onRestoreFollowup}
        onRewindQueued={onRewindQueued}
        onFailedFollowupsChange={onFailedFollowupsChange}
      />
    )}
  </div></MessageArtifacts></AnswerCitations>;
});
