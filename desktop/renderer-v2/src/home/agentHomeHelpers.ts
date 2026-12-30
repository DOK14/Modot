// AgentHome 纯逻辑、常量、派生状态与斜杠内置项构建（无 React Hook 或 DOM 副作用）。
import { loadJSON, type ReconciledReceipt } from "../client";
import { attachmentNeedsReselection } from "../ComposerInputs";
import type { SlashBuiltinAction } from "../composerSlash";
import type { EventRow } from "../domain";
import type { Attachment, Conversation } from "../generated";
import type { UiTranslator } from "../uiMessages";
import type { ToastInput } from "../ui";
import { MAX_MESSAGE_ATTACHMENTS } from "../useConversationAttachments";

export const CONVERSATIONS_BASE = "/api/v2/conversations";
export const UNDOABLE_REWINDS_STORAGE_KEY = "undoable-rewinds-v1";
export const SLASH_FILE_ACCEPT = ".txt,.md,.png,.jpg,.jpeg,.pdf,.docx,.csv,.tsv,.xlsx,.mp4,.webm";

export type RewindConflictItem = {
  path: string;
  rel?: string;
  reason?: string;
  detail?: string;
};

export type RewindFileRollback = {
  status: "rolled_back" | "no_changes" | "no_checkpoint" | "partial";
  restored: string[];
  removed: string[];
  skipped: string[];
  warnings: string[];
  conflicts?: RewindConflictItem[];
};

export type RewindResponse = {
  ok: boolean;
  rewindId?: string;
  restoredText?: string;
  restoredAttachments?: unknown[];
  generation?: string;
  remainingTurns?: number;
  stoppedRunning?: boolean;
  cliSessionReset?: boolean;
  cancelledQueued?: boolean;
  fileRollback?: RewindFileRollback;
};

export type RewindUndoResponse = {
  ok: boolean;
  rewindId: string;
  generation?: string;
  restoredFiles?: string[];
  warnings?: string[];
  partial?: boolean;
  retryable?: boolean;
  conflicts?: RewindConflictItem[];
};

export type UndoableRewind = {
  rewindId: string;
  title: string;
  description?: string;
  restoredText?: string;
  restoredAttachmentIds?: string[];
};

export type ReferenceFolderItem = {
  id: string;
  name: string;
  path: string;
};

export type ToastFn = (input: ToastInput) => string;

export const PERMANENT_UNDO_ERROR_CODES = new Set([
  "rewind_undo_expired",
  "rewind_backup_not_found",
  "rewind_backup_corrupt",
  "rewind_not_committed",
]);

export const PENDING_TERMINAL_STATES = new Set([
  "failed",
  "interrupted",
  "cancelled",
  "stopped",
  "error",
  "stuck",
  "paused",
  "unknown",
  "completed",
  "success",
]);

export function loadUndoableRewinds(): Record<string, UndoableRewind> {
  const raw = loadJSON<unknown>(UNDOABLE_REWINDS_STORAGE_KEY, {});
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const result: Record<string, UndoableRewind> = {};
  for (const [owner, entry] of Object.entries(raw as Record<string, unknown>)) {
    if (!owner || !entry || typeof entry !== "object" || Array.isArray(entry)) continue;
    const rec = entry as Record<string, unknown>;
    if (typeof rec.rewindId !== "string" || !rec.rewindId || typeof rec.title !== "string") continue;
    result[owner] = {
      rewindId: rec.rewindId,
      title: rec.title,
      description: typeof rec.description === "string" ? rec.description : undefined,
      restoredText: typeof rec.restoredText === "string" ? rec.restoredText : undefined,
      restoredAttachmentIds: Array.isArray(rec.restoredAttachmentIds)
        ? rec.restoredAttachmentIds.filter((id): id is string => typeof id === "string" && !!id)
        : undefined,
    };
  }
  return result;
}

export function extractRestoredAttachmentIds(raw?: unknown[]): string[] {
  if (!Array.isArray(raw)) return [];
  const ids: string[] = [];
  for (const item of raw) {
    const id =
      typeof item === "string"
        ? item.trim()
        : item && typeof item === "object" && typeof (item as { id?: unknown }).id === "string"
          ? (item as { id: string }).id.trim()
          : "";
    if (id && !ids.includes(id)) ids.push(id);
  }
  return ids;
}

