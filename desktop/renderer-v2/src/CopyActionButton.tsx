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

const HTML_ENTITIES: Record<string, string> = {
  "&amp;": "&",
  "&lt;": "<",
  "&gt;": ">",
  "&quot;": '"',
  "&#39;": "'",
  "&#x27;": "'",
  "&apos;": "'",
  "&nbsp;": " ",
};

function decodeHtmlEntities(text: string): string {
  return text.replace(/&(?:amp|lt|gt|quot|apos|nbsp|#39|#x27);/gi, entity => {
    return HTML_ENTITIES[entity.toLowerCase()] ?? entity;
  });
}

function isEscapedAt(text: string, index: number): boolean {
  let backslashes = 0;
  for (let i = index - 1; i >= 0 && text[i] === "\\"; i -= 1) backslashes += 1;
  return backslashes % 2 === 1;
}

/** 按 CommonMark 反引号等长规则暂存行内代码片段，避免破坏其中的星号、下划线、实体与竖线。 */
function stashInlineCode(text: string, inlineCodes: string[]): string {
  let out = "";
  let i = 0;
  while (i < text.length) {
    if (text[i] === "`" && !isEscapedAt(text, i)) {
      let ticks = 1;
      while (i + ticks < text.length && text[i + ticks] === "`") ticks += 1;
      const opener = "`".repeat(ticks);
      let close = -1;
      let searchFrom = i + ticks;
      while (searchFrom < text.length) {
        const pos = text.indexOf(opener, searchFrom);
        if (pos < 0) break;
        const beforeOk = pos === 0 || text[pos - 1] !== "`";
        const afterOk = pos + ticks >= text.length || text[pos + ticks] !== "`";
        if (beforeOk && afterOk) {
          close = pos;
          break;
        }
        searchFrom = pos + 1;
      }
      if (close >= 0) {
        let code = text.slice(i + ticks, close);
        if (code.length >= 2 && code.startsWith(" ") && code.endsWith(" ") && code.trim().length > 0) {
          code = code.slice(1, -1);
        }
        const idx = inlineCodes.length;
        inlineCodes.push(code);
        out += `\u0000CODE${idx}\u0000`;
        i = close + ticks;
        continue;
      }
      out += opener;
      i += ticks;
      continue;
    }
    out += text[i];
    i += 1;
  }
  return out;
}

/** 暂存行内数学公式 `$...$` / `$$...$$`，保护 LaTeX 反斜杠、星号与下标，同时不误伤 `$5 and $10` / `$5-$10`。 */
function stashInlineMath(text: string, mathSpans: string[]): string {
  let out = "";
  let i = 0;
  while (i < text.length) {
    if (text[i] === "$" && !isEscapedAt(text, i)) {
      if (text[i + 1] === "$") {
        let close = -1;
        for (let j = i + 2; j < text.length - 1; j += 1) {
          if (text[j] === "$" && text[j + 1] === "$" && !isEscapedAt(text, j)) {
            close = j;
            break;
          }
        }
        if (close > i + 2) {
          const idx = mathSpans.length;
          mathSpans.push(text.slice(i, close + 2));
          out += `\u0000MATH${idx}\u0000`;
          i = close + 2;
          continue;
        }
      } else {
        const nextChar = text[i + 1];
        if (nextChar && !/\s/.test(nextChar)) {
          let close = -1;
          for (let j = i + 1; j < text.length; j += 1) {
            if (text[j] === "\n") break;
            if (text[j] === "$" && !isEscapedAt(text, j)) {
              if (text[j + 1] === "$") break;
              const prevChar = text[j - 1];
              const afterChar = text[j + 1];
              if (prevChar && !/\s/.test(prevChar) && !(afterChar && /[0-9]/.test(afterChar))) {
                close = j;
              }
              break;
            }
          }
          if (close > i) {
            const idx = mathSpans.length;
            mathSpans.push(text.slice(i, close + 1));
            out += `\u0000MATH${idx}\u0000`;
            i = close + 1;
            continue;
          }
        }
      }
    }
    out += text[i];
    i += 1;
  }
  return out;
}

