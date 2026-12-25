import type { UiMessage, UiTranslator } from "./uiMessages";
import { useUiLanguage } from "./UiLanguage";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { parentEvent } from "./conversationProjection";
import type { EventRow, Runtime } from "./generated";
import { UiIcon } from "./UiIcon";

export type Status = {
  kind: "running" | "reconnecting" | "waiting" | "paused" | "failed";
  label: UiMessage;
  modelName?: string;
  attempt?: number;
  startedAtMs?: number;
  paused?: boolean;
  detail?: string;
};

const unconfirmed: Status = { kind: "waiting", label: "运行状态暂未确认" };
const waitingForApproval: Status = { kind: "waiting", label: "等待批准" };
const closingRecoveryStates = new Set(["recovered", "exhausted", "failed", "cancelled"]);
const providerProgress = new Set(["user", "execution_config", "llm", "say", "role_attempt_end"]);
const liveStreamActs = new Set(["agent_message_chunk", "agent_thought_chunk", "tool_prepare", "action"]);

function eventAtMs(event: EventRow): number | undefined {
  return typeof event.at === "number" && Number.isFinite(event.at) ? Math.round(event.at * 1000) : undefined;
}

function eventModel(event: EventRow | undefined): string | undefined {
  return typeof event?.modelName === "string" && event.modelName.trim() ? event.modelName.trim() : undefined;
}

function eventAttempt(event: EventRow | undefined): number | undefined {
  return typeof event?.attempt === "number" && Number.isFinite(event.attempt) && event.attempt > 0
    ? Math.floor(event.attempt) : undefined;
}