export function formatRewindFeedback(
  result: RewindResponse,
  t: UiTranslator,
): { title: string; description?: string; tone: "success" | "warning" } {
  if (result.cancelledQueued) {
    return {
      title: t("已撤回排队中的消息"),
      description: t("原消息已回填到输入框，可修改后重新发送。"),
      tone: "success",
    };
  }
  const rb = result.fileRollback;
  const changedCount = (rb?.restored?.length ?? 0) + (rb?.removed?.length ?? 0);
  let title: string;
  let tone: "success" | "warning" = "success";
  if (rb?.status === "rolled_back" && changedCount > 0) {
    title = t("已撤回，并还原了 {n} 个文件改动", { n: changedCount });
  } else if (rb?.status === "partial") {
    tone = "warning";
    title = changedCount > 0
      ? t("已撤回，已还原 {n} 个文件改动（部分文件跳过）", { n: changedCount })
      : t("已撤回对话记录（部分文件改动未能自动还原）");
  } else if (rb?.status === "no_checkpoint") {
    title = t("已撤回对话记录（该历史轮次无文件快照）");
  } else {
    title = t("已撤回（无文件改动）");
  }
  const descParts: string[] = [];
  if (result.stoppedRunning) descParts.push(t("已停止当前运行并回退本轮。"));
  if (result.cliSessionReset) descParts.push(t("外部 CLI 将在下次发送时以干净上下文续接。"));
  if (rb?.warnings?.length) {
    descParts.push(...rb.warnings.slice(0, 3));
  } else if (rb?.skipped?.length) {
    descParts.push(rb.skipped.slice(0, 5).join("、"));
  }
  return {
    title,
    description: descParts.length ? descParts.join(" ") : undefined,
    tone,
  };
}

export function formatReceiptNote(
  rec: ReconciledReceipt,
  threads: readonly Conversation[],
  isCurrentThread: boolean,
): string {
  const targetTitle = rec.conversationId
    ? threads.find(item => item.id === rec.conversationId)?.title?.trim()
    : undefined;
  const label = !isCurrentThread && targetTitle ? `「${targetTitle}」` : "";
  if (rec.state === "failed") {
    if (isCurrentThread) return "上一条请求未能完成，请查看当前会话并按需重试。";
    return label ? `会话${label}的原请求未能完成，请切换查看。` : "有一条后台请求未能完成，请查看对应会话。";
  }
  if (rec.state === "completed") {
    if (isCurrentThread) return "原请求已确认收讫，请查看当前会话的最新进度。";
    return label ? `会话${label}的原请求已确认收讫，请查看进度。` : "原请求已确认收讫，请查看对应会话的进度。";
  }
  if (isCurrentThread) return "原请求结果暂未确认，系统不会自动重放，请先核对当前会话进度。";
  return label
    ? `会话${label}的请求结果暂未确认，系统不会自动重放。`
    : "有一条请求结果暂未确认，系统不会自动重放，请查看对应会话。";
}

export function filterExistingAttachments(
  list: readonly Attachment[] | undefined,
  hasError: boolean,
  selectedAttachmentIds: readonly string[],
): Attachment[] {
  if (hasError || !list) return [];
  const selectedSet = new Set(selectedAttachmentIds);
  return list
    .map((item, index) => ({ item, index }))
    .filter(({ item }) =>
      item.permission === "read" &&
      item.status === "ready" &&
      !attachmentNeedsReselection(item) &&
      !selectedSet.has(item.id),
    )
    .sort((a, b) => {
      const aTime = (a.item as Attachment & { uploadedAt?: number }).uploadedAt ?? 0;
      const bTime = (b.item as Attachment & { uploadedAt?: number }).uploadedAt ?? 0;
      if (bTime !== aTime) return bTime - aTime;
      return b.index - a.index;
    })
    .map(({ item }) => item);
}

export function filterDisplaySidebarThreads(
  sidebarThreads: readonly Conversation[],
  interjectionHandoff: boolean,
  selected: string,
): Conversation[] {
  if (!interjectionHandoff || !selected) return [...sidebarThreads];
  return sidebarThreads.map(row =>
    row.id === selected && !row.runtime?.active
      ? { ...row, runtime: { ...row.runtime, active: true, state: "running" } }
      : row,
  );
}