function stripInlineMarkdown(line: string, options?: { inTable?: boolean }): string {
  let out = line;
  // 移除 Modot 内部动作引用标记 [[action:...]]
  out = out.replace(/[ \t]*\[\[action:[A-Za-z0-9_-]{1,128}\]\]/g, "");
  // 暂存行内代码与数学公式片段，避免破坏代码与 LaTeX 中的星号、下划线、反斜杠与 HTML 实体
  const inlineCodes: string[] = [];
  out = stashInlineCode(out, inlineCodes);
  const mathSpans: string[] = [];
  out = stashInlineMath(out, mathSpans);
  // HTML 换行标签转为纯文本换行（表格单元格内转为空格以保持行结构）
  out = out.replace(/<br\s*\/?>/gi, options?.inTable ? " " : "\n");
  // 图片 ![alt](url) -> alt
  out = out.replace(/!\[([^\]]*)\]\((?:[^()\\]|\\.|(?:\([^()]*\)))*\)/g, (_m, alt: string) => alt.trim());
  // 行内链接 [label](url "title") -> label
  out = out.replace(/\[([^\]]+)\]\((?:[^()\\]|\\.|(?:\([^()]*\)))*\)/g, (_m, label: string) => label);
  // 引用式链接 [label][ref] -> label
  out = out.replace(/\[([^\]]+)\]\[[^\]]*\]/g, (_m, label: string) => label);
  // 自动链接 <https://...> -> https://...
  out = out.replace(/<((?:https?:\/\/|mailto:)[^>\s]+)>/gi, "$1");
  // 粗体 / 斜体 / 删除线（要求 * 内侧非空白保护 2 * 3 * 4；_ 边界采用 Unicode 词字符保护中文下划线与 snake_case）
  out = out.replace(/\*\*\*(?!\s)([\s\S]*?\S)\*\*\*/g, "$1");
  out = out.replace(/\*\*(?!\s)([\s\S]*?\S)\*\*/g, "$1");
  out = out.replace(/(^|[^\p{L}\p{N}_\\])___(?!\s)([\s\S]*?\S)___(?=$|[^\p{L}\p{N}_])/gu, "$1$2");
  out = out.replace(/(^|[^\p{L}\p{N}_\\])__(?!\s)([\s\S]*?\S)__(?=$|[^\p{L}\p{N}_])/gu, "$1$2");
  out = out.replace(/~~([\s\S]+?)~~/g, "$1");
  out = out.replace(/(^|[^*\\])\*(?!\s|\*)([^*\n]*?[^\s*\\])\*(?!\*)/g, "$1$2");
  out = out.replace(/(^|[^\p{L}\p{N}_\\])_(?!\s|_)([^_\n]*?[^\s_\\])_(?=$|[^\p{L}\p{N}_])/gu, "$1$2");
  // 还原反斜杠转义符号
  out = out.replace(/\\([\\`*_{}[\]()#+\-.!~|])/g, "$1");
  // 解码常见 HTML 实体（位于代码/公式还原前，确保不误改源码与 LaTeX）
  out = decodeHtmlEntities(out);
  // 还原数学公式与行内代码内容
  out = out.replace(/\u0000MATH(\d+)\u0000/g, (_m, idx: string) => mathSpans[Number(idx)] ?? "");
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx: string) => inlineCodes[Number(idx)] ?? "");
  return out;
}

function stripQuotePrefixes(raw: string, maxDepth?: number): { line: string; depth: number } {
  let rest = raw;
  let depth = 0;
  while (maxDepth === undefined || depth < maxDepth) {
    const match = rest.match(/^[ \t]*>[ \t]?/);
    if (!match) break;
    rest = rest.slice(match[0].length);
    depth += 1;
  }
  return { line: rest, depth };
}

function isTableSeparatorLine(line: string): boolean {
  return /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
}

function isTableRowLine(line: string): boolean {
  const trimmed = line.trim();
  return trimmed.includes("|") && (trimmed.startsWith("|") || trimmed.endsWith("|") || (trimmed.match(/\|/g)?.length ?? 0) >= 2);
}

/** 仅按行内代码外且未转义的 `|` 拆分表格单元格，避免拆碎 ``| `a | b` | c \| d |``。 */
function splitTableCells(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !isEscapedAt(trimmed, trimmed.length - 1)) {
    trimmed = trimmed.slice(0, -1);
  }
  const cells: string[] = [];
  let current = "";
  let i = 0;
  while (i < trimmed.length) {
    const ch = trimmed[i];
    if (ch === "`" && !isEscapedAt(trimmed, i)) {
      let ticks = 1;
      while (i + ticks < trimmed.length && trimmed[i + ticks] === "`") ticks += 1;
      const opener = "`".repeat(ticks);
      let close = -1;
      let searchFrom = i + ticks;
      while (searchFrom < trimmed.length) {
        const pos = trimmed.indexOf(opener, searchFrom);
        if (pos < 0) break;
        const beforeOk = pos === 0 || trimmed[pos - 1] !== "`";
        const afterOk = pos + ticks >= trimmed.length || trimmed[pos + ticks] !== "`";
        if (beforeOk && afterOk) {
          close = pos;
          break;
        }
        searchFrom = pos + 1;
      }
      if (close >= 0) {
        current += trimmed.slice(i, close + ticks);
        i = close + ticks;
        continue;
      }
      current += opener;
      i += ticks;
      continue;
    }
    if (ch === "\\" && i + 1 < trimmed.length && trimmed[i + 1] === "|") {
      current += "\\|";
      i += 2;
      continue;
    }
    if (ch === "|") {
      cells.push(current);
      current = "";
      i += 1;
      continue;
    }
    current += ch;
    i += 1;
  }
  cells.push(current);
  return cells;
}

