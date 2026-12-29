import { useUiLanguage } from "./UiLanguage";
import type { PermissionMode } from "./ComposerPermissions";
import { useLayoutEffect, useRef, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { useApplicationSettings } from "./ApplicationSettings";
import type { EngineBinding, Project } from "./generated";
import { groupSidebarConversations } from "./conversationSidebarGroups";
import { UiIcon, type UiIconName } from "./UiIcon";
import { ModotBrandMark } from "./ModotBrandMark";
import { WorktreeSourceSelect, type WorktreeSource } from "./ConversationWorkspace";
import { PendingMessageBubble, type PendingUserMessage } from "./ConversationTimeline";
import { handleComposerEnterKey } from "./composerShortcuts";
import { AgentWaitingPresence } from "./AgentWaitingPresence";
import type { UiMessage } from "./uiMessages";
import "./new-conversation-setup.css";

export type ConversationSetup = {
  projectId: string | null; title: string; workFolder: boolean;
  worktreeMode?: "auto" | "local" | "manual";
};
export type CreationAttempt = {
  id: string;
  body: ConversationSetup & { permissionMode?: PermissionMode; confirmFullAccess?: boolean; sandboxDraft?: boolean; engineBinding?: EngineBinding };
  worktreeResourceId?: string;
  worktreeSource?: WorktreeSource;
  firstMessage?: string;
  sendFirst?: boolean;
};
export type SetupDraft = ConversationSetup & { permissionMode?: PermissionMode; sandboxDraft?: boolean; worktreeResourceId?: string; worktreeSource?: WorktreeSource; attempt?: CreationAttempt };

export function projectCodeRoots(project?: Project) {
  return Object.values(project?.resources ?? {}).filter(root => root.kind === "code" && root.permission === "read" && !root.worktreeOf);
}

export function newChatWorktreeRoots(project?: Project) {
  const roots = projectCodeRoots(project);
  return project?.folderResourceId ? roots.filter(root => root.id === project.folderResourceId) : roots;
}

const STARTER_CARDS: ReadonlyArray<{
  id: string;
  icon: UiIconName;
  tone: "info" | "danger" | "success" | "accent";
  title: UiMessage;
  summary: UiMessage;
  prompt: UiMessage;
}> = [
  {
    id: "architecture",
    icon: "code",
    tone: "info",
    title: "梳理项目架构与改动",
    summary: "快速读懂模块职责与近期变更",
    prompt: "帮我梳理当前项目的核心模块结构与最近的代码改动，并列出潜在风险点。",
  },
  {
    id: "debug",
    icon: "alert",
    tone: "danger",
    title: "排查报错与定位根因",
    summary: "结合日志和源码找出最小修复",
    prompt: "帮我定位这个报错的根本原因，先检查相关代码与日志再给出最小修复方案：",
  },
  {
    id: "plan",
    icon: "document",
    tone: "success",
    title: "整理方案与执行清单",
    summary: "把零散想法沉淀成可落地步骤",
    prompt: "基于当前上下文，帮我整理一份结构清晰的设计方案与分步实施清单：",
  },
  {
    id: "script",
    icon: "sparkles",
    tone: "accent",
    title: "编写脚本或自动化工具",
    summary: "生成可复用脚本并附上验证命令",
    prompt: "帮我编写一个可靠、可复用的脚本，并附上运行方式与验证步骤：",
  },
];

export function NewConversationHome({ draft, text, projects, heading, blockedReason, sendBlocked, busy, error, onDismissError, pendingMessage, onChange, onText, onConfirm, onReturn, onNewProject, addMenu, slashMenu, slashOpen, slashListboxId, slashActiveOptionId, onSlashKeyDown, onSlashCaretChange, canSubmitSlashBuiltin, composerInputRef, composerComposingRef, attachments, hasAttachments, onFiles, onPasteText, permissions, model, voiceControl, children }: {
  draft: SetupDraft;
  text: string;
  projects: readonly Project[];
  heading: RefObject<HTMLHeadingElement | null>;
  blockedReason: string;
  sendBlocked: string;
  busy: boolean;
  error: string;
  onDismissError?: () => void;
  pendingMessage?: PendingUserMessage;
  onChange: (value: SetupDraft) => void;
  onText: (value: string) => void;
  onConfirm: (sendFirst: boolean) => void;
  onReturn?: () => void;
  onNewProject: () => void;
  addMenu?: ReactNode;
  slashMenu?: ReactNode;
  slashOpen?: boolean;
  slashListboxId?: string;
  slashActiveOptionId?: string;
  onSlashKeyDown?: (event: KeyboardEvent<HTMLTextAreaElement>) => boolean;
  onSlashCaretChange?: (caret: number | null) => void;
  canSubmitSlashBuiltin?: boolean;
  composerInputRef?: RefObject<HTMLTextAreaElement | null>;
  composerComposingRef?: RefObject<boolean>;
  attachments?: ReactNode;
  hasAttachments?: boolean;
  onFiles?: (files: File[]) => void;
  onPasteText?: (text: string, range: { start: number; end: number }, html?: string) => boolean;
  permissions: ReactNode;
  model: ReactNode;
  voiceControl?: ReactNode;
  children?: ReactNode;
}) {
  const { t } = useUiLanguage();
  const { reducedMotion, preferences } = useApplicationSettings();
  const skipMotion = reducedMotion || preferences.interfaceMode === "minimal";
  const localComposing = useRef(false);
  const composing = composerComposingRef ?? localComposing;
  const plainPasteUntil = useRef(0);
  const localInputRef = useRef<HTMLTextAreaElement>(null);
  const inputRef = composerInputRef ?? localInputRef;
  const formRef = useRef<HTMLFormElement>(null);
  const lastFormTop = useRef<number | null>(null);
  const wasSending = useRef(!!pendingMessage);

  // 发送首条消息时，输入框从首页居中平滑滑落到底部，避免欢迎态到会话态硬切跳变。
  useLayoutEffect(() => {
    const form = formRef.current;
    if (!form) return;
    const nextTop = form.getBoundingClientRect().top;
    const sending = !!pendingMessage;
    const prevTop = lastFormTop.current;
    const prevSending = wasSending.current;
    lastFormTop.current = nextTop;
    wasSending.current = sending;
    if (
      skipMotion ||
      !sending ||
      prevSending ||
      prevTop === null ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const deltaY = prevTop - nextTop;
    if (Math.abs(deltaY) < 6) return;
    const anim = form.animate(
      [
        { transform: `translate3d(0, ${deltaY}px, 0)` },
        { transform: "translate3d(0, 0, 0)" },
      ],
      { duration: 300, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
    return () => anim.cancel();
  }, [pendingMessage, skipMotion]);
  const settings = draft.attempt?.body ?? draft;
  const project = projects.find(item => item.id === settings.projectId);
  const roots = newChatWorktreeRoots(project);
  const worktree = (draft.attempt ? draft.attempt.worktreeResourceId : draft.worktreeResourceId) ?? "";
  const choices = groupSidebarConversations([], projects).projects;
  const feedback = busy ? t("正在准备会话，请稍候。") : blockedReason ||
    (draft.attempt ? t("创建结果待确认，草稿已保留。") : "");
  const hasInput = Boolean(text.trim() || hasAttachments);
  const sendDisabled = feedback || sendBlocked || (!hasInput ? t("输入内容后发送。") : "");
  const shownFeedback = feedback || (hasInput && sendBlocked);

  function applyStarter(prompt: string) {
    const next = text.trim() ? `${text.trimEnd()}\n\n${prompt}` : prompt;
    onText(next);
    requestAnimationFrame(() => {
      const field = inputRef.current;
      if (!field) return;
      field.focus();
      const end = field.value.length;
      field.setSelectionRange(end, end);
    });
  }

  return <section className="new-conversation-home" aria-labelledby="new-conversation-title" data-sending={!!pendingMessage || undefined}>
    {onReturn && <button type="button" className="new-conversation-return" title={t("返回上个会话")}
      aria-label={t("返回上个会话")} disabled={busy} onClick={onReturn}>
      <UiIcon name="back" size="sm" />
      <span>{t("返回上个会话")}</span>
    </button>}
    <div className="new-conversation-center">
      <div className="new-conversation-welcome" data-sending={!!pendingMessage || undefined}>
        {!pendingMessage && (
          <div className="new-conversation-hero">
            <span className="new-conversation-emblem" aria-hidden="true"><ModotBrandMark /></span>
            <h1 id="new-conversation-title" ref={heading} tabIndex={-1}>{t("今天想做什么？")}</h1>
            <p className="new-conversation-subtitle">{t("选择一个项目或直接提问，Modot 会自动协同代码、工具与上下文。")}</p>
          </div>
        )}
        {pendingMessage && <h1 id="new-conversation-title" className="sr-only" ref={heading} tabIndex={-1}>{t("今天想做什么？")}</h1>}
        {pendingMessage && <PendingMessageBubble message={pendingMessage}/>}
        {pendingMessage && (
          <AgentWaitingPresence
            phase="creating"
            startedAt={pendingMessage.submittedAt}
          />
        )}
      </div>
      <form ref={formRef} className="new-conversation-setup" aria-label={t("开始新会话")} aria-busy={busy}
        onCompositionStart={() => { composing.current = true; }}
        onCompositionEnd={() => { composing.current = false; }}
        onSubmit={event => {
          event.preventDefault();
          if (!composing.current && (!sendDisabled || canSubmitSlashBuiltin)) onConfirm(true);
        }}>
        {children}
        <fieldset disabled={busy || !!draft.attempt} className="new-conversation-destination">
          <legend className="sr-only">{t("会话归属和工作位置")}</legend>
          <label className="new-conversation-destination-item new-conversation-destination-pill" title={t("会话归属")}>
            <UiIcon name="folder" size="sm"/>
            <select aria-label={t("归属")} value={settings.projectId ?? ""} onChange={event => onChange({
              ...draft, projectId: event.target.value || null, worktreeResourceId: undefined, worktreeMode: undefined, worktreeSource: undefined,
            })}>
              <option value="">{t("普通会话")}</option>
              {settings.projectId && !project && <option value={settings.projectId} disabled>{t("项目暂未列出")}</option>}
              {choices.map(choice => <option key={choice.id} value={choice.id}>{choice.label}</option>)}
            </select>
          </label>
          <button type="button" className="new-conversation-destination-item new-conversation-project" onClick={onNewProject}
            title={t("在当前草稿中创建项目")}>
            <UiIcon name="plus" size="sm"/>{t("新建项目")}
          </button>
          {settings.projectId ? <label className="new-conversation-destination-item new-conversation-destination-pill" title={t("工作位置")}>
            <UiIcon name="branch" size="sm"/>
            <select aria-label={t("工作位置")} value={settings.worktreeMode === "local" ? "local" : worktree}
              onChange={event => {
                const value = event.target.value;
                onChange({ ...draft, worktreeMode: value === "local" ? "local" : value ? "manual" : "auto",
                  worktreeResourceId: value && value !== "local" ? value : undefined, worktreeSource: undefined });
              }}>
              <option value="">{t("自动")}</option>
              <option value="local">{t("项目原目录")}</option>
              {worktree && !roots.some(root => root.id === worktree) && <option value={worktree} disabled>{t("工作树来源暂不可用")}</option>}
              {roots.map(root => <option key={root.id} value={root.id}>{t("新建独立工作树")}{roots.length > 1 ? " · " + root.name : ""}</option>)}
            </select>
          </label> : <span className="new-conversation-destination-item new-conversation-destination-hint"><UiIcon name="folder-open" size="sm"/>{t("独立会话目录")}</span>}
          {worktree && <label className="new-conversation-destination-item new-conversation-destination-pill">
            <WorktreeSourceSelect source={(draft.attempt ?? draft).worktreeSource}
              onChange={worktreeSource => onChange({ ...draft, worktreeSource })}/>
          </label>}
        </fieldset>
        <div className="new-conversation-composer"
          onDragOver={event => { if (onFiles && event.dataTransfer.types.includes("Files")) event.preventDefault(); }}
          onDrop={event => {
            if (onFiles && event.dataTransfer.files.length) {
              event.preventDefault();
              onFiles(Array.from(event.dataTransfer.files));
            }
          }}>
          {slashMenu}
          {attachments}
          <label className="sr-only" htmlFor="agent-composer">{t("首条消息")}</label>
          <textarea ref={inputRef} id="agent-composer" value={text} placeholder={t("输入第一条消息…")}
            aria-expanded={slashOpen ? true : undefined}
            aria-controls={slashOpen ? slashListboxId : undefined}
            aria-activedescendant={slashOpen ? slashActiveOptionId : undefined}
            onChange={event => {
              onText(event.target.value);
              onSlashCaretChange?.(event.currentTarget.selectionStart);
            }}
            onSelect={event => onSlashCaretChange?.(event.currentTarget.selectionStart)}
            onClick={event => onSlashCaretChange?.(event.currentTarget.selectionStart)}
            onKeyUp={event => onSlashCaretChange?.(event.currentTarget.selectionStart)}
            onPaste={event => {
              const files = Array.from(event.clipboardData.files);
              if (files.length && onFiles) {
                event.preventDefault();
                onFiles(files);
                return;
              }
              if (onPasteText && Date.now() > plainPasteUntil.current) {
                const pasted = event.clipboardData.getData("text/plain");
                const pastedHtml = event.clipboardData.getData("text/html");
                const target = event.currentTarget;
                if (pasted && onPasteText(pasted, { start: target.selectionStart ?? text.length, end: target.selectionEnd ?? text.length }, pastedHtml)) {
                  event.preventDefault();
                }
              }
            }}
            onKeyDown={event => {
              if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === "v") {
                plainPasteUntil.current = Date.now() + 400;
                return;
              }
              if (onSlashKeyDown?.(event)) return;
              handleComposerEnterKey(event, {
                value: text,
                composing: composing.current,
                onChange: onText,
                onSend: () => { if (!sendDisabled || canSubmitSlashBuiltin) onConfirm(true); },
              });
            }}/>
          <div className="composer-toolbar new-conversation-toolbar">
            {addMenu}
            {permissions}
            {model}
            {voiceControl}
            <button type="button" className="new-conversation-confirm" disabled={busy || !!blockedReason}
              title={draft.attempt ? undefined : t("创建会话并保留草稿")}
              aria-describedby={feedback ? "new-conversation-feedback" : undefined}
              onClick={() => { if (!composing.current) onConfirm(false); }}>
              {busy ? t("准备中…") : draft.attempt ? t("核对创建回执") : t("创建会话")}
            </button>
            <button id="go" className="primary" type="submit" aria-label={t("发送")} title={canSubmitSlashBuiltin ? t("执行") : sendDisabled || t("发送并开始会话")}
              disabled={!!sendDisabled && !canSubmitSlashBuiltin}><UiIcon name="send"/></button>
          </div>
          {error && (
            <p className="new-conversation-feedback" role="alert">
              <span>{error}</span>
              {onDismissError && (
                <button
                  type="button"
                  className="composer-error-dismiss"
                  aria-label={t("关闭提示")}
                  title={t("关闭提示")}
                  onClick={onDismissError}
                >
                  <UiIcon name="close" size="sm" />
                </button>
              )}
            </p>
          )}
          <p className="new-conversation-feedback" id="new-conversation-feedback" role="status">{shownFeedback}</p>
        </div>
      </form>
      {!pendingMessage && (
        <div className="new-conversation-starters" role="group" aria-label={t("快捷操作")}>
          {STARTER_CARDS.map(card => (
            <button
              key={card.id}
              type="button"
              className="new-conversation-starter-card"
              disabled={busy || !!draft.attempt}
              onClick={() => applyStarter(t(card.prompt))}
            >
              <span className="new-conversation-starter-icon" data-tone={card.tone} aria-hidden="true">
                <UiIcon name={card.icon} size="md" />
              </span>
              <span className="new-conversation-starter-copy">
                <strong>{t(card.title)}</strong>
                <small>{t(card.summary)}</small>
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  </section>;
}
