// MOSS 活体核心：在正常模式下呈现光学眼 + 稳态意图标题 + 平滑流动的实时思考视窗；
// 在极简模式或减弱动效下完全静止、仅保留清晰的高熵标题与计时，避免动画负担。

import { memo, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import {
  formatWaitingPrimaryCopy,
  formatWaitingSlowHint,
  isSlowWaitingPhase,
  type AgentWaitingState,
} from "./AgentWaitingPresence";
import type { ConversationItem } from "./conversationProjection";
import { ModotThinkingEye, type EyeChoreographyPhase } from "./ModotThinkingEye";
import { StepDisclosure } from "./StepDisclosure";
import {
  extractThoughtHeadline,
  extractThoughtLiveTail,
  type LiveCoreActivity,
  type OpticalEyeMode,
} from "./timelineSummaries";
import { useUiLanguage } from "./UiLanguage";
import "./modot-live-core.css";

const NOOP = () => {};

function formatCompactElapsed(sec: number): string {
  return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}m ${String(sec % 60).padStart(2, "0")}s`;
}

/** 对快速变化的思考标题做轻度节流，确保主行标题始终稳态可读，不被高频 token 闪得看不清。 */
export function useThrottledHeadline(raw: string, active: boolean, intervalMs = 1200): string {
  const [shown, setShown] = useState(raw);
  const lastUpdatedAt = useRef(0);
  const timer = useRef<number>(0);

  useEffect(() => {
    window.clearTimeout(timer.current);
    if (!active || !raw || !shown) {
      lastUpdatedAt.current = Date.now();
      setShown(raw);
      return;
    }
    if (raw === shown) return;
    const elapsed = Date.now() - lastUpdatedAt.current;
    if (elapsed >= intervalMs) {
      lastUpdatedAt.current = Date.now();
      setShown(raw);
      return;
    }
    timer.current = window.setTimeout(() => {
      lastUpdatedAt.current = Date.now();
      setShown(raw);
    }, intervalMs - elapsed);
    return () => window.clearTimeout(timer.current);
  }, [raw, active, intervalMs, shown]);

  useEffect(() => () => window.clearTimeout(timer.current), []);
  return shown || raw;
}

/** 正常模式专用的双行实时思考流动视窗：填满恒定双行副槽并平滑贴底，仅在超出两行时开启顶部柔和羽化。 */
export const LiveThoughtTicker = memo(function LiveThoughtTicker({
  explanation,
  enabled,
}: {
  explanation: string | undefined;
  enabled: boolean;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const rafRef = useRef<number>(0);
  const [scrolled, setScrolled] = useState(false);
  const tail = enabled ? extractThoughtLiveTail(explanation, 420) : "";

  useLayoutEffect(() => {
    const view = viewportRef.current;
    if (!enabled || !view || !tail) {
      setScrolled(false);
      return;
    }
    const overflowing = view.scrollHeight > view.clientHeight + 2;
    setScrolled(overflowing);
    const step = () => {
      const target = Math.max(0, view.scrollHeight - view.clientHeight);
      const diff = target - view.scrollTop;
      if (diff <= 1) {
        view.scrollTop = target;
        rafRef.current = 0;
        return;
      }
      view.scrollTop += Math.max(1.5, diff * 0.28);
      rafRef.current = window.requestAnimationFrame(step);
    };
    window.cancelAnimationFrame(rafRef.current);
    rafRef.current = window.requestAnimationFrame(step);
    return () => window.cancelAnimationFrame(rafRef.current);
  }, [tail, enabled]);

  if (!enabled || !tail) return null;
  return (
    <div
      className="modot-live-ticker"
      data-modot-live-ticker
      data-scrolled={scrolled ? "true" : undefined}
      ref={viewportRef}
      aria-hidden="true"
    >
      <div className="modot-live-ticker-track">{tail}</div>
    </div>
  );
});

/** 从思考内容提炼单行高熵标题：无实质摘要时回退基础标签，始终保留可访问语义标签。 */
export function ThoughtHeadlineLabel({
  baseLabel,
  explanation,
  running,
  prefix,
}: {
  baseLabel: string;
  explanation?: string;
  running: boolean;
  prefix?: string;
}) {
  const raw = extractThoughtHeadline(explanation, { live: running, maxChars: running ? 34 : 42 });
  const headline = useThrottledHeadline(raw, running, 1200);
  const labelRef = useRef<HTMLSpanElement>(null);
  const prevHeadline = useRef(headline);

  useLayoutEffect(() => {
    const prev = prevHeadline.current;
    prevHeadline.current = headline;
    const node = labelRef.current;
    if (
      !running ||
      !node ||
      !headline ||
      !prev ||
      prev === headline ||
      document.documentElement.dataset.interfaceMode === "minimal" ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const anim = node.animate(
      [
        { opacity: 0.52 },
        { opacity: 1 },
      ],
      { duration: 180, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
    return () => anim.cancel();
  }, [headline, running]);

  if (!headline) {
    return (
      <span className="conversation-step-label" data-running={running || undefined}>
        {baseLabel}
      </span>
    );
  }
  return (
    <>
      <span className="conversation-step-label sr-only" data-running={running || undefined}>
        {baseLabel}
      </span>
      <span className="step-headline" ref={labelRef} data-running={running || undefined}>
        {prefix ? `${prefix} · ${headline}` : headline}
      </span>
    </>
  );
}

export type LiveAnchorMode =
  | {
      kind: "waiting";
      waiting: AgentWaitingState;
    }
  | {
      kind: "thought";
      item: ConversationItem;
      baseLabel: string;
      titleAttr: string;
      open: boolean;
      onToggle: (open: boolean) => void;
      startedAt: number;
      renderBody: (showThought: boolean) => ReactNode;
    }
  | {
      kind: "activity";
      activity: LiveCoreActivity;
    };

export type SmoothStageExitSnapshot = {
  eyeMode: OpticalEyeMode;
  title: string;
  detail?: string;
  showDetail?: boolean;
};

/**
 * 统一活跃执行容器：
 * - 运行期间保持自然流式布局，不再高频劫持高度动画去和外层滚动监听器打架；
 * - 切入正式总结正文或结束本轮时，在原位渲染与活体锚点像素级等高的光学眼残影并做 880ms 柔和原地溶出，
 *   待彻底淡出后再通知外层一并浮现折叠条与正文，绝不抢跑、不缩形、不闪回。
 */
export function SmoothRunStage({
  visible = true,
  hasTrail,
  hasAnchor,
  minimal,
  interjectionAck = false,
  interjectionPhase,
  freshEnter = false,
  resumedMount = false,
  exitSnapshot,
  onExitComplete,
  children,
}: {
  visible?: boolean;
  hasTrail: boolean;
  hasAnchor: boolean;
  minimal: boolean;
  glideSeq?: number;
  interjectionAck?: boolean;
  interjectionPhase?: EyeChoreographyPhase;
  freshEnter?: boolean;
  resumedMount?: boolean;
  exitSnapshot?: SmoothStageExitSnapshot;
  onExitComplete?: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const prevHeight = useRef(0);
  const animRef = useRef<Animation | null>(null);
  const timerRef = useRef<number>(0);
  const exitingRef = useRef(false);
  const freshEnterLatchedRef = useRef(false);
  const onExitCompleteRef = useRef(onExitComplete);
  onExitCompleteRef.current = onExitComplete;
  const [retained, setRetained] = useState(visible);
  const snapshotRef = useRef<SmoothStageExitSnapshot | undefined>(exitSnapshot);

  if (visible) {
    if (exitSnapshot) snapshotRef.current = exitSnapshot;
    if (freshEnter && !exitingRef.current) freshEnterLatchedRef.current = true;
    if (!retained) setRetained(true);
  } else {
    freshEnterLatchedRef.current = false;
  }

  function measureNaturalHeight(el: HTMLElement): number {
    const innerEl = innerRef.current;
    if (!innerEl) return el.getBoundingClientRect().height;
    const cs = getComputedStyle(el);
    const borderY = (parseFloat(cs.borderTopWidth) || 0) + (parseFloat(cs.borderBottomWidth) || 0);
    return innerEl.getBoundingClientRect().height + borderY;
  }

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const sampleHeight = () => {
      if (!animRef.current && !exitingRef.current) {
        prevHeight.current = el.getBoundingClientRect().height;
      }
    };
    sampleHeight();
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(sampleHeight) : null;
    observer?.observe(el);
    if (innerRef.current) observer?.observe(innerRef.current);
    return () => observer?.disconnect();
  }, [retained]);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const skipMotion = minimal || document.hidden || matchMedia("(prefers-reduced-motion: reduce)").matches;

    if (!visible) {
      if (!retained) return;
      if (skipMotion || !snapshotRef.current) {
        window.clearTimeout(timerRef.current);
        animRef.current?.cancel();
        animRef.current = null;
        exitingRef.current = false;
        prevHeight.current = 0;
        setRetained(false);
        onExitCompleteRef.current?.();
        return;
      }
      if (exitingRef.current) return;
      const rect = el.getBoundingClientRect();
      const exitNatural = Math.max(44, measureNaturalHeight(el));
      const from = Math.max(prevHeight.current, rect.height, exitNatural);
      const feed = el.closest("#feed") as HTMLElement | null;
      const feedRect = feed?.getBoundingClientRect();
      // 只有光学眼所在的舞台底部已移出可视区时才跳过退场；高舞台顶部超出视口不再误判为不可见而瞬间消失。
      const offscreen =
        rect.bottom <= (feedRect ? feedRect.top + 24 : 24) ||
        rect.top >= (feedRect ? feedRect.bottom : window.innerHeight);
      animRef.current?.cancel();
      animRef.current = null;
      if (from < 2 || offscreen) {
        if (feed) feed.dataset.modotStageCollapsedAt = String(performance.now());
        prevHeight.current = 0;
        snapshotRef.current = undefined;
        setRetained(false);
        onExitCompleteRef.current?.();
        return;
      }
      exitingRef.current = true;
      const cs = getComputedStyle(el);
      let onFeedScroll: (() => void) | null = null;
      const finishExit = () => {
        // 卸载前先钉死不可见与零高，杜绝 WAAPI 结束瞬间与 React 卸载之间把光学眼残影闪回一帧。
        el.style.opacity = "0";
        el.style.height = "0px";
        if (feed) feed.dataset.modotStageCollapsedAt = String(performance.now());
        if (feed && onFeedScroll) {
          feed.removeEventListener("scroll", onFeedScroll);
          onFeedScroll = null;
        }
        window.clearTimeout(timerRef.current);
        timerRef.current = 0;
        animRef.current = null;
        exitingRef.current = false;
        prevHeight.current = 0;
        snapshotRef.current = undefined;
        setRetained(false);
        onExitCompleteRef.current?.();
      };
      const hasTrailAbove = from > exitNatural + 8;
      const keyframes: Keyframe[] = hasTrailAbove
        ? [
            {
              offset: 0,
              height: `${from}px`,
              opacity: 1,
              transform: "scale(1)",
              marginTop: cs.marginTop,
              marginBottom: cs.marginBottom,
            },
            {
              offset: 0.24,
              height: `${exitNatural}px`,
              opacity: 1,
              transform: "scale(1)",
              marginTop: cs.marginTop,
              marginBottom: cs.marginBottom,
            },
            {
              offset: 0.78,
              height: `${exitNatural}px`,
              opacity: 0,
              transform: "scale(0.975)",
              marginTop: cs.marginTop,
              marginBottom: cs.marginBottom,
            },
            {
              offset: 1,
              height: "0px",
              opacity: 0,
              transform: "scale(0.97)",
              marginTop: "0px",
              marginBottom: "0px",
              borderTopWidth: "0px",
              borderBottomWidth: "0px",
            },
          ]
        : [
            {
              offset: 0,
              height: `${exitNatural}px`,
              opacity: 1,
              transform: "scale(1)",
              marginTop: cs.marginTop,
              marginBottom: cs.marginBottom,
            },
            {
              offset: 0.76,
              height: `${exitNatural}px`,
              opacity: 0,
              transform: "scale(0.975)",
              marginTop: cs.marginTop,
              marginBottom: cs.marginBottom,
            },
            {
              offset: 1,
              height: "0px",
              opacity: 0,
              transform: "scale(0.97)",
              marginTop: "0px",
              marginBottom: "0px",
              borderTopWidth: "0px",
              borderBottomWidth: "0px",
            },
          ];
      const anim = el.animate(keyframes, {
        duration: 880,
        easing: "cubic-bezier(0.4, 0, 0.2, 1)",
        fill: "both",
      });
      animRef.current = anim;
      if (feed) {
        onFeedScroll = () => {
          if (animRef.current !== anim) return;
          const r = el.getBoundingClientRect();
          const fr = feed.getBoundingClientRect();
          if (r.bottom <= fr.top) {
            el.style.opacity = "0";
            el.style.height = "0px";
            anim.cancel();
            finishExit();
          }
        };
        feed.addEventListener("scroll", onFeedScroll, { passive: true });
      }
      timerRef.current = window.setTimeout(() => {
        if (animRef.current === anim) {
          el.style.opacity = "0";
          el.style.height = "0px";
          anim.cancel();
          finishExit();
        }
      }, 980);
      void anim.finished.then(
        () => {
          if (animRef.current === anim) finishExit();
        },
        () => {},
      );
      return;
    }

    // 舞台切回活跃态：立刻清理残留退场样式，恢复纯自然流式高度，绝不对运行中内容强套 WAAPI 高度动画。
    if (animRef.current || exitingRef.current || el.style.opacity || el.style.height) {
      window.clearTimeout(timerRef.current);
      timerRef.current = 0;
      animRef.current?.cancel();
      animRef.current = null;
      exitingRef.current = false;
      el.style.opacity = "";
      el.style.height = "";
    }
    prevHeight.current = el.getBoundingClientRect().height;
  });

  useLayoutEffect(() => () => {
    window.clearTimeout(timerRef.current);
    timerRef.current = 0;
    animRef.current?.cancel();
    animRef.current = null;
    exitingRef.current = false;
  }, []);

  if (!visible && !retained) return null;
  const exiting = !visible;
  const ghost = exiting ? snapshotRef.current : undefined;

  return (
    <section
      ref={ref}
      className={exiting ? "modot-run-stage modot-run-stage--exiting" : "modot-run-stage"}
      data-modot-run-stage={exiting ? undefined : ""}
      data-modot-run-stage-exiting={exiting ? "true" : undefined}
      data-has-trail={!exiting && hasTrail ? "true" : undefined}
      data-has-anchor={exiting ? "true" : hasAnchor ? "true" : undefined}
      data-interjection-ack={!exiting && interjectionAck ? "true" : undefined}
      data-interjection-phase={!exiting ? interjectionPhase : undefined}
      data-fresh-enter={!exiting && (freshEnter || freshEnterLatchedRef.current) ? "true" : undefined}
      data-resumed-mount={!exiting && resumedMount ? "true" : undefined}
      aria-hidden={exiting || undefined}
    >
      <div ref={innerRef} className="modot-run-stage-inner">
        {exiting && ghost ? (
          <div className="modot-run-stage-exit-row">
            <span className="modot-anchor-eye" aria-hidden="true">
              <ModotThinkingEye size="lg" mode={ghost.eyeMode} />
            </span>
            <div className="modot-anchor-copy">
              <div className="modot-anchor-head">
                <span className="modot-run-stage-exit-title">{ghost.title}</span>
              </div>
              {!minimal && ghost.showDetail !== false && (
                <div className="modot-anchor-detail">
                  <p className="modot-anchor-detail-text">{ghost.detail || ""}</p>
                </div>
              )}
            </div>
          </div>
        ) : (
          children
        )}
      </div>
    </section>
  );
}

/**
 * 统一常驻的 MOSS 活体锚点：跨等待、思考、过渡语、工具执行与重连全程共用同一个 DOM 骨架与光学眼，
 * 彻底消除动作衔接时的图标闪灭、旋转归零与入场抽搐。
 */
export function ModotLiveAnchor({
  mode,
  minimal,
  pulseKey,
  choreographyPhase,
}: {
  mode: LiveAnchorMode;
  minimal: boolean;
  pulseKey?: number;
  choreographyPhase?: EyeChoreographyPhase;
}) {
  const { t } = useUiLanguage();
  const startedAt =
    mode.kind === "waiting"
      ? mode.waiting.startedAt
      : mode.kind === "thought"
        ? mode.startedAt
        : mode.activity.startedAt;
  const [elapsedSec, setElapsedSec] = useState(() =>
    Math.max(0, Math.floor((Date.now() - startedAt) / 1000)),
  );

  useEffect(() => {
    const sync = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    sync();
    const id = window.setInterval(sync, 1000);
    return () => window.clearInterval(id);
  }, [startedAt]);

  const eyeMode: OpticalEyeMode =
    mode.kind === "waiting"
      ? mode.waiting.phase === "stopping"
        ? "recovery"
        : "waiting"
      : mode.kind === "thought"
        ? "thinking"
        : mode.activity.eyeMode;

  const isThought = mode.kind === "thought";
  const isWaiting = mode.kind === "waiting";
  const isActivity = mode.kind === "activity";

  const articleClass = isThought
    ? "conversation-item activity modot-live-anchor"
    : isWaiting
      ? "conversation-item modot-live-anchor agent-waiting"
      : "conversation-item modot-live-anchor modot-live-core";

  const waitingCopy = isWaiting ? formatWaitingPrimaryCopy(mode.waiting, t) : "";
  const showSlowHint = isWaiting && isSlowWaitingPhase(mode.waiting.phase) && elapsedSec >= 6;
  const headRef = useRef<HTMLDivElement>(null);
  const detailRef = useRef<HTMLDivElement>(null);
  const transitionKey = isThought
    ? `thought:${mode.item.id}`
    : isWaiting
      ? `waiting:${mode.waiting.phase}:${waitingCopy}`
      : `activity:${mode.activity.eyeMode}:${mode.activity.title}`;
  const prevTransitionKey = useRef(transitionKey);
  const detailKey = isThought
    ? `thought:${mode.item.id}`
    : isWaiting
      ? `waiting:${showSlowHint ? `slow:${mode.waiting.phase}` : mode.waiting.phase}`
      : `activity:${mode.activity.ticker ?? ""}`;
  const prevDetailKey = useRef(detailKey);

  // 主行与双行副槽各自做柔和淡切；外框高度跨思考/工具/等待恒定不变，消除突兀缩放与位移。
  useLayoutEffect(() => {
    const prev = prevTransitionKey.current;
    prevTransitionKey.current = transitionKey;
    const node = headRef.current;
    if (
      !node ||
      minimal ||
      prev === transitionKey ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const anim = node.animate(
      [
        { opacity: 0.45 },
        { opacity: 1 },
      ],
      { duration: 180, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
    return () => anim.cancel();
  }, [transitionKey, minimal]);

  useLayoutEffect(() => {
    const prev = prevDetailKey.current;
    prevDetailKey.current = detailKey;
    const node = detailRef.current;
    if (
      !node ||
      minimal ||
      prev === detailKey ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const anim = node.animate(
      [
        { opacity: 0.32 },
        { opacity: 1 },
      ],
      { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
    return () => anim.cancel();
  }, [detailKey, minimal]);

  const showDetailSlot = !minimal && !(isThought && mode.open);
  const showThoughtTicker = isThought && showDetailSlot && !!mode.item.explanation;

  return (
    <article
      className={articleClass}
      data-modot-live-anchor={mode.kind}
      data-agent-waiting={isWaiting ? mode.waiting.phase : undefined}
      data-live-thought-core={isThought ? "true" : undefined}
      data-modot-live-core={isActivity ? mode.activity.eyeMode : undefined}
      data-conversation-item-id={isThought ? mode.item.id : undefined}
      data-role={isThought ? mode.item.role : undefined}
      data-history-run={isThought ? mode.item.event.run_id : undefined}
      data-history-offset={isThought ? mode.item.event.sourceOffset : undefined}
      role={isThought ? undefined : "status"}
      aria-live={isThought ? undefined : "polite"}
    >
      <StepDisclosure
        className={isThought ? "step-disclosure" : "modot-anchor-disclosure"}
        open={isThought ? mode.open : false}
        onOpen={isThought ? mode.onToggle : NOOP}
        interactive={isThought}
        summary={
          <summary
            aria-expanded={isThought ? mode.open : undefined}
            tabIndex={isThought ? undefined : -1}
          >
            <span
              className="modot-anchor-eye"
              data-stopping={isWaiting && mode.waiting.phase === "stopping" ? "true" : undefined}
              aria-hidden="true"
            >
              <ModotThinkingEye size="lg" mode={eyeMode} pulseKey={pulseKey} choreographyPhase={choreographyPhase} />
            </span>
            <div
              className={isThought ? "modot-anchor-copy modot-anchor-thought-copy" : "modot-anchor-copy"}
            >
              <div className="modot-anchor-head" ref={headRef}>
                {isThought && (
                  <>
                    <span className="tool-call-title" title={mode.titleAttr}>
                      {showThoughtTicker ? (
                        <>
                          <span className="conversation-step-label sr-only" data-running="true">
                            {mode.baseLabel}
                          </span>
                          <span className="step-headline" data-running="true">
                            {t("正在思考")}
                          </span>
                        </>
                      ) : (
                        <ThoughtHeadlineLabel
                          baseLabel={mode.baseLabel}
                          explanation={mode.item.explanation}
                          running={true}
                          prefix={t("正在思考")}
                        />
                      )}
                    </span>
                    {elapsedSec >= 1 && (
                      <small className="tool-call-status">
                        <span className="tool-call-elapsed">{formatCompactElapsed(elapsedSec)}</span>
                      </small>
                    )}
                  </>
                )}
                {isWaiting && (
                  <>
                    <span
                      className="agent-waiting-label"
                      data-shimmer={mode.waiting.phase !== "stopping" || undefined}
                    >
                      {waitingCopy}
                    </span>
                    {elapsedSec >= 1 && (
                      <span className="agent-waiting-elapsed">{t("{n} 秒", { n: elapsedSec })}</span>
                    )}
                  </>
                )}
                {isActivity && (
                  <>
                    <span className="modot-live-core-title" data-shimmer={!minimal || undefined}>
                      {mode.activity.title}
                    </span>
                    {elapsedSec >= 1 && (
                      <span className="modot-live-core-elapsed">{t("{n} 秒", { n: elapsedSec })}</span>
                    )}
                  </>
                )}
              </div>
              {showDetailSlot && (
                <div className="modot-anchor-detail" ref={detailRef}>
                  {isThought ? (
                    mode.item.explanation ? (
                      <LiveThoughtTicker explanation={mode.item.explanation} enabled={true} />
                    ) : (
                      <p className="modot-anchor-detail-text">{t("正在整理思路…")}</p>
                    )
                  ) : isWaiting ? (
                    <p className="modot-anchor-detail-text">
                      {showSlowHint
                        ? formatWaitingSlowHint(mode.waiting.phase, t)
                        : t("正在等待模型返回下一步…")}
                    </p>
                  ) : (
                    <p
                      className="modot-anchor-detail-text"
                      title={mode.activity.ticker || undefined}
                    >
                      {mode.activity.ticker || t("正在执行当前步骤并等待返回…")}
                    </p>
                  )}
                </div>
              )}
            </div>
          </summary>
        }
      >
        {present => (isThought ? <div className="tool-call-body">{mode.renderBody(present)}</div> : null)}
      </StepDisclosure>
    </article>
  );
}

/** 运行中在工具/准备/重连阶段常驻底部的 MOSS 活体核心条。 */
export function ModotLiveCore({
  activity,
  minimal,
}: {
  activity: LiveCoreActivity;
  minimal: boolean;
}) {
  const { t } = useUiLanguage();
  const [elapsedSec, setElapsedSec] = useState(() =>
    Math.max(0, Math.floor((Date.now() - activity.startedAt) / 1000)),
  );

  useEffect(() => {
    const sync = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - activity.startedAt) / 1000)));
    sync();
    const id = window.setInterval(sync, 1000);
    return () => window.clearInterval(id);
  }, [activity.startedAt]);

  return (
    <article
      className="conversation-item modot-live-core"
      data-modot-live-core={activity.eyeMode}
      role="status"
      aria-live="polite"
    >
      <div className="modot-live-core-main">
        <span className="modot-live-core-eye">
          <ModotThinkingEye size="lg" mode={activity.eyeMode} />
        </span>
        <div className="modot-live-core-copy">
          <div className="modot-live-core-head">
            <span className="modot-live-core-title" data-shimmer={!minimal || undefined}>
              {activity.title}
            </span>
            {elapsedSec >= 1 && (
              <span className="modot-live-core-elapsed">{t("{n} 秒", { n: elapsedSec })}</span>
            )}
          </div>
          {!minimal && activity.ticker && (
            <div className="modot-live-core-sub" title={activity.ticker}>
              {activity.ticker}
            </div>
          )}
        </div>
      </div>
    </article>
  );
}
