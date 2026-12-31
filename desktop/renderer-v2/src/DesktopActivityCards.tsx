// 聊天时间线中的桌面操作回执卡与同名目标消歧卡。
// 把连续的桌面观测/点击/等待步骤收拢为一张可读回执，不把聊天塞满重复工具标题。
// 主要引用方：`ConversationTimeline.tsx`。
import { useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type { ConversationItem } from "./conversationProjection";
import { isDesktopActivity, toolTitle } from "./toolActivityGroups";
import { DesktopTraceReplay } from "./DesktopTraceReplay";
import { traceTranslator } from "./traceUiMessages";
import { Badge, Button, UiIcon, useToast, type SemanticTone } from "./ui";
import { useUiLanguage } from "./UiLanguage";
import type { UiMessage } from "./uiMessages";
import "./desktop-activity.css";

export type AmbiguousDesktopTarget = {
  targetId?: string;
  title?: string;
  app?: string;
  pid?: number;
  url?: string;
  backend?: string;
  isolatedInput?: boolean;
  unsaved?: boolean;
  windowState?: string;
  elevated?: boolean;
  ambiguityGroup?: string;
};

export type DesktopFocusVisual = {
  stage?: string;
  label?: string;
  overlayVisibility?: string;
  hasPreview?: boolean;
  previewVersion?: string;
};

export type DesktopEventMeta = {
  tool?: string;
  targetId?: string;
  title?: string;
  app?: string;
  url?: string;
  windowState?: string;
  executionBackend?: string;
  isolatedInput?: boolean;
  inputOccupied?: boolean;
  focusStolenByApp?: boolean;
  reclaimedByUser?: boolean;
  status?: string;
  action?: string;
  valueMatched?: boolean;
  errorCode?: string;
  operationId?: string;
  until?: string;
  mode?: string;
  reason?: string;
  resumeHint?: string;
  highlightLabel?: string;
  diskBoundaryNotice?: string;
  sensitiveWindowWarning?: string;
  visionTranscribedBy?: string;
  captureMode?: string;
  imageSent?: boolean;
  imageWidth?: number;
  imageHeight?: number;
  controlCount?: number;
  targetCount?: number;
  watchPath?: string;
  loadFailed?: boolean;
  documentFound?: boolean;
  builtinBrowserStatus?: string;
  builtinBrowserError?: string;
  focusVisual?: DesktopFocusVisual;
  ambiguousTargets?: AmbiguousDesktopTarget[];
  observedFacts?: {
    resumedBy?: string;
    note?: string;
    fileExists?: boolean;
    path?: string;
    sizeBytes?: number;
    windowClosed?: boolean;
    controlChanged?: boolean;
  };
};

function failedDesktopStep(item: ConversationItem) {
  const e = item.event;
  const meta = e.desktopMeta as DesktopEventMeta | undefined;
  return e.state === "failed" || e.ok === false || !!meta?.errorCode || !!meta?.loadFailed || meta?.valueMatched === false;
}

function inputIssue(meta?: DesktopEventMeta): UiMessage | undefined {
  if (meta?.errorCode === "value_unconfirmed") return "未能核对输入值";
  if (meta?.valueMatched === false) return "输入值不匹配";
}

// 操作名称来自模型，只描述动作。旧填写回执只在核对输入值后才记录 verified。
function completedStepLabel(item: ConversationItem): UiMessage {
  const e = item.event;
  if (e.state === "waiting_approval") return "等待批准";
  if (e.state === "cancelled_before_start") return "已停止";
  if (e.state !== "completed") return "待核对";
  if (e.tool !== "desktop_act") return "已完成";
  const meta = e.desktopMeta as DesktopEventMeta | undefined;
  const action = meta?.action || (e.args as {action?:string} | undefined)?.action;
  const verified = meta?.valueMatched ?? (action === "set_value" && meta?.focusVisual?.stage === "verified");
  return verified ? "输入值已核对" : "已执行";
}

export function isPureDesktopBatch(items: readonly ConversationItem[]): boolean {
  const activities = items.filter(item => item.kind === "activity" && !item.thoughtOnly);
  return activities.length > 0 && activities.every(isDesktopActivity);
}

export function hasInteractiveDesktopCard(items: readonly ConversationItem[]): boolean {
  return items.some(item => {
    if (!isDesktopActivity(item)) return false;
    const meta = (item.event.desktopMeta || {}) as DesktopEventMeta;
    const args = (item.event.args || {}) as Record<string, unknown>;
    const hasPicker = Array.isArray(meta.ambiguousTargets) && meta.ambiguousTargets.length > 1;
    // 在 desktop_request_input 刚进入 running 态时立即通过 args.mode 识别，消除与悬浮任务卡之间的时序差
    const isHumanWait =
      item.event.state === "running" &&
      (meta.until === "user_resumed" ||
        meta.mode === "human_step" ||
        (item.event.tool === "desktop_request_input" && args.mode === "human_step"));
    return hasPicker || isHumanWait;
  });
}

function errorCodeLabel(code: string | undefined): UiMessage | undefined {
  switch (code) {
    case "reclaimed_by_user":
      return "用户已收回键鼠";
    case "target_focus_lost":
      return "目标窗口失去焦点，已中止输入";
    case "control_not_actionable":
      return "控件不支持后台直点";
    case "elevated_target":
      return "目标为管理员窗口";
    case "window_minimized":
      return "目标窗口已最小化";
    case "window_closed":
      return "目标窗口已关闭";
    case "navigation_failed":
      return "网页加载失败";
    case "builtin_browser_unavailable":
      return "内置浏览器通道不可用";
    default:
      return undefined;
  }
}

function focusStageLabel(stage: string | undefined): UiMessage | undefined {
  switch (stage) {
    case "observing":
      return "正在查看";
    case "preparing":
      return "准备操作";
    case "acted":
    case "executed":
      return "已执行";
    default:
      return undefined;
  }
}

function windowStateLabel(state: string | undefined): UiMessage | undefined {
  if (state === "minimized") return "已最小化";
  if (state === "visible") return "前台窗口";
  if (state === "visible_background") return "后台窗口";
  return undefined;
}

export function DesktopTargetPickerCard({
  targets,
  disabled,
  onChoose,
}: {
  targets: readonly AmbiguousDesktopTarget[];
  disabled?: boolean;
  onChoose?: (message: string) => void;
}) {
  const { t, locale } = useUiLanguage();
  const { toast } = useToast();
  const [chosenId, setChosenId] = useState<string>("");
  const isolatedDesktopLabel = locale === "en" ? "Isolated Desktop · Input Free" : "隔离桌面 · 不占主键鼠";

  function pick(target: AmbiguousDesktopTarget) {
    if (!onChoose || !target.targetId) return;
    setChosenId(target.targetId);
    const label = target.title || target.targetId;
    const detail = target.url
      ? `URL: ${target.url}`
      : [target.app, target.pid ? `PID ${target.pid}` : ""].filter(Boolean).join(" / ");
    const suffix = detail ? `（${detail}，targetId: ${target.targetId}）` : `（targetId: ${target.targetId}）`;
    onChoose(`请操作这个目标：${label}${suffix}`);
    toast({ id: "desktop-target-picked", title: t("已发送目标选择"), tone: "success", durationMs: 2000 });
  }

  return (
    <div className="desktop-picker" role="group" aria-label={t("发现多个同名目标，请确认要操作哪一个")}>
      <div className="desktop-picker-head">
        <UiIcon name="list" size="sm" />
        <span>{t("发现多个同名目标，请确认要操作哪一个")}</span>
      </div>
      <ul className="desktop-picker-list">
        {targets.map((target, index) => {
          const stateText = windowStateLabel(target.windowState);
          const sub = [
            target.app,
            target.pid ? `PID ${target.pid}` : undefined,
            target.url,
            target.targetId,
          ]
            .filter(Boolean)
            .join(" · ");
          const key = target.targetId || String(index);
          const selected = !!chosenId && chosenId === target.targetId;
          const isIsoTarget = Boolean(
            target.targetId?.startsWith("iso:") ||
            target.backend === "isolated_desktop" ||
            (target.isolatedInput && !target.targetId?.startsWith("tab:")),
          );
          return (
            <li key={key} className="desktop-picker-item">
              <div className="desktop-picker-info">
                <div className="desktop-picker-title">
                  <span>{target.title || target.targetId || `#${index + 1}`}</span>
                  {target.unsaved && <Badge tone="warning">{t("未保存")}</Badge>}
                  {target.elevated && <Badge tone="danger">{t("管理员窗口")}</Badge>}
                  <Badge
                    tone={isIsoTarget || target.isolatedInput ? "success" : "neutral"}
                    className={isIsoTarget ? "desktop-isolated-pill" : undefined}
                  >
                    {isIsoTarget ? isolatedDesktopLabel : t(target.isolatedInput ? "独立键鼠" : "原窗口")}
                  </Badge>
                  {stateText && <Badge tone="neutral">{t(stateText)}</Badge>}
                </div>
                {sub && <span className="desktop-picker-sub" title={sub}>{sub}</span>}
              </div>
              {onChoose && target.targetId && (
                <Button
                  variant={selected ? "secondary" : "primary"}
                  size="sm"
                  disabled={disabled || !!chosenId}
                  onClick={() => pick(target)}
                >
                  {t(selected ? "已发送目标选择" : "选择此目标")}
                </Button>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function DesktopReceiptCard({
  items,
  conversationId,
  active,
  pickerActionable = false,
  targetTitles,
  renderThought,
  onEvidence,
  onSendReply,
}: {
  items: readonly ConversationItem[];
  conversationId?: string;
  active?: boolean;
  pickerActionable?: boolean;
  targetTitles?: ReadonlyMap<string, string>;
  renderThought: (item: ConversationItem) => ReactNode;
  onEvidence: (actionId: string | null, runId?: string) => void;
  onSendReply?: (text: string) => void;
}) {
  const { t, locale } = useUiLanguage();
  const tt = traceTranslator(locale);
  const { toast } = useToast();
  const [expanded, setExpanded] = useState(false);
  const [showTrace, setShowTrace] = useState(false);
  const [resuming, setResuming] = useState(false);
  const queryClient = useQueryClient();

  const calls = items.filter(isDesktopActivity);
  if (!calls.length) return null;
  let stepNumber = 0;

  let targetLabel = "";
  let isolated = false;
  let isolatedDesktop = false;
  let hostInputUsed = false;
  let screenshotsSent = 0;
  let diskNotice = "";
  let sensitiveWarning = "";
  let activeHumanWait: { opId?: string; reason?: string; hint?: string } | undefined;
  let ambiguousTargets: AmbiguousDesktopTarget[] | undefined;
  let summary: {label: UiMessage; text: string} | undefined;
  let failures = 0;
  let latestStage: UiMessage | undefined;
  let failedItem: ConversationItem | undefined;
  let failedMeta: DesktopEventMeta | undefined;
  let anyRunning = false;
  let anyStopped = false;

  for (const item of calls) {
    const e = item.event;
    const meta = (e.desktopMeta || {}) as DesktopEventMeta;
    const args = (e.args || {}) as Record<string, unknown>;
    const tid = meta.targetId || (typeof args.target_id === "string" ? args.target_id : "");
    if (meta.title) targetLabel = meta.title;
    else if (!targetLabel) {
      if (tid) targetLabel = targetTitles?.get(tid) || tid;
      else if (typeof args.url === "string" && args.url) targetLabel = args.url;
    }
    const isIsoTarget = Boolean(
      (tid && tid.startsWith("iso:")) ||
      meta.executionBackend === "isolated_desktop",
    );
    const isTabTarget = Boolean((tid && tid.startsWith("tab:")) || e.tool === "desktop_open_page");
    if (isIsoTarget || (meta.isolatedInput && !isTabTarget)) {
      isolatedDesktop = true;
      isolated = true;
    } else if (meta.isolatedInput || isTabTarget) {
      isolated = true;
    }
    if (meta.inputOccupied) hostInputUsed = true;
    if (meta.imageSent) screenshotsSent += 1;
    if (meta.diskBoundaryNotice) diskNotice = meta.diskBoundaryNotice;
    if (meta.sensitiveWindowWarning) sensitiveWarning = meta.sensitiveWindowWarning;
    if (Array.isArray(meta.ambiguousTargets) && meta.ambiguousTargets.length > 1) {
      ambiguousTargets = meta.ambiguousTargets;
    }
    if (e.state === "running") {
      latestStage = focusStageLabel(meta.focusVisual?.stage);
      const opId = typeof e.operationId === "string" ? e.operationId : meta.operationId;
      // 与悬浮任务卡对齐：desktop_request_input(mode="human_step") 进入 running 即刻展示接手提示，不等待二次回写 operationId
      const isHumanWait =
        (e.tool === "desktop_request_input" && (meta.mode === "human_step" || args.mode === "human_step")) ||
        (!!opId && (meta.until === "user_resumed" || meta.mode === "human_step"));
      if (active || isHumanWait) anyRunning = true;
      if (isHumanWait) {
        activeHumanWait = {
          opId,
          reason: meta.reason || (typeof args.reason === "string" ? args.reason : undefined),
          hint: meta.resumeHint || (typeof args.resume_hint === "string" ? args.resume_hint : undefined),
        };
      }
    }
    if (e.checkState === "cancelled" || meta.status === "stopped") {
      anyStopped = true;
    } else if (failedDesktopStep(item)) {
      failures++;
      failedItem = item;
      failedMeta = meta;
      summary = undefined;
    } else if (e.state === "completed") {
      if (meta.observedFacts?.fileExists && meta.observedFacts.path) {
        const bytes = typeof meta.observedFacts.sizeBytes === "number" ? `（${meta.observedFacts.sizeBytes.toLocaleString()} B）` : "";
        summary = {label: "已验证结果", text: `文件已落盘：${meta.observedFacts.path}${bytes}`};
      } else if (meta.observedFacts?.resumedBy) {
        summary = {label: "已完成", text: "用户已完成交接并继续执行"};
      } else if (e.tool === "desktop_act" || meta.highlightLabel) {
        summary = {label: completedStepLabel(item), text: meta.highlightLabel || item.text};
      }
    }
  }

  const cardTone: "warning" | "danger" | undefined =
    failedItem ? "danger" : (activeHumanWait || diskNotice || hostInputUsed ? "warning" : undefined);

  const awaitingApproval = calls.some(item => item.event.state === "waiting_approval");
  const statusTone: SemanticTone = activeHumanWait || awaitingApproval
    ? "warning"
    : anyRunning
      ? "accent"
      : anyStopped
        ? "neutral"
        : failedItem
          ? "danger"
          : "success";

  const statusText: UiMessage = awaitingApproval ? "等待批准" : activeHumanWait
    ? "等待你操作"
    : anyRunning
      ? "进行中"
      : anyStopped
        ? "已停止"
        : failedItem
          ? "未成功"
          : "已完成";

  const channelBadge: { label: string; tone: SemanticTone; isIsolatedDesktop?: boolean } = hostInputUsed
    ? { label: t("真实键鼠 · 动鼠/Esc收回"), tone: "warning" }
    : isolatedDesktop
      ? {
          label: locale === "en" ? "Isolated Desktop · Input Free" : "隔离桌面 · 不占主键鼠",
          tone: "success",
          isIsolatedDesktop: true,
        }
      : isolated
        ? { label: t("独立键鼠 · 0干扰"), tone: "success" }
        : { label: t("未占用键鼠"), tone: "neutral" };

  const {action_id: evidenceId, run_id: evidenceRun} = (failedItem ?? calls.at(-1)!).event;
  const failTitle = inputIssue(failedMeta) || errorCodeLabel(failedMeta?.errorCode) ||
    (failedMeta?.loadFailed ? "网页加载失败" : undefined);

  async function resumeHumanStep() {
    if (!conversationId || !activeHumanWait?.opId || resuming) return;
    setResuming(true);
    const toastKey = activeHumanWait.opId || conversationId;
    try {
      await api("/api/v2/desktop/resume", { conversationId, operationId: activeHumanWait.opId });
      void queryClient.invalidateQueries({ queryKey: ["desktop-waits", conversationId] });
      toast({ id: `resume-card:${toastKey}`, title: t("已交回控制权，Modot 正在继续任务"), tone: "success", durationMs: 2400 });
    } catch (failure) {
      toast({
        id: `resume-card-err:${toastKey}`,
        title: t("继续桌面任务失败"),
        description: failure instanceof Error ? failure.message : String(failure),
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      setResuming(false);
    }
  }

  return (
    <section
      className="desktop-receipt-card"
      data-tone={cardTone}
      aria-label={t("桌面操作回执")}
    >
      <header className="desktop-receipt-header">
        <span className="desktop-receipt-icon" aria-hidden="true">
          <UiIcon name={activeHumanWait ? "hand" : isolatedDesktop ? "pip" : isolated ? "browser" : "activity"} size="sm" />
        </span>
        <span className="desktop-receipt-title" title={targetLabel || t("桌面与浏览器")}>
          {targetLabel || t("桌面与浏览器")}
        </span>
        <div className="desktop-receipt-badges">
          {anyRunning && latestStage && <Badge tone="neutral">{t(latestStage)}</Badge>}
          <Badge
            tone={channelBadge.tone}
            className={channelBadge.isIsolatedDesktop ? "desktop-isolated-pill" : undefined}
          >
            {channelBadge.label}
          </Badge>
          <Badge tone={statusTone}>{t(statusText)}</Badge>
        </div>
      </header>

      <div className="desktop-receipt-body">
        <div className="desktop-receipt-meta">
          <span>{t("共 {n} 步", { n: calls.length })}</span>
          {!!failures && <Badge tone="danger">{t("{n} 步失败", { n: failures })}</Badge>}
          <span>·</span>
          <span>
            {screenshotsSent > 0
              ? t("已发送 {n} 张单窗/局部画面", { n: screenshotsSent })
              : t("仅控件树 · 未发截图")}
          </span>
        </div>

        {activeHumanWait && (
          <div className="desktop-receipt-notice" data-tone="warning">
            <UiIcon name="hand" size="sm" />
            <div className="desktop-receipt-notice-text">
              <strong>{t("当前正在等待你接手")}</strong>
              <span>{activeHumanWait.reason || activeHumanWait.hint}</span>
            </div>
            {conversationId && (
              <Button
                variant="primary"
                size="sm"
                disabled={resuming || !activeHumanWait.opId}
                loading={resuming}
                onClick={() => void resumeHumanStep()}
              >
                {t(resuming ? "正在继续…" : "我操作完了，继续")}
              </Button>
            )}
          </div>
        )}

        {diskNotice && (
          <div className="desktop-receipt-notice" data-tone="warning">
            <UiIcon name="alert" size="sm" />
            <div className="desktop-receipt-notice-text">
              <strong>{t("外部写盘边界提示")}</strong>
              <span>{diskNotice}</span>
            </div>
          </div>
        )}

        {sensitiveWarning && (
          <div className="desktop-receipt-notice" data-tone="warning">
            <UiIcon name="shield" size="sm" />
            <div className="desktop-receipt-notice-text">
              <span>{sensitiveWarning}</span>
            </div>
          </div>
        )}

        {failedItem && (
          <div className="desktop-receipt-notice" data-tone="danger">
            <UiIcon name="alert" size="sm" />
            <div className="desktop-receipt-notice-text">
              <strong>{failTitle ? t(failTitle) : toolTitle(String(failedItem.event.tool || ""))}</strong>
              <span>{String(failedItem.event.error || failedItem.text)}</span>
            </div>
          </div>
        )}

        {!activeHumanWait && summary && (
          <div className="desktop-receipt-notice" data-tone={summary.label === "已执行" ? "neutral" : "success"}>
            <UiIcon name={summary.label === "已执行" ? "activity" : "check"} size="sm" />
            <div className="desktop-receipt-notice-text">
              <strong>{t(summary.label)}</strong>
              <span>{summary.text}</span>
            </div>
          </div>
        )}

        {ambiguousTargets && pickerActionable && (
          <DesktopTargetPickerCard
            targets={ambiguousTargets}
            disabled={!pickerActionable}
            onChoose={pickerActionable ? onSendReply : undefined}
          />
        )}

        <div className="desktop-receipt-actions">
          <Button variant="ghost" size="sm" onClick={() => setExpanded(v => !v)}>
            <UiIcon name={expanded ? "chevron-up" : "chevron-down"} size="sm" />
            {t(expanded ? "收起步骤" : "展开步骤")}
          </Button>
          {evidenceId && (
            <Button variant="ghost" size="sm" onClick={() => onEvidence(evidenceId, evidenceRun ?? undefined)}>
              <UiIcon name="search" size="sm" />
              {t("查看原始证据")}
            </Button>
          )}
          {conversationId && (
            <Button
              variant="ghost"
              size="sm"
              data-trace-toggle="true"
              onClick={() => setShowTrace(v => !v)}
            >
              <UiIcon name="video" size="sm" />
              {tt(showTrace ? "收起回放" : "轨迹回放")}
            </Button>
          )}
        </div>

        {showTrace && conversationId && (
          <DesktopTraceReplay
            conversationId={conversationId}
            defaultTitle={targetLabel || undefined}
          />
        )}

        {expanded && (
          <ol className="desktop-receipt-steps">
            {items.map(item => {
              if (item.thoughtOnly) return <li key={item.id}>{renderThought(item)}</li>;
              if (!isDesktopActivity(item)) return null;
              const e = item.event;
              const meta = (e.desktopMeta || {}) as DesktopEventMeta;
              const actionId = typeof e.action_id === "string" ? e.action_id : null;
              const stepDesc = meta.highlightLabel || item.text || toolTitle(String(e.tool || ""));
              const failed = failedDesktopStep(item);
              const stepTone: SemanticTone =
                failed
                  ? "danger"
                  : e.state === "running"
                    ? "accent"
                    : "neutral";
              return (
                <li key={item.id} className="desktop-receipt-step">
                  <span className="desktop-receipt-step-index">#{++stepNumber}</span>
                  <span className="desktop-receipt-step-text" title={stepDesc}>
                    {stepDesc}
                  </span>
                  {meta.imageSent && <Badge tone="neutral">{meta.captureMode || "img"}</Badge>}
                  <Badge tone={stepTone}>
                    {t(failed ? inputIssue(meta) || "未成功" :
                      e.state === "running" && active ? "进行中" : completedStepLabel(item))}
                  </Badge>
                  {actionId && (
                    <Button variant="ghost" size="sm" onClick={() => onEvidence(actionId, e.run_id ?? undefined)}>
                      <UiIcon name="search" size="sm" />
                    </Button>
                  )}
                </li>
              );
            })}
          </ol>
        )}
      </div>
    </section>
  );
}
