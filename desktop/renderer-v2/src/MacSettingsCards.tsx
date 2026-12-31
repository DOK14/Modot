// macOS 专属设置卡片（外置应用控制权限、本地 .app 原子更新）与跨平台沙箱草稿文案。
// 主要引用方包括 `Settings.tsx`。

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import { useUiLanguage } from "./UiLanguage";
import type { UiMessage } from "./uiMessages";
import { Badge, Button, InlineAlert } from "./ui";

export type MacDesktopPermissionsPayload = {
  ok: boolean;
  error?: string;
  permissions?: {
    accessibility?: boolean;
    screenRecording?: boolean;
    appPath?: string;
    isAdhoc?: boolean;
    signingMode?: string;
  };
  capabilities?: {
    canObserveControls?: boolean;
    canBackgroundControl?: boolean;
    canCaptureAndOcr?: boolean;
    canLiveMonitor?: boolean;
  };
};

export function sandboxDraftDescription(): UiMessage {
  if (typeof navigator !== "undefined" && navigator.platform.startsWith("Mac")) {
    return "开启后，新会话的文件改动与终端命令默认先落入 macFUSE 隔离暂存，核对后再写回真实目录（默认关闭，直接作用于真实目录以获得原生速度与网络兼容性）。";
  }
  if (typeof navigator !== "undefined" && !navigator.platform.startsWith("Win")) {
    return "开启后，新会话的文件改动与终端命令默认先落入 FUSE 隔离暂存，核对后再写回真实目录（默认关闭，直接作用于真实目录以获得原生速度与网络兼容性）。";
  }
  return "开启后，新会话的文件改动与终端命令默认先落入 Dokan 隔离暂存，核对后再写回真实目录（默认关闭，直接作用于真实目录以获得原生速度与网络兼容性）。";
}