/**
 * 将 Markdown 转为适合直接粘贴到文档/聊天/邮件的可读纯文本：
 * 去除标题井号、粗斜体、链接与图片语法、围栏符号，保留段落结构、代码块正文、数学公式、列表与表格内容。
 */
export function markdownToPlainText(markdown: string): string {
  if (!markdown) return "";
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const out: string[] = [];
  let fenceChar: "`" | "~" | "" = "";
  let fenceLen = 0;
  let fenceQuoteDepth = 0;
  let inMathBlock = false;
  let mathQuoteDepth = 0;
  let inTable = false;

  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];

    if (fenceChar) {
      const codeLine = fenceQuoteDepth > 0 ? stripQuotePrefixes(raw, fenceQuoteDepth).line : raw;
      const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
      if (closeRe.test(codeLine)) {
        fenceChar = "";
        fenceLen = 0;
        fenceQuoteDepth = 0;
        continue;
      }
      out.push(codeLine);
      continue;
    }

    if (inMathBlock) {
      const mathLine = mathQuoteDepth > 0 ? stripQuotePrefixes(raw, mathQuoteDepth).line : raw;
      out.push(mathLine);
      if (/^\s*\$\$\s*$/.test(mathLine)) {
        inMathBlock = false;
        mathQuoteDepth = 0;
      }
      continue;
    }

    // 先剥离引用前缀 `>`，再统一判断围栏代码块、数学块、分隔线与表格
    const { line, depth: quoteDepth } = stripQuotePrefixes(raw);

    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})(.*)$/);
    const isValidFenceOpen =
      !!fenceMatch && (fenceMatch[1][0] === "~" || !fenceMatch[2].includes("`"));
    if (isValidFenceOpen && fenceMatch) {
      inTable = false;
      fenceChar = fenceMatch[1][0] as "`" | "~";
      fenceLen = fenceMatch[1].length;
      fenceQuoteDepth = quoteDepth;
      continue;
    }

    if (/^\s*\$\$\s*$/.test(line)) {
      inTable = false;
      inMathBlock = true;
      mathQuoteDepth = quoteDepth;
      out.push(line.trim());
      continue;
    }

    // 跳过链接引用定义行 [ref]: https://...
    if (/^\s*\[[^\]]+\]:\s+\S+/.test(line)) {
      inTable = false;
      continue;
    }
    // 跳过分隔线 --- / *** / ___
    if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      inTable = false;
      if (out.length && out[out.length - 1] !== "") out.push("");
      continue;
    }
    // 表格分隔行直接跳过；表格数据行按行内代码外未转义 `|` 拆列并转换为紧凑的「 | 」分隔文本
    if (isTableSeparatorLine(line)) {
      inTable = true;
      continue;
    }
    const prevLine = i > 0 ? stripQuotePrefixes(lines[i - 1]).line : "";
    const nextLine = i + 1 < lines.length ? stripQuotePrefixes(lines[i + 1]).line : "";
    const isRow =
      line.includes("|") &&
      (isTableSeparatorLine(nextLine) ||
        isTableSeparatorLine(prevLine) ||
        inTable ||
        (isTableRowLine(line) && line.trim().startsWith("|")));
    if (isRow) {
      inTable = true;
      const cells = splitTableCells(line).map(cell => stripInlineMarkdown(cell.trim(), { inTable: true }));
      out.push(cells.join(" | "));
      continue;
    }
    inTable = false;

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
