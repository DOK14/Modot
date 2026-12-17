// 基于 Modot 品牌徽标（橙色方圆壳 + 深黑精密镜头 + 纯净明亮光瞳）的动态光学核心，
// 融合 HAL 9000 / MOSS 镜头景深、固定玻璃弧面反光、恒速精密刻度环与状态切换果冻弹性过渡；
// 在减弱动效或极简模式下自动静止，不产生额外负担。
import { useEffect, useId, useRef } from "react";
import type { OpticalEyeMode } from "./timelineSummaries";
import "./modot-thinking-eye.css";

export function ModotThinkingEye({
  size = "md",
  mode = "thinking",
  pulseKey,
  className,
}: {
  size?: "sm" | "md" | "lg";
  mode?: OpticalEyeMode;
  pulseKey?: number;
  className?: string;
}) {
  const uid = useId().replace(/:/g, "");
  const lensGradId = `modot-eye-lens-${uid}`;
  const irisGradId = `modot-eye-iris-${uid}`;
  const glassGradId = `modot-eye-glass-${uid}`;
  const clipId = `modot-eye-clip-${uid}`;

  const jellyRef = useRef<HTMLSpanElement>(null);
  const pulseRingRef = useRef<SVGCircleElement>(null);
  const prevMode = useRef<OpticalEyeMode | null>(null);
  const prevPulseKey = useRef<number>(pulseKey ?? 0);

  // 状态切换（等待 / 思考 / 扫描 / 编辑 / 运行 / 恢复）时触发柔和的果冻弹性微冲量，
  // 让光学核心的形态衔接自然灵动，不生硬卡顿。
  useEffect(() => {
    const previous = prevMode.current;
    prevMode.current = mode;
    const node = jellyRef.current;
    if (
      !node ||
      previous === null ||
      previous === mode ||
      document.documentElement.dataset.interfaceMode === "minimal" ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const anim = node.animate(
      [
        { transform: "scale(1, 1)" },
        { transform: "scale(1.13, 0.89)", offset: 0.24 },
        { transform: "scale(0.94, 1.07)", offset: 0.54 },
        { transform: "scale(1.03, 0.98)", offset: 0.78 },
        { transform: "scale(1, 1)" },
      ],
      { duration: 460, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
    return () => anim.cancel();
  }, [mode]);

  // 收到用户插话时触发柔和的接收回波脉冲：光瞳轻度收束响应 + 细暖光环向外扩散，直观反馈「已听见并准备调整」。
  useEffect(() => {
    const nextPulse = pulseKey ?? 0;
    const prevPulse = prevPulseKey.current;
    prevPulseKey.current = nextPulse;
    if (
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
      data-modot-thinking-eye
      data-eye-mode={mode}
      aria-hidden="true"
    >
      <span className="modot-eye-jelly" ref={jellyRef}>
        <svg className="modot-thinking-eye-svg" viewBox="0 0 64 64" width="100%" height="100%" focusable="false">
          <defs>
            <radialGradient id={lensGradId} cx="42%" cy="34%" r="68%">
              <stop offset="0%" stopColor="#262230" />
              <stop offset="56%" stopColor="#13121A" />
              <stop offset="100%" stopColor="#08080D" />
            </radialGradient>
            <radialGradient id={irisGradId} cx="44%" cy="40%" r="58%">
              <stop offset="0%" stopColor="#FFFFFF" />
              <stop offset="78%" stopColor="#FAF8F6" />
              <stop offset="100%" stopColor="#EDE8E3" />
            </radialGradient>
            <linearGradient id={glassGradId} x1="18%" y1="14%" x2="72%" y2="74%">
              <stop offset="0%" stopColor="#FFFFFF" stopOpacity="0.44" />
              <stop offset="48%" stopColor="#FFFFFF" stopOpacity="0.08" />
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
            {/* 恒速精密扫描弧：跨状态不改周期，避免角度瞬移跳帧 */}
            <circle
              className="modot-eye-scan"
              cx="32"
              cy="32"
              r="19.6"
              fill="none"
              strokeWidth="1.7"
              strokeLinecap="round"
              strokeDasharray="19 21 7 25 14 37"
            />
            {/* 反向慢旋内刻度细环，营造光学仪器景深 */}
            <circle
              className="modot-eye-reticle"
              cx="32"
              cy="32"
              r="15.8"
              fill="none"
              strokeWidth="1"
              strokeLinecap="round"
              strokeDasharray="4 14 11 18 5 24"
            />

            {/* 纯净无斑点的白色光学瞳孔核心：在玻璃罩后方柔和巡视与果冻呼吸 */}
            <g className="modot-eye-gaze">
              <g className="modot-eye-shutter">
                <circle className="modot-eye-halo" cx="32" cy="32" r="14.4" />
                <circle className="modot-eye-iris" cx="32" cy="32" r="11" fill={`url(#${irisGradId})`} />
              </g>
            </g>

            {/* 固定在镜头玻璃表面的上弧反光：光瞳在玻璃后方转动，建立真实 3D 光学质感 */}
            <path
              className="modot-eye-glass"
              d="M15.5 24.5 A19 19 0 0 1 44.5 16.5 A22 22 0 0 0 18.5 28.5 Z"
              fill={`url(#${glassGradId})`}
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
