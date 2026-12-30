// 脱敏会话导出下拉按钮（Markdown / HTML），零硬编码色值、自包含中英双语。
import { useCallback, useEffect, useRef, useState } from "react";
import * as client from "./client";
import { UiIcon } from "./UiIcon";
import { useToast } from "./ui";

export type ExportFormat = "markdown" | "html";
export type ExportLocale = "zh-CN" | "en";

export type ConversationExportPayload = {
  ok?: boolean;
  sessionId?: string;
  format?: ExportFormat;
  contentType: string;
  filename: string;
  content: string;
  redactionCount?: number;
  messageCount?: number;
};

export type ExportToastNotice = {
  tone: "success" | "danger";
  title: string;
  description?: string;
};

export const exportMenuMessages = {
  "zh-CN": {
    triggerLabel: "导出",
    triggerTitle: "导出脱敏会话（Markdown / HTML）",
    menuAriaLabel: "导出脱敏会话选项",
    exportMarkdown: "导出 Markdown（已脱敏）",
    exportHtml: "导出 HTML（已脱敏）",
    redactionHint: "导出前自动脱敏密钥、路径与敏感窗口",
    exporting: "正在导出…",
    toastSuccessTitle: "已导出脱敏会话",
    toastSuccessWithCount: "已下载 {filename}（已遮蔽 {count} 处敏感信息）",
    toastSuccessPlain: "已下载 {filename}",
    toastErrorTitle: "导出会话失败",
    toastErrorFallback: "请稍后重试",
  },
  en: {
    triggerLabel: "Export",
    triggerTitle: "Export redacted conversation (Markdown / HTML)",
    menuAriaLabel: "Redacted conversation export options",
    exportMarkdown: "Export Markdown (Redacted)",
    exportHtml: "Export HTML (Redacted)",
    redactionHint: "Secrets, paths & sensitive windows scrubbed before download",
    exporting: "Exporting…",
    toastSuccessTitle: "Redacted conversation exported",
    toastSuccessWithCount: "Downloaded {filename} ({count} sensitive items redacted)",
    toastSuccessPlain: "Downloaded {filename}",
    toastErrorTitle: "Conversation export failed",
    toastErrorFallback: "Please try again later",
  },
} as const;

export type ExportMessageKey = keyof (typeof exportMenuMessages)["zh-CN"];

export function resolveExportLocale(lang?: string): ExportLocale {
  const raw = String(
    lang || (typeof document !== "undefined" ? document.documentElement?.lang : "") || "zh-CN",
  ).toLowerCase();
  return raw.startsWith("en") ? "en" : "zh-CN";
}

export function formatExportMessage(
  locale: ExportLocale,
  key: ExportMessageKey,
  vars?: Record<string, string | number>,
): string {
  const template: string = exportMenuMessages[locale][key];
  if (!vars) return template;
  return template.replace(/\{(\w+)\}/g, (_m, name: string) =>
    vars[name] !== undefined ? String(vars[name]) : `{${name}}`,
  );
}