export function computeScheduledWaitingState(params: {
  selected: string;
  thread?: Conversation;
  currentRunId?: string;
  dismissedEntry?: { convRunId: string; schedRunId: string };
  pendingApproval: boolean;
  nativeEnd?: EventRow;
  hasQuestion: boolean;
}) {
  const { selected, thread, currentRunId, dismissedEntry, pendingApproval, nativeEnd, hasQuestion } = params;
  const runtime = thread?.runtime;
  const scheduledWaitingPlanId = thread?.scheduledWaiting?.planId || thread?.scheduledPlanId || "";
  const locallyDismissedWaiting = Boolean(
    dismissedEntry &&
    dismissedEntry.convRunId === (currentRunId || "") &&
    (!thread?.scheduledWaiting?.runId || dismissedEntry.schedRunId === thread.scheduledWaiting.runId),
  );
  const hasWaitingPhase = Boolean(
    runtime?.state === "needs_human" ||
    runtime?.state === "waiting_human" ||
    (!runtime?.active && !pendingApproval && runtime?.state === "waiting_approval") ||
    nativeEnd?.status === "needs_human" ||
    nativeEnd?.status === "waiting_human",
  );
  const isScheduledWaiting = Boolean(
    selected &&
    thread &&
    scheduledWaitingPlanId &&
    !thread.archived &&
    !thread.readonlyEvidence &&
    !runtime?.active &&
    !pendingApproval &&
    (
      Boolean(thread.scheduledWaiting) ||
      (thread.scheduledWaiting === undefined && !locallyDismissedWaiting && hasWaitingPhase)
    ),
  );
  const suppressStaleScheduledWaiting = Boolean(
    selected &&
    thread?.scheduledPlanId &&
    !runtime?.active &&
    !pendingApproval &&
    hasWaitingPhase &&
    (locallyDismissedWaiting || (thread.scheduledWaiting === null && !hasQuestion)),
  );
  return {
    scheduledWaitingPlanId,
    locallyDismissedWaiting,
    hasWaitingPhase,
    isScheduledWaiting,
    suppressStaleScheduledWaiting,
  };
}

export function computeSendReason(params: {
  text: string;
  hasDraftAttachments: boolean;
  tooManyDraftAttachments: boolean;
  thread?: Conversation;
  selected: string;
  rewinding: boolean;
  undoingRewind: boolean;
  busy: boolean;
  submitting: boolean;
  interjectionHandoff: boolean;
  nativeEndActive: boolean;
  attachmentBusy: boolean;
  scopeBusy: boolean;
  modelUnavailable: string;
  hasScopeData: boolean;
  scopeError: boolean;
  worktreePending: boolean;
  hasExecutionData: boolean;
  executionError: boolean;
  awaitingQuestionNeedsConfig: boolean;
  emptyDraftFeedback: string;
  t: UiTranslator;
}): string {
  const {
    text, hasDraftAttachments, tooManyDraftAttachments, thread, selected,
    rewinding, undoingRewind, busy, submitting, interjectionHandoff, nativeEndActive,
    attachmentBusy, scopeBusy, modelUnavailable, hasScopeData, scopeError,
    worktreePending, hasExecutionData, executionError, awaitingQuestionNeedsConfig,
    emptyDraftFeedback, t,
  } = params;
  const hasInput = Boolean(text.trim() || hasDraftAttachments);
  if (thread?.archived) return t("此对话已归档，草稿保留。");
  if (thread?.subtaskOf) return t("请返回主会话继续输入。");
  if (selected && rewinding) return t("正在撤回…");
  if (selected && undoingRewind) return t("正在撤销撤回…");
  if (busy || submitting) return t("正在提交，草稿仍可继续编辑。");
  if (interjectionHandoff) return hasInput ? t("正在结合插话调整…") : emptyDraftFeedback;
  if (nativeEndActive) return t("正在同步本轮结束状态…");
  if (attachmentBusy) return t("正在上传附件，请稍候。");
  if (tooManyDraftAttachments) {
    return t("单条消息最多附带 {n} 个附件，请移除多余勾选后再发送。", { n: MAX_MESSAGE_ATTACHMENTS });
  }
  if (scopeBusy) return t("正在保存设置，请稍候。");
  if (modelUnavailable) return modelUnavailable;
  if (selected && (!hasScopeData || scopeError)) {
    return scopeError ? t("会话状态读取失败，请稍后重试。") : t("正在同步会话状态…");
  }
  if (worktreePending) return t("所选工作树待确认，首条消息保存在草稿。");
  if (selected && (!hasExecutionData || executionError)) {
    return executionError ? t("运行设置读取失败，请打开高级运行设置核对。") : t("正在核对运行设置…");
  }
  if (awaitingQuestionNeedsConfig) return t("正在核对待答轮次…");
  return hasInput ? "" : emptyDraftFeedback;
}

