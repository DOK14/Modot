// 聊天时间线中的桌面操作回执卡与同名目标消歧卡。
// 把连续的桌面观测/点击/等待步骤收拢为一张可读回执，不把聊天塞满重复工具标题。
// 主要引用方：`ConversationTimeline.tsx`。
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type { ConversationItem } from "./conversationProjection";
import { toolTitle } from "./toolActivityGroups";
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

export function isDesktopActivity(item: ConversationItem): boolean {
  return (
    item.kind === "activity" &&
    !item.thoughtOnly &&
    typeof item.event.tool === "string" &&
    item.event.tool.startsWith("desktop_")
  );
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
    case "verified":
      return "已确认结果";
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
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const [chosenId, setChosenId] = useState<string>("");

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
          return (
            <li key={key} className="desktop-picker-item">
              <div className="desktop-picker-info">
                <div className="desktop-picker-title">
                  <span>{target.title || target.targetId || `#${index + 1}`}</span>
                  {target.unsaved && <Badge tone="warning">{t("未保存")}</Badge>}
                  {target.elevated && <Badge tone="danger">{t("管理员窗口")}</Badge>}
                  <Badge tone={target.isolatedInput ? "success" : "neutral"}>
                    {t(target.isolatedInput ? "独立键鼠" : "原窗口")}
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
  targetTitles,
  onEvidence,
  onSendReply,
}: {
  items: readonly ConversationItem[];
  conversationId?: string;
  active?: boolean;
  targetTitles?: ReadonlyMap<string, string>;
  onEvidence: (actionId: string | null, runId?: string) => void;
  onSendReply?: (text: string) => void;
}) {
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const [expanded, setExpanded] = useState(false);
  const [resuming, setResuming] = useState(false);
  const queryClient = useQueryClient();

  const calls = items.filter(isDesktopActivity);
  if (!calls.length) return null;

  let targetLabel = "";
  let isolated = false;
  let hostInputUsed = false;
  let screenshotsSent = 0;
  let diskNotice = "";
  let sensitiveWarning = "";
  let activeHumanWait: { opId?: string; reason?: string; hint?: string } | undefined;
  let ambiguousTargets: AmbiguousDesktopTarget[] | undefined;
  let verifiedSummary = "";
  let latestStage: UiMessage | undefined;
  let failedItem: ConversationItem | undefined;
  let failedMeta: DesktopEventMeta | undefined;
  let anyRunning = false;
  let anyStopped = false;

  for (const item of calls) {
    const e = item.event;
    const meta = (e.desktopMeta || {}) as DesktopEventMeta;
    const args = (e.args || {}) as Record<string, unknown>;
    if (meta.title) targetLabel = meta.title;
    else if (!targetLabel) {
      const tid = meta.targetId || (typeof args.target_id === "string" ? args.target_id : "");
      if (tid) targetLabel = targetTitles?.get(tid) || tid;
      else if (typeof args.url === "string" && args.url) targetLabel = args.url;
    }
    if (meta.isolatedInput || (meta.targetId && meta.targetId.startsWith("tab:")) || e.tool === "desktop_open_page") {
      isolated = true;
    }
    if (meta.inputOccupied) hostInputUsed = true;
    if (meta.imageSent) screenshotsSent += 1;
    if (meta.diskBoundaryNotice) diskNotice = meta.diskBoundaryNotice;
    if (meta.sensitiveWindowWarning) sensitiveWarning = meta.sensitiveWindowWarning;
    if (meta.focusVisual?.stage) {
      const stageText = focusStageLabel(meta.focusVisual.stage);
      if (stageText) latestStage = stageText;
    }
    if (Array.isArray(meta.ambiguousTargets) && meta.ambiguousTargets.length > 1) {
      ambiguousTargets = meta.ambiguousTargets;
    }
    if (meta.observedFacts?.fileExists && meta.observedFacts.path) {
      const bytes = typeof meta.observedFacts.sizeBytes === "number" ? `（${meta.observedFacts.sizeBytes.toLocaleString()} B）` : "";
      verifiedSummary = `文件已落盘：${meta.observedFacts.path}${bytes}`;
    } else if (meta.observedFacts?.resumedBy) {
      verifiedSummary = "用户已完成交接并继续执行";
    } else if (meta.highlightLabel && e.state === "completed") {
      verifiedSummary = meta.highlightLabel;
    }
    if (e.state === "running") {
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
    } else if (e.state === "failed" || e.ok === false || meta.errorCode || meta.loadFailed) {
      failedItem = item;
      failedMeta = meta;
    }
  }

  const cardTone: "warning" | "danger" | undefined =
    failedItem ? "danger" : (activeHumanWait || diskNotice || hostInputUsed ? "warning" : undefined);

  const statusTone: SemanticTone = activeHumanWait
    ? "warning"
    : anyRunning
      ? "accent"
      : anyStopped
        ? "neutral"
        : failedItem
          ? "danger"
          : "success";

  const statusText: UiMessage = activeHumanWait
    ? "等待你操作"
    : anyRunning
      ? "进行中"
      : anyStopped
        ? "已停止"
        : failedItem
          ? "未成功"
          : "已完成";

  const channelBadge: { label: UiMessage; tone: SemanticTone } = hostInputUsed
    ? { label: "真实键鼠 · 动鼠/Esc收回", tone: "warning" }
    : isolated
      ? { label: "独立键鼠 · 0干扰", tone: "success" }
      : { label: "未占用键鼠", tone: "neutral" };

  const lastAction = calls.at(-1)!;
  const lastActionId = typeof lastAction.event.action_id === "string" ? lastAction.event.action_id : null;
  const lastRunId = lastAction.event.run_id ?? undefined;
  const failTitle = errorCodeLabel(failedMeta?.errorCode) || (failedMeta?.loadFailed ? "网页加载失败" : undefined);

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
          <UiIcon name={activeHumanWait ? "hand" : isolated ? "browser" : "activity"} size="sm" />
        </span>
        <span className="desktop-receipt-title" title={targetLabel || t("桌面与浏览器")}>
          {targetLabel || t("桌面与浏览器")}
        </span>
        <div className="desktop-receipt-badges">
          {anyRunning && latestStage && <Badge tone="neutral">{t(latestStage)}</Badge>}
          <Badge tone={channelBadge.tone}>{t(channelBadge.label)}</Badge>
          <Badge tone={statusTone}>{t(statusText)}</Badge>
        </div>
      </header>

      <div className="desktop-receipt-body">
        <div className="desktop-receipt-meta">
          <span>{t("共 {n} 步", { n: calls.length })}</span>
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

        {!failedItem && !activeHumanWait && verifiedSummary && (
          <div className="desktop-receipt-notice" data-tone="success">
            <UiIcon name="check" size="sm" />
            <div className="desktop-receipt-notice-text">
              <strong>{t("已验证结果")}</strong>
              <span>{verifiedSummary}</span>
            </div>
          </div>
        )}

        {ambiguousTargets && (
          <DesktopTargetPickerCard
            targets={ambiguousTargets}
            disabled={false}
            onChoose={onSendReply}
          />
        )}

        <div className="desktop-receipt-actions">
          <Button variant="ghost" size="sm" onClick={() => setExpanded(v => !v)}>
            <UiIcon name={expanded ? "chevron-up" : "chevron-down"} size="sm" />
            {t(expanded ? "收起步骤" : "展开步骤")}
          </Button>
          {lastActionId && (
            <Button variant="ghost" size="sm" onClick={() => onEvidence(lastActionId, lastRunId)}>
              <UiIcon name="search" size="sm" />
              {t("查看原始证据")}
            </Button>
          )}
        </div>

        {expanded && (
          <ol className="desktop-receipt-steps">
            {calls.map((item, idx) => {
              const e = item.event;
              const meta = (e.desktopMeta || {}) as DesktopEventMeta;
              const actionId = typeof e.action_id === "string" ? e.action_id : null;
              const stepDesc = meta.highlightLabel || item.text || toolTitle(String(e.tool || ""));
              const stepTone: SemanticTone =
                e.state === "failed" || e.ok === false
                  ? "danger"
                  : e.state === "running"
                    ? "accent"
                    : "neutral";
              return (
                <li key={item.id} className="desktop-receipt-step">
                  <span className="desktop-receipt-step-index">#{idx + 1}</span>
                  <span className="desktop-receipt-step-text" title={stepDesc}>
                    {stepDesc}
                  </span>
                  {meta.imageSent && <Badge tone="neutral">{meta.captureMode || "img"}</Badge>}
                  <Badge tone={stepTone}>
                    {e.state === "failed" || e.ok === false
                      ? t("未成功")
                      : e.state === "running" && active
                        ? t("进行中")
                        : t("已完成")}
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
