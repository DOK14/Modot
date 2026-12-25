// 统一带图标与绿色 ✓ 状态反馈的快捷复制按钮，以及保留可读排版的 Markdown 纯文本转换器。
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { UiIcon, type UiIconName, type UiIconSize } from "./UiIcon";
import { useToast } from "./ui";
import { useUiLanguage } from "./UiLanguage";

const COPIED_FEEDBACK_MS = 1800;

/** 优先使用现代 Clipboard API，在桌面窗口偶发失焦场景下回退至隐藏 textarea 复制。 */
export async function copyTextToClipboard(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // Fallback below if clipboard permission or focus is momentarily unavailable.
    }
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  try {
    const ok = document.execCommand("copy");
    if (!ok) throw new Error("copy_failed");
  } finally {
    document.body.removeChild(textarea);
  }
}

function stripInlineMarkdown(line: string): string {
  let out = line;
  // 移除 Modot 内部动作引用标记 [[action:...]]
  out = out.replace(/[ \t]*\[\[action:[A-Za-z0-9_-]{1,128}\]\]/g, "");
  // 暂存行内代码片段，避免破坏代码中的星号、下划线和方括号
  const inlineCodes: string[] = [];
  out = out.replace(/(`+)([\s\S]*?)\1/g, (_m, _ticks: string, code: string) => {
    const idx = inlineCodes.length;
    inlineCodes.push(code.trim().length === 0 ? code : code.replace(/^ | $/g, ""));
    return `\u0000CODE${idx}\u0000`;
  });
  // 图片 ![alt](url) -> alt
  out = out.replace(/!\[([^\]]*)\]\((?:[^()\\]|\\.|(?:\([^()]*\)))*\)/g, (_m, alt: string) => alt.trim());
  // 行内链接 [label](url "title") -> label
  out = out.replace(/\[([^\]]+)\]\((?:[^()\\]|\\.|(?:\([^()]*\)))*\)/g, (_m, label: string) => label);
  // 引用式链接 [label][ref] -> label
  out = out.replace(/\[([^\]]+)\]\[[^\]]*\]/g, (_m, label: string) => label);
  // 自动链接 <https://...> -> https://...
  out = out.replace(/<((?:https?:\/\/|mailto:)[^>\s]+)>/gi, "$1");
  // 粗体 / 斜体 / 删除线（避免误伤 snake_case 标识符里的下划线）
  out = out.replace(/\*\*\*([\s\S]+?)\*\*\*/g, "$1");
  out = out.replace(/\*\*([\s\S]+?)\*\*/g, "$1");
  out = out.replace(/(^|[^\w])___([\s\S]+?)___(?=$|[^\w])/g, "$1$2");
  out = out.replace(/(^|[^\w])__([\s\S]+?)__(?=$|[^\w])/g, "$1$2");
  out = out.replace(/~~([\s\S]+?)~~/g, "$1");
  out = out.replace(/(^|[^*\\])\*([^*\n]+?)\*(?!\*)/g, "$1$2");
  out = out.replace(/(^|[^\w\\])_([^_\n]+?)_(?=$|[^\w])/g, "$1$2");
  // 还原反斜杠转义符号
  out = out.replace(/\\([\\`*_{}[\]()#+\-.!~|])/g, "$1");
  // 还原行内代码内容
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx: string) => inlineCodes[Number(idx)] ?? "");
  return out;
}

function isTableSeparatorLine(line: string): boolean {
  return /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
}

function isTableRowLine(line: string): boolean {
  const trimmed = line.trim();
  return trimmed.includes("|") && (trimmed.startsWith("|") || trimmed.endsWith("|") || (trimmed.match(/\|/g)?.length ?? 0) >= 2);
}

/**
 * 将 Markdown 转为适合直接粘贴到文档/聊天/邮件的可读纯文本：
 * 去除标题井号、粗斜体、链接与图片语法、围栏符号，保留段落结构、代码块正文、列表与表格内容。
 */