export function computePersistentSendFeedback(params: {
  thread?: Conversation;
  attachmentBusy: boolean;
  tooManyDraftAttachments: boolean;
  modelUnavailable: string;
  selected: string;
  scopeError: boolean;
  worktreePending: boolean;
  executionError: boolean;
  t: UiTranslator;
}): string {
  const {
    thread, attachmentBusy, tooManyDraftAttachments, modelUnavailable,
    selected, scopeError, worktreePending, executionError, t,
  } = params;
  if (thread?.archived) return t("此对话已归档，草稿保留。");
  if (thread?.subtaskOf) return t("请返回主会话继续输入。");
  if (attachmentBusy) return t("正在上传附件，请稍候。");
  if (tooManyDraftAttachments) {
    return t("单条消息最多附带 {n} 个附件，请移除多余勾选后再发送。", { n: MAX_MESSAGE_ATTACHMENTS });
  }
  if (modelUnavailable) return modelUnavailable;
  if (selected && scopeError) return t("会话状态读取失败，请稍后重试。");
  if (worktreePending) return t("所选工作树待确认，首条消息保存在草稿。");
  if (selected && executionError) return t("运行设置读取失败，请打开高级运行设置核对。");
  return "";
}

export function buildActiveSlashBuiltins(params: {
  t: UiTranslator;
  newChatBlockedReason: string;
  canStopActiveRun: boolean;
  isSubtask: boolean;
  activeRewindBusy: boolean;
  canRewindThread: boolean;
  canAttachFiles: boolean;
  onStartNewChat: () => void;
  onStopActiveRun: () => void;
  onRewindLastTurn: () => void;
  onClearDraft: () => void;
  onPickFiles: () => void;
  onOpenExtensions: () => void;
  onOpenEngines: () => void;
  onOpenSchedules: () => void;
  onOpenSettings: () => void;
  onOpenOnboarding: () => void;
}): SlashBuiltinAction[] {
  const {
    t, newChatBlockedReason, canStopActiveRun, isSubtask, activeRewindBusy,
    canRewindThread, canAttachFiles, onStartNewChat, onStopActiveRun, onRewindLastTurn,
    onClearDraft, onPickFiles, onOpenExtensions, onOpenEngines, onOpenSchedules,
    onOpenSettings, onOpenOnboarding,
  } = params;
  const list: SlashBuiltinAction[] = [
    {
      name: "new",
      description: t("新建对话"),
      keywords: "new chat conversation 新建 对话",
      icon: "compose",
      disabled: !!newChatBlockedReason,
      disabledReason: newChatBlockedReason || undefined,
      onRun: onStartNewChat,
    },
    {
      name: "stop",
      description: t("停止当前运行"),
      keywords: "stop abort cancel 停止 取消",
      icon: "stop",
      disabled: !canStopActiveRun || isSubtask || activeRewindBusy,
      disabledReason: t("当前没有正在运行的任务。"),
      onRun: onStopActiveRun,
    },
  ];
  if (canRewindThread) {
    list.push({
      name: "rewind",
      description: t("撤回上一轮并还原文件"),
      keywords: "rewind undo rollback 撤回 还原",
      icon: "undo",
      disabled: activeRewindBusy,
      disabledReason: t("正在撤回…"),
      onRun: onRewindLastTurn,
    });
  }
  list.push(
    {
      name: "clear",
      description: t("清空输入框草稿"),
      keywords: "clear reset draft 清空 草稿",
      icon: "close",
      onRun: onClearDraft,
    },
    {
      name: "files",
      description: t("添加附件文件"),
      keywords: "files attach upload 附件 文件 图片 文档",
      icon: "paperclip",
      disabled: !canAttachFiles,
      disabledReason: t("当前无法添加附件。"),
      onRun: onPickFiles,
    },
    {
      name: "plugins",
      description: t("打开插件与扩展设置"),
      keywords: "plugins extensions mcp skills 插件 扩展",
      icon: "extensions",
      onRun: onOpenExtensions,
    },
    {
      name: "engines",
      description: t("打开外部 CLI 与 Local MCP 设置"),
      keywords: "engines cli mcp 引擎 外部",
      icon: "terminal",
      onRun: onOpenEngines,
    },
    {
      name: "schedules",
      description: t("打开定时任务管理"),
      keywords: "schedules cron timer 定时 任务",
      icon: "calendar",
      onRun: onOpenSchedules,
    },
    {
      name: "settings",
      description: t("打开应用设置"),
      keywords: "settings preferences config 设置 偏好",
      icon: "settings",
      onRun: onOpenSettings,
    },
    {
      name: "onboarding",
      description: t("打开首次启动设置与上手向导"),
      keywords: "onboarding guide wizard setup cli 首启 引导 向导",
      icon: "sparkles",
      onRun: onOpenOnboarding,
    },
  );
  return list;
}

