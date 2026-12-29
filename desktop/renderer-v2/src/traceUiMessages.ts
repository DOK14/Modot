// 桌面轨迹回放与评测用例导出独立中英文案模块（保持 uiMessages.ts 零增长）。
import type { Locale } from "./UiLanguage";

export const traceEnglish = {
  "轨迹回放": "Trace replay",
  "收起回放": "Hide replay",
  "桌面轨迹回放": "Desktop trace replay",
  "上一帧": "Previous",
  "下一帧": "Next",
  "刷新": "Refresh",
  "导出评测用例": "Export Eval Case",
  "正在导出…": "Exporting…",
  "已导出评测用例：{filename}": "Exported eval case: {filename}",
  "已复制评测用例 JSON": "Copied eval case JSON",
  "导出评测用例失败": "Failed to export eval case",
  "正在加载轨迹…": "Loading trace…",
  "暂无桌面操作轨迹": "No desktop trace steps recorded yet",
  "加载轨迹失败": "Failed to load trace",
  "敏感窗口已脱敏": "Sensitive window redacted",
  "为保护隐私，敏感窗口未保存画面缩略图。": "Thumbnail was omitted to protect sensitive window content.",
  "此步骤未保存缩略图": "No thumbnail captured for this step",
  "正在加载画面…": "Loading frame…",
  "画面不可用": "Frame unavailable",
  "成功": "OK",
  "失败": "Failed",
  "效果未核验": "Effect unverified",
  "观测": "Observe",
  "操作": "Act",
  "已脱敏": "Redacted",
  "第 {current} / {total} 步": "Step {current} / {total}",
  "轨迹步数滑块": "Trace step scrubber",
  "观测摘要": "Obs hash",
} as const;

export type TraceUiMessage = keyof typeof traceEnglish;

export const traceChinese: Record<TraceUiMessage, string> = Object.fromEntries(
  (Object.keys(traceEnglish) as TraceUiMessage[]).map(key => [key, key]),
) as Record<TraceUiMessage, string>;

export function isTraceUiMessage(value: string): value is TraceUiMessage {
  return Object.hasOwn(traceEnglish, value);
}

export type TraceUiTranslator = (
  message: TraceUiMessage,
  values?: Record<string, string | number>,
) => string;

export function traceTranslator(locale: Locale): TraceUiTranslator {
  return (message, values) => {
    const text = locale === "en" ? traceEnglish[message] : traceChinese[message];
    return values
      ? text.replace(/\{(\w+)\}/g, (original, name) => String(values[name] ?? original))
      : text;
  };
}
