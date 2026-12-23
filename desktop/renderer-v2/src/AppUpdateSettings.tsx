// 应用版本展示与零服务器自检更新卡片（挂载在「设置 → 常规」）。
// 仅通过主进程 IPC 通信，按当前产品频道（harness / clihub）独立查包并校验 SHA-256。
import { useEffect, useState } from "react";
import type { AppUpdateState } from "./client";
import { useUiLanguage } from "./UiLanguage";
import { Badge, Button, InlineAlert } from "./ui";

function formatSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${bytes} B`;
}

export function AppUpdateSettings() {
  const { t } = useUiLanguage();
  const [state, setState] = useState<AppUpdateState | null>(null);
  const [actionError, setActionError] = useState("");
  const [installing, setInstalling] = useState(false);

  useEffect(() => {
    let active = true;
    const api = window.workbench.appUpdate;
    if (!api) return;
    void api({ action: "status" })
      .then((res) => {
        if (active && res && "currentVersion" in res) setState(res);
      })
      .catch(() => {});
    const unsubscribe = window.workbench.onAppUpdateState?.((next) => {
      if (active) setState(next);
    });
    return () => {
      active = false;
      unsubscribe?.();
    };
  }, []);

  if (!window.workbench.appUpdate) return null;

  async function runStateCommand(command: Parameters<NonNullable<typeof window.workbench.appUpdate>>[0]) {
    setActionError("");
    try {
      const res = await window.workbench.appUpdate!(command);
      if (res && "currentVersion" in res) setState(res);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    }
  }

  async function installNow() {
    setActionError("");
    setInstalling(true);
    try {
      await window.workbench.appUpdate!({ action: "install" });
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setInstalling(false);
    }
  }

  const busyCheck = state?.status === "checking";
  const downloading = state?.status === "downloading";
  const downloaded = state?.status === "downloaded";
  const available = state?.status === "available";
  const upToDate = state?.status === "up-to-date";
  const channelBadge = state?.channel === "clihub" ? t("CLI Hub 频道") : t("开源版频道");

  return (
    <div className="settings-line-block" data-setting-item="app-update">
      <div className="settings-line">
        <span className="settings-line-copy">
          <strong>
            {t("版本与更新")}
            {state && (
              <>
                {" "}
                <Badge tone="neutral">{channelBadge}</Badge>
              </>
            )}
          </strong>
          <small>
            {state
              ? `${state.productName} · ${t("当前版本 {version}", { version: state.currentVersion })}`
              : t("正在检查更新…")}
          </small>
        </span>
        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          <Button
            variant="secondary"
            size="sm"
            disabled={busyCheck || downloading}
            onClick={() => void runStateCommand({ action: "check" })}
          >
            {busyCheck ? t("正在检查更新…") : t("检查更新")}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => void runStateCommand({ action: "open-release" })}
          >
            {t("打开发布页")}
          </Button>
        </div>
      </div>

      {state && (
        <label className="settings-line">
          <span className="settings-line-copy">
            <strong>{t("启动时自动检查更新")}</strong>
            <small>{t("开启后将在应用启动后静默检查当前频道的新版本，不会自动覆盖安装。")}</small>
          </span>
          <select
            aria-label={t("启动时自动检查更新")}
            value={state.autoCheck ? "on" : "off"}
            onChange={(e) => void runStateCommand({ action: "set-auto-check", enabled: e.currentTarget.value === "on" })}
          >
            <option value="on">{t("开启")}</option>
            <option value="off">{t("关闭自动检查")}</option>
          </select>
        </label>
      )}

      {upToDate && (
        <p style={{ margin: "6px 0 0", fontSize: "var(--text-sm)", color: "var(--fg-secondary)" }} role="status">
          {t("已是最新版本")}
        </p>
      )}

      {(available || downloading || downloaded) && state?.latest && (
        <div
          style={{
            marginTop: 10,
            padding: "10px 12px",
            borderRadius: "var(--radius-md)",
            border: "1px solid var(--border-subtle)",
            background: "var(--bg-subtle)",
          }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <strong style={{ fontSize: "var(--text-sm)" }}>
              {downloaded
                ? t("更新已就绪 v{version}", { version: state.latest.version })
                : t("发现新版本 v{version}", { version: state.latest.version })}
            </strong>
            <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
              {available && state.asset && (
                <Button variant="primary" size="sm" onClick={() => void runStateCommand({ action: "download" })}>
                  {t("下载更新")}
                  {state.asset.size ? ` (${formatSize(state.asset.size)})` : ""}
                </Button>
              )}
              {available && !state.asset && (
                <Button variant="primary" size="sm" onClick={() => void runStateCommand({ action: "open-release" })}>
                  {t("打开发布页")}
                </Button>
              )}
              {downloading && (
                <Button variant="secondary" size="sm" onClick={() => void runStateCommand({ action: "cancel-download" })}>
                  {t("取消下载")}
                </Button>
              )}
              {downloaded && (
                <>
                  <Button variant="primary" size="sm" disabled={installing} onClick={() => void installNow()}>
                    {t("立即安装")}
                  </Button>
                  <Button variant="secondary" size="sm" onClick={() => void runStateCommand({ action: "reveal" })}>
                    {t("在文件夹中显示")}
                  </Button>
                </>
              )}
            </div>
          </div>

          {downloading && state.progress && (
            <div style={{ marginTop: 8 }}>
              <div style={{ fontSize: "var(--text-xs)", color: "var(--fg-secondary)", marginBottom: 4 }}>
                {t("正在下载更新… {percent}%", { percent: state.progress.percent })}
                {state.progress.total > 0 ? ` (${formatSize(state.progress.received)} / ${formatSize(state.progress.total)})` : ""}
              </div>
              <div style={{ height: 4, borderRadius: 2, background: "var(--border-subtle)", overflow: "hidden" }}>
                <div style={{ height: "100%", width: `${state.progress.percent}%`, background: "var(--accent)", transition: "width 120ms linear" }} />
              </div>
            </div>
          )}

          {downloaded && (
            <p style={{ margin: "6px 0 0", fontSize: "var(--text-xs)", color: "var(--fg-secondary)" }}>
              {t("安装包已通过 SHA-256 校验，可放心安装并保留本地会话与配置。")}
            </p>
          )}

          {available && !state.asset && (
            <p style={{ margin: "6px 0 0", fontSize: "var(--text-xs)", color: "var(--fg-secondary)" }}>
              {t("当前平台暂未提供直链安装包，可打开发布页手动下载。")}
            </p>
          )}

          {state.latest.notes && (
            <details style={{ marginTop: 8 }}>
              <summary style={{ cursor: "pointer", fontSize: "var(--text-xs)", color: "var(--fg-secondary)" }}>
                {t("查看发布说明")}
              </summary>
              <pre
                style={{
                  margin: "6px 0 0",
                  padding: "8px 10px",
                  maxHeight: 200,
                  overflow: "auto",
                  whiteSpace: "pre-wrap",
                  fontSize: "var(--text-xs)",
                  background: "var(--bg-surface)",
                  borderRadius: "var(--radius-sm)",
                }}
              >
                {state.latest.notes}
              </pre>
            </details>
          )}
        </div>
      )}

      {(actionError || (state?.status === "error" && state.error)) && (
        <div style={{ marginTop: 8 }}>
          <InlineAlert
            tone="danger"
            title={actionError || state?.error || ""}
            action={
              <Button variant="secondary" size="sm" onClick={() => void runStateCommand({ action: "check" })}>
                {t("重试")}
              </Button>
            }
          />
        </div>
      )}
    </div>
  );
}