export function buildNewChatSlashBuiltins(params: {
  t: UiTranslator;
  newChatBlockedReason: string;
  hasProjectId: boolean;
  filesDisabled: boolean;
  onStartNewChat: () => void;
  onClearDraft: () => void;
  onPickFiles: () => void;
  onOpenExtensions: () => void;
  onOpenEngines: () => void;
  onOpenSchedules: () => void;
  onOpenSettings: () => void;
  onOpenOnboarding: () => void;
}): SlashBuiltinAction[] {
  const {
    t, newChatBlockedReason, hasProjectId, filesDisabled,
    onStartNewChat, onClearDraft, onPickFiles, onOpenExtensions,
    onOpenEngines, onOpenSchedules, onOpenSettings, onOpenOnboarding,
  } = params;
  return [
    {
      name: "new",
      description: t("新建对话"),
      keywords: "new chat conversation 新建 对话",
      icon: "compose",
      disabled: !!newChatBlockedReason || !hasProjectId,
      disabledReason: newChatBlockedReason || t("当前已在新建对话页面。"),
      onRun: onStartNewChat,
    },
    {
      name: "stop",
      description: t("停止当前运行"),
      keywords: "stop abort cancel 停止 取消",
      icon: "stop",
      disabled: true,
      disabledReason: t("当前没有正在运行的任务。"),
      onRun: () => {},
    },
    {
      name: "clear",
      description: t("清空输入框草稿"),
      keywords: "clear reset draft 清空 草稿",
      icon: "close",
      onRun: onClearDraft,
    },
    {
      name: "files",
      description: t("添加附件文件"),
      keywords: "files attach upload 附件 文件 图片 文档",
      icon: "paperclip",
      disabled: filesDisabled,
      disabledReason: t("当前无法添加附件。"),
      onRun: onPickFiles,
    },
    {
      name: "plugins",
      description: t("打开插件与扩展设置"),
      keywords: "plugins extensions mcp skills 插件 扩展",
      icon: "extensions",
      onRun: onOpenExtensions,
    },
    {
      name: "engines",
      description: t("打开外部 CLI 与 Local MCP 设置"),
      keywords: "engines cli mcp 引擎 外部",
      icon: "terminal",
      onRun: onOpenEngines,
    },
    {
      name: "schedules",
      description: t("打开定时任务管理"),
      keywords: "schedules cron timer 定时 任务",
      icon: "calendar",
      onRun: onOpenSchedules,
    },
    {
      name: "settings",
      description: t("打开应用设置"),
      keywords: "settings preferences config 设置 偏好",
      icon: "settings",
      onRun: onOpenSettings,
    },
    {
      name: "onboarding",
      description: t("打开首次启动设置与上手向导"),
      keywords: "onboarding guide wizard setup cli 首启 引导 向导",
      icon: "sparkles",
      onRun: onOpenOnboarding,
    },
  ];
}
