// 从思考流与工具调用中提炼高信息熵标题、目标摘要、探索阶段归并及活跃核心状态。
// 纯数据逻辑，零副作用，供 `ConversationTimeline.tsx`、`ModotLiveCore.tsx` 与单测复用。

import type { ConversationItem } from "./conversationProjection";
import type { EventRow } from "./generated";
import { toolTitle } from "./toolActivityGroups";
import type { UiIconName } from "./UiIcon";
import { isUiMessage, type UiTranslator } from "./uiMessages";

export type ToolCategory = "read" | "edit" | "run" | "net" | "desktop" | "other";
export type OpticalEyeMode = "thinking" | "scanning" | "editing" | "running" | "waiting" | "recovery";

export type TimelineStepGroup = {
  id: string;
  items: ConversationItem[];
  batch: boolean;
};

export type ExplorationPartitionEntry =
  | { kind: "group"; group: TimelineStepGroup }
  | { kind: "exploration"; id: string; groups: TimelineStepGroup[] };

const GENERIC_FILENAMES = new Set([
  "index.ts",
  "index.tsx",
  "index.js",
  "index.jsx",
  "index.py",
  "__init__.py",
  "main.ts",
  "main.tsx",
  "main.py",
  "package.json",
  "readme.md",
  "mod.rs",
  "lib.rs",
]);

const LEADING_CN_FILLER =
  /^(?:好的|嗯|行|好吧|好|那么|现在|首先|接下来|然后|下面|让我先|我先来|让我|我需要先|我来先|我们现在|我现在)(?:[，,：:、\s]+|(?=.{5,}))/;
