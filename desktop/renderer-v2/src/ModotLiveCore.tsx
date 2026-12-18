// MOSS 活体核心：在正常模式下呈现光学眼 + 稳态意图标题 + 平滑流动的实时思考视窗；
// 在极简模式或减弱动效下完全静止、仅保留清晰的高熵标题与计时，避免动画负担。

import { memo, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { formatWaitingPrimaryCopy, type AgentWaitingState } from "./AgentWaitingPresence";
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

/** 正常模式专用的双行实时思考流动视窗：平滑向上缓动贴底，营造 AI 高速运转质感而不撑跳布局。 */
export const LiveThoughtTicker = memo(function LiveThoughtTicker({
  explanation,
  enabled,
}: {
  explanation: string | undefined;
  enabled: boolean;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const rafRef = useRef<number>(0);
  const tail = enabled ? extractThoughtLiveTail(explanation, 420) : "";

  useLayoutEffect(() => {
    const view = viewportRef.current;
    if (!enabled || !view || !tail) return;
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
    <div className="modot-live-ticker" data-modot-live-ticker ref={viewportRef} aria-hidden="true">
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
        { opacity: 0.34, transform: "translate3d(0, 3px, 0)" },
        { opacity: 1, transform: "translate3d(0, 0, 0)" },
      ],
      { duration: 220, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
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
};

/**
 * 统一活跃执行容器：
 * - 运行期间通过 WAAPI 监听步骤增减/折叠并做 220ms 柔和高度缓动；
 * - 切入正式总结正文或结束本轮时，在原位渲染无重复 DOM 语义的轻量光学眼残影并做 620ms 柔和呼气 + 收束溶出，
 *   让 MOSS 光学眼从容淡出并拉高答案期待感，绝不 0ms 闪没，也不在退场期残留重复的 article / 等待节点；极简与减弱动效零动画。
 */
export function SmoothRunStage({
  visible = true,
  hasTrail,
  hasAnchor,
  minimal,
  glideSeq = 0,
  interjectionAck = false,
  interjectionPhase,
  freshEnter = false,
  resumedMount = false,
  exitSnapshot,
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
  children: ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const prevHeight = useRef(0);
  const lastAnchorTopRef = useRef<number | null>(null);
  const prevGlideSeqRef = useRef(glideSeq);
  const animRef = useRef<Animation | null>(null);
  const animStateRef = useRef<{ kind: "height" | "glide" | "exit"; targetHeight: number } | null>(null);
  const timerRef = useRef<number>(0);
  const exitingRef = useRef(false);
  const [retained, setRetained] = useState(visible);
  const snapshotRef = useRef<SmoothStageExitSnapshot | undefined>(exitSnapshot);

  if (visible) {
    if (exitSnapshot) snapshotRef.current = exitSnapshot;
    if (!retained) setRetained(true);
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
    const sampleAnchor = () => {
      if (!animRef.current && !exitingRef.current) {
        prevHeight.current = el.getBoundingClientRect().height;
        const anchorEl = el.querySelector<HTMLElement>("[data-modot-live-anchor]") ?? el;
        lastAnchorTopRef.current = anchorEl.getBoundingClientRect().top;
      }
    };
    sampleAnchor();
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(sampleAnchor) : null;
    observer?.observe(el);
    if (innerRef.current) observer?.observe(innerRef.current);
    const feed = el.closest("#feed") as HTMLElement | null;
    feed?.addEventListener("scroll", sampleAnchor, { passive: true });
    return () => {
      observer?.disconnect();
      feed?.removeEventListener("scroll", sampleAnchor);
    };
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
        animStateRef.current = null;
        exitingRef.current = false;
        prevHeight.current = 0;
        setRetained(false);
        return;
      }
      if (exitingRef.current) return;
      const rect = el.getBoundingClientRect();
      const from = Math.max(prevHeight.current, rect.height);
      const exitNatural = measureNaturalHeight(el);
      const feed = el.closest("#feed") as HTMLElement | null;
      const feedRect = feed?.getBoundingClientRect();
      const offscreen =
        rect.bottom <= (feedRect ? feedRect.top : 0) ||
        rect.top >= (feedRect ? feedRect.bottom : window.innerHeight) ||
        (!!feed && feed.scrollHeight - feed.clientHeight > 240 && rect.top < (feedRect ? feedRect.top + 160 : 160));
      animRef.current?.cancel();
      animRef.current = null;
      animStateRef.current = null;
      if (from < 2 || offscreen) {
        if (feed) feed.dataset.modotStageCollapsedAt = String(performance.now());
        prevHeight.current = 0;
        snapshotRef.current = undefined;
        setRetained(false);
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
        animStateRef.current = null;
        exitingRef.current = false;
        prevHeight.current = 0;
        snapshotRef.current = undefined;
        setRetained(false);
      };
      // 若退场前容器包含较高桌面卡/轨迹，前段立刻收束至退场光学眼自身高度，杜绝留出大片黑色空框。
      const midHeight = Math.min(from, Math.max(exitNatural, 44));
      const anim = el.animate(
        [
          {
            offset: 0,
            height: `${from}px`,
            opacity: 1,
            transform: "scale(1)",
            marginTop: cs.marginTop,
            marginBottom: cs.marginBottom,
          },
          {
            offset: 0.32,
            height: `${midHeight}px`,
            opacity: 0.76,
            transform: "scale(0.992)",
            marginTop: cs.marginTop,
            marginBottom: cs.marginBottom,
          },
          {
            offset: 1,
            height: "0px",
            opacity: 0,
            transform: "scale(0.978)",
            marginTop: "0px",
            marginBottom: "0px",
            borderTopWidth: "0px",
            borderBottomWidth: "0px",
          },
        ],
        { duration: 540, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "both" },
      );
      animRef.current = anim;
      animStateRef.current = { kind: "exit", targetHeight: 0 };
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
          // 取消 fill: "both" 前先钉死不可见与零高，防止兜底收尾瞬间把光学眼残影弹回 opacity: 1 闪一帧。
          el.style.opacity = "0";
          el.style.height = "0px";
          anim.cancel();
          finishExit();
        }
      }, 680);
      void anim.finished.then(
        () => {
          if (animRef.current === anim) finishExit();
        },
        () => {},
      );
      return;
    }

    if (skipMotion) {
      window.clearTimeout(timerRef.current);
      animRef.current?.cancel();
      animRef.current = null;
      animStateRef.current = null;
      exitingRef.current = false;
      prevGlideSeqRef.current = glideSeq;
      prevHeight.current = el.getBoundingClientRect().height;
      const anchorEl = el.querySelector<HTMLElement>("[data-modot-live-anchor]") ?? el;
      lastAnchorTopRef.current = anchorEl.getBoundingClientRect().top;
      return;
    }

    const wasExiting = exitingRef.current;
    const glideTriggered = glideSeq > prevGlideSeqRef.current;
    prevGlideSeqRef.current = glideSeq;

    // 测量内部自然目标高度，无需先打断正在播出的 WAAPI 高度或插话让位动画。
    const naturalTo = measureNaturalHeight(el);
    const activeAnim = animRef.current;
    const activeState = animStateRef.current;

    if (!wasExiting && !glideTriggered && activeAnim && activeState) {
      if (activeState.kind === "glide" && Math.abs(naturalTo - activeState.targetHeight) < 6) {
        return;
      }
      if (activeState.kind === "height" && Math.abs(naturalTo - activeState.targetHeight) < 3) {
        return;
      }
    }

    window.clearTimeout(timerRef.current);
    timerRef.current = 0;
    exitingRef.current = false;
    el.style.opacity = "";
    el.style.height = "";
    const from = activeAnim ? el.getBoundingClientRect().height : prevHeight.current;
    const fromOpacity = wasExiting ? Number(getComputedStyle(el).opacity) || 0 : 1;
    activeAnim?.cancel();
    animRef.current = null;
    animStateRef.current = null;
    delete el.dataset.interjectionGlide;
    const to = measureNaturalHeight(el);
    const anchorEl = el.querySelector<HTMLElement>("[data-modot-live-anchor]") ?? el;
    const nextTop = anchorEl.getBoundingClientRect().top;
    const prevTop = lastAnchorTopRef.current;
    prevHeight.current = to;
    lastAnchorTopRef.current = nextTop;

    // 用户运行中插话时，让光学眼舞台顺着新气泡平滑单向向下让位，不再被高频重渲染中途掐断。
    if (glideTriggered && to > 0) {
      const feed = el.closest("#feed") as HTMLElement | null;
      const feedRect = feed?.getBoundingClientRect();
      const rect = el.getBoundingClientRect();
      const offscreen =
        rect.bottom <= (feedRect ? feedRect.top : 0) ||
        rect.top >= (feedRect ? feedRect.bottom : window.innerHeight);
      if (!offscreen) {
        // 仅做轻柔单向向下让位，避免与上方插话前步骤折叠的向上收缩互相拉扯产生回弹晃动。
        const rawDy = prevTop !== null ? prevTop - nextTop : -14;
        const dy = rawDy < -6 ? Math.max(-36, rawDy) : -12;
        el.dataset.interjectionGlide = "true";
        const anim = el.animate(
          [
            { transform: `translate3d(0, ${dy}px, 0)`, opacity: 0.88 },
            { transform: "translate3d(0, 0, 0)", opacity: 1 },
          ],
          { duration: 280, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
        );
        animRef.current = anim;
        animStateRef.current = { kind: "glide", targetHeight: to };
        void anim.finished.then(
          () => {
            if (animRef.current === anim) {
              animRef.current = null;
              animStateRef.current = null;
              delete el.dataset.interjectionGlide;
              prevHeight.current = el.getBoundingClientRect().height;
              const liveAnchorEl = el.querySelector<HTMLElement>("[data-modot-live-anchor]") ?? el;
              lastAnchorTopRef.current = liveAnchorEl.getBoundingClientRect().top;
            }
          },
          () => {
            if (animRef.current === anim) {
              animRef.current = null;
              animStateRef.current = null;
            }
            delete el.dataset.interjectionGlide;
          },
        );
      }
      return;
    }

    // 子节点 StepDisclosure 展开/折叠自带动画，此处让位避免双重动画叠架。
    if (!wasExiting && el.querySelector("details[data-folding]")) return;
    if (wasExiting && to > 0) {
      const anim = el.animate(
        [
          { height: `${from}px`, opacity: fromOpacity, transform: "scale(0.985)" },
          { height: `${to}px`, opacity: 1, transform: "scale(1)" },
        ],
        { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
      );
      animRef.current = anim;
      animStateRef.current = { kind: "height", targetHeight: to };
      void anim.finished.then(
        () => {
          if (animRef.current === anim) {
            animRef.current = null;
            animStateRef.current = null;
            prevHeight.current = el.getBoundingClientRect().height;
            const liveAnchorEl = el.querySelector<HTMLElement>("[data-modot-live-anchor]") ?? el;
            lastAnchorTopRef.current = liveAnchorEl.getBoundingClientRect().top;
          }
        },
        () => {},
      );
      return;
    }
    if (from > 0 && to > 0 && Math.abs(to - from) >= 3) {
      const anim = el.animate(
        [{ height: `${from}px` }, { height: `${to}px` }],
        { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
      );
      animRef.current = anim;
      animStateRef.current = { kind: "height", targetHeight: to };
      void anim.finished.then(
        () => {
          if (animRef.current === anim) {
            animRef.current = null;
            animStateRef.current = null;
            prevHeight.current = el.getBoundingClientRect().height;
            const liveAnchorEl = el.querySelector<HTMLElement>("[data-modot-live-anchor]") ?? el;
            lastAnchorTopRef.current = liveAnchorEl.getBoundingClientRect().top;
          }
        },
        () => {},
      );
    }
  });

  useLayoutEffect(() => () => {
    window.clearTimeout(timerRef.current);
    timerRef.current = 0;
    animRef.current?.cancel();
    animRef.current = null;
    animStateRef.current = null;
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
      data-fresh-enter={!exiting && freshEnter ? "true" : undefined}
      data-resumed-mount={!exiting && resumedMount ? "true" : undefined}
      aria-hidden={exiting || undefined}
    >
      <div ref={innerRef} className="modot-run-stage-inner">
        {exiting && ghost ? (
          <div className="modot-run-stage-exit-row">
            <span className="modot-anchor-eye" aria-hidden="true">
              <ModotThinkingEye size="lg" mode={ghost.eyeMode} />
            </span>
            <span className="modot-run-stage-exit-title">{ghost.title}</span>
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
  const showSlowHint =
    isWaiting &&
    (mode.waiting.phase === "waiting_model" || mode.waiting.phase === "continuing") &&
    elapsedSec >= 6;
  const copyRef = useRef<HTMLDivElement>(null);
  const transitionKey = isThought
    ? `thought:${mode.item.id}`
    : isWaiting
      ? `waiting:${mode.waiting.phase}:${waitingCopy}`
      : `activity:${mode.activity.eyeMode}:${mode.activity.title}`;
  const prevTransitionKey = useRef(transitionKey);

  // 状态或主文案切换时，给右侧文案区施加轻量淡入与上浮衔接，配合光学眼果冻微冲量消除生硬跳切。
  useLayoutEffect(() => {
    const prev = prevTransitionKey.current;
    prevTransitionKey.current = transitionKey;
    const node = copyRef.current;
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
        { opacity: 0.45, transform: "translate3d(0, 3px, 0)" },
        { opacity: 1, transform: "translate3d(0, 0, 0)" },
      ],
      { duration: 220, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
    return () => anim.cancel();
  }, [transitionKey, minimal]);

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
              ref={copyRef}
            >
              {isThought && (
                <div className="modot-anchor-head">
                  <span className="tool-call-title" title={mode.titleAttr}>
                    <ThoughtHeadlineLabel
                      baseLabel={mode.baseLabel}
                      explanation={mode.item.explanation}
                      running={true}
                      prefix={t("正在思考")}
                    />
                  </span>
                  {elapsedSec >= 1 && (
                    <small className="tool-call-status">
                      <span className="tool-call-elapsed">{formatCompactElapsed(elapsedSec)}</span>
                    </small>
                  )}
                </div>
              )}
              {isWaiting && (
                <>
                  <div className="modot-anchor-head">
                    <span
                      className="agent-waiting-label"
                      data-shimmer={mode.waiting.phase !== "stopping" || undefined}
                    >
                      {waitingCopy}
                    </span>
                    {elapsedSec >= 1 && (
                      <span className="agent-waiting-elapsed">{t("{n} 秒", { n: elapsedSec })}</span>
                    )}
                  </div>
                  {showSlowHint && (
                    <p className="agent-waiting-hint">
                      {t("思考或长上下文模型首次响应可能需要几秒，Modot 正在持续等待…")}
                    </p>
                  )}
                </>
              )}
              {isActivity && (
                <>
                  <div className="modot-anchor-head">
                    <span className="modot-live-core-title" data-shimmer={!minimal || undefined}>
                      {mode.activity.title}
                    </span>
                    {elapsedSec >= 1 && (
                      <span className="modot-live-core-elapsed">{t("{n} 秒", { n: elapsedSec })}</span>
                    )}
                  </div>
                  {!minimal && mode.activity.ticker && (
                    <div className="modot-live-core-sub" title={mode.activity.ticker}>
                      {mode.activity.ticker}
                    </div>
                  )}
                </>
              )}
            </div>
            {isThought && !mode.open && !minimal && mode.item.explanation && (
              <LiveThoughtTicker explanation={mode.item.explanation} enabled={true} />
            )}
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
