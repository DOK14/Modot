// 工具步骤、思考流、日志回看、事件卡片与活动详情子组件，供 ConversationTimeline 复用。
import { memo, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import type { ActionReview } from "../ActionFileReview";
import { api, queryString } from "../client";
import { ConversationImageCard } from "../ConversationImageCard";
import type { ConversationItem } from "../conversationProjection";
import type { EvidenceOutput, RunChangeSummary } from "../generated";
import { InlineCodeChanges, type ReviewLocation } from "../InlineCodeChanges";
import { ReplyFiles } from "../Message";
import type { OpenArtifact } from "../MessageArtifact";
import { LiveThoughtTicker, ThoughtHeadlineLabel } from "../ModotLiveCore";
import { ModotThinkingEye } from "../ModotThinkingEye";
import { PanelVisible, usePanelQuery } from "../PanelVisibility";
import { runChangesKey, runFileLocation } from "../RunChanges";
import { StepDisclosure } from "../StepDisclosure";
import { StreamingMessage } from "../StreamingMessage";
import { extractThoughtHeadline, formatShellCommandLabel } from "../timelineSummaries";
import { timelineToolStatus, toolTitle, type ToolStatus } from "../toolActivityGroups";
import { UiIcon } from "../UiIcon";
import { useUiLanguage } from "../UiLanguage";
import { isUiMessage, type UiTranslator } from "../uiMessages";
import { activityStep, titleText } from "./timelineHelpers";

// 思考正文由运行投影传入；跟随其局部滚动，展开期间保留读者的位置。
export const ThoughtBlock = memo(function ThoughtBlock({
  text,
  revealing,
  streaming,
  settle,
  onRevealed,
}: {
  text: string;
  revealing: boolean;
  streaming: boolean;
  settle: boolean;
  onRevealed?: () => void;
}) {
  const { t } = useUiLanguage();
  const viewport = useRef<HTMLDivElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    const view = viewport.current;
    const content = body.current;
    if (!revealing || !view || !content || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (follow.current && view.clientHeight) view.scrollTop = view.scrollHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [revealing]);
  return (
    <div
      ref={viewport}
      className="thought-block"
      role="region"
      tabIndex={0}
      aria-label={t("思考内容")}
      onScroll={e => {
        const v = e.currentTarget;
        follow.current = v.scrollHeight - v.clientHeight - v.scrollTop <= 16;
      }}
    >
      <div ref={body}>
        <StreamingMessage
          text={text}
          streaming={streaming}
          reveal={revealing}
          immediate={!revealing}
          settle={settle}
          reasoning
          onRevealed={onRevealed}
        />
      </div>
    </div>
  );
});

// 正文只订阅本轮变更卡已有的数据，翻历史不会为每条回复再发请求。
export function ReplyFileContext({
  conversationId,
  run,
  revision,
  children,
}: {
  conversationId: string;
  run: string;
  revision?: string;
  children: ReactNode;
}) {
  const changes = useQuery<RunChangeSummary>({
    queryKey: runChangesKey(conversationId, run, revision),
    enabled: false,
  });
  const summary = revision && !changes.error ? changes.data : undefined;
  const files = useMemo(
    () =>
      summary && summary.nextOffset == null
        ? summary.files
            .filter(f => f.status !== "deleted")
            .map(file => ({
              resourceId: file.resourceId,
              path: file.path,
              review: runFileLocation(conversationId, run, file),
            }))
        : [],
    [summary, conversationId, run],
  );
  return <ReplyFiles.Provider value={files}>{children}</ReplyFiles.Provider>;
}

export function CallIcon({
  label,
  icon,
  activate,
  disabled,
}: {
  label: string;
  icon: "search" | "log-end" | "stop";
  activate: () => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      disabled={disabled}
      onKeyDown={event => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        event.stopPropagation();
        if (!event.repeat) activate();
      }}
      onClick={event => {
        event.preventDefault();
        event.stopPropagation();
        activate();
      }}
    >
      <UiIcon name={icon} />
    </button>
  );
}

