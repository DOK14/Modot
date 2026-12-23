/**
 * 输入栏权限档位菜单与独立「沙箱草稿」开关组件。
 *
 * 将「信任档位（请求批准 / 帮我批准 / 完全访问权限）」与「沙箱草稿（Dokan 隔离暂存）」正交解耦：
 * 任何权限档位下都可按需开启或关闭沙箱草稿。
 */
import { useEffect, useRef, useState } from "react";
import { useUiLanguage } from "./UiLanguage";
import { UiIcon } from "./UiIcon";

export const permissionOptions = [
  ["ask", "请求批准", "跨目录读写、修改文件或高风险操作前询问你，可按目录设本会话允许", "hand"],
  ["auto", "帮我批准", "安全读取与常见测试自动放行，跨目录写入、破坏性命令与联网发包请示你", "terminal"],
  ["full", "完全访问权限", "可读写本机非底线文件、在宿主终端运行命令并联网免审批；私钥凭据与系统关键目录始终受保护", "shield"],
] as const;
export type PermissionMode = typeof permissionOptions[number][0];

type Props = {
  policy?: string;
  readOnly?: boolean;
  sandboxDraft?: boolean;
  cliEngine?: string;
  pending: boolean;
  count: number;
  disabled?: boolean;
  onChange: (value: PermissionMode) => Promise<void>;
  onToggleSandboxDraft?: (next: boolean) => Promise<void>;
  onRetry: () => void;
  onSettings: () => void;
};

const BIDIRECTIONAL_APPROVAL_CLIS = new Set(["codex", "agy", "workbuddy"]);

export function ComposerPermissions({
  policy,
  readOnly,
  sandboxDraft = false,
  cliEngine = "",
  pending,
  count,
  disabled,
  onChange,
  onToggleSandboxDraft,
  onRetry,
  onSettings,
}: Props) {
  const { t } = useUiLanguage();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const host = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const choice = permissionOptions.find(([id]) => id === policy);
  const label = t(choice ? (readOnly ? "只读" : choice[1]) : pending ? "正在读取权限…" : "权限读取失败 · 重试");
  function close() {
    setOpen(false);
    trigger.current?.focus();
  }
  useEffect(() => {
    if (!open || !choice) return;
    (menu.current?.querySelector<HTMLButtonElement>('[aria-checked=true]') ?? menu.current?.querySelector('button'))?.focus();
    const outside = (e: PointerEvent) => { if (!host.current?.contains(e.target as Node)) setOpen(false); };
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape" && !e.isComposing) { e.preventDefault(); close(); } };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape, true);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape, true);
    };
  }, [open, choice]);
  async function choose(value: PermissionMode) {
    close();
    if (busy || (value === policy && !readOnly)) return;
    setBusy(true);
    try { await onChange(value); } finally { setBusy(false); }
  }
  async function toggleDraft() {
    if (busy || !onToggleSandboxDraft) return;
    setBusy(true);
    try { await onToggleSandboxDraft(!sandboxDraft); } finally { setBusy(false); }
  }
  return <div className="composer-permissions" ref={host} onBlur={e => {
    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOpen(false);
  }}>
    <button ref={trigger} type="button" id="cgatesel" data-policy={choice?.[0]}
      data-sandbox-draft={sandboxDraft ? "true" : undefined}
      aria-label={choice ? t("权限") : label} aria-haspopup={choice ? "menu" : undefined}
      aria-expanded={choice ? open : undefined}
      title={t("权限") + " · " + label + (sandboxDraft ? " · " + t("沙箱草稿") : "")}
      disabled={disabled || busy || (!choice && pending)} onClick={() => choice ? setOpen(!open) : onRetry()}
      onKeyDown={e => { if (choice && e.key === "ArrowDown") { e.preventDefault(); setOpen(true); } }}>
      <UiIcon name={choice?.[3] ?? "shield"}/><span>{label}</span>
      {sandboxDraft && <span className="composer-sandbox-pill">{t("沙箱草稿")}</span>}
      {count > 0 && <span aria-label={t("{count}项待批准", {count})}> · {count}</span>}
      {choice && <UiIcon name="chevron-down" size="sm"/>}
    </button>
    {open && choice && <div ref={menu} className="composer-permissions-menu" role="menu" aria-label={t("权限选项")}
      onKeyDown={e => {
        if (!["ArrowDown","ArrowUp","Home","End"].includes(e.key)) return;
        e.preventDefault();
        const buttons = Array.from(e.currentTarget.querySelectorAll<HTMLButtonElement>("button"));
        const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
        const next = e.key === "Home" ? 0 : e.key === "End" ? buttons.length - 1 :
          (index + (e.key === "ArrowUp" ? -1 : 1) + buttons.length) % buttons.length;
        buttons[next]?.focus();
      }}>
      {permissionOptions.map(([value, name, description, icon]) => {
        const eid = cliEngine.trim().toLowerCase();
        const effDesc = value === "ask" && eid
          ? (BIDIRECTIONAL_APPROVAL_CLIS.has(eid)
              ? "修改文件或运行命令前将在 Modot 弹出审批卡询问你，支持本会话允许"
              : eid === "grok"
                ? "Grok CLI 无头模式暂不支持逐次确认（仅只读与 Modot 工具）；改代码/跑命令请选「帮我批准」"
                : "外部 CLI 无头模式暂不支持逐次确认（仅只读与 Modot 工具）；改代码/跑命令请选「帮我批准」")
          : description;
        return <button type="button" key={value} data-mode={value} aria-label={t(name)} role="menuitemradio"
          aria-checked={!readOnly && policy === value} onClick={() => void choose(value)}>
          <UiIcon name={icon}/><span className="permission-copy"><span>{t(name)}</span><small>{t(effDesc)}</small></span>
          {policy === value && !readOnly && <UiIcon name="check" size="sm"/>}
        </button>;
      })}
      {onToggleSandboxDraft && !readOnly && (
        <button
          type="button"
          className="composer-sandbox-toggle"
          data-sandbox-toggle="true"
          role="menuitemcheckbox"
          aria-checked={sandboxDraft}
          disabled={busy}
          onClick={() => void toggleDraft()}
        >
          <UiIcon name="model"/>
          <span className="permission-copy">
            <span>{t("沙箱草稿")}</span>
            <small>{t("开启后改动与命令先落入隔离草稿，核对后再写回真实目录")}</small>
          </span>
          <span className="composer-sandbox-switch" data-checked={sandboxDraft ? "true" : "false"} aria-hidden="true"/>
        </button>
      )}
      {count > 0 && <button type="button" role="menuitem" onClick={() => { close(); onSettings(); }}>
        {t("权限与批准记录")}（{count}）
      </button>}
    </div>}
  </div>;
}