export function markdownToPlainText(markdown: string): string {
  if (!markdown) return "";
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const out: string[] = [];
  let fenceChar: "`" | "~" | "" = "";
  let fenceLen = 0;

  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];
    const fenceMatch = raw.match(/^\s*(`{3,}|~{3,})(.*)$/);
    if (!fenceChar && fenceMatch) {
      fenceChar = fenceMatch[1][0] as "`" | "~";
      fenceLen = fenceMatch[1].length;
      continue;
    }
    if (fenceChar) {
      const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
      if (closeRe.test(raw)) {
        fenceChar = "";
        fenceLen = 0;
        continue;
      }
      out.push(raw);
      continue;
    }

    // 跳过链接引用定义行 [ref]: https://...
    if (/^\s*\[[^\]]+\]:\s+\S+/.test(raw)) {
      continue;
    }
    // 跳过分隔线 --- / *** / ___
    if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(raw)) {
      if (out.length && out[out.length - 1] !== "") out.push("");
      continue;
    }
    // 表格分隔行直接跳过；表格数据行转换为紧凑的「 | 」分隔文本
    if (isTableSeparatorLine(raw)) {
      continue;
    }
    if (isTableRowLine(raw) && ((i + 1 < lines.length && isTableSeparatorLine(lines[i + 1])) || (i > 0 && isTableSeparatorLine(lines[i - 1])) || raw.trim().startsWith("|"))) {
      const cells = raw
        .trim()
        .replace(/^\|/, "")
        .replace(/\|$/, "")
        .split("|")
        .map(cell => stripInlineMarkdown(cell.trim()));
      out.push(cells.join(" | "));
      continue;
    }

    let line = raw;
    // 去除引用前缀 >
    line = line.replace(/^\s*(?:>\s?)+/, "");
    // 去除 ATX 标题前缀 # 和尾部装饰 #
    const headingMatch = line.match(/^\s*#{1,6}\s+(.*?)\s*#*\s*$/);
    if (headingMatch) {
      out.push(stripInlineMarkdown(headingMatch[1]));
      continue;
    }
    // 任务列表项 - [x] / - [ ]
    const taskMatch = line.match(/^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$/);
    if (taskMatch) {
      const mark = taskMatch[2].toLowerCase() === "x" ? "[x]" : "[ ]";
      out.push(`${taskMatch[1]}${mark} ${stripInlineMarkdown(taskMatch[3])}`);
      continue;
    }
    // 无序列表项转成柔和项目符号
    const bulletMatch = line.match(/^(\s*)[-*+]\s+(.*)$/);
    if (bulletMatch) {
      out.push(`${bulletMatch[1]}• ${stripInlineMarkdown(bulletMatch[2])}`);
      continue;
    }
    // 有序列表项保留编号
    const orderedMatch = line.match(/^(\s*\d+[.)])\s+(.*)$/);
    if (orderedMatch) {
      out.push(`${orderedMatch[1]} ${stripInlineMarkdown(orderedMatch[2])}`);
      continue;
    }

    out.push(stripInlineMarkdown(line));
  }

  return out
    .join("\n")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

export type CopyActionButtonProps = {
  text: string | (() => string);
  label: string;
  copiedLabel?: string;
  ariaLabel?: string;
  title?: string;
  toastTitle?: string;
  toastId?: string;
  icon?: UiIconName;
  iconSize?: UiIconSize;
  iconOnly?: boolean;
  className?: string;
  disabled?: boolean;
  stopPropagation?: boolean;
};

export function CopyActionButton({
  text,
  label,
  copiedLabel,
  ariaLabel,
  title,
  toastTitle,
  toastId = "copy-action",
  icon = "copy",
  iconSize = "sm",
  iconOnly = false,
  className,
  disabled = false,
  stopPropagation = false,
}: CopyActionButtonProps) {
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number>(0);
  const requestSeq = useRef(0);

  const resolvedCopiedLabel = copiedLabel ?? t("已复制");
  const textKey = typeof text === "string" ? text : undefined;

  useLayoutEffect(() => {
    requestSeq.current += 1;
    window.clearTimeout(timerRef.current);
    setCopied(false);
  }, [textKey]);

  useEffect(
    () => () => {
      requestSeq.current += 1;
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  async function handleCopy(event: React.MouseEvent<HTMLButtonElement>) {
    if (stopPropagation) {
      event.preventDefault();
      event.stopPropagation();
    }
    if (disabled) return;
    const seq = ++requestSeq.current;
    const value = typeof text === "function" ? text() : text;
    try {
      await copyTextToClipboard(value);
      if (requestSeq.current !== seq) return;
      setCopied(true);
      window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => {
        if (requestSeq.current === seq) setCopied(false);
      }, COPIED_FEEDBACK_MS);
      toast({
        id: toastId,
        title: toastTitle ?? resolvedCopiedLabel,
        tone: "success",
        durationMs: 2000,
      });
    } catch {
      if (requestSeq.current !== seq) return;
      setCopied(false);
      toast({
        id: `${toastId}:fail`,
        title: t("复制失败"),
        tone: "danger",
        durationMs: 2600,
      });
    }
  }

  const displayLabel = copied ? resolvedCopiedLabel : label;
  const resolvedAria = copied ? resolvedCopiedLabel : ariaLabel || label;
  const resolvedTitle = copied ? resolvedCopiedLabel : title || label;

  return (
    <button
      type="button"
      className={className ? `copy-action-btn ${className}` : "copy-action-btn"}
      data-copied={copied ? "true" : undefined}
      disabled={disabled}
      title={resolvedTitle}
      aria-label={resolvedAria}
      onClick={event => void handleCopy(event)}
    >
      <UiIcon name={copied ? "check" : icon} size={iconSize} />
      {!iconOnly && <span className="copy-action-btn-label">{displayLabel}</span>}
    </button>
  );
}