function providerStatus(
  events: EventRow[] | undefined,
  runId: string,
  end?: EventRow,
  phase?: string | null,
): Status | undefined {
  if (!events) return;
  const settled = new Map<string, { state: string; modelName?: string; attempt?: number; errorKind?: unknown; detail?: string }>();
  const earliestAtMs = new Map<string, number>();
  let unavailable: { modelName?: string; attempt?: number; errorKind?: unknown; detail?: string } | undefined;
  let latestWait: {
    seq: number;
    requestId: string;
    errorKind: unknown;
    requestSent: unknown;
    modelName?: string;
    attempt?: number;
    atMs?: number;
    detail?: string;
  } | undefined;
  let latestSent: { seq: number; requestId?: string; modelName?: string; attempt?: number; atMs?: number } | undefined;
  let latestLiveOutputSeq = -1;

  for (let index = events.length - 1; index >= 0; index--) {
    const event = events[index];
    if (event.run_id !== runId || !parentEvent(event) || (event.role && event.role !== "executor")) continue;
    if (end && event.seq > end.seq) continue;
    if (event.act === "provider_unavailable") {
      unavailable ??= {
        modelName: eventModel(event),
        attempt: eventAttempt(event),
        errorKind: event.errorKind,
        detail: typeof event.reason === "string" && event.reason.trim() ? event.reason.trim() : undefined,
      };
      continue;
    }
    if (providerProgress.has(event.act)) break;
    if (liveStreamActs.has(event.act) && latestLiveOutputSeq < 0) {
      latestLiveOutputSeq = event.seq;
      continue;
    }
    if (event.act === "model_request_sent" && !latestSent) {
      latestSent = {
        seq: event.seq,
        requestId: typeof event.requestId === "string" ? event.requestId : undefined,
        modelName: eventModel(event),
        attempt: eventAttempt(event),
        atMs: eventAtMs(event),
      };
      continue;
    }
    if (event.act !== "provider_recovery" || typeof event.requestId !== "string" || !event.requestId
      || typeof event.state !== "string") continue;

    const atMs = eventAtMs(event);
    if (atMs !== undefined) earliestAtMs.set(event.requestId, atMs);

    if (event.state === "waiting") {
      latestWait ??= {
        seq: event.seq,
        requestId: event.requestId,
        errorKind: event.errorKind,
        requestSent: event.requestSent,
        modelName: eventModel(event),
        attempt: eventAttempt(event),
        atMs,
        detail: typeof event.detail === "string" && event.detail.trim() ? event.detail.trim() : undefined,
      };
    } else if (closingRecoveryStates.has(event.state) && !settled.has(event.requestId)) {
      settled.set(event.requestId, {
        state: event.state,
        modelName: eventModel(event),
        attempt: eventAttempt(event),
        errorKind: event.errorKind,
        detail: typeof event.detail === "string" && event.detail.trim() ? event.detail.trim() : undefined,
      });
    }
  }

  const unavailableStatus = (modelName?: string, attempt?: number, errorKind?: unknown, detail?: string): Status => {
    const isBalance = errorKind === "balance" ||
      (typeof detail === "string" && /insufficient_user_quota|insufficient_quota|not enough quota|credit balance is too low|exceeded your current quota|余额不足|配额不足/i.test(detail));
    const isRateLimit = errorKind === "rate_limit";
    const label: UiMessage = isBalance
      ? (phase === "paused" ? "已暂停 · 模型余额或配额不足" : "模型余额或配额不足")
      : isRateLimit
        ? (phase === "paused" ? "已暂停 · 模型限流或配额不足" : "模型限流或配额不足")
        : (phase === "paused" ? "已暂停 · 模型服务暂不可用" : "模型服务暂不可用");
    return {
      kind: "failed",
      label,
      modelName,
      attempt,
      paused: phase === "paused",
      detail,
    };
  };

  if (unavailable) {
    const matchedSettled = latestWait ? settled.get(latestWait.requestId) : undefined;
    return unavailableStatus(
      unavailable.modelName ?? matchedSettled?.modelName ?? latestWait?.modelName ?? latestSent?.modelName,
      unavailable.attempt ?? matchedSettled?.attempt ?? latestWait?.attempt ?? latestSent?.attempt,
      unavailable.errorKind ?? matchedSettled?.errorKind ?? latestWait?.errorKind,
      matchedSettled?.detail ?? unavailable.detail ?? latestWait?.detail,
    );
  }

  // Once another POST has been sent, show its own wait clock, not the previous backoff.
  if (!end && latestSent && latestSent.seq > latestLiveOutputSeq &&
      (!latestWait || latestSent.seq > latestWait.seq) &&
      !(latestSent.requestId && settled.has(latestSent.requestId))) {
    return {
      kind: "running",
      label: "等待首段响应",
      modelName: latestSent.modelName,
      attempt: latestSent.attempt,
      startedAtMs: latestSent.atMs,
    };
  }

  // A receipt only settles its own request. A delayed waiting record cannot reopen it.
  if (latestWait) {
    const terminal = settled.get(latestWait.requestId);
    if (terminal?.state === "exhausted") {
      return unavailableStatus(
        terminal.modelName ?? latestWait.modelName ?? latestSent?.modelName,
        terminal.attempt ?? latestWait.attempt ?? latestSent?.attempt,
        terminal.errorKind ?? latestWait.errorKind,
        terminal.detail ?? latestWait.detail,
      );
    }
    if (!terminal) {
      const sameRequestSent = latestSent && (!latestSent.requestId || latestSent.requestId === latestWait.requestId)
        ? latestSent : undefined;
      const modelName = sameRequestSent?.modelName ?? latestWait.modelName ?? latestSent?.modelName;
      const attempt = Math.max(latestWait.attempt ?? 0, sameRequestSent?.attempt ?? 0) || undefined;
      const startedAtMs = earliestAtMs.get(latestWait.requestId) ?? latestWait.atMs;
      if (!end && latestLiveOutputSeq > latestWait.seq) {
        return { kind: "running", label: "运行中", modelName, attempt };
      }
      if (latestWait.errorKind === "rate_limit") {
        return { kind: "waiting", label: "模型服务限流 · 等待重试", modelName, attempt, startedAtMs };
      }
      if (latestWait.errorKind === "incomplete_stream") {
        return { kind: "reconnecting", label: "输出中断 · 正在重试", modelName, attempt, startedAtMs };
      }
      if (latestWait.errorKind === "no_first_chunk") {
        return { kind: "reconnecting", label: "未收到首段响应 · 正在重试", modelName, attempt, startedAtMs };
      }
      if (latestWait.errorKind === "heartbeat_timeout") {
        return { kind: "reconnecting", label: "上游无有效输出 · 正在重试", modelName, attempt, startedAtMs };
      }
      if (latestWait.errorKind === "network") {
        return {
          kind: "reconnecting",
          label: latestWait.requestSent === false ? "等待网络 · 正在重连" : "模型连接中断 · 正在重连",
          modelName,
          attempt,
          startedAtMs,
        };
      }
      return { kind: "reconnecting", label: "模型请求异常 · 正在重试", modelName, attempt, startedAtMs };
    }
  }

}