export function LiveElapsed({ startedAt, prefix }: { startedAt?: number; prefix?: string }) {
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
export function CallDetails({
  open,
  onToggle,
  leading,
  title,
  titleContent,
  summaryExtra,
  status,
  liveTimer,
  running,
  evidence,
  onEvidence,
  control,
  logTail,
  children,
}: {
  open: boolean;
  onToggle: (open: boolean) => void;
  leading?: ReactNode;
  title: string;
  titleContent?: ReactNode;
  summaryExtra?: ReactNode;
  status: ToolStatus;
  liveTimer?: ReactNode;
  running: boolean;
  evidence?: string;
  onEvidence: () => void;
  control?: ReactNode;
  logTail: boolean;
  children: (tail: HTMLSpanElement | null, showThought: boolean) => ReactNode;
}) {
  const [tail, setTail] = useState<HTMLSpanElement | null>(null);
  return (
    <StepDisclosure
      className="step-disclosure"
      open={open}
      onOpen={onToggle}
      summary={
        <summary aria-expanded={open}>
          {leading}
          <span className="tool-call-title" title={title}>
            {titleContent ?? (
              <span className="conversation-step-label" data-running={running || undefined}>
                {title}
              </span>
            )}
          </span>
          <span className="tool-call-actions">
            <span ref={logTail ? setTail : undefined} />
            {control}
            {evidence && <CallIcon label={evidence} icon="search" activate={onEvidence} />}
          </span>
          {(status.label || liveTimer) && (
            <small className="tool-call-status" data-tone={status.tone}>
              {status.label}
              {status.label && liveTimer ? " · " : ""}
              {liveTimer}
            </small>
          )}
          {summaryExtra}
        </summary>
      }
    >
      {present => <div className="tool-call-body">{children(tail, present)}</div>}
    </StepDisclosure>
  );
}

export function StopProjectCommand({ conversationId, operationId }: { conversationId: string; operationId: string }) {
  const { t } = useUiLanguage();
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState("");
  async function stop() {
    setStopping(true);
    setError("");
    try {
      const receipt = await api<{ ok: boolean }>(
        `/api/v2/conversations/threads/${queryString(conversationId)}/project-processes/${queryString(operationId)}/stop`,
        {},
      );
      if (!receipt.ok) throw new Error(t("待核对"));
    } catch (failure) {
      setStopping(false);
      setError(String(failure instanceof Error ? failure.message : failure));
    }
  }
  return (
    <>
      <CallIcon
        icon="stop"
        label={t(stopping ? "正在停止命令" : "停止此命令")}
        disabled={stopping}
        activate={() => void stop()}
      />
      {error && <small role="alert">{error}</small>}
    </>
  );
}

export function DokanInstall() {
  const { t } = useUiLanguage();
  const [state, setState] = useState<
    "idle" | "pending" | Awaited<ReturnType<typeof window.workbench.installDokan>>
  >("idle");
  const message = (
    {
      idle: "",
      pending: "正在检查或安装 Dokan 2…",
      ready: "驱动已就绪，可以重新运行项目命令。",
      cancelled: "已取消驱动安装。",
      restart: "请重新启动 Windows 后再运行项目命令。",
      busy: "Windows 正在安装其他软件，请稍后重试。",
      invalid: "驱动安装包校验失败，请重新安装 Modot。",
      failed: "驱动尚未就绪，请在 Windows 设置中检查 Dokan 2。",
      newer: "检测到较新的 Dokan，请在 Windows 设置中修复并启动驱动。",
      unavailable: "源码模式请安装官方 Dokan 2 x64 驱动。",
    } as const
  )[state];
  async function install() {
    setState("pending");
    try {
      setState(await window.workbench.installDokan());
    } catch {
      setState("failed");
    }
  }
  return (
    <div>
      <button type="button" disabled={state === "pending" || state === "ready"} onClick={install}>
        {t("安装或检查 Dokan 2 驱动")}
      </button>
      {message && <small role="status">{t(message)}</small>}
    </div>
  );
}

function FuseGuide({ component }: { component: "macfuse" | "fuse3" }) {
  const { t } = useUiLanguage();
  const isMac = component === "macfuse";
  return (
    <div>
      <small role="status">
        {t(
          isMac
            ? "沙箱草稿需要 macFUSE 与 Python mfusepy。请先安装 macFUSE 并重启系统后重试；也可在输入框权限菜单中关闭「沙箱草稿」以直接作用于项目目录。"
            : "沙箱草稿需要 FUSE 3（/dev/fuse）与 Python mfusepy。请安装系统 libfuse3 与 mfusepy 后重试；也可在输入框权限菜单中关闭「沙箱草稿」以直接作用于项目目录。",
        )}
      </small>
    </div>
  );
}

// 按会话、动作和当前读取范围加载工具原输出；轮询及滚动跟随与实际运行态绑定。
export function ToolCallLog({
  conversationId,
  actionId,
  accessVersion,
  running,
  tail,
}: {
  conversationId: string;
  actionId: string;
  accessVersion: string;
  running: boolean;
  tail: HTMLSpanElement | null;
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
    queryFn: ({ pageParam }) =>
      api<EvidenceOutput>(`${evidencePath}/output?format=readable&live=${running ? 1 : 0}&after=${pageParam}`),
    getNextPageParam: page => (page.hasMore ? page.next : undefined),
    refetchInterval: running ? 1500 : false,
    enabled: visible && allowed,
    gcTime: 0,
  });
  const pages = allowed && !output.error ? output.data?.pages : undefined;
  const page = pages?.at(-1);
  const text = pages?.map(part => part.text).join("");
  const toLatest = () => {
    const log = viewport.current;
    if (log) log.scrollTop = log.scrollHeight;
    follow.current = true;
    setAway(false);
  };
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
  useEffect(() => {
    if (!viewport.current || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(updatePosition);
    observer.observe(viewport.current);
    return () => observer.disconnect();
  }, [!!text]);
  const terminal = page?.terminal;
  const endLabel = t(output.hasNextPage ? "到已加载末尾" : "回到日志末尾");
  return (
    <section className={terminal ? "tool-call-log shell-transcript" : "tool-call-log"} aria-label={terminal ? "Shell" : t("调用日志")}>
      <h4>{terminal ? "Shell" : t("调用日志")}</h4>
      {terminal && (
        <pre className="shell-command" aria-label={t("实际命令")}>
          {terminal.command ? "$ " + terminal.command : t("这条旧记录没有保留命令。")}
        </pre>
      )}
      {!running && access.error && (
        <p role="alert">
          {access.error.message} <button onClick={() => access.refetch()}>{t("重试")}</button>
        </p>
      )}
      {!running && access.data?.review.restricted && (
        <p role="alert">{access.data.review.reason || t("这次调用的资料已不在读取范围内。")}</p>
      )}
      {(allowed ? output.isPending : access.isPending) && <small role="status">{t("正在读取工具输出…")}</small>}
      {allowed && output.error && (
        <p role="alert">
          {output.error.message} <button onClick={() => output.refetch()}>{t("重试")}</button>
        </p>
      )}
      {text && (
        <pre ref={viewport} tabIndex={0} aria-label={t("工具调用日志")} onScroll={updatePosition}>
          {text}
        </pre>
      )}
      {page && !page.complete && (
        <small>{running && !text ? t("执行中，等待可读取的输出。") : page.reason}</small>
      )}
      {page?.complete && !text && <small>{t("工具没有文本输出。")}</small>}
      {page?.requiredComponent === "dokan2" && <DokanInstall />}
      {(page?.requiredComponent === "macfuse" || page?.requiredComponent === "fuse3") && (
        <FuseGuide component={page.requiredComponent} />
      )}
      {terminal && (
        <footer>
          <span>
            {terminal.timedOut ? t("已超时") : terminal.error}
            {terminal.pid ? ` · PID ${terminal.pid}` : ""}
          </span>
          <span>
            {typeof terminal.exitCode === "number"
              ? t("退出码 {n}", { n: terminal.exitCode })
              : running
                ? t("执行中")
                : t("未记录退出码")}
          </span>
        </footer>
      )}
      {pages && output.hasNextPage && (
        <button disabled={output.isFetchingNextPage} onClick={() => output.fetchNextPage()}>
          {t("加载更多输出")}
        </button>
      )}
      {text && tail && away && createPortal(<CallIcon label={endLabel} icon="log-end" activate={toLatest} />, tail)}
    </section>
  );
}

/** 网络、图片查看、图片成果与网页搜索事件卡。 */
export function TimelineEventCard({
  item,
  label,
  action,
  running,
  open,
  detailsVisible,
  revealing,
  settle,
  thinkMode,
  conversationId,
  scopeVersion,
  onToggleDisclosure,
  onRevealed,
  onEvidence,
  onSources,
  onArtifact,
}: {
  item: ConversationItem;
  label: string;
  action: string | null;
  running: boolean;
  open: boolean;
  detailsVisible: boolean;
  revealing: boolean;
  settle: boolean;
  thinkMode: string;
  conversationId?: string;
  scopeVersion?: string;
  onToggleDisclosure: (next: boolean) => void;
  onRevealed?: () => void;
  onEvidence: (actionId: string | null, runId?: string) => void;
  onSources?: (run: string) => void;
  onArtifact?: OpenArtifact;
}) {
  const { t } = useUiLanguage();
  const e = item.event;
  const network = e.observedNetwork as
    | { kind?: string; host: string; state?: string; operation?: string; httpStatus?: number; bytes?: number }
    | undefined;
  const networkStatus = network
    ? [
        network.state === "received"
          ? typeof network.bytes === "number"
            ? t("已接收 {n} 字节", { n: network.bytes.toLocaleString() })
            : t("已收到远端数据")
          : network.state === "failed"
            ? t("联网动作未完成")
            : network.state === "interrupted"
              ? t("传输已中断")
              : network.state === "response"
                ? t("已收到响应")
                : t("正在连接"),
        typeof network.httpStatus === "number" ? `HTTP ${network.httpStatus}` : null,
      ]
        .filter(Boolean)
        .join(" · ")
    : undefined;
  const title = t(
    e.eventCard === "network"
      ? network?.kind === "download"
        ? "联网下载"
        : "网络操作"
      : e.eventCard === "imageArtifact"
        ? "图片成果"
        : e.eventCard === "search"
          ? "网页搜索"
          : "查看图片",
  );
  const toolStatus = network ? timelineToolStatus(e) : undefined;
  return (
    <article
      data-conversation-item-id={item.id}
      data-history-run={e.run_id}
      data-history-offset={e.sourceOffset}
      className="conversation-event-card"
      data-event-card={String(e.eventCard)}
      data-activity-kind={network ? (network.kind === "download" ? "download" : "network") : undefined}
      data-network-state={network?.state}
    >
      <header>
        <span>
          <UiIcon name={network || e.eventCard === "search" ? "browser" : "image"} />
          <span className="conversation-step-label" data-running={running || undefined}>
            {title}
          </span>
        </span>
        <small>{label}</small>
        {toolStatus && (
          <small className="tool-batch-status" data-tone={toolStatus.tone}>
            {t(toolStatus.label)}
          </small>
        )}
        {action && (
          <CallIcon label={t("审查这次调用")} icon="search" activate={() => onEvidence(action, e.run_id ?? undefined)} />
        )}
      </header>
      {network && (
        <small className="conversation-network-receipt" title={network.operation}>
          <span>{network.host}</span>
          <span>{networkStatus}</span>
        </small>
      )}
      {item.explanation && thinkMode !== "hide" && (
        <StepDisclosure
          className="event-explanation"
          open={open}
          onOpen={onToggleDisclosure}
          summary={<summary aria-expanded={open}>{t("此前梳理")}</summary>}
        >
          {present => (
            <div>
              {detailsVisible && present && (
                <ThoughtBlock
                  text={item.explanation!}
                  revealing={revealing}
                  streaming={false}
                  settle={settle}
                  onRevealed={onRevealed}
                />
              )}
            </div>
          )}
        </StepDisclosure>
      )}
      {e.eventCard === "imageHistory" ? (
        <small>{t("原图未关联，历史预览不可用。")}</small>
      ) : e.eventCard === "search" ? (
        e.run_id && onSources && <button onClick={() => onSources(e.run_id!)}>{t("查看本轮来源")}</button>
      ) : (
        e.eventCard !== "network" &&
        detailsVisible &&
        action &&
        conversationId && (
          <ConversationImageCard
            conversation={conversationId}
            action={action}
            version={scopeVersion}
            title={title}
            state={e.state}
            queued={e.imageQueued === true}
            onArtifact={onArtifact}
          />
        )
      )}
    </article>
  );
}

/** 单条活动步骤卡片（思考、工具准备、网络恢复通知、命令与文件改动）。 */
export function TimelineActivityCard({
  item,
  label,
  action,
  command,
  running,
  inActiveRun,
  active,
  open,
  detailsVisible,
  revealing,
  settle,
  thinkMode,
  minimalMode,
  conversationId,
  scopeVersion,
  progressTitles,
  onToggle,
  onRevealed,
  onEvidence,
  onReview,
}: {
  item: ConversationItem;
  label: string;
  action: string | null;
  command?: string;
  running: boolean;
  inActiveRun: boolean;
  active?: boolean;
  open: boolean;
  detailsVisible: boolean;
  revealing: boolean;
  settle: boolean;
  thinkMode: string;
  minimalMode: boolean;
  conversationId?: string;
  scopeVersion?: string;
  progressTitles: ReadonlyMap<string, string>;
  onToggle: (next: boolean) => void;
  onRevealed?: () => void;
  onEvidence: (actionId: string | null, runId?: string) => void;
  onReview?: (location: ReviewLocation) => void;
}) {
  const { t } = useUiLanguage();
  const e = item.event;
  const toolStatus = timelineToolStatus(e);
  const isProviderNotice = e.act === "provider_recovery" || e.act === "provider_stream_interrupted";
  const providerModel = isProviderNotice && typeof e.modelName === "string" && e.modelName ? e.modelName : undefined;
  const providerAttempt =
    isProviderNotice && typeof e.attempt === "number" && e.attempt > 0 ? Math.floor(e.attempt) : undefined;
  const providerStartedAt =
    e.act === "provider_recovery"
      ? typeof e.recoveryStartedAt === "number"
        ? e.recoveryStartedAt
        : typeof e.at === "number"
          ? e.at
          : undefined
      : typeof e.at === "number"
        ? e.at
        : undefined;
  const providerStageHint = (() => {
    if (e.act !== "provider_recovery") return undefined;
    if (e.heartbeatOnly === true || e.errorKind === "heartbeat_timeout") {
      return t("仅收到保活或空帧，未产生有效模型进展");
    }
    if (e.stage === "awaiting_first_chunk" || e.errorKind === "no_first_chunk") {
      return t("已发送请求体，等待上游首段有效输出");
    }
    if (e.stage === "streaming" || e.errorKind === "incomplete_stream") {
      return t("已收到部分输出后中途停顿");
    }
    if (e.stage === "connecting" || e.requestSent === false) {
      return t("尚未完成请求体发送（建立连接阶段）");
    }
    return undefined;
  })();
  const isLiveThoughtCore = running && !!item.thoughtOnly;
  const thoughtBaseLabel =
    item.thoughtOnly && item.text === "梳理当前步骤"
      ? t("思考详情")
      : item.thoughtOnly && isUiMessage(item.text)
        ? t(item.text)
        : item.text;
  const thoughtTitleAttr = item.thoughtOnly
    ? extractThoughtHeadline(item.explanation, { live: running, maxChars: 64 }) || thoughtBaseLabel
    : "";
  const shellCmd = e.tool === "run_project_shell" ? formatShellCommandLabel(item) : "";
  const resolvedTitle =
    e.act === "tool_prepare"
      ? t("正在准备工具 · {tool}", { tool: t(toolTitle(String(e.tool || "")) as Parameters<UiTranslator>[0]) })
      : (e.act === "background_wait" || isProviderNotice) && isUiMessage(item.text)
        ? t(item.text)
        : item.thoughtOnly
          ? thoughtTitleAttr
          : shellCmd
            ? t("运行命令：{cmd}", { cmd: shellCmd })
            : typeof e.tool === "string" && titleText(item.text) === progressTitles.get(activityStep(item))
              ? t(toolTitle(e.tool) as Parameters<UiTranslator>[0])
              : item.text;

  return (
    <CallDetails
      open={open}
      running={running}
      logTail={!item.thoughtOnly && !!action}
      leading={
        isLiveThoughtCore ? (
          <ModotThinkingEye size="lg" mode="thinking" />
        ) : item.thoughtOnly ? (
          <UiIcon name="sparkles" size="sm" className="step-thought-icon" />
        ) : e.tool === "run_project_shell" ? (
          <UiIcon name="terminal" size="sm" className="step-command-icon" />
        ) : undefined
      }
      title={resolvedTitle}
      titleContent={
        item.thoughtOnly ? (
          <ThoughtHeadlineLabel
            baseLabel={thoughtBaseLabel}
            explanation={item.explanation}
            running={running}
            prefix={running ? t("正在思考") : undefined}
          />
        ) : undefined
      }
      summaryExtra={
        isLiveThoughtCore && !open && !minimalMode && item.explanation ? (
          <LiveThoughtTicker explanation={item.explanation} enabled={true} />
        ) : undefined
      }
      control={command && conversationId ? <StopProjectCommand conversationId={conversationId} operationId={command} /> : undefined}
      status={{
        label: [
          label,
          providerModel,
          providerAttempt && providerAttempt > 1
            ? e.state === "exhausted" || e.state === "failed"
              ? t("共 {n} 次", { n: providerAttempt })
              : t("第 {n} 次", { n: providerAttempt })
            : undefined,
          toolStatus && t(toolStatus.label),
        ]
          .filter(Boolean)
          .join(" · "),
        tone: toolStatus?.tone ?? (e.act === "provider_recovery" && e.state === "exhausted" ? "failed" : undefined),
      }}
      liveTimer={
        running && (item.thoughtOnly || e.act === "tool_prepare" || e.act === "provider_recovery") ? (
          <LiveElapsed startedAt={providerStartedAt} />
        ) : undefined
      }
      evidence={
        !item.thoughtOnly && e.act !== "tool_prepare"
          ? action
            ? t("审查这次调用")
            : e.run_id
              ? t("查看本轮证据")
              : undefined
          : undefined
      }
      onEvidence={() => onEvidence(action, e.run_id ?? undefined)}
      onToggle={onToggle}
    >
      {(tail, showThought) => (
        <>
          {detailsVisible && showThought && item.explanation && thinkMode !== "hide" && (
            <ThoughtBlock
              text={item.explanation}
              revealing={revealing}
              streaming={!!item.pendingExplanation && inActiveRun}
              settle={settle}
              onRevealed={onRevealed}
            />
          )}
          {detailsVisible && !item.thoughtOnly && action && (
            <>
              {open && typeof e.error === "string" && <p className="tool-call-error">{e.error}</p>}
              {open && conversationId && scopeVersion && (
                <ToolCallLog
                  key={scopeVersion}
                  conversationId={conversationId}
                  actionId={action}
                  accessVersion={scopeVersion}
                  running={e.state === "running" || (!!active && e.state === "waiting_approval")}
                  tail={tail}
                />
              )}
            </>
          )}
          {e.act === "tool_prepare" && <p>{t("模型正在流式构建参数，完成后将立即执行。")}</p>}
          {e.act === "provider_recovery" && (
            <div className="provider-recovery-details">
              {providerModel && <p>{t("当前模型：{model}", { model: providerModel })}</p>}
              {providerStageHint && <p>{t("请求阶段：{stage}", { stage: providerStageHint })}</p>}
              {providerAttempt && <p>{t("已尝试 {n} 次", { n: providerAttempt })}</p>}
              {e.state === "waiting" && typeof e.retryAfterSeconds === "number" && e.retryAfterSeconds > 0 && (
                <p>{t("下次重试等待 {n} 秒", { n: Math.round(e.retryAfterSeconds) })}</p>
              )}
              {typeof e.httpStatus === "number" && e.httpStatus > 0 && <p>HTTP {e.httpStatus}</p>}
              {typeof e.detail === "string" && e.detail && <p>{e.detail}</p>}
            </div>
          )}
          {e.act === "provider_stream_interrupted" && <p>{t("上次中断的残缺输出与未完成工具调用已丢弃，不会执行。")}</p>}
          {!item.thoughtOnly && e.act !== "tool_prepare" && !isProviderNotice && !action && (
            <p>{t("旧记录没有精确动作引用，可从本轮证据核对。")}</p>
          )}
          {detailsVisible && open && action && conversationId && onReview && scopeVersion && (
            <InlineCodeChanges
              key={scopeVersion}
              accessVersion={scopeVersion}
              conversationId={conversationId}
              actionId={action}
              active={active}
              onReview={onReview}
            />
          )}
        </>
      )}
    </CallDetails>
  );
}
