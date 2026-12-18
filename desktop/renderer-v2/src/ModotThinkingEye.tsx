// 基于 Modot 品牌徽标（橙色方圆壳 + 深黑精密镜头 + 纯净明亮光瞳）的动态光学核心，
// 融合 HAL 9000 / MOSS 镜头景深、固定玻璃弧面反光、恒速精密刻度环与状态切换果冻弹性过渡；
// 在减弱动效或极简模式下自动静止，不产生额外负担。
import { useEffect, useId, useRef, type CSSProperties } from "react";
import type { OpticalEyeMode } from "./timelineSummaries";
import "./modot-thinking-eye.css";

// 全局单调相位起点：切走并切回运行中会话时，光学眼从同一旋转与呼吸相位无缝衔接，绝不归零重演。
const EYE_CLOCK_ORIGIN = typeof performance !== "undefined" ? performance.now() : Date.now();

export type EyeChoreographyPhase = "ingesting" | "digesting" | "expelling";

export function ModotThinkingEye({
  size = "md",
  mode = "thinking",
  pulseKey,
  choreographyPhase,
  className,
}: {
  size?: "sm" | "md" | "lg";
  mode?: OpticalEyeMode;
  pulseKey?: number;
  choreographyPhase?: EyeChoreographyPhase;
  className?: string;
}) {
  const uid = useId().replace(/:/g, "");
  const lensGradId = `modot-eye-lens-${uid}`;
  const irisGradId = `modot-eye-iris-${uid}`;
  const glassGradId = `modot-eye-glass-${uid}`;
  const clipId = `modot-eye-clip-${uid}`;

  const jellyRef = useRef<HTMLSpanElement>(null);
  const pulseRingRef = useRef<SVGCircleElement>(null);
  const prevPulseKey = useRef<number>(pulseKey ?? 0);
  const prevPhase = useRef<EyeChoreographyPhase | undefined>(undefined);
  const phaseDelayRef = useRef<string | null>(null);
  if (phaseDelayRef.current === null) {
    const elapsedSec = ((typeof performance !== "undefined" ? performance.now() : Date.now()) - EYE_CLOCK_ORIGIN) / 1000;
    phaseDelayRef.current = `${(-Math.max(0, elapsedSec)).toFixed(3)}s`;
  }

  // 常规工作态切换（等待 / 思考 / 扫描 / 编辑 / 运行 / 恢复）仅由内部光学刻度环与色调平滑衔接，
  // 不再对整个外壳施加高频缩放冲量，避免连续工具调用时光学眼本体来回抖动；
  // 果冻弹性冲量仅保留给明确的用户插话三拍编排与接收脉冲。

  // 插话三拍活体编排：吞入（张合+内收光环）→ 消化（两拍果冻咀嚼脉动）→ 排出（轻弹回冲+外扩光环）。
  useEffect(() => {
    const previous = prevPhase.current;
    prevPhase.current = choreographyPhase;
    if (
      !choreographyPhase ||
      choreographyPhase === previous ||
      document.documentElement.dataset.interfaceMode === "minimal" ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const animations: Animation[] = [];
    const node = jellyRef.current;
    const ring = pulseRingRef.current;

    if (choreographyPhase === "ingesting") {
      if (node) {
        animations.push(
          node.animate(
            [
              { transform: "scale(1, 1)" },
              { transform: "scale(1.24, 0.84)", offset: 0.32 },
              { transform: "scale(0.84, 1.18)", offset: 0.7 },
              { transform: "scale(1.04, 0.96)", offset: 0.9 },
              { transform: "scale(1, 1)" },
            ],
            { duration: 760, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
          ),
        );
      }
      if (ring) {
        // 光环向内收缩吸入镜头中心，呼应气泡被光学眼「吃进去」。
        animations.push(
          ring.animate(
            [
              { transform: "scale(1.62)", opacity: 0 },
              { transform: "scale(1.22)", opacity: 0.92, offset: 0.36 },
              { transform: "scale(0.54)", opacity: 0 },
            ],
            { duration: 760, easing: "cubic-bezier(0.32, 0, 0.2, 1)" },
          ),
        );
      }
    } else if (choreographyPhase === "digesting") {
      if (node) {
        // 三拍从容且清晰的果冻咀嚼呼吸，让用户一眼看清「正在咀嚼消化插话」。
        animations.push(
          node.animate(
            [
              { transform: "scale(1, 1)" },
              { transform: "scale(1.2, 0.84)", offset: 0.14 },
              { transform: "scale(0.86, 1.16)", offset: 0.29 },
              { transform: "scale(1.16, 0.86)", offset: 0.45 },
              { transform: "scale(0.88, 1.14)", offset: 0.61 },
              { transform: "scale(1.1, 0.91)", offset: 0.77 },
              { transform: "scale(0.95, 1.05)", offset: 0.9 },
              { transform: "scale(1, 1)" },
            ],
            { duration: 1240, easing: "cubic-bezier(0.37, 0, 0.63, 1)" },
          ),
        );
      }
    } else if (choreographyPhase === "expelling") {
      if (node) {
        // 吐出旧段与定锚插话瞬间做柔和的向上推离与回弹。
        animations.push(
          node.animate(
            [
              { transform: "scale(0.86, 1.16)" },
              { transform: "scale(1.16, 0.86)", offset: 0.32 },
              { transform: "scale(0.96, 1.04)", offset: 0.68 },
              { transform: "scale(1, 1)" },
            ],
            { duration: 560, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
          ),
        );
      }
      if (ring) {
        animations.push(
          ring.animate(
            [
              { transform: "scale(0.8)", opacity: 0.2 },
              { transform: "scale(1.14)", opacity: 0.88, offset: 0.28 },
              { transform: "scale(1.58)", opacity: 0 },
            ],
            { duration: 560, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
          ),
        );
      }
    }
    return () => {
      for (const anim of animations) anim.cancel();
    };
  }, [choreographyPhase]);

  // 收到非编排场景插话（如正文阶段/无前置舞台）时触发轻柔的接收回波脉冲。
  useEffect(() => {
    const nextPulse = pulseKey ?? 0;
    const prevPulse = prevPulseKey.current;
    prevPulseKey.current = nextPulse;
    if (
      choreographyPhase ||
      nextPulse <= 0 ||
      nextPulse === prevPulse ||
      document.documentElement.dataset.interfaceMode === "minimal" ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const animations: Animation[] = [];
    const node = jellyRef.current;
    if (node) {
      animations.push(
        node.animate(
          [
            { transform: "scale(1, 1)" },
            { transform: "scale(0.9, 1.1)", offset: 0.22 },
            { transform: "scale(1.1, 0.93)", offset: 0.52 },
            { transform: "scale(0.98, 1.02)", offset: 0.78 },
            { transform: "scale(1, 1)" },
          ],
          { duration: 440, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
        ),
      );
    }
    const ring = pulseRingRef.current;
    if (ring) {
      animations.push(
        ring.animate(
          [
            { transform: "scale(0.9)", opacity: 0 },
            { transform: "scale(1.04)", opacity: 0.76, offset: 0.22 },
            { transform: "scale(1.42)", opacity: 0 },
          ],
          { duration: 560, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
        ),
      );
    }
    return () => {
      for (const anim of animations) anim.cancel();
    };
  }, [pulseKey]);

  return (
    <span
      className={`modot-thinking-eye modot-thinking-eye--${size}${className ? ` ${className}` : ""}`}
      style={{ "--eye-phase-delay": phaseDelayRef.current } as CSSProperties}
      data-modot-thinking-eye
      data-eye-mode={mode}
      data-eye-phase={choreographyPhase}
      aria-hidden="true"
    >
      <span className="modot-eye-jelly" ref={jellyRef}>
        <svg className="modot-thinking-eye-svg" viewBox="0 0 64 64" width="100%" height="100%" focusable="false">
          <defs>
            <radialGradient id={lensGradId} cx="40%" cy="30%" r="72%">
              <stop offset="0%" stopColor="#322C42" />
              <stop offset="52%" stopColor="#12111B" />
              <stop offset="100%" stopColor="#050509" />
            </radialGradient>
            <radialGradient id={irisGradId} cx="38%" cy="34%" r="64%">
              <stop offset="0%" stopColor="#FFFFFF" />
              <stop offset="68%" stopColor="#FBF9F6" />
              <stop offset="100%" stopColor="#DFD7CE" />
            </radialGradient>
            <linearGradient id={glassGradId} x1="16%" y1="12%" x2="74%" y2="76%">
              <stop offset="0%" stopColor="#FFFFFF" stopOpacity="0.58" />
              <stop offset="46%" stopColor="#FFFFFF" stopOpacity="0.14" />
              <stop offset="100%" stopColor="#FFFFFF" stopOpacity="0" />
            </linearGradient>
            <clipPath id={clipId}>
              <circle cx="32" cy="32" r="22.8" />
            </clipPath>
          </defs>

          {/* 外壳：Modot 经典橙色方圆基座与柔和内高光边 */}
          <rect className="modot-eye-shell" x="2" y="2" width="60" height="60" rx="15" />
          <rect
            className="modot-eye-shell-sheen"
            x="3"
            y="3"
            width="58"
            height="58"
            rx="14"
            fill="none"
            stroke="#FFFFFF"
            strokeOpacity="0.22"
            strokeWidth="1.2"
          />

          {/* 深邃精密镜头舱与外圈倒角 */}
          <circle className="modot-eye-lens" cx="32" cy="32" r="23.4" fill={`url(#${lensGradId})`} />
          <circle
            className="modot-eye-bezel"
            cx="32"
            cy="32"
            r="23"
            fill="none"
            stroke="#FFFFFF"
            strokeOpacity="0.1"
            strokeWidth="1"
          />

          <g clipPath={`url(#${clipId})`}>
            {/* 恒速精密扫描弧：适度加粗提亮，在 26px 尺寸下仍清晰可见精密光学转动 */}
            <circle
              className="modot-eye-scan"
              cx="32"
              cy="32"
              r="19.3"
              fill="none"
              strokeWidth="2.4"
              strokeLinecap="round"
              strokeDasharray="21 20 8 24 15 34"
            />
            {/* 反向慢旋内刻度细环，营造光学仪器景深 */}
            <circle
              className="modot-eye-reticle"
              cx="32"
              cy="32"
              r="15.3"
              fill="none"
              strokeWidth="1.35"
              strokeLinecap="round"
              strokeDasharray="5 13 11 16 6 22"
            />

            {/* 纯净无橙点的珍珠白光学瞳孔核心：精修比例并搭配清晰光晕与微扫视，在玻璃罩后方灵动有神 */}
            <g className="modot-eye-gaze">
              <g className="modot-eye-shutter">
                <circle className="modot-eye-halo" cx="32" cy="32" r="13.4" />
                <circle className="modot-eye-iris" cx="32" cy="32" r="9.4" fill={`url(#${irisGradId})`} />
                <circle
                  cx="29"
                  cy="28.6"
                  r="2.4"
                  fill="#FFFFFF"
                  fillOpacity="0.92"
                />
              </g>
            </g>

            {/* 固定在镜头玻璃表面的上弧反光与下缘微回光：光瞳在玻璃后方转动，建立真实 3D 光学质感 */}
            <path
              className="modot-eye-glass"
              d="M14.5 24.5 A19.5 19.5 0 0 1 45.5 15.8 A22 22 0 0 0 18.2 29 Z"
              fill={`url(#${glassGradId})`}
            />
            <path
              className="modot-eye-glass"
              d="M36 49.5 A18 18 0 0 0 49.2 37.5"
              fill="none"
              stroke="#FFFFFF"
              strokeOpacity="0.22"
              strokeWidth="1.5"
              strokeLinecap="round"
            />
          </g>
          {/* 收到插话时向外扩散的柔和接收光环，默认完全透明不占视觉 */}
          <circle
            ref={pulseRingRef}
            className="modot-eye-pulse-ring"
            cx="32"
            cy="32"
            r="25"
            fill="none"
            strokeWidth="2.2"
          />
        </svg>
      </span>
    </span>
  );
}
