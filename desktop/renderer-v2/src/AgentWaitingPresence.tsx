// 在用户发消息后到模型首字节返回前，在正文流里给出即时、诚实的受理与等待反馈，避免界面空白造成卡死错觉。
// 主要引用方包括 `ConversationTimeline.tsx` 和 `NewConversationSetup.tsx`。

import { useEffect, useState } from "react";
import { parentEvent, type ConversationItem } from "./conversationProjection";
import type { EventRow } from "./generated";
import { ModotThinkingEye } from "./ModotThinkingEye";
import { useUiLanguage } from "./UiLanguage";
import type { UiTranslator } from "./uiMessages";
import "./agent-waiting-presence.css";

export type AgentWaitingPhase =
  | "creating"
  | "sending"
  | "accepted"
  | "preparing"
  | "waiting_model"
  | "continuing"
  | "stopping";

export type AgentWaitingState = {
  phase: AgentWaitingPhase;
  startedAt: number;
  modelLabel?: string;
  attempt?: number;
  interjected?: boolean;
};

type WaitingInput = {
  events: readonly EventRow[];
  items: readonly ConversationItem[];
  active?: boolean;
  runId?: string;
  runStatus?: string;
  hasOutcome?: boolean;
  awaitingApproval?: boolean;
  awaitingQuestion?: boolean;
  pendingSubmittedAt?: number;
  pendingActive?: boolean;
  anchorStartedAt?: number;
};

/** 根据当前发送态与后端真实事件，决定正文流底部是否展示「已受理 / 等待模型响应」指示行。 */
export function deriveWaitingState({
  events,
  items,
  active,
  runId,
  runStatus,
  hasOutcome,
  awaitingApproval,
  awaitingQuestion,
  pendingSubmittedAt,
  pendingActive,
  anchorStartedAt,
}: WaitingInput): AgentWaitingState | null {
  if (awaitingApproval || awaitingQuestion) return null;

  if (active && runId && !hasOutcome) {
    if (runStatus === "stopping") {
      return { phase: "stopping", startedAt: anchorStartedAt ?? Date.now() };
    }
    const runEvents = events.filter(event => event.run_id === runId && parentEvent(event));
    let lastRequest: EventRow | undefined;
    let latestRecovery: EventRow | undefined;
    let cliModelLabel: string | undefined;
    for (const event of runEvents) {
      if (event.act === "model_request_sent" || (event.act === "context_request" && event.purpose === "dialogue")) {
        lastRequest = event;
      }
      if (event.act === "provider_recovery" && (!event.role || event.role === "executor")) {
        latestRecovery = event;
      }
      if (event.act === "run_config" && event.crew === "cli") {
        const eng = typeof event.engine === "string" ? event.engine.trim() : "";
        const mod = typeof event.model === "string" ? event.model.trim() : "";
        if (eng) cliModelLabel = mod ? `${eng}:${mod}` : eng;
      }
    }
    const sent = lastRequest?.act === "model_request_sent" ? lastRequest : undefined;
    const retrySentInFlight =
      !!sent &&
      !!latestRecovery &&
      latestRecovery.state === "waiting" &&
      sent.seq > latestRecovery.seq;

    const runItems = items.filter(item => item.event.run_id === runId && parentEvent(item.event));
    const hasLiveOutput = runItems.some(item => {
      if (item.kind === "message" && item.streaming) return true;
      if (item.thoughtOnly && item.pendingExplanation) return true;
      if (item.kind === "activity") {
        const e = item.event;
        if (e.state === "running" || e.state === "waiting_approval") return true;
        if (e.act === "context_compaction" && e.state === "preparing") return true;
        if (e.act === "background_wait" && e.state === "waiting") return true;
        if (e.act === "provider_recovery" && e.state === "waiting") return !retrySentInFlight;
      }
      return false;
    });
    if (hasLiveOutput) return null;

    // 已经出现过助手错误条时不再把等待条叠在报错下方。
    if (runItems.some(item => item.kind === "error")) return null;

    const firstEventAtMs = (() => {
      for (const event of runEvents) {
        if (typeof event.at === "number" && Number.isFinite(event.at)) return Math.round(event.at * 1000);
      }
      return undefined;
    })();
    const startedAt = anchorStartedAt ?? pendingSubmittedAt ?? firstEventAtMs ?? Date.now();
    const sentAtMs =
      sent && typeof sent.at === "number" && Number.isFinite(sent.at) ? Math.round(sent.at * 1000) : undefined;
    const modelLabel =
      (typeof sent?.modelName === "string" && sent.modelName.trim()) ||
      (typeof latestRecovery?.modelName === "string" && latestRecovery.modelName.trim()) ||
      cliModelLabel ||
      undefined;
    const attempt =
      typeof sent?.attempt === "number" && sent.attempt > 0
        ? sent.attempt
        : retrySentInFlight && typeof latestRecovery?.attempt === "number" && latestRecovery.attempt > 0
          ? latestRecovery.attempt
          : undefined;
    const lastItem = runItems.reduce<ConversationItem | undefined>((previous, item) =>
      item.role !== "user" ? item : previous, undefined);
    const lastStep = lastItem?.event;
    if (retrySentInFlight) {
      return { phase: "waiting_model", startedAt: sentAtMs ?? startedAt, modelLabel, attempt };
    }
    if (lastStep) {
      if (sent && sent.seq > lastStep.seq) {
        return { phase: "waiting_model", startedAt: sentAtMs ?? startedAt, modelLabel, attempt };
      }
      // 正式总结回复已定稿（streaming 刚变为 false、end 事件尚在落盘途中）时，
      // 绝不再回到 continuing 等待态，避免已退场的光学眼在正文即将展示完前突然跳出一下。
      if (
        lastItem &&
        lastItem.kind === "message" &&
        !lastItem.streaming &&
        lastItem.event.toolPrelude !== true &&
        lastItem.event.toolPreludeFallback !== true &&
        lastItem.event.act !== "ask_human" &&
        lastItem.event.act !== "needs_human" &&
        lastItem.event.act !== "video_generation_result"
      ) {
        return null;
      }
      const stepAtMs =
        typeof lastStep.at === "number" && Number.isFinite(lastStep.at) ? Math.round(lastStep.at * 1000) : undefined;
      return { phase: "continuing", startedAt: stepAtMs ?? startedAt, modelLabel };
    }
    if (sent) {
      return { phase: "waiting_model", startedAt: sentAtMs ?? startedAt, modelLabel, attempt };
    }
    const preparing = runStatus === "preparing" || runStatus === "running" || runEvents.some(event =>
      event.act === "run_config" || event.act === "execution_config" || event.act === "prep" || event.act === "user",
    );
    if (preparing) {
      return { phase: "preparing", startedAt };
    }
    return { phase: "accepted", startedAt };
  }

  // 刚点发送、后端尚未回传 runId 的 0ms 窗口：立刻给出受理反馈，不等第一次轮询。
  if (pendingActive && typeof pendingSubmittedAt === "number") {
    return { phase: "sending", startedAt: pendingSubmittedAt };
  }
  return null;
}