function waitingForBackground(events: EventRow[] | undefined, runId: string): Status | undefined {
  if (!events) return;
  for (let index = events.length - 1; index >= 0; index--) {
    const event = events[index];
    if (event.run_id !== runId || !parentEvent(event)) continue;
    if (event.act === "background_wait") {
      return event.state === "waiting" ? {kind:"waiting", label:"等待后台结果"} : undefined;
    }
    if (providerProgress.has(event.act)) return;
  }
}

export type RunFacts = {
  runtime?: Runtime;
  end?: EventRow;
  events?: EventRow[];
  runtimeReadFailed: boolean;
  awaitingApproval: boolean;
  interjectionHandoff?: boolean;
};

export function presentRunStatus({ runtime, end, events, runtimeReadFailed, awaitingApproval, interjectionHandoff }: RunFacts): Status | undefined {
  if (interjectionHandoff) return { kind: "running", label: "正在结合插话调整" };
  const phase = end ? end.status : runtime?.state;
  const runId = runtime?.run_id;

  const endWhy = typeof end?.why === "string" && end.why.trim() ? end.why.trim() : undefined;

  if (phase === "success" || phase === "completed") return;
  if (phase === "failed" || phase === "error" || phase === "paused") {
    const provider = runId ? providerStatus(events, runId, end, phase) : undefined;
    if (provider?.kind === "failed") return provider;
    return phase === "paused"
      ? { kind: "paused", label: "本轮已暂停", detail: endWhy }
      : { kind: "failed", label: "本轮运行失败", detail: endWhy };
  }
  if (phase === "interrupted") return { kind: "waiting", label: "本轮已中断", detail: endWhy };
  if (phase === "needs_human" || phase === "waiting_human") return { kind: "waiting", label: "等待回应" };
  if (phase === "stuck") return { kind: "failed", label: "本轮执行受阻", detail: endWhy };
  if (phase === "budget") return { kind: "waiting", label: "本轮达到运行上限", detail: endWhy };
  if (end) return unconfirmed;

  if (runtimeReadFailed) return runtime?.active ? unconfirmed : undefined;
  if (phase === "waiting_approval") return waitingForApproval;
  if (phase === "unknown" && runId) return unconfirmed;
  if (!runtime?.active) return;
  if (phase === "stopping") return { kind: "waiting", label: "正在停止" };
  if (awaitingApproval) return waitingForApproval;
  if (phase === "preparing") return { kind: "running", label: "准备中" };
  if (phase !== "running" || !runId) return unconfirmed;

  return providerStatus(events, runId, undefined, phase) ?? waitingForBackground(events, runId) ?? { kind: "running", label: "运行中" };
}

function formatDuration(seconds: number, t: UiTranslator): string {
  const whole = Math.max(0, Math.floor(seconds));
  if (whole < 60) return t("{n} 秒", { n: whole });
  const mins = Math.floor(whole / 60);
  const secs = whole % 60;
  return `${t("{n} 分", { n: mins })} ${t("{n} 秒", { n: secs })}`;
}

export function formatStatusSummary(status: Status, elapsedSec: number | undefined, t: UiTranslator): string {
  const parts: string[] = [t(status.label)];
  if (status.attempt && status.attempt > 1) {
    parts.push(status.kind === "failed" ? t("共 {n} 次", { n: status.attempt }) : t("第 {n} 次", { n: status.attempt }));
  }
  if (status.modelName) parts.push(status.modelName);
  if (typeof elapsedSec === "number" && elapsedSec >= 1) parts.push(formatDuration(elapsedSec, t));
  return parts.join(" · ");
}

