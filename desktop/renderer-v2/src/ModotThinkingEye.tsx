// 基于 Modot 品牌徽标（橙色方圆壳 + 深黑镜头圈 + 白色光瞳）的动态思考小形象，
// 借鉴 HAL 9000 / MOSS 光学核心的巡视、呼吸与脉冲质感；在减弱动效或极简模式下自动静止。
import "./modot-thinking-eye.css";

export function ModotThinkingEye({
  size = "md",
  className,
}: {
  size?: "sm" | "md";
  className?: string;
}) {
  return (
    <span
      className={`modot-thinking-eye modot-thinking-eye--${size}${className ? ` ${className}` : ""}`}
      data-modot-thinking-eye
      aria-hidden="true"
    >
      <svg className="modot-thinking-eye-svg" viewBox="0 0 64 64" width="100%" height="100%" focusable="false">
        <rect className="modot-eye-shell" x="2" y="2" width="60" height="60" rx="15" />
        <circle className="modot-eye-lens" cx="32" cy="32" r="24" fill="#14131A" />
        <circle
          className="modot-eye-scan"
          cx="32"
          cy="32"
          r="19.5"
          fill="none"
          strokeWidth="2.8"
          strokeLinecap="round"
          strokeDasharray="16 24 8 24 18 32"
        />
        <g className="modot-eye-gaze">
          <g className="modot-eye-shutter">
            <circle className="modot-eye-halo" cx="32" cy="32" r="15.5" />
            <circle className="modot-eye-iris" cx="32" cy="32" r="12" fill="#FFFFFF" />
            <circle className="modot-eye-glint" cx="35.8" cy="28.2" r="2.7" />
          </g>
        </g>
      </svg>
    </span>
  );
}