export function formatWaitingPrimaryCopy(
  { phase, modelLabel, attempt, interjected }: Pick<AgentWaitingState, "phase" | "modelLabel" | "attempt" | "interjected">,
  t: UiTranslator,
): string {
  if (interjected && phase !== "stopping") {
    if (phase === "waiting_model" && modelLabel) {
      return t("已收到插话，等待 {model} 调整…", { model: modelLabel });
    }
    return t("已收到插话，正在结合调整…");
  }
  switch (phase) {
    case "creating":
      return t("Modot 已受理，正在建立会话…");
    case "sending":
      return t("Modot 已受理，正在送入本轮…");
    case "accepted":
      return t("Modot 已受理，正在启动本轮…");
    case "preparing":
      return t("Modot 已受理，正在准备上下文…");
    case "continuing":
      return modelLabel
        ? t("步骤已完成，等待 {model} 继续…", { model: modelLabel })
        : t("步骤已完成，正在等待模型继续…");
    case "stopping":
      return t("正在停止本轮运行…");
    case "waiting_model":
    default:
      if (attempt && attempt > 1) {
        return modelLabel
          ? t("已向 {model} 发起第 {n} 次请求，正在等待首段响应…", { model: modelLabel, n: attempt })
          : t("已发起第 {n} 次请求，正在等待首段响应…", { n: attempt });
      }
      return modelLabel
        ? t("已发送给 {model}，正在等待响应…", { model: modelLabel })
        : t("已发送给模型，正在等待响应…");
  }
}

export function isSlowWaitingPhase(phase: AgentWaitingPhase): boolean {
  return phase === "waiting_model" || phase === "continuing" || phase === "preparing";
}

export function formatWaitingSlowHint(phase: AgentWaitingPhase, t: UiTranslator): string {
  if (phase === "preparing") {
    return t("正在启动引擎并装载历史上下文，冷启动或长上下文可能耗时较久，Modot 正在持续等待…");
  }
  return t("思考或长上下文模型首次响应可能需要几秒，Modot 正在持续等待…");
}

export function AgentWaitingPresence({
  phase,
  startedAt,
  modelLabel,
  attempt,
}: AgentWaitingState) {
  const { t } = useUiLanguage();
  const [elapsedSec, setElapsedSec] = useState(() =>
    Math.max(0, Math.floor((Date.now() - startedAt) / 1000)),
  );

  useEffect(() => {
    const sync = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    sync();
    const timer = window.setInterval(sync, 1000);
    return () => window.clearInterval(timer);
  }, [startedAt]);

  const primaryCopy = formatWaitingPrimaryCopy({ phase, modelLabel, attempt }, t);

  const showSlowHint = isSlowWaitingPhase(phase) && elapsedSec >= 6;

  return (
    <article
      className="conversation-item agent-waiting"
      data-agent-waiting={phase}
      role="status"
      aria-live="polite"
    >
      <div className="agent-waiting-row">
        <span className="agent-waiting-mark" data-stopping={phase === "stopping" || undefined} aria-hidden="true">
          {phase === "stopping" ? (
            <>
              <span className="agent-waiting-ring" />
              <span className="agent-waiting-core" />
            </>
          ) : (
            <ModotThinkingEye size="lg" mode="waiting" />
          )}
        </span>
        <span className="agent-waiting-label" data-shimmer={phase !== "stopping" || undefined}>
          {primaryCopy}
        </span>
        {elapsedSec >= 1 && (
          <span className="agent-waiting-elapsed">{t("{n} 秒", { n: elapsedSec })}</span>
        )}
      </div>
      {showSlowHint && (
        <p className="agent-waiting-hint">
          {formatWaitingSlowHint(phase, t)}
        </p>
      )}
    </article>
  );
}
