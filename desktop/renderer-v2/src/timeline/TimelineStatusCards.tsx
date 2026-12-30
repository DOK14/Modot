// 状态卡片、错误卡片、行内编辑器、跨会话协同卡片、插话排出槽与折叠容器，供 ConversationTimeline 复用。
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { CopyActionButton, markdownToPlainText } from "../CopyActionButton";
import type { ConversationItem } from "../conversationProjection";
import type { Conversation, RelayedFrom } from "../generated";
import { InputBudgetDetails } from "../InputBudgetDetails";
import { ThoughtHeadlineLabel } from "../ModotLiveCore";
import { StepDisclosure } from "../StepDisclosure";
import { StreamingMessage } from "../StreamingMessage";
import { UiIcon } from "../UiIcon";
import { useUiLanguage } from "../UiLanguage";
import type { UiMessage } from "../uiMessages";
import { CallIcon, ThoughtBlock } from "./TimelineStepCards";
import {
  classifyTimelineError,
  EXPEL_STEPS_MS,
  formatCompactTokens,
  formatRunUsageTooltip,
  SEND_MOTION_EASE,
  type CrossConversationCardInfo,
  type RunTokenUsage,
} from "./timelineHelpers";

export function UserMessageInlineEditor({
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
        onCompositionStart={() => {
          composingRef.current = true;
        }}
        onCompositionEnd={() => {
          composingRef.current = false;
        }}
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
          <button type="button" className="user-inline-editor-cancel" disabled={busy} onClick={onCancel}>
            {t("取消")}
          </button>
          <button type="button" className="user-inline-editor-submit" disabled={!canSubmit} onClick={submitNow}>
            {t(busy ? (running ? "正在停止并重发…" : "正在重发…") : "重发")}
          </button>
        </div>
      </div>
    </div>
  );
}