const LEADING_EN_FILLER =
  /^(?:okay|ok|alright|well|now|first|next|let me|i(?:'ll| will| should| need to| want to| am going to))[,\s:]+/i;
const LEADING_TOOL_VERB =
  /^(?:查看|读取|查阅|搜索|查找|检视|检查|修改|局部编辑|编辑|写入|创建|删除|恢复|撤销|运行|执行|处理|列举|核对|浏览|下载|打开|观测|读取历史)(?:项目文件|项目代码|终端命令|项目命令|命令|代码|文件|目录|历史|日志|内容|资料)?[\s：:·]*/;

function clampChars(text: string, maxChars: number): string {
  const chars = Array.from(text.trim());
  if (chars.length <= maxChars) return chars.join("");
  const sliced = chars
    .slice(0, Math.max(1, maxChars - 1))
    .join("")
    .replace(/[,，:：;；\-—·\s]+$/, "")
    .replace(/(?:是否|还有|以及|并且|的|了|在|与|和|及|或|以|对|为|把|被|将|是)$/, "")
    .replace(/[,，:：;；\-—·\s]+$/, "");
  return `${sliced || chars.slice(0, Math.max(1, maxChars - 1)).join("")}…`;
}

const SUBTASK_SCOPE_CUT =
  /(?:\r?\n|[。！？；]|(?<![A-Za-z0-9_])\.(?=\s|$)|(?:目录|路径|范围|文件|代码位置|要求|注意|约束|输出)[：:]|\s*(?:代码在|重点看|重点查|不要改|请勿|仅查看|只读输出))/;
const SUBTASK_LEAD_FILLER =
  /^(?:请你|请|帮我|帮忙|负责|协助|仅|只读(?=\s*(?:审查|检查|核对|排查|分析|阅读|查看|浏览|对比|调研|梳理)))[\s：:，,]*/;

/** 从子 Agent 完整任务提示词中提炼简短高熵摘要，剥离目录清单与约束尾注，完整原文留给悬浮提示和侧栏详情。 */
export function summarizeSubtaskTitle(rawTitle: string | undefined, maxChars = 22): string {
  if (!rawTitle || !rawTitle.trim()) return "";
  let text = rawTitle.trim();
  const cutIndex = text.search(SUBTASK_SCOPE_CUT);
  if (cutIndex > 0) text = text.slice(0, cutIndex);
  text = stripInlineMarkdown(text);
  for (let i = 0; i < 2; i++) {
    const stripped = text.replace(SUBTASK_LEAD_FILLER, "").trim();
    if (Array.from(stripped).length >= 5) text = stripped;
  }
  text = text.replace(/[，,：:、。！？；\s]+$/g, "").trim();
  if (!text) text = stripInlineMarkdown(rawTitle);
  return clampChars(text, maxChars);
}

function stripInlineMarkdown(text: string): string {
  return text
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/__([^_]+)__/g, "$1")
    .replace(/\*([^*\n]+)\*/g, "$1")
    .replace(/^#{1,6}\s+/, "")
    .replace(/^(?:[-*+•]|\d+[.)、])\s+/, "")
    .replace(/^>\s+/, "")
    .replace(/\s+/g, " ")
    .trim();
}

function cleanClause(raw: string): string {
  let s = stripInlineMarkdown(raw);
  if (!s) return "";
  // 截到第一句语义边界，但避免把 provider.py / 1.0.11 中的小数点误当句号。
  const boundary = s.search(/[。！？；]|(?<![A-Za-z0-9_])\.(?=\s|$)/);
  if (boundary > 0) s = s.slice(0, boundary);
  s = s.replace(/^[，,：:、\-—·\s]+|[，,：:、。！？；\s]+$/g, "");
  for (let i = 0; i < 3; i++) {
    const before = s;
    const strippedCn = s.replace(LEADING_CN_FILLER, "").trim();
    if (Array.from(strippedCn).length >= 5) s = strippedCn;
    const strippedEn = s.replace(LEADING_EN_FILLER, "").trim();
    if (Array.from(strippedEn).length >= 6) s = strippedEn;
    if (s === before) break;
  }
  s = s.replace(/[，,：:、。！？；\s]+$/g, "").trim();
  return s;
}

/** 从思考文本中提炼单行高熵标题：实时阶段追踪最新小标题/焦点，结束后取首段核心意图。 */
export function extractThoughtHeadline(
  explanation: string | undefined,
  options?: { live?: boolean; maxChars?: number },
): string {
  if (!explanation || !explanation.trim()) return "";
  const live = options?.live === true;
  const maxChars = options?.maxChars ?? 36;
  const withoutCode = explanation.replace(/```[\s\S]*?```/g, "\n").trim();
  if (!withoutCode) return "";

  // 1. 优先识别模型自带的 Markdown 粗体小标题或 # 标题（Gemini / Claude 思考流常见）。
  const headings: string[] = [];
  for (const rawLine of withoutCode.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const hMatch = /^#{1,4}\s+(.+)$/.exec(line);
    if (hMatch) {
      const cleaned = cleanClause(hMatch[1]);
      if (Array.from(cleaned).length >= 3) headings.push(cleaned);
      continue;
    }
    const boldLineMatch = /^\*\*([^*\n]{3,60})\*\*(?:[：:\s].*)?$/.exec(line);
    if (boldLineMatch) {
      const cleaned = cleanClause(boldLineMatch[1]);
      if (Array.from(cleaned).length >= 3) headings.push(cleaned);
    }
  }
  if (headings.length > 0) {
    const picked = live ? headings[headings.length - 1] : headings[0];
    return clampChars(picked, maxChars);
  }

  // 2. 无显式小标题时，从段落中提取实质句。
  const paragraphs = withoutCode
    .split(/\r?\n+/)
    .map(line => cleanClause(line))
    .filter(line => Array.from(line).length >= 4);

  if (paragraphs.length === 0) {
    const fallback = cleanClause(withoutCode);
    return Array.from(fallback).length >= 2 ? clampChars(fallback, maxChars) : "";
  }

  if (live && withoutCode.length > 160 && paragraphs.length > 1) {
    // 实时长思考：取最近一个完整实质句（避开刚吐出半个词的末尾碎片）。
    const candidate =
      paragraphs.length >= 2 && Array.from(paragraphs[paragraphs.length - 1]).length < 8
        ? paragraphs[paragraphs.length - 2]
        : paragraphs[paragraphs.length - 1];
    return clampChars(candidate, maxChars);
  }

  return clampChars(paragraphs[0], maxChars);
}

/** 提取适合正常模式双行实时视窗滚动展示的思考尾部流文本。 */
export function extractThoughtLiveTail(explanation: string | undefined, maxChars = 420): string {
  if (!explanation || !explanation.trim()) return "";
  const normalized = explanation
    .replace(/```[^\n]*\n?/g, "")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/^\s*#{1,6}\s+/gm, "")
    .replace(/\r\n/g, "\n")
    .replace(/\n{2,}/g, "\n")
    .trim();
  const chars = Array.from(normalized);
  if (chars.length <= maxChars) return normalized;
  return chars.slice(chars.length - maxChars).join("").replace(/^\S{0,8}\s/, "");
}

export function classifyToolKind(tool: string | null | undefined, event?: EventRow): ToolCategory {
  if (!tool) return "other";
  if (tool === "download_project_file") return "net";
  if (/^desktop_/.test(tool)) return "desktop";
  if (/^(edit_|write_|create_project_file|delete_project_file|restore_|apply_patch|undo_own_project_write|replace_)/.test(tool)) {
    return "edit";
  }
  if (/^(run_|stop_project_check$)/.test(tool)) return "run";
  if (tool === "project_process") {
    const args = (event?.args || {}) as Record<string, unknown>;
    return event?.processAction === "stop" || args.action === "stop" ? "run" : "read";
  }
  if (/^(read_|inspect_|search_|list_|get_|find_|grep_)/.test(tool)) return "read";
  if (/^(web_|navigate_)/.test(tool)) return "net";
  return "other";
}

function shortPathName(raw: string): string {
  const cleaned = raw.trim().replace(/\\/g, "/").replace(/\/+$/, "");
  if (!cleaned) return "";
  const parts = cleaned.split("/").filter(Boolean);
  if (parts.length === 0) return "";
  const leaf = parts[parts.length - 1];
  if (parts.length >= 2 && GENERIC_FILENAMES.has(leaf.toLowerCase())) {
    return `${parts[parts.length - 2]}/${leaf}`;
  }
  return leaf;
}

const SECRET_ARG_RE = /(?:token|secret|password|passwd|api[_-]?key|authorization|bearer|ghp_|gho_|hf_|sk-[a-z0-9]|^--?auth)/i;

/** 从 `run_project_shell` 的 argv / command 中安全提取高信息熵短命令（如 `git status --short`），脱敏敏感参数。 */
export function formatShellCommandLabel(item: ConversationItem): string {
  const e = item.event;
  if (e.tool !== "run_project_shell") return "";
  const args = e.args && typeof e.args === "object" ? (e.args as Record<string, unknown>) : {};
  let tokens: string[] = [];
  if (Array.isArray(args.argv) && args.argv.length > 0) {
    tokens = args.argv.map(part => String(part ?? "").trim()).filter(Boolean);
  } else if (typeof e.command === "string" && e.command.trim()) {
    tokens = [e.command.trim()];
  } else if (typeof args.command === "string" && args.command.trim()) {
    tokens = [args.command.trim()];
  } else if (typeof args.cmd === "string" && args.cmd.trim()) {
    tokens = [args.cmd.trim()];
  }
  if (!tokens.length) return "";

  // 剥离 cmd.exe /c、powershell -Command、bash -c 等外层壳，直达真实执行的命令。
  const firstLeaf = shortPathName(tokens[0]).toLowerCase();
  if (
    tokens.length >= 3 &&
    (firstLeaf === "cmd" || firstLeaf === "cmd.exe") &&
    /^\/[ck]$/i.test(tokens[1])
  ) {
    tokens = tokens.slice(2);
  } else if (
    tokens.length >= 3 &&
    (firstLeaf === "powershell" || firstLeaf === "powershell.exe" || firstLeaf === "pwsh" || firstLeaf === "pwsh.exe")
  ) {
    const cmdIdx = tokens.findIndex(tok => /^-(?:c|cmd|command)$/i.test(tok));
    if (cmdIdx >= 0 && cmdIdx + 1 < tokens.length) tokens = tokens.slice(cmdIdx + 1);
  } else if (
    tokens.length >= 3 &&
    (firstLeaf === "sh" || firstLeaf === "bash" || firstLeaf === "bash.exe") &&
    tokens[1] === "-c"
  ) {
    tokens = tokens.slice(2);
  }

  let joined = tokens.length === 1 ? tokens[0] : "";
  if (!joined) {
    const head = shortPathName(tokens[0]) || tokens[0];
    const safeArgs: string[] = [];
    for (let i = 1; i < tokens.length && safeArgs.length < 3; i++) {
      const tok = tokens[i];
      if (!tok || SECRET_ARG_RE.test(tok)) {
        safeArgs.push("…");
        break;
      }
      // 像 `git commit -m "..."` 这种长消息参数截短即可，保留子命令语义。
      if (tok === "-m" || tok === "--message") {
        safeArgs.push(tok);
        break;
      }
      if (/^["']/.test(tok) && tok.length > 24) {
        safeArgs.push("…");
        break;
      }
      safeArgs.push(tok.length > 24 ? shortPathName(tok) || clampChars(tok, 24) : tok);
    }
    joined = [head, ...safeArgs].join(" ");
  } else {
    joined = joined.replace(/\s+/g, " ").trim();
    if (SECRET_ARG_RE.test(joined)) {
      const firstWord = joined.split(/\s+/)[0] || "";
      joined = firstWord ? `${shortPathName(firstWord)} …` : "";
    }
  }
  return joined ? clampChars(joined.replace(/\s+/g, " ").trim(), 42) : "";
}

/** 从工具事件参数或后端人话 summary 中提取高信息熵目标名（文件名、搜索词、命令名等）。 */
export function extractToolTarget(item: ConversationItem): string {
  const e = item.event;
  const shellCmd = formatShellCommandLabel(item);
  if (shellCmd) return shellCmd;
  const args = e.args && typeof e.args === "object" ? (e.args as Record<string, unknown>) : {};
  for (const key of ["relative_path", "path", "file_path", "target_path", "file", "directory", "dir", "folder"]) {
    const val = args[key];
    if (typeof val === "string" && val.trim()) {
      const name = shortPathName(val);
      if (name) return clampChars(name, 28);
    }
  }
  for (const key of ["query", "pattern", "regex", "keyword", "symbol", "symbol_name"]) {
    const val = args[key];
    if (typeof val === "string" && val.trim()) {
      return `“${clampChars(val.trim().replace(/\s+/g, " "), 20)}”`;
    }
  }
  for (const key of ["command", "cmd"]) {
    const val = args[key];
    if (typeof val === "string" && val.trim()) {
      return clampChars(val.trim().replace(/\s+/g, " "), 28);
    }
  }
  if (typeof args.url === "string" && args.url.trim()) {
    try {
      const parsed = new URL(args.url.trim());
      return clampChars(parsed.host + (parsed.pathname !== "/" ? parsed.pathname : ""), 28);
    } catch {
      return clampChars(args.url.trim(), 28);
    }
  }
  const summary = typeof e.summary === "string" && e.summary.trim() ? e.summary.trim() : item.text.trim();
  if (!summary) return "";
  const stripped = summary.replace(LEADING_TOOL_VERB, "").trim();
  if (stripped && stripped !== summary && Array.from(stripped).length >= 2) {
    if (/[\\/]/.test(stripped) && !/\s/.test(stripped)) {
      return clampChars(shortPathName(stripped), 28);
    }
    return clampChars(stripped, 28);
  }
  return "";
}

function uniqueTargets(items: ConversationItem[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of items) {
    if (item.kind !== "activity" || item.thoughtOnly) continue;
    const target = extractToolTarget(item);
    if (!target || seen.has(target)) continue;
    seen.add(target);
    out.push(target);
  }
  return out;
}

export function formatTargetList(targets: string[], maxVisible = 2, t?: UiTranslator): string {
  if (targets.length === 0) return "";
  const head = targets.slice(0, maxVisible).join("、");
  if (targets.length <= maxVisible) return head;
  return t
    ? t("{targets} 等 {n} 处", { targets: head, n: targets.length })
    : `${head} 等 ${targets.length} 处`;
}

export type ToolBatchPresentation = {
  title: string;
  targetPreview: string;
  icon: UiIconName;
  category: ToolCategory;
};

/** 生成高信息熵的工具批处理标题：外露具体文件名/搜索词，按读写执行区分图标与层级。 */
export function summarizeToolBatch(calls: ConversationItem[], t: UiTranslator): ToolBatchPresentation {
  const categories = new Set(calls.map(item => classifyToolKind(typeof item.event.tool === "string" ? item.event.tool : undefined, item.event)));
  const targets = uniqueTargets(calls);
  const targetPreview = formatTargetList(targets, 2, t);

  let category: ToolCategory = "other";
  let icon: UiIconName = "activity";
  let title = t("其他操作");

  if (categories.has("edit")) {
    category = "edit";
    icon = "compose";
    title = categories.size === 1 ? t("修改文件") : t("读取与修改");
  } else if (categories.has("run")) {
    category = "run";
    icon = "terminal";
    title = t("运行与检查");
  } else if (categories.has("net")) {
    category = "net";
    icon = "browser";
    title = t("网络操作");
  } else if (categories.has("desktop")) {
    category = "desktop";
    icon = "activity";
    title = t("桌面与浏览器");
  } else if (categories.has("read")) {
    category = "read";
    icon = "search";
    title = targetPreview ? t("查阅") : t("读取与搜索");
  }

  return { title, targetPreview, icon, category };
}

/** 判断一个步骤分组是否属于纯只读探索（不含改动、运行、联网、报错、审批、正文）。 */
export function isReadOnlyExplorationGroup(group: TimelineStepGroup, allowThoughtFold: boolean): boolean {
  if (!group.items.length) return false;
  for (const item of group.items) {
    const e = item.event;
    if (item.kind === "error") return false;
    if (item.kind === "message") {
      if (e.toolPreludeFallback === true) continue;
      return false;
    }
    if (item.kind !== "activity") return false;
    if (e.eventCard || e.observedNetwork) return false;
    if (
      e.act === "tool_prepare" ||
      e.act === "provider_recovery" ||
      e.act === "provider_stream_interrupted" ||
      e.act === "background_wait" ||
      e.act === "context_compaction"
    ) {
      return false;
    }
    if (
      e.state === "running" ||
      e.state === "waiting_approval" ||
      e.state === "failed" ||
      e.state === "unknown" ||
      e.ok === false ||
      !!e.error
    ) {
      return false;
    }
    if (item.thoughtOnly) {
      if (item.pendingExplanation || !allowThoughtFold) return false;
      continue;
    }
    const tool = typeof e.tool === "string" ? e.tool : "";
    if (!tool || tool === "run_project_shell") return false;
    if (classifyToolKind(tool, e) !== "read") return false;
  }
  return true;
}

/**
 * 判断运行中收揽容器内的单步是否可被归并进「更早步骤」：
 * 只要该步已正常完成且无报错、无审批、无桌面交互卡、无用户正文/手写过渡说明，
 * 均可纳入精简轨迹（包括已完成读取、已完成终端命令与已收束思考），只保留最近 2–3 步直接可见。
 */
export function isCompactableCompletedStep(group: TimelineStepGroup, allowThoughtFold: boolean): boolean {
  if (!group.items.length) return false;
  for (const item of group.items) {
    const e = item.event;
    if (item.kind === "error") return false;
    if (item.kind === "message") {
      if (e.toolPreludeFallback === true) continue;
      return false;
    }
    if (item.kind !== "activity") return false;
    if (e.eventCard || e.observedNetwork) return false;
    if (
      e.act === "tool_prepare" ||
      e.act === "provider_recovery" ||
      e.act === "provider_stream_interrupted" ||
      e.act === "background_wait" ||
      e.act === "context_compaction"
    ) {
      return false;
    }
    if (
      e.state === "running" ||
      e.state === "waiting_approval" ||
      e.state === "failed" ||
      e.state === "unknown" ||
      e.ok === false ||
      !!e.error
    ) {
      return false;
    }
    if (item.thoughtOnly) {
      if (item.pendingExplanation || !allowThoughtFold) return false;
      continue;
    }
    if (typeof e.tool !== "string" && typeof e.action_id !== "string") return false;
  }
  return true;
}

/**
 * 归并连续多轮的探索/已完成中间步骤：保留每段最近 `keepRecent` 步（默认 3 步）的高熵明细，
 * 更早步骤压成一条可随时展开的汇总行；高价值未完成/报错/正文节点永不吞并。
 */
export function partitionExplorationTrail(
  groups: TimelineStepGroup[],
  options: { allowThoughtFold: boolean; keepRecent?: number; minFoldCount?: number; includeAllCompleted?: boolean },
): ExplorationPartitionEntry[] {
  const keepRecent = options.keepRecent ?? 3;
  const minFoldCount = options.minFoldCount ?? 2;
  const match = options.includeAllCompleted ? isCompactableCompletedStep : isReadOnlyExplorationGroup;
  const result: ExplorationPartitionEntry[] = [];
  let span: TimelineStepGroup[] = [];

  const flush = () => {
    if (!span.length) return;
    if (span.length >= keepRecent + minFoldCount) {
      const earlier = span.slice(0, span.length - keepRecent);
      const recent = span.slice(span.length - keepRecent);
      result.push({
        kind: "exploration",
        id: `explore:${earlier[0].id}:${earlier.length}`,
        groups: earlier,
      });
      for (const group of recent) result.push({ kind: "group", group });
    } else {
      for (const group of span) result.push({ kind: "group", group });
    }
    span = [];
  };

  for (const group of groups) {
    if (match(group, options.allowThoughtFold)) {
      span.push(group);
    } else {
      flush();
      result.push({ kind: "group", group });
    }
  }
  flush();
  return result;
}

export type ActiveStageTrailOptions = {
  maxVisibleActions?: number;
  expandAllThoughts?: boolean;
  keepOpenIds?: ReadonlySet<string>;
  actionablePickerGroupId?: string;
};

export type ActiveStageTrailResult = {
  entries: ExplorationPartitionEntry[];
  /** 已归并进「更早 N 步」生命周期抽屉的 progressThought 对应宿主消息 ID（渲染时不再在正文下方重复挂出） */
  foldedProgressThoughtOwners: ReadonlySet<string>;
};

function isStageNarrationGroup(group: TimelineStepGroup): boolean {
  if (group.items.length !== 1) return false;
  const item = group.items[0];
  if (item.kind !== "message") return false;
  if (item.event.toolPreludeFallback === true) return false;
  return item.event.toolPrelude === true || isProvisionalPreludeMessage(item);
}

function isRunningStageGroup(group: TimelineStepGroup, actionablePickerGroupId?: string): boolean {
  return group.items.some(item => {
    const e = item.event;
    const meta = e.desktopMeta as {
      ambiguousTargets?: unknown[];
      diskBoundaryNotice?: string;
      sensitiveWindowWarning?: string;
      until?: string;
      mode?: string;
    } | undefined;
    const args = e.args as { until?: string; mode?: string } | undefined;
    const activeDesktopWait =
      (e.state === "running" || e.state === "waiting_approval") &&
      (e.tool === "desktop_request_input" ||
        (meta?.until || args?.until) === "user_resumed" ||
        (meta?.mode || args?.mode) === "human_step");
    const interactiveDesktop =
      item.kind === "activity" &&
      typeof e.tool === "string" &&
      e.tool.startsWith("desktop_") &&
      (activeDesktopWait ||
        (!!meta?.ambiguousTargets?.length && group.id === actionablePickerGroupId) ||
        !!meta?.diskBoundaryNotice ||
        !!meta?.sensitiveWindowWarning);
    return (
      e.state === "running" ||
      e.state === "waiting_approval" ||
      e.act === "tool_prepare" ||
      interactiveDesktop ||
      (e.act === "provider_recovery" && e.state === "waiting") ||
      (e.act === "context_compaction" && e.state === "preparing") ||
      (e.act === "background_wait" && e.state === "waiting")
    );
  });
}

/**
 * 方案 B（硬上限焦点窗 + 完整生命周期可探索入口）：
 * - 高亮阶段性正文始终保留可见；
 * - 非正文动作硬封顶只直接露出最近 `maxVisibleActions`（默认 2）条高价值动作（外加正在运行或用户手动展开的步骤）；
 * - 其余全部历史查阅、命令、失败重试与中间思考（含阶段说明附带的已完成思考）一字不丢，
 *   按原始时间顺序统一收进唯一一条可随时展开的「更早 N 步」抽屉，且抽屉 ID 稳定，展开查看期间不会被新步骤顶合。
 */
export function partitionActiveStageTrail(
  groups: TimelineStepGroup[],
  options?: ActiveStageTrailOptions,
): ActiveStageTrailResult {
  const maxVisibleActions = options?.maxVisibleActions ?? 2;
  const expandAllThoughts = options?.expandAllThoughts === true;
  const keepOpenIds = options?.keepOpenIds;
  const isKeptOpen = (group: TimelineStepGroup) =>
    !!keepOpenIds && (keepOpenIds.has(group.id) || group.items.some(item => keepOpenIds.has(item.id)));

  const actionIndices: number[] = [];
  const pinnedIndices = new Set<number>();
  const narrationIndices = new Set<number>();

  for (let i = 0; i < groups.length; i++) {
    const group = groups[i];
    if (isStageNarrationGroup(group)) {
      narrationIndices.add(i);
      continue;
    }
    const isThoughtOnly = group.items.length === 1 && !!group.items[0].thoughtOnly;
    if (isKeptOpen(group) || isRunningStageGroup(group, options?.actionablePickerGroupId) || (expandAllThoughts && isThoughtOnly)) {
      pinnedIndices.add(i);
    }
    if (!isThoughtOnly) {
      actionIndices.push(i);
    }
  }

  // 动作硬上限：始终保留最近 `maxVisibleActions` 个动作组直接可见（运行中与手动展开项额外保活）。
  const recentActionIndices = new Set<number>(
    maxVisibleActions > 0 ? actionIndices.slice(-maxVisibleActions) : [],
  );

  const visibleIndices = new Set<number>([...narrationIndices, ...pinnedIndices, ...recentActionIndices]);
  const earlierGroups: TimelineStepGroup[] = [];
  let firstEarlierIdx = -1;
  const foldedProgressThoughtOwners = new Set<string>();

  for (let i = 0; i < groups.length; i++) {
    const group = groups[i];
    if (narrationIndices.has(i)) {
      const msg = group.items[0];
      const pt = msg.progressThought;
      if (pt?.explanation && !expandAllThoughts && !keepOpenIds?.has(pt.id)) {
        if (firstEarlierIdx < 0) firstEarlierIdx = i;
        earlierGroups.push({ id: pt.id, batch: false, items: [pt] });
        foldedProgressThoughtOwners.add(msg.id);
      }
      continue;
    }
    if (!visibleIndices.has(i)) {
      if (firstEarlierIdx < 0) firstEarlierIdx = i;
      earlierGroups.push(group);
    }
  }

  const entries: ExplorationPartitionEntry[] = [];
  let insertedEarlier = earlierGroups.length === 0;
  const earlierEntry: ExplorationPartitionEntry | null = earlierGroups.length
    ? {
        kind: "exploration",
        id: `stage-earlier:${earlierGroups[0].id}`,
        groups: earlierGroups,
      }
    : null;

  // 按时间线锚定唯一的「更早 N 步」抽屉在最早被收拢步骤的原始位置，
  // 避免后续新增阶段过渡句时把抽屉在过渡句上下反复搬家跳位。
  for (let i = 0; i < groups.length; i++) {
    if (!insertedEarlier && earlierEntry && i >= firstEarlierIdx) {
      entries.push(earlierEntry);
      insertedEarlier = true;
    }
    if (!visibleIndices.has(i)) continue;
    entries.push({ kind: "group", group: groups[i] });
  }
  if (!insertedEarlier && earlierEntry) {
    entries.push(earlierEntry);
  }

  return { entries, foldedProgressThoughtOwners };
}

export type ExplorationClusterSummary = {
  title: string;
  targetPreview: string;
  meta: string;
  readSteps: number;
  thoughtRounds: number;
};

/** 为被收束的「更早 N 步 / 更早探索」汇总行生成高信息熵摘要。 */
export function summarizeExplorationCluster(
  groups: TimelineStepGroup[],
  t: UiTranslator,
  options?: { showStepCountTitle?: boolean },
): ExplorationClusterSummary {
  const allItems = groups.flatMap(g => g.items);
  const toolCalls = allItems.filter(item => item.kind === "activity" && !item.thoughtOnly);
  const thoughtRounds = allItems.filter(item => item.thoughtOnly || !!item.explanation).length;
  let readSteps = 0;
  let editSteps = 0;
  let runSteps = 0;
  for (const item of toolCalls) {
    const kind = classifyToolKind(typeof item.event.tool === "string" ? item.event.tool : undefined, item.event);
    if (kind === "read") readSteps++;
    else if (kind === "edit") editSteps++;
    else if (kind === "run") runSteps++;
  }
  const targets = uniqueTargets(toolCalls);
  const targetPreview = formatTargetList(targets, 2, t);
  const hasNonRead = editSteps > 0 || runSteps > 0;
  const metaParts: string[] = [];
  if (readSteps > 0) metaParts.push(t("{n} 步查阅", { n: readSteps }));
  if (editSteps > 0) metaParts.push(t("修改 {n} 处", { n: editSteps }));
  if (runSteps > 0) metaParts.push(t("运行 {n} 次", { n: runSteps }));
  if (thoughtRounds > 0) metaParts.push(t("{n} 轮思考", { n: thoughtRounds }));
  const totalSteps = toolCalls.length + allItems.filter(item => item.thoughtOnly).length || groups.length;
  return {
    title: options?.showStepCountTitle
      ? t("更早 {n} 步", { n: totalSteps })
      : hasNonRead
        ? t("更早步骤")
        : t("更早探索"),
    targetPreview,
    meta: metaParts.join(" · "),
    readSteps,
    thoughtRounds,
  };
}

/** 为已完成轮次的 `.conversation-process` 折叠条生成高熵结构化统计标签。 */
export function summarizeCompletedProcess(steps: TimelineStepGroup[], t: UiTranslator): string[] {
  const allItems = steps.flatMap(g => g.items);
  const activities = allItems.filter(item => item.kind === "activity" && !item.thoughtOnly);
  let reads = 0;
  let edits = 0;
  let runs = 0;
  const editTargets = new Set<string>();
  const readTargets = new Set<string>();
  for (const item of activities) {
    const kind = classifyToolKind(typeof item.event.tool === "string" ? item.event.tool : undefined, item.event);
    const target = extractToolTarget(item);
    if (kind === "read") {
      reads++;
      if (target) readTargets.add(target);
    } else if (kind === "edit") {
      edits++;
      if (target) editTargets.add(target);
    } else if (kind === "run") {
      runs++;
    }
  }
  const parts: string[] = [];
  if (reads > 0) parts.push(t("查阅 {n} 处", { n: readTargets.size || reads }));
  if (edits > 0) parts.push(t("修改 {n} 处", { n: editTargets.size || edits }));
  if (runs > 0) parts.push(t("运行 {n} 次", { n: runs }));
  return parts;
}

export type LiveCoreActivity = {
  eyeMode: OpticalEyeMode;
  title: string;
  ticker?: string;
  startedAt: number;
};

/**
 * 判断流式中的正文片段是否仍属于“单段短过渡说明”形态：
 * 在模型尚未吐出 tool_calls 前，后端还不会给 delta 标 `toolPrelude: true`。
 * 若本轮此前已有思考或工具步骤，把这类单段短流式文本暂留在收揽容器内，
 * 可避免过渡句先以大号正文+时间戳跳出容器，半秒后又缩回容器的突兀闪跳。
 */
export function isProvisionalPreludeMessage(item: ConversationItem): boolean {
  if (item.kind !== "message" || !item.streaming) return false;
  const e = item.event;
  if (e.act === "ask_human" || e.act === "needs_human") return false;
  if (e.toolPrelude === true || e.toolPreludeFallback === true) return true;
  const text = item.text.trim();
  if (!text) return true;
  if (/\r?\n\s*\r?\n/.test(text)) return false;
  if (/^(?:#{1,6}\s|```|[-*+]\s|\d+[.)]\s|> )/m.test(text)) return false;
  if (Array.from(text).length > 260) return false;
  return true;
}