export function ComposerFeedback({ runtime, end, events, runtimeReadFailed, awaitingApproval, interjectionHandoff, forceWaitingStatus, suppressWaitingStatus, sendFeedback, idleHint, error, onDismissError, notice, canResumeRun, resumingRun, children }: RunFacts & {
  forceWaitingStatus?: boolean;
  suppressWaitingStatus?: boolean;
  sendFeedback: string;
  idleHint: boolean;
  error?: string;
  onDismissError?: () => void;
  notice?: string;
  canResumeRun?: boolean;
  resumingRun?: boolean;
  children?: ReactNode;
}) {
  const { t } = useUiLanguage();
  // The draft can change on every keystroke. Recheck the event window only when its inputs change.
  const status = useMemo(() => presentRunStatus({ runtime, end, events, runtimeReadFailed, awaitingApproval, interjectionHandoff }),
    [runtime, end, events, runtimeReadFailed, awaitingApproval, interjectionHandoff]);
  // 常规运行、等待首段响应及瞬态过渡（状态暂未确认/正在停止/等待后台结果）已由光学眼与后台任务条承接，
  // 浮层提示条仅在真正需要关注的失败、重连、限流、暂停/中断或人工批准时显示。
  const transientWaiting = status?.kind === "waiting" && (
    status.label === unconfirmed.label || status.label === "正在停止" || status.label === "等待后台结果"
  );
  const baseVisibleStatus = status && status.kind !== "running" && !transientWaiting ? status : undefined;
  const staleWaitingApproval = Boolean(
    !runtime?.active &&
    !awaitingApproval &&
    baseVisibleStatus?.kind === "waiting" &&
    baseVisibleStatus.label === "等待批准",
  );
  const isSuppressibleWaiting = Boolean(
    baseVisibleStatus?.kind === "waiting" &&
    (baseVisibleStatus.label === "等待回应" || staleWaitingApproval),
  );
  const visibleStatus = suppressWaitingStatus && isSuppressibleWaiting
    ? undefined
    : forceWaitingStatus && (!baseVisibleStatus || staleWaitingApproval)
      ? { kind: "waiting" as const, label: "等待回应" as const }
      : baseVisibleStatus;
  const liveStartedAtMs = runtime?.active && !end ? visibleStatus?.startedAtMs : undefined;
  const [elapsedSec, setElapsedSec] = useState<number | undefined>(() =>
    liveStartedAtMs !== undefined ? Math.max(0, Math.floor((Date.now() - liveStartedAtMs) / 1000)) : undefined,
  );
  useEffect(() => {
    if (liveStartedAtMs === undefined) {
      setElapsedSec(undefined);
      return;
    }
    const sync = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - liveStartedAtMs) / 1000)));
    sync();
    const timer = window.setInterval(sync, 1000);
    return () => window.clearInterval(timer);
  }, [liveStartedAtMs]);
  const statusText = visibleStatus ? formatStatusSummary(visibleStatus, elapsedSec, t) : undefined;
  const statusDetail = visibleStatus?.detail ? visibleStatus.detail : undefined;
  const message = error || notice;
  const resumeHint = canResumeRun
    ? t(resumingRun ? "正在恢复…" : "点击 ▶ 继续原任务，或输入新消息")
    : "";
  const nonIdleFeedback = idleHint ? "" : sendFeedback;
  const feedbackText = message || (statusDetail && idleHint ? statusDetail : (resumeHint && idleHint ? resumeHint : nonIdleFeedback));
  if (!visibleStatus && !feedbackText && !error && !children) return null;
  return <div className="composer-feedback">
    <div className="composer-feedback-main">
      {visibleStatus && <span className="composer-run-status" role="status" aria-label={t("本轮运行状态")} data-state={visibleStatus.kind} title={statusDetail ? `${statusText} — ${statusDetail}` : statusText}>
        <span className="composer-run-mark" aria-hidden="true">
          {visibleStatus.kind === "reconnecting" && <UiIcon name="reload" />}
        </span>
        <span>{statusText}</span>
      </span>}
      {feedbackText && <span id="composer-feedback" className="composer-send-feedback" role={error ? "alert" : "status"}
        data-notice={!!message||undefined} title={message || resumeHint || undefined}>{feedbackText}</span>}
      {error && onDismissError && (
        <button type="button" className="composer-error-dismiss" aria-label={t("关闭提示")} title={t("关闭提示")} onClick={onDismissError}>
          <UiIcon name="close" size="sm" />
        </button>
      )}
      {children}
    </div>
  </div>;
}