export function MacDesktopPermissionsCard({
  visible,
  highlighted,
}: {
  visible: boolean;
  highlighted?: boolean;
}) {
  const { t } = useUiLanguage();
  const isMac = typeof navigator !== "undefined" && navigator.platform.startsWith("Mac");
  const [busyKind, setBusyKind] = useState<string>("");
  const permsQuery = useQuery<MacDesktopPermissionsPayload>({
    queryKey: ["macos-desktop-permissions"],
    queryFn: () => api<MacDesktopPermissionsPayload>("/api/v2/desktop/permissions"),
    enabled: isMac && visible,
    staleTime: 0,
    retry: false,
  });

  useEffect(() => {
    if (!isMac || !visible) return;
    const onFocus = () => {
      void permsQuery.refetch();
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [isMac, visible, permsQuery.refetch]);

  if (!isMac) return null;

  const perms = permsQuery.data?.permissions;
  const axOk = !!perms?.accessibility;
  const scOk = !!perms?.screenRecording;
  const bothOk = axOk && scOk;
  const anyOk = axOk || scOk;
  const isAdhoc = !!perms?.isAdhoc;
  const appPath = perms?.appPath || "Modot.app";

  async function requestAccess(kind: "accessibility" | "screen_recording") {
    if (busyKind) return;
    setBusyKind(`req:${kind}`);
    try {
      await api("/api/v2/desktop/request-permission", { kind, openSettings: true });
    } catch {
      try {
        await api("/api/v2/desktop/open-permission-settings", { kind });
      } catch {}
    } finally {
      setBusyKind("");
      void permsQuery.refetch();
    }
  }

  async function openSystemSettings(kind: "accessibility" | "screen_recording") {
    if (busyKind) return;
    setBusyKind(`open:${kind}`);
    try {
      await api("/api/v2/desktop/open-permission-settings", { kind });
    } catch {
    } finally {
      setBusyKind("");
    }
  }

  const summaryMessage: UiMessage = bothOk
    ? "两项权限已就绪：可纯后台操控外部应用并开启实时监看小窗。"
    : scOk && !axOk
      ? "当前仅可查看画面与 Vision OCR（不能后台点击）；开启「辅助功能」后即可纯后台操控。"
      : axOk && !scOk
        ? "当前已可读控件树与纯后台点击；开启「屏幕录制」后可启用单窗截图与小窗监看。"
        : "macOS 将「辅助功能」与「屏幕录制」分开管理，请按下方两步分别开启；勾选后切回本窗口将自动刷新状态。";

  return (
    <div
      className="settings-card mac-desktop-perms-card"
      data-setting-item="macos-desktop-permissions"
      data-highlight={highlighted}
    >
      <div className="mac-desktop-perms-head">
        <div className="mac-desktop-perms-title">
          <strong>{t("macOS 外置应用控制权限")}</strong>
          <Badge tone={bothOk ? "success" : anyOk ? "accent" : "warning"}>
            {t(bothOk ? "已就绪" : anyOk ? "部分就绪" : "待授权")}
          </Badge>
        </div>
        <Button
          variant="secondary"
          size="sm"
          loading={permsQuery.isFetching}
          onClick={() => void permsQuery.refetch()}
        >
          {t("重新检测")}
        </Button>
      </div>
      <p className="mac-desktop-perms-summary">{t(summaryMessage)}</p>

      {permsQuery.isError || (permsQuery.data && !permsQuery.data.ok) ? (
        <InlineAlert
          tone="danger"
          title={t("暂无法检测 macOS 桌面权限状态。")}
          description={permsQuery.data?.error}
          action={
            <Button variant="secondary" size="sm" onClick={() => void permsQuery.refetch()}>
              {t("重试")}
            </Button>
          }
        />
      ) : (
        <div className="mac-desktop-perms-steps">
          <div className="settings-line mac-desktop-perms-row">
            <span className="settings-line-copy">
              <strong>
                1. {t("辅助功能（Accessibility）")}{" "}
                <Badge tone={axOk ? "success" : "warning"}>{t(axOk ? "已开启" : "未开启")}</Badge>
              </strong>
              <small>{t("读取控件树并执行纯后台点击与输入（不抢前台焦点）。")}</small>
            </span>
            {!axOk && (
              <span className="mac-desktop-perms-actions">
                <Button
                  variant="primary"
                  size="sm"
                  loading={busyKind === "req:accessibility"}
                  disabled={!!busyKind}
                  onClick={() => void requestAccess("accessibility")}
                >
                  {t("弹窗申请")}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  loading={busyKind === "open:accessibility"}
                  disabled={!!busyKind}
                  onClick={() => void openSystemSettings("accessibility")}
                >
                  {t("打开系统设置")}
                </Button>
              </span>
            )}
          </div>

          <div className="settings-line mac-desktop-perms-row">
            <span className="settings-line-copy">
              <strong>
                2. {t("屏幕录制（Screen Recording）")}{" "}
                <Badge tone={scOk ? "success" : "warning"}>{t(scOk ? "已开启" : "未开启")}</Badge>
              </strong>
              <small>{t("支持遮挡态单窗截图、Vision 本地 OCR 与不抢焦点实时监看小窗。")}</small>
            </span>
            {!scOk && (
              <span className="mac-desktop-perms-actions">
                <Button
                  variant="primary"
                  size="sm"
                  loading={busyKind === "req:screen_recording"}
                  disabled={!!busyKind}
                  onClick={() => void requestAccess("screen_recording")}
                >
                  {t("弹窗申请")}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  loading={busyKind === "open:screen_recording"}
                  disabled={!!busyKind}
                  onClick={() => void openSystemSettings("screen_recording")}
                >
                  {t("打开系统设置")}
                </Button>
              </span>
            )}
          </div>
        </div>
      )}

      {isAdhoc && !bothOk && (
        <InlineAlert
          tone="warning"
          title={t("换包后旧授权可能已失效（ad-hoc 签名）")}
          description={t(
            "当前应用为临时 ad-hoc 签名，重打包会更换签名指纹。若系统设置已显示 Modot 开启但此处仍未生效，请先选中旧的 Modot 条目点「−」删除，再点「+」添加当前应用（{appPath}）并重启 Modot。运行一次 bash desktop/scripts/setup-macos-local-cert.sh 创建本机固定证书后，后续重打包可永久保留授权。",
            { appPath },
          )}
        />
      )}
    </div>
  );
}

export function MacAppUpdateCard({
  visible,
  highlighted,
}: {
  visible: boolean;
  highlighted?: boolean;
}) {
  const { t } = useUiLanguage();
  const isMac = typeof navigator !== "undefined" && navigator.platform.startsWith("Mac");
  const bridge = typeof window !== "undefined" ? window.workbench?.macAppUpdate : undefined;
  const [busy, setBusy] = useState<"" | "install" | "force-install" | "cleanup">("");
  const [pendingSourceApp, setPendingSourceApp] = useState<string>("");
  const [notice, setNotice] = useState<{ tone: "info" | "warning" | "danger"; text: string } | null>(null);

  const statusQuery = useQuery({
    queryKey: ["mac-app-update-status"],
    queryFn: () => bridge!({ operation: "status" }),
    enabled: isMac && visible && !!bridge,
    staleTime: 0,
    retry: false,
  });

  if (!isMac || !bridge) return null;
  const st = statusQuery.data;
  const legacyCount = Number(st?.legacyCount || 0);
  const isFixedCert = st && !st.isAdhoc;

  async function installLocalUpdate(opts?: { sourceApp?: string; allowSignatureChange?: boolean }) {
    if (busy || !bridge) return;
    const isForce = Boolean(opts?.allowSignatureChange);
    setBusy(isForce ? "force-install" : "install");
    setNotice(null);
    try {
      const payload: Record<string, unknown> = { operation: "install-local", cleanupLegacy: true };
      if (opts?.sourceApp) payload.sourceApp = opts.sourceApp;
      if (isForce) payload.allowSignatureChange = true;
      const res = await bridge(payload);
      if (res?.cancelled) {
        if (!isForce) setPendingSourceApp("");
        return;
      }
      if (res?.ok && res?.restarting) {
        setPendingSourceApp("");
        setNotice({ tone: "info", text: t("正在退出并替换到最新应用，请稍候…") });
        return;
      }
      if (res?.errorCode === "signature_mismatch" && typeof res?.sourceApp === "string" && res.sourceApp.trim()) {
        setPendingSourceApp(res.sourceApp.trim());
        setNotice({ tone: "warning", text: res?.error || t("更新操作未完成。") });
        return;
      }
      setPendingSourceApp("");
      setNotice({ tone: res?.errorCode === "signature_mismatch" ? "warning" : "danger", text: res?.error || t("更新操作未完成。") });
    } catch (err) {
      setNotice({ tone: "danger", text: err instanceof Error ? err.message : t("更新操作未完成。") });
    } finally {
      setBusy("");
      void statusQuery.refetch();
    }
  }

  async function cleanupLegacy() {
    if (busy || !bridge) return;
    setBusy("cleanup");
    setNotice(null);
    try {
      const res = await bridge({ operation: "cleanup-legacy" });
      const count = res?.removed?.length ?? 0;
      setNotice({
        tone: "info",
        text: count > 0 ? t("已清理 {count} 个旧版 Modot-local-* 目录。", { count }) : t("未发现多余的旧版目录。"),
      });
    } catch (err) {
      setNotice({ tone: "danger", text: err instanceof Error ? err.message : t("更新操作未完成。") });
    } finally {
      setBusy("");
      void statusQuery.refetch();
    }
  }

  return (
    <div
      className="settings-card mac-desktop-perms-card"
      data-setting-item="mac-app-update"
      data-highlight={highlighted}
    >
      <div className="mac-desktop-perms-head">
        <div className="mac-desktop-perms-title">
          <strong>{t("应用更新与旧版清理")}</strong>
          {st && (
            <Badge tone={isFixedCert ? "success" : "warning"}>
              {t(isFixedCert ? "固定证书 · 更新保留权限" : "临时 ad-hoc 签名")}
            </Badge>
          )}
        </div>
        <span className="mac-desktop-perms-actions">
          <Button
            variant="primary"
            size="sm"
            loading={busy === "install"}
            disabled={!!busy}
            onClick={() => void installLocalUpdate()}
          >
            {t("安装本地更新包…")}
          </Button>
          {pendingSourceApp && (
            <Button
              variant="danger"
              size="sm"
              loading={busy === "force-install"}
              disabled={!!busy}
              onClick={() => void installLocalUpdate({ sourceApp: pendingSourceApp, allowSignatureChange: true })}
            >
              {t("强制替换")}
            </Button>
          )}
          {legacyCount > 0 && (
            <Button
              variant="secondary"
              size="sm"
              loading={busy === "cleanup"}
              disabled={!!busy}
              onClick={() => void cleanupLegacy()}
            >
              {t("清理 {count} 个旧版目录", { count: legacyCount })}
            </Button>
          )}
        </span>
      </div>
      <p className="mac-desktop-perms-summary">
        {t("选择新版 Modot.app 后自动退出旧进程、原地覆盖到 ~/Applications/Modot.app 并重新启动，保留用户数据与固定证书权限。")}
        {st?.currentApp ? ` (${st.currentApp})` : ""}
      </p>
      {notice && <InlineAlert tone={notice.tone} title={notice.text} />}
    </div>
  );
}