/**
 * 为运行中的工具调用/准备/重连/过渡语阶段推导出底部常驻 MOSS 活体核心状态，
 * 让光学眼在整个任务期间持续在线，绝不在动作衔接或过渡语之间闪灭。
 */
export function deriveLiveCoreActivity(
  runItems: readonly ConversationItem[],
  t: UiTranslator,
  fallbackStartedAt?: number,
  options?: { holdProvisionalPrelude?: boolean },
): LiveCoreActivity | null {
  const holdProvisional = options?.holdProvisionalPrelude === true;
  // 如果当前已有流式思考行、正在流式输出明确最终回答，或末尾已落盘正式总结回复，不叠加第二个活体核心。
  if (runItems.some(item => item.thoughtOnly && item.pendingExplanation)) return null;
  const lastRunItem = runItems.at(-1);
  if (
    lastRunItem &&
    lastRunItem.kind === "message" &&
    lastRunItem.role !== "user" &&
    !lastRunItem.streaming &&
    lastRunItem.event.toolPrelude !== true &&
    lastRunItem.event.toolPreludeFallback !== true &&
    lastRunItem.event.act !== "ask_human" &&
    lastRunItem.event.act !== "needs_human" &&
    lastRunItem.event.act !== "video_generation_result"
  ) {
    return null;
  }
  if (
    runItems.some(
      item =>
        item.kind === "message" &&
        item.streaming &&
        item.event.toolPrelude !== true &&
        !(holdProvisional && isProvisionalPreludeMessage(item)),
    )
  ) {
    return null;
  }

  const runningActivities = runItems.filter(item => {
    if (item.kind !== "activity" || item.thoughtOnly) return false;
    const e = item.event;
    return (
      e.state === "running" ||
      e.act === "tool_prepare" ||
      (e.act === "context_compaction" && e.state === "preparing") ||
      (e.act === "background_wait" && e.state === "waiting") ||
      (e.act === "provider_recovery" && e.state === "waiting")
    );
  });

  // 仅为当前正在运行的工具提炼实时、准确的副槽说明，不再把早就过期的上轮思考首句挂在工具下方误导视线。
  const extractLiveToolDetail = (item: ConversationItem, headline: string): string | undefined => {
    const ev = item.event;
    const args = ev.args && typeof ev.args === "object" ? (ev.args as Record<string, unknown>) : {};
    const shellCmd = formatShellCommandLabel(item);
    if (shellCmd && !headline.includes(shellCmd)) return shellCmd;
    const rawPath =
      typeof args.relative_path === "string" && args.relative_path.trim()
        ? args.relative_path.trim()
        : typeof args.path === "string" && args.path.trim()
          ? args.path.trim()
          : typeof args.file_path === "string" && args.file_path.trim()
            ? args.file_path.trim()
            : typeof args.directory === "string" && args.directory.trim()
              ? args.directory.trim()
              : "";
    if (rawPath && rawPath !== headline) {
      return clampChars(rawPath.replace(/\\/g, "/"), 78);
    }
    const queryVal =
      typeof args.query === "string" && args.query.trim()
        ? args.query.trim()
        : typeof args.pattern === "string" && args.pattern.trim()
          ? args.pattern.trim()
          : "";
    if (queryVal && !headline.includes(queryVal)) {
      return clampChars(queryVal.replace(/\s+/g, " "), 72);
    }
    const summaryText = (typeof ev.summary === "string" && ev.summary.trim() ? ev.summary.trim() : item.text.trim())
      .replace(/\s+/g, " ");
    if (summaryText && summaryText !== headline && !headline.includes(summaryText)) {
      return clampChars(summaryText, 78);
    }
    return undefined;
  };

  if (runningActivities.length === 0) {
    // 若正在流式输出过渡语（含已标记 toolPrelude 或本轮过程内尚未定稿的短过渡句），保持光学眼稳态在线，防止闪灭。
    const streamingPrelude = [...runItems].reverse().find(
      item =>
        item.kind === "message" &&
        item.streaming &&
        (item.event.toolPrelude === true || (holdProvisional && isProvisionalPreludeMessage(item))),
    );
    if (streamingPrelude) {
      const startedAt =
        typeof streamingPrelude.event.at === "number"
          ? Math.round(streamingPrelude.event.at * 1000)
          : fallbackStartedAt ?? Date.now();
      return {
        eyeMode: "thinking",
        title: t("正在衔接下一步操作…"),
        ticker: t("正在整理当前进展并准备下一步…"),
        startedAt,
      };
    }
    return null;
  }

  const latest = runningActivities[runningActivities.length - 1];
  const e = latest.event;
  const startedAt =
    typeof e.recoveryStartedAt === "number"
      ? Math.round(e.recoveryStartedAt * 1000)
      : typeof e.at === "number"
        ? Math.round(e.at * 1000)
        : fallbackStartedAt ?? Date.now();

  if (e.act === "provider_recovery") {
    const recoveryLabel = isUiMessage(latest.text) ? t(latest.text) : latest.text || t("正在重连上游，任务进度保留");
    return {
      eyeMode: "recovery",
      title: recoveryLabel,
      ticker: typeof e.modelName === "string" && e.modelName ? t("当前模型：{model}", { model: e.modelName }) : undefined,
      startedAt,
    };
  }
  if (e.act === "context_compaction") {
    return {
      eyeMode: "waiting",
      title: t("正在整理上下文，完成后继续"),
      ticker: t("正在压缩历史上下文并保留关键事实…"),
      startedAt,
    };
  }
  if (e.act === "background_wait") {
    return {
      eyeMode: "waiting",
      title: t("等待后台结果"),
      ticker: extractLiveToolDetail(latest, t("等待后台结果")) ?? t("正在等待后台进程返回输出…"),
      startedAt,
    };
  }
  if (e.act === "tool_prepare") {
    const localizedTool = typeof e.tool === "string" && e.tool ? t(toolTitle(e.tool) as Parameters<UiTranslator>[0]) : "";
    const title = localizedTool ? t("正在准备工具 · {tool}", { tool: localizedTool }) : t("正在准备工具参数…");
    return {
      eyeMode: "thinking",
      title,
      ticker: t("模型正在流式构建参数，完成后将立即执行。"),
      startedAt,
    };
  }

  const targets = uniqueTargets(runningActivities);
  const targetPreview = formatTargetList(targets, 2, t);
  const kind = classifyToolKind(typeof e.tool === "string" ? e.tool : undefined, e);

  if (kind === "edit") {
    const title = targetPreview ? t("正在修改 {targets}", { targets: targetPreview }) : latest.text || t("正在修改文件…");
    return {
      eyeMode: "editing",
      title,
      ticker: extractLiveToolDetail(latest, title) ?? t("正在写入变更并核对内容…"),
      startedAt,
    };
  }
  if (kind === "run") {
    const title = targetPreview ? t("正在运行 {targets}", { targets: targetPreview }) : latest.text || t("正在运行检查与命令…");
    return {
      eyeMode: "running",
      title,
      ticker: extractLiveToolDetail(latest, title) ?? t("正在执行命令并等待返回输出…"),
      startedAt,
    };
  }
  if (kind === "read") {
    const title = targetPreview ? t("正在查阅 {targets}", { targets: targetPreview }) : latest.text || t("正在读取与检索资料…");
    return {
      eyeMode: "scanning",
      title,
      ticker: extractLiveToolDetail(latest, title) ?? t("正在读取并核对相关内容…"),
      startedAt,
    };
  }
  if (kind === "net") {
    const title = targetPreview ? t("正在访问 {targets}", { targets: targetPreview }) : latest.text || t("正在执行网络操作…");
    return {
      eyeMode: "scanning",
      title,
      ticker: extractLiveToolDetail(latest, title) ?? t("正在请求远端资源并等待响应…"),
      startedAt,
    };
  }
  const fallbackTitle = targetPreview ? `${latest.text || t("正在执行")} · ${targetPreview}` : latest.text || t("正在执行当前步骤…");
  return {
    eyeMode: "running",
    title: fallbackTitle,
    ticker: extractLiveToolDetail(latest, fallbackTitle),
    startedAt,
  };
}