export function sanitizeExportFilename(rawName: string | undefined, format: ExportFormat): string {
  const ext = format === "html" ? ".html" : ".md";
  const base = String(rawName || "")
    .replace(/^.*[\\/]/, "")
    .replace(/[<>:"/\\|?*\x00-\x1f]+/g, "-")
    .replace(/\.\.+/g, "-")
    .replace(/\s+/g, "-")
    .replace(/-{2,}/g, "-")
    .replace(/^[.\-_]+|[.\-_]+$/g, "");
  const stripped = base.replace(/\.(?:md|markdown|html|htm)$/i, "").slice(0, 64).replace(/[.\-_]+$/g, "");
  return `${stripped || "conversation-redacted"}${ext}`;
}

export function triggerExportDownload(
  payload: Pick<ConversationExportPayload, "filename" | "content" | "contentType">,
  format: ExportFormat,
): string {
  const safeName = sanitizeExportFilename(payload.filename, format);
  const mime = payload.contentType || (format === "html" ? "text/html; charset=utf-8" : "text/markdown; charset=utf-8");
  const blob = new Blob([String(payload.content ?? "")], { type: mime });
  if (typeof URL !== "undefined" && typeof URL.createObjectURL === "function" && typeof document !== "undefined") {
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.setAttribute("href", objectUrl);
    link.setAttribute("download", safeName);
    link.style.display = "none";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    if (typeof URL.revokeObjectURL === "function") setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  }
  return safeName;
}

type ExportClientFn = (sessionId: string, format: ExportFormat) => Promise<ConversationExportPayload>;

export async function requestConversationExport(
  sessionId: string,
  format: ExportFormat,
): Promise<ConversationExportPayload> {
  const clientMod = client as unknown as Record<string, unknown>;
  if (typeof clientMod.exportConversation === "function") {
    return (clientMod.exportConversation as ExportClientFn)(sessionId, format);
  }
  const apiFn = clientMod.api as unknown as Record<string, unknown> | undefined;
  if (apiFn && typeof apiFn.exportConversation === "function") {
    return (apiFn.exportConversation as ExportClientFn)(sessionId, format);
  }
  return client.api<ConversationExportPayload>(
    `/api/v2/conversations/threads/${encodeURIComponent(sessionId)}/export`,
    { format },
    true,
  );
}

export function ConversationExportMenu({
  sessionId,
  lang,
  disabled = false,
  onExport,
  onNotify,
}: {
  sessionId: string;
  lang?: string;
  disabled?: boolean;
  onExport?: (fmt: ExportFormat) => Promise<ConversationExportPayload>;
  onNotify?: (notice: ExportToastNotice) => void;
}) {
  const { toast } = useToast();
  const locale = resolveExportLocale(lang);
  const [open, setOpen] = useState(false);
  const [busyFormat, setBusyFormat] = useState<ExportFormat | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  const notify = useCallback(
    (notice: ExportToastNotice) => { if (onNotify) onNotify(notice); else toast(notice); },
    [onNotify, toast],
  );

  useEffect(() => {
    if (!open) return;
    const onDocClick = (event: MouseEvent) => {
      const node = event.target as Node | null;
      if (rootRef.current && node && !rootRef.current.contains(node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const handleExport = useCallback(async (format: ExportFormat) => {
    if (!sessionId || busyFormat) return;
    setBusyFormat(format);
    setOpen(false);
    try {
      const result = onExport ? await onExport(format) : await requestConversationExport(sessionId, format);
      const safeName = triggerExportDownload(result, format);
      const count = typeof result.redactionCount === "number" ? result.redactionCount : undefined;
      notify({
        tone: "success",
        title: formatExportMessage(locale, "toastSuccessTitle"),
        description: count !== undefined
          ? formatExportMessage(locale, "toastSuccessWithCount", { filename: safeName, count })
          : formatExportMessage(locale, "toastSuccessPlain", { filename: safeName }),
      });
    } catch (err) {
      const msg = err && typeof err === "object" && "message" in err && typeof (err as { message?: unknown }).message === "string"
        ? (err as { message: string }).message : "";
      notify({
        tone: "danger",
        title: formatExportMessage(locale, "toastErrorTitle"),
        description: msg || formatExportMessage(locale, "toastErrorFallback"),
      });
    } finally {
      setBusyFormat(null);
    }
  }, [sessionId, busyFormat, onExport, notify, locale]);

  const isDisabled = disabled || !sessionId || busyFormat !== null;
  const triggerText = formatExportMessage(locale, busyFormat ? "exporting" : "triggerLabel");

  return (
    <div ref={rootRef} className="conversation-export-menu" data-export-menu="true"
      style={{ position: "relative", display: "inline-flex", alignItems: "center" }}>
      <button type="button" className="ui-btn" data-variant="ghost" data-size="sm" data-export-trigger="true"
        disabled={isDisabled} aria-haspopup="menu" aria-expanded={open}
        aria-label={formatExportMessage(locale, "triggerTitle")} title={formatExportMessage(locale, "triggerTitle")}
        onClick={() => setOpen(prev => !prev)}>
        <UiIcon name="save" size="sm" />
        <span>{triggerText}</span>
        <UiIcon name="chevron-down" size="sm" />
      </button>
      {open && (
        <div role="menu" className="ui-menu" data-export-dropdown="true"
          aria-label={formatExportMessage(locale, "menuAriaLabel")}
          style={{
            position: "absolute", top: "calc(100% + var(--space-1))", right: 0, zIndex: "var(--z-dropdown)",
            minWidth: "220px", background: "var(--bg-surface-raised, var(--bg-surface))",
            border: "1px solid var(--border-control)", borderRadius: "var(--radius-md)", boxShadow: "var(--shadow-lg)",
          }}>
          <button type="button" role="menuitem" className="ui-menu-item" data-export-option="markdown"
            disabled={busyFormat !== null} onClick={() => void handleExport("markdown")}>
            <UiIcon name="document" size="sm" />
            <span className="ui-menu-item-label">{formatExportMessage(locale, "exportMarkdown")}</span>
          </button>
          <button type="button" role="menuitem" className="ui-menu-item" data-export-option="html"
            disabled={busyFormat !== null} onClick={() => void handleExport("html")}>
            <UiIcon name="code" size="sm" />
            <span className="ui-menu-item-label">{formatExportMessage(locale, "exportHtml")}</span>
          </button>
          <div role="separator" className="ui-menu-sep" />
          <div data-export-hint="true" style={{
            padding: "var(--space-1) var(--space-2)", fontSize: "var(--text-2xs)", color: "var(--fg-muted)", lineHeight: 1.4,
          }}>
            {formatExportMessage(locale, "redactionHint")}
          </div>
        </div>
      )}
    </div>
  );
}