/** 排出拍：插话前步骤从光学眼顶部向上吐出并落位，跨活跃轨→历史段按已过时间无缝续播。 */
export function ExpelledStepsSlot({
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
    if (reducedMotion || !node || typeof expelledAt !== "number" || typeof node.animate !== "function") return;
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

export function CrossConversationCards({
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
        const kindLabel: UiMessage = card.rework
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

export function TimelineUserRelayedBanner({
  relayed,
  onOpenConversation,
}: {
  relayed?: RelayedFrom;
  onOpenConversation?: (id: string) => void;
}) {
  const { t } = useUiLanguage();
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
}

export function TimelineUserActions({
  itemId,
  text,
  runId,
  active,
  rewinding,
  canEditResend,
  canRewind,
  onStartEdit,
  onRewindLastTurn,
}: {
  itemId: string;
  text: string;
  runId?: string;
  active?: boolean;
  rewinding?: boolean;
  canEditResend: boolean;
  canRewind: boolean;
  onStartEdit: () => void;
  onRewindLastTurn?: (meta?: { expectedRunId?: string; fallbackText?: string }) => Promise<void> | void;
}) {
  const { t } = useUiLanguage();
  const hasUserText = !!text.trim();
  if (!hasUserText && !canEditResend && !canRewind) return null;
  return (
    <div className="user-message-actions" data-active={canRewind && rewinding ? "true" : undefined}>
      {hasUserText && (
        <CopyActionButton
          text={text}
          label={t("复制")}
          toastTitle={t("已复制消息内容")}
          toastId={`copy-user:${itemId}`}
          className="user-msg-action-btn"
        />
      )}
      {canEditResend && (
        <button
          type="button"
          className="user-msg-action-btn"
          data-edit-resend-trigger={itemId}
          disabled={!!rewinding}
          title={t("编辑这条消息并重新发送")}
          aria-label={t("编辑重发")}
          onClick={onStartEdit}
        >
          <UiIcon name="edit" size="sm" />
          <span>{t("编辑重发")}</span>
        </button>
      )}
      {canRewind && onRewindLastTurn && (
        <button
          type="button"
          className="user-msg-action-btn user-msg-rewind-btn"
          disabled={!!rewinding}
          data-busy={rewinding ? "true" : undefined}
          title={t("撤回最后一条消息并回填到输入框")}
          aria-label={t(rewinding ? (active ? "正在停止并撤回…" : "正在撤回…") : "撤回")}
          onClick={() =>
            void onRewindLastTurn({
              expectedRunId: runId,
              fallbackText: text,
            })
          }
        >
          <UiIcon name="undo" size="sm" />
          <span>{t(rewinding ? (active ? "正在停止并撤回…" : "正在撤回…") : "撤回")}</span>
        </button>
      )}
    </div>
  );
}

export function TimelineErrorCard({
  item,
  modelByRun,
  tokenAnchorByRun,
  usageByRun,
}: {
  item: ConversationItem;
  modelByRun: ReadonlyMap<string, string>;
  tokenAnchorByRun: ReadonlyMap<string, string>;
  usageByRun: ReadonlyMap<string, RunTokenUsage>;
}) {
  const { t } = useUiLanguage();
  const e = item.event;
  const errInfo = classifyTimelineError(e, item.text);
  const cleanDetail = item.text.replace(/^ProviderError:\s*/, "").trim();
  const errModel =
    typeof e.modelName === "string" && e.modelName
      ? e.modelName
      : typeof e.model === "string" && e.model
        ? e.model
        : e.run_id
          ? modelByRun.get(e.run_id) || ""
          : "";
  const runUsage = e.run_id && tokenAnchorByRun.get(e.run_id) === item.id ? usageByRun.get(e.run_id) : undefined;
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
          {runUsage && runUsage.grandTotalTokens > 0 && (
            <span
              className="conversation-message-tokens"
              data-run-tokens={runUsage.grandTotalTokens}
              title={formatRunUsageTooltip(runUsage)}
            >
              {formatCompactTokens(runUsage.grandTotalTokens)} tokens
            </span>
          )}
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
}

export function TimelineMessageFooter({
  item,
  action,
  canStartChat,
  canForkHere,
  forkBusy,
  modelByRun,
  tokenAnchorByRun,
  usageByRun,
  onForkAt,
  onDiscuss,
  onEvidence,
}: {
  item: ConversationItem;
  action: string | null;
  canStartChat: boolean;
  canForkHere: boolean;
  forkBusy?: boolean;
  modelByRun: ReadonlyMap<string, string>;
  tokenAnchorByRun: ReadonlyMap<string, string>;
  usageByRun: ReadonlyMap<string, RunTokenUsage>;
  onForkAt?: (offset: number) => void;
  onDiscuss: (text: string) => void;
  onEvidence: (actionId: string | null, runId?: string) => void;
}) {
  const { t } = useUiLanguage();
  const e = item.event;
  const runUsage =
    item.role !== "user" && e.run_id && tokenAnchorByRun.get(e.run_id) === item.id
      ? usageByRun.get(e.run_id)
      : undefined;
  const replyModel =
    item.role !== "user"
      ? (typeof e.model === "string" && e.model.trim()) || (e.run_id ? modelByRun.get(e.run_id) : "")
      : "";
  return (
    <div className="conversation-message-meta-row">
      <div className="conversation-message-footer">
        {item.role !== "user" && typeof e.t === "string" && <span className="ts">{e.t}</span>}
        {runUsage && runUsage.grandTotalTokens > 0 && (
          <span
            className="conversation-message-tokens"
            data-run-tokens={runUsage.grandTotalTokens}
            title={formatRunUsageTooltip(runUsage)}
          >
            {formatCompactTokens(runUsage.grandTotalTokens)} tokens
            {runUsage.subtaskTokens > 0 ? " (含子任务)" : ""}
          </span>
        )}
        {replyModel && <span className="conversation-message-model">{replyModel}</span>}
      </div>
      {(canStartChat || action) && (
        <div className="conversation-message-side">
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
          {canForkHere && onForkAt && (
            <button
              type="button"
              disabled={forkBusy}
              title={t("从此处分支，沿用到此处的问答和分叉时的工作进度")}
              aria-label={t("从此处分支")}
              onClick={() => onForkAt(e.sourceOffset!)}
            >
              <UiIcon name="branch" size="sm" />
            </button>
          )}
          {canStartChat && (
            <button
              type="button"
              title={t("引用到新会话（仅带入这段回复）")}
              aria-label={t("用这段回复开新会话")}
              onClick={() => onDiscuss(item.text)}
            >
              <UiIcon name="compose" size="sm" />
            </button>
          )}
          {action && (
            <CallIcon
              label={t("查看这一步的证据")}
              icon="search"
              activate={() => onEvidence(action, e.run_id ?? undefined)}
            />
          )}
        </div>
      )}
    </div>
  );
}

export function TimelineLiveUsageBadge({ usage }: { usage?: RunTokenUsage }) {
  const { t } = useUiLanguage();
  if (!usage) return null;
  return (
    <div
      className="modot-live-usage"
      data-live-run-tokens={usage.grandTotalTokens}
      title={formatRunUsageTooltip(usage)}
      aria-live="off"
    >
      <span className="modot-live-usage-dot" aria-hidden="true" />
      <span className="modot-live-usage-value">{formatCompactTokens(usage.grandTotalTokens)} tokens</span>
      {usage.calls > 0 && <span className="modot-live-usage-calls">· {t("{n} 次调用", { n: usage.calls })}</span>}
    </div>
  );
}

export function TimelineAgentMessageCard({
  item,
  label,
  streaming,
  revealing,
  settle,
  visibleUntil,
  onRevealed,
  onEvidence,
}: {
  item: ConversationItem;
  label: string;
  streaming: boolean;
  revealing: boolean;
  settle: boolean;
  visibleUntil?: number;
  onRevealed?: () => void;
  onEvidence: (actionId: string | null, runId?: string) => void;
}) {
  const { t } = useUiLanguage();
  const e = item.event;
  return (
    <div className="turn" data-role={item.role}>
      <div className="msg agent">
        {item.role === "executor" ? (
          <span className="sr-only">Agent</span>
        ) : (
          <div className="mhead">
            <span className="mname">
              {label}
              {item.roleSummary ? " · " + t("总结") : ""}
              {typeof e.model === "string" ? " · " + e.model : ""}
            </span>
          </div>
        )}
        <div className="body md">
          <StreamingMessage
            text={item.text}
            streaming={streaming}
            reveal={revealing}
            immediate={!revealing}
            settle={settle}
            visibleUntil={visibleUntil}
            onRevealed={onRevealed}
            onEvidence={onEvidence}
          />
        </div>
      </div>
    </div>
  );
}

export function TimelineProgressThoughtDisclosure({
  explanation,
  open,
  onOpenChange,
}: {
  explanation: string;
  open: boolean;
  onOpenChange: (value: boolean) => void;
}) {
  const { t } = useUiLanguage();
  return (
    <StepDisclosure
      className="progress-thought"
      open={open}
      onOpen={onOpenChange}
      summary={
        <summary aria-expanded={open}>
          <UiIcon name="sparkles" size="sm" className="step-thought-icon" />
          <ThoughtHeadlineLabel baseLabel={t("思考详情")} explanation={explanation} running={false} />
        </summary>
      }
    >
      {present => present && <ThoughtBlock text={explanation} revealing={false} streaming={false} settle={true} />}
    </StepDisclosure>
  );
}
