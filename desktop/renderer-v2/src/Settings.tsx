// 承载桌面设置各页并管理模型档案、权限模式与窗口行为等全局设置。
// 主要引用方包括 `ApplicationSettings.tsx`。

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError, loadJSON, saveJSON, workbenchBootstrapPath } from "./client";
import { SIDEBAR_DENSITY_KEY, SIDEBAR_GROUP_MODE_KEY, SIDEBAR_PREFS_EVENT } from "./ConversationSidebar";
import { useUiLanguage, type LanguageChoice } from "./UiLanguage";
import { isUiMessage, type UiMessage } from "./uiMessages";
import { DEFAULT_SHORTCUTS, chord, bound, type ShortcutName } from "./shortcuts";
import { CacheMetricsSettings } from "./CacheMetricsSettings";
import { ConversationSettings, type DisplayPreferences } from "./ConversationSettings";
import { permissionOptions } from "./ComposerPermissions";
import { PermissionReview } from "./PermissionReview";
import type { ExecutionConfig, VisionCorePreset } from "./generated";
import { LocalStorageSettings } from "./LocalStorageSettings";
import { UiIcon } from "./UiIcon";
import { ModelBrandIcon } from "./ModelBrandIcon";
import { WorkFolderSettings } from "./NewFolderProject";
import { AppUpdateSettings } from "./AppUpdateSettings";
import { VoiceSttSettings } from "./VoiceSttSettings";
import { CliEnginesSettings } from "./CliEnginesSettings";
import { InterfaceZoomControl, type InterfaceZoom } from "./InterfaceZoom";
import { Badge, Button, InlineAlert, UiDialog, type UiIconName } from "./ui";

export type Theme = "light" | "dark" | "contrast";
export type ReadingWidth = "standard" | "wide" | "xwide" | "full";
export const READING_WIDTH_VALUES: Record<ReadingWidth, string> = {
  standard: "850px",
  wide: "1020px",
  xwide: "1200px",
  full: "9999px",
};
// 本机展示偏好。
// `system` 让外观跟随系统，`shortcuts` 只存用户覆盖项，其余从默认快捷键表读取。
export type Preferences = {
  interfaceMode: "normal" | "minimal";
  fontSize: number;
  codeSize?: number;
  readingWidth?: ReadingWidth;
  theme: Theme | "system";
  compact: boolean;
  shortcuts?: Partial<typeof DEFAULT_SHORTCUTS>;
};

type ConfirmDialogState = {
  title: string;
  body: string;
  confirmLabel: string;
  tone?: "primary" | "danger";
  onConfirm: () => void;
};

const chatTestMessages = {
  ok: "测试对话成功，已收到有效回复（{ms} 毫秒）。",
  auth: "对话鉴权失败",
  network: "对话接口连接失败",
  limit: "对话请求受限",
  rejected: "对话请求被拒",
  invalid: "测试对话未完成",
} as const;
type ChatTest = { status: keyof typeof chatTestMessages; ms?: number; detail?: string };

const groups = [
  ["应用", [["general", "常规", "settings"], ["appearance", "外观", "palette"], ["shortcuts", "快捷键", "terminal"]]],
  ["Agent", [["conversation", "对话与执行", "compose"], ["models", "模型", "model"], ["engines", "外部 CLI 与 MCP", "terminal"], ["permissions", "权限", "shield"]]],
  ["管理", [["storage", "存储与归档", "memory"], ["extensions", "扩展与连接", "extensions"], ["worktrees", "本地环境与工作树", "branch"], ["resources", "高级 · 会话诊断", "sources"]]],
] as const;
const pages = groups.flatMap(([, items]) => [...items]);
const themeSwatches: readonly { value: Preferences["theme"]; label: UiMessage; icon: UiIconName }[] = [
  { value: "light", label: "浅色", icon: "sun" },
  { value: "dark", label: "深色", icon: "moon" },
  { value: "contrast", label: "高对比度", icon: "contrast" },
  { value: "system", label: "跟随系统", icon: "sparkles" },
];
const readingWidthChoices: readonly { value: ReadingWidth; label: UiMessage }[] = [
  { value: "standard", label: "标准 (850px)" },
  { value: "wide", label: "宽屏 (1020px)" },
  { value: "xwide", label: "超宽 (1200px)" },
  { value: "full", label: "自适应铺满" },
];
const options = [
  ["general", "language", "界面语言", "language English 中文 语言 locale"],
  ["general", "close-window", "关闭窗口时", "退出 后台 托盘 保留"],
  ["general", "app-update", "版本与更新", "版本 更新 升级 检查更新 新版本 version update release"],
  ["general", "work-folders", "工作总目录", "文件夹 项目 会话 路径 保存 工作文件"],
  ["general", "voice-stt", "语音输入（STT）", "voice stt speech dictation mic 语音 听写 麦克风 离线模型 SenseVoice"],
  ["general", "mac-app-update", "应用更新与旧版清理", "更新 升级 安装包 替换 旧版 Modot-local update"],
  ["appearance", "interface-mode", "界面模式", "正常模式 极简模式 低配电脑 性能 动画 绘制 interface mode normal minimal low-end performance animations"],
  ["appearance", "theme", "主题", "深色 浅色 颜色 跟随系统 高对比度 dark light"],
  ["appearance", "density", "紧凑密度", "密度 紧凑 舒适 间距 导航 compact density"],
  ["appearance", "sidebar-group", "左栏分组方式", "侧栏 分组 按项目 按引擎 sidebar group project engine"],
  ["appearance", "sidebar-density", "左栏会话密度", "侧栏 双行 极简 单行 副标 sidebar density dual compact"],
  ["appearance", "zoom", "界面缩放", "比例 120% 放大 缩小 scale"],
  ["appearance", "reading-width", "正文阅读宽度", "正文 宽度 宽屏 全屏 铺满 reading width wide full"],
  ["appearance", "font", "界面字号", "字体 大小 font"],
  ["appearance", "code", "代码字号", "终端 差异 字体 font"],
  ["shortcuts", "shortcuts", "键盘快捷键", "按键 Ctrl Enter Ctrl P Ctrl S"],
  ["conversation", "execution", "对话与执行", "工具 动作 输出 角色 上下文"],
  ["resources", "session-diagnostics", "高级 · 会话诊断", "运行记录 产物 任务与验收 恢复历史 diagnostics scope"],
  ["models", "key", "供应商与 API Key", "模型 密钥 凭据 连接 DeepSeek"],
  ["models", "vision-core", "视觉核心模型", "任务核心 视觉 图片 投影 读图 模型 供应商"],
  ["models", "atlas-core", "图谱副核心模型", "图谱 副核心 白话 架构 解读 atlas 模型 供应商"],
  ["models", "cache-metrics", "缓存命中率", "cache hit rate prefix stability savings 缓存 命中率 前缀 稳定性 节省"],
  ["engines", "cli-engines", "外部 CLI 引擎与 Local MCP", "AGY Codex WorkBuddy CodeBuddy CLI PATH MCP 额度 登录 会话挂接 团队分工 成本档位 岗位 调度"],
  ["permissions", "permission", "默认权限", "批准 审批 完全访问"],
  ["permissions", "sandbox-draft", "默认开启沙箱草稿", "沙箱 草稿 dokan macfuse fuse 隔离 暂存 sandbox draft"],
  ["permissions", "macos-desktop-permissions", "macOS 外置桌面权限", "辅助功能 屏幕录制 桌面控制 accessibility screen recording macOS 一次授权"],
  ["permissions", "inherit-parent-permission", "跨项目派生会话继承父会话权限", "继承 权限 跨项目 子会话 父会话 完全访问 inherit parent permission cross project"],
  ["permissions", "autonomous-cross-project", "允许父会话自主跨项目派单（免弹窗审批）", "跨项目 自主 派单 团队 调度 免审批 autonomous cross project orchestrator"],
  ["permissions", "agent-create-project", "允许父会话自主创建新项目（免弹窗审批）", "创建项目 新建项目 自主 团队 集群 create project autonomous"],
  ["storage", "storage", "存储空间", "磁盘 容量 占用 刷新 storage"],
  ["storage", "archive", "已归档的会话", "历史 恢复 archive"],
  ["extensions", "extensions", "插件与外部工具", "MCP Skill Hook 连接"],
  ["worktrees", "worktree", "托管工作树", "worktree git checkout 本地环境"],
] as const;

// 从 `lifecycle-v2.cjs` 读取并保存窗口关闭方式，控件只显示宿主确认的值。
function WindowCloseSetting() {
  const { t } = useUiLanguage();
  const query = useQueryClient();
  const current = useQuery({
    queryKey: ["window-close-behavior"],
    queryFn: () => window.workbench.closeBehavior(),
  });
  const save = useMutation({
    mutationFn: (value: "background" | "quit") => window.workbench.closeBehavior(value),
    onSuccess: value => query.setQueryData(["window-close-behavior"], value),
  });
  return (
    <div className="settings-line-block" data-setting-item="close-window">
      <label className="settings-line">
        <span className="settings-line-copy">
          <strong>{t("关闭窗口时")}</strong>
          <small>{t("保留后台时，任务继续运行，可从系统托盘重新打开。")}</small>
        </span>
        <select
          aria-label={t("关闭窗口时")}
          value={save.isPending ? save.variables : current.data ?? ""}
          disabled={!current.data || save.isPending}
          onChange={event => save.mutate(event.currentTarget.value as "background" | "quit")}
        >
          {!current.data && <option value="">{t("读取中")}</option>}
          <option value="background">{t("保留后台运行")}</option>
          <option value="quit">{t("结束并退出")}</option>
        </select>
      </label>
      {current.isError && (
        <InlineAlert
          tone="danger"
          title={t("无法读取关闭方式。")}
          action={<Button variant="secondary" size="sm" onClick={() => void current.refetch()}>{t("重试")}</Button>}
        />
      )}
      {save.isError && <InlineAlert tone="danger" title={t("保存关闭方式失败，请重试。")} />}
    </div>
  );
}

type MacDesktopPermissionsPayload = {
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

function MacDesktopPermissionsCard({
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

function MacAppUpdateCard({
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

const visionPresetPath = "/api/v2/plugins/presets/vision";

function VisionCoreSwitch({ modelRevision }: { modelRevision?: string }) {
  const { t } = useUiLanguage();
  const client = useQueryClient();
  const queryKey = ["plugins", "vision-core-preset", modelRevision] as const;
  const preset = useQuery({
    queryKey,
    queryFn: () => api<VisionCorePreset>(visionPresetPath),
  });
  const toggle = useMutation({
    mutationFn: (change: { enabled: boolean; fingerprint: string; expectedRevision: number | null }) =>
      api<VisionCorePreset>(visionPresetPath, change),
    onSuccess: result => {
      client.setQueryData(queryKey, result);
      void client.invalidateQueries({ queryKey: ["plugins"] });
    },
    onError: () => { void preset.refetch(); },
  });
  const current = preset.data;
  return (
    <div className="settings-line-block">
      <label className="settings-line simple-switch">
        <span className="settings-line-copy">
          <strong>{t("启用视觉核心")}</strong>
          {current?.model && (
            <small>{t("当前使用 {provider} · {model}", { provider: current.model.provider, model: current.model.model })}</small>
          )}
        </span>
        <input
          type="checkbox"
          role="switch"
          checked={current?.enabled ?? false}
          disabled={!current || preset.isError || toggle.isPending}
          onChange={event =>
            current &&
            toggle.mutate({
              enabled: event.currentTarget.checked,
              fingerprint: current.fingerprint,
              expectedRevision: current.revision,
            })
          }
        />
      </label>
      {current?.enabled && current.modelState === "worker_model_missing" && (
        <InlineAlert tone="warning" title={t("请先为视觉核心选择模型连接。")} />
      )}
      {current?.enabled && current.modelState === "worker_model_same" && (
        <InlineAlert tone="warning" title={t("请选择与默认 L0 不同的模型。")} />
      )}
      {preset.isError && <InlineAlert tone="danger" title={t("无法读取视觉核心预设。")} />}
      {toggle.isError && <InlineAlert tone="danger" title={toggle.error.message} />}
    </div>
  );
}

// 接收应用偏好与会话默认值，将模型配置、权限与外观提交到各自的拥有者。
export function Settings({
  preferences,
  zoom,
  initialTab,
  conversationId,
  workflowSettings,
  onWorkflowVisible,
  defaults,
  onDefaults,
  display,
  onDisplay,
  onChange,
  onClose,
  onSelectConversation,
  onConversationDeleted,
  canLeave,
  onError,
  onPolicy,
  onOpenPlugins,
}: {
  preferences: Preferences;
  zoom: InterfaceZoom;
  workflowSettings: HTMLDivElement;
  onWorkflowVisible: (visible: boolean) => void;
  initialTab: string;
  conversationId: string;
  defaults: ExecutionConfig;
  onDefaults: (v: ExecutionConfig) => void;
  display: DisplayPreferences;
  onDisplay: (v: DisplayPreferences) => void;
  onChange: (p: Preferences) => void;
  onClose: () => void;
  onSelectConversation?: (id: string) => void;
  onConversationDeleted: (id: string) => void;
  canLeave: RefObject<(() => boolean) | null>;
  onError: (e: unknown) => void;
  onPolicy: (policy: string) => void;
  onOpenPlugins: () => void;
}) {
  const { t, locale, preference, choose, saving: savingLanguage, error: languageError } = useUiLanguage();
  const pageName = (id: string) => {
    const entry = pages.find(row => row[0] === id);
    return entry ? t(entry[1]) : "";
  };
  const [tab, setTab] = useState(initialTab);
  const [listOpen, setListOpen] = useState(initialTab === "appearance");
  const [search, setSearch] = useState("");
  const [jump, setJump] = useState<{ item: string }>();
  const [confirmState, setConfirmState] = useState<ConfirmDialogState>();
  const settingRoot = useRef<HTMLElement>(null);
  const searchField = useRef<HTMLInputElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const content = useRef<HTMLElement>(null);
  const mountWorkflow = useCallback(
    (host: HTMLDivElement | null) => {
      if (host) host.append(workflowSettings);
      else workflowSettings.remove();
      onWorkflowVisible(!!host);
    },
    [workflowSettings, onWorkflowVisible],
  );
  const words = search.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const score = (name: string, aliases: string) => {
    if (words.every(word => name.toLocaleLowerCase().includes(word))) return 0;
    if (words.every(word => (name + " " + aliases).toLocaleLowerCase().includes(word))) return 1;
    return 2;
  };
  const labelOf = (s: string) => (isUiMessage(s) ? t(s) : locale === "en" && s === "缓存命中率" ? "Prompt Cache Metrics" : locale === "en" && s === "语音输入（STT）" ? "Voice Dictation (STT)" : s);
  const matches = options
    .filter(([page, , name, aliases]) =>
      words.every(word => (labelOf(name) + " " + name + " " + aliases + " " + page + " " + pageName(page)).toLocaleLowerCase().includes(word)),
    )
    .sort((a, b) => score(labelOf(a[2]), a[3]) - score(labelOf(b[2]), b[3]));
  const [advanced, setAdvanced] = useState(false);
  const [sidebarGroupMode, setSidebarGroupMode] = useState<"project" | "engine">(() =>
    loadJSON<string>(SIDEBAR_GROUP_MODE_KEY, "project") === "engine" ? "engine" : "project",
  );
  const [sidebarDensity, setSidebarDensity] = useState<"dual" | "compact">(() =>
    loadJSON<string>(SIDEBAR_DENSITY_KEY, "dual") === "compact" ? "compact" : "dual",
  );
  function updateSidebarGroupMode(next: "project" | "engine") {
    setSidebarGroupMode(next);
    saveJSON(SIDEBAR_GROUP_MODE_KEY, next);
    window.dispatchEvent(new Event(SIDEBAR_PREFS_EVENT));
  }
  function updateSidebarDensity(next: "dual" | "compact") {
    setSidebarDensity(next);
    saveJSON(SIDEBAR_DENSITY_KEY, next);
    window.dispatchEvent(new Event(SIDEBAR_PREFS_EVENT));
  }
  const [connectionError, setConnectionError] = useState("");
  const [sandboxDraftBusy, setSandboxDraftBusy] = useState(false);
  const [permFlagBusy, setPermFlagBusy] = useState("");
  const settingsQueryClient = useQueryClient();
  const policy = useQuery({
    queryKey: ["policy-v2"],
    queryFn: () => api(workbenchBootstrapPath),
  });
  const permissionChoice = policy.isError
    ? undefined
    : permissionOptions.find(([mode]) => mode === policy.data?.permissions?.mode);

  async function applyPolicy(value: string) {
    const current = policy.data?.permissions;
    if (!current || (current.mode === value && current.sandboxMode !== "read-only")) return;
    try {
      const result = await api("/api/v2/permissions", {
        mode: value,
        expectedRevision: current.revision,
        confirm: value === "full",
      });
      onPolicy(result.mode);
      setNote("仅用于之后新建的会话");
    } catch (error) {
      onError(error);
    } finally {
      await Promise.all([
        policy.refetch(),
        settingsQueryClient.invalidateQueries({ queryKey: ["permission-profile", ""], exact: true }),
      ]);
    }
  }

  async function toggleDefaultSandboxDraft(next: boolean) {
    const current = policy.data?.permissions;
    if (!current || sandboxDraftBusy) return;
    setSandboxDraftBusy(true);
    try {
      await api("/api/v2/permissions", {
        sandboxDraft: next,
        expectedRevision: current.revision,
      });
      setNote("仅用于之后新建的会话");
    } catch (error) {
      onError(error);
    } finally {
      await Promise.all([
        policy.refetch(),
        settingsQueryClient.invalidateQueries({ queryKey: ["permission-profile", ""], exact: true }),
      ]);
      setSandboxDraftBusy(false);
    }
  }

  async function togglePermissionFlag(
    flag: "inheritParentPermission" | "allowAutonomousCrossProject" | "allowAgentCreateProject",
    next: boolean,
  ) {
    const current = policy.data?.permissions;
    if (!current || permFlagBusy) return;
    setPermFlagBusy(flag);
    try {
      await api("/api/v2/permissions", {
        [flag]: next,
        expectedRevision: current.revision,
      });
      setNote("仅用于之后新建的会话");
    } catch (error) {
      onError(error);
    } finally {
      await Promise.all([
        policy.refetch(),
        settingsQueryClient.invalidateQueries({ queryKey: ["permission-profile", ""], exact: true }),
      ]);
      setPermFlagBusy("");
    }
  }

  function changePolicy(value: string) {
    const current = policy.data?.permissions;
    if (!current || (current.mode === value && current.sandboxMode !== "read-only")) return;
    if (value === "full") {
      setConfirmState({
        title: t("开启默认完全访问权限"),
        body: t("为新会话默认开启完全访问权限？可读写本机非底线文件、在宿主终端运行命令并联网免审批；私钥凭据与系统关键目录始终受保护。"),
        confirmLabel: t("确认开启"),
        tone: "danger",
        onConfirm: () => {
          setConfirmState(undefined);
          void applyPolicy(value);
        },
      });
      return;
    }
    void applyPolicy(value);
  }

  const state = useQuery({
    queryKey: ["models"],
    queryFn: () => api("/api/models"),
  });
  const [name, setName] = useState(""),
    [url, setURL] = useState(""),
    [model, setModel] = useState(""),
    [key, setKey] = useState(""),
    [wireApi, setWireApi] = useState(""),
    [note, setNote] = useState<UiMessage | "">("");
  const [importCount, setImportCount] = useState(0);
  const [editId, setEditId] = useState("");
  const [editRevision, setEditRevision] = useState<string | undefined>();
  const [modelPending, setModelPending] = useState("");
  const modelBusy = !!modelPending;
  const [chatTest, setChatTest] = useState<ChatTest>();
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [providerChoice, setProviderChoice] = useState("");
  const providers = state.data?.providers || [];
  const providerId =
    providerChoice ||
    providers.find((p: any) => p.base_url && [p.base_url, ...(p.aliases || [])].includes(url.replace(/\/$/, "")))?.id ||
    (editId || url ? "custom" : "pick");
  const selectedProvider = providers.find((p: any) => p.id === providerId);
  const blockedProvider = selectedProvider?.runtime_supported === false;
  const custom = providerId === "custom";
  const addressInput = useRef<HTMLInputElement>(null);
  const addressCaret = useRef<number | null>(null);
  // Editing a preset URL moves the field out of Advanced. Continue typing at the same offset.
  useLayoutEffect(() => {
    if (!custom || addressCaret.current === null) return;
    addressInput.current?.focus();
    addressInput.current?.setSelectionRange(addressCaret.current, addressCaret.current);
    addressCaret.current = null;
  }, [custom]);
  const canProbe = !blockedProvider && !!(editId || (url.trim() && key.trim()));
  const canTest = canProbe && !!model.trim();
  const [discovery, setDiscovery] = useState<{
    list_url: string;
    fetched_at: number;
    provider?: { name: string; docs_url: string };
    availability: string;
    omitted: number;
    has_more?: boolean;
  }>();
  useEffect(() => {
    setAvailableModels([]);
    setDiscovery(undefined);
    setConnectionError("");
  }, [url, key, editId]);
  useEffect(() => setChatTest(undefined), [url, key, editId, model, wireApi]);

  function resetModelForm() {
    setEditId("");
    setEditRevision(undefined);
    setName("");
    setURL("");
    setModel("");
    setKey("");
    setWireApi("");
    setProviderChoice("");
    setAdvanced(false);
    setAvailableModels([]);
    setDiscovery(undefined);
    setConnectionError("");
  }

  function applyEditProfile(p: any) {
    setProviderChoice(
      providers.find((v: any) => v.base_url && [v.base_url, ...(v.aliases || [])].includes(p.base_url))?.id || "custom",
    );
    setEditId(p.id);
    setEditRevision(state.data?.revision);
    setName(p.name);
    setModel(p.model);
    setURL("");
    setKey("");
    setWireApi(p.wire_api || "");
    setAvailableModels([]);
    setDiscovery(undefined);
    setAdvanced(false);
    setConnectionError("");
    setNote("");
    settingRoot.current?.querySelector(".settings-model-form")?.scrollIntoView({ block: "start" });
  }

  // 按原档案与配置修订开始编辑。存在未保存输入时通过 UiDialog 确认后再切换。
  function requestEditProfile(p: any, afterSwitch?: () => void) {
    const hasUnsaved =
      !!(name || url || model || key || wireApi) &&
      (editId !== p.id || name !== p.name || model !== p.model || wireApi !== (p.wire_api || "") || !!url || !!key);
    if (hasUnsaved) {
      setConfirmState({
        title: t("切换编辑档案"),
        body: t("切换编辑将放弃本表单尚未保存的字段，继续？"),
        confirmLabel: t("继续切换"),
        tone: "primary",
        onConfirm: () => {
          setConfirmState(undefined);
          applyEditProfile(p);
          afterSwitch?.();
        },
      });
      return;
    }
    applyEditProfile(p);
    afterSwitch?.();
  }

  // 将模型操作绑定到已读取修订，按新增、更新或探测结果刷新配置及界面反馈。
  async function write(body: { act: string; [key: string]: unknown }) {
    if (modelBusy) return;
    const action = body.act;
    setModelPending(action);
    setNote("");
    setConnectionError("");
    setChatTest(undefined);
    try {
      const result = await api(
        "/api/models",
        {
          ...body,
          expectedRevision:
            action === "save" && editId ? editRevision : state.data?.revision,
        },
        action === "probe" || action === "test_chat",
      );
      if (action === "test_chat") {
        setChatTest({ status: result.chatStatus, ms: result.elapsedMs });
        return;
      }
      if (action === "import_env") setImportCount(result.ids?.length ?? 0);
      setNote(
        action === "probe"
          ? "已读取模型列表，未更改配置"
          : action === "save"
            ? body.useAsDefault ? "已保存并设为默认，下次运行时生效。" : "模型连接已保存"
            : action === "select"
              ? body.role === "vision"
                ? "视觉核心模型已更新"
                : body.role === "atlas"
                  ? "图谱副核心模型已更新"
                  : "默认模型已更新"
              : action === "del"
                ? "模型连接已删除"
                : "已导入 {count} 份模型配置",
      );
      if (action === "save") resetModelForm();
      if (Array.isArray(result.models)) {
        setConnectionError("");
        setAvailableModels(
          result.models
            .map((m: any) => (typeof m === "string" ? m : m.id))
            .filter(Boolean),
        );
        setDiscovery(result);
        if (!model && result.models.length === 1) {
          setModel(typeof result.models[0] === "string" ? result.models[0] : result.models[0].id);
        }
      }
      await state.refetch({ throwOnError: true });
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      if (action === "test_chat") {
        const status = e instanceof APIError && Object.hasOwn(chatTestMessages, e.code)
          ? e.code as ChatTest["status"] : "invalid";
        setChatTest({ status, detail: message });
      } else if (action === "probe") {
        setAvailableModels([]);
        setDiscovery(undefined);
        setConnectionError(message);
        if (!custom) setAdvanced(true);
      } else {
        setNote("");
        onError(e);
      }
    } finally {
      setModelPending("");
    }
  }

  const back = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    back.current?.focus();
  }, []);
  useLayoutEffect(() => {
    if (!jump) return;
    const target = settingRoot.current?.querySelector<HTMLElement>('[data-setting-item="' + jump.item + '"]');
    if (!target) return;
    if (target instanceof HTMLDetailsElement) target.open = true;
    const focus =
      target.querySelector<HTMLElement>("input:enabled,select:enabled,button:enabled,summary,[tabindex='-1']") ||
      heading.current;
    focus?.focus({ preventScroll: true });
    target.scrollIntoView({ block: "nearest" });
  }, [jump]);

  const saved = state.data?.profiles?.find((p: any) => p.id === editId);
  const dirty = !!(
    url ||
    key ||
    (editId
      ? name !== saved?.name || model !== saved?.model || wireApi !== (saved?.wire_api || "")
      : name || model || wireApi)
  );
  useLayoutEffect(() => {
    canLeave.current = () => !modelBusy && (!dirty || confirm(t("放弃尚未保存的模型连接修改？")));
    return () => {
      canLeave.current = null;
    };
  }, [canLeave, dirty, modelBusy, t]);

  const chooseProvider = (id: string) => {
    const p = providers.find((item: any) => item.id === id);
    setProviderChoice(id);
    setURL(p?.base_url || "");
    setKey(p?.local ? "local-not-required" : "");
    setModel("");
    setWireApi("");
    setNote("");
    setConnectionError("");
    setAdvanced(!!p?.requires_endpoint);
  };

  function saveModel(useAsDefault = false) {
    void write({
      act: "save", id: editId, name: name.trim() || model.trim(), base_url: url.trim(),
      model: model.trim(), api_key: key.trim(),
      ...(wireApi || editId ? { wire_api: wireApi } : {}),
      ...(useAsDefault ? {useAsDefault} : {}),
    });
  }

  function go(page: string, item?: string) {
    setTab(page);
    setListOpen(false);
    setSearch("");
    setNote("");
    setJump(item ? { item } : undefined);
    if (!item) {
      requestAnimationFrame(() => {
        content.current?.scrollTo(0, 0);
        heading.current?.focus({ preventScroll: true });
      });
    }
  }

  const highlight = (id: string) => jump?.item === id || undefined;
  const profiles: any[] = state.data?.profiles || [];
  const addressField = (
    <input ref={addressInput} autoComplete="off" placeholder={t("API 地址")} title={editId ? saved?.base_url : undefined}
      value={url} onChange={e => {
        setURL(e.target.value);
        setNote("");
        if (!custom && !selectedProvider?.requires_endpoint) {
          if (e.currentTarget === document.activeElement) addressCaret.current = e.currentTarget.selectionStart;
          setProviderChoice("custom");
        }
      }}/>
  );
  const modelField = (
    <input autoComplete="off" placeholder={t("模型名称")} list="settings-model-list"
      value={model} onChange={e => setModel(e.target.value)}/>
  );
  const modelList = (
    <select id="settings-model-select" aria-label={t("可用模型")}
      disabled={!availableModels.length} hidden={custom && !availableModels.length}
      value={availableModels.includes(model) ? model : ""} onChange={e => setModel(e.target.value)}>
      <option value="">{availableModels.length ? t("选择模型") : t("连接后自动读取")}</option>
      {availableModels.map(m => <option key={m} value={m}>{m}</option>)}
    </select>
  );

  return (
    <section
      ref={settingRoot}
      className="settings-dialog focused-settings"
      data-list-open={listOpen}
      aria-label={t("应用设置")}
      onKeyDown={e => {
        if (confirmState) return;
        if (e.key === "Escape" && !e.defaultPrevented && !e.nativeEvent.isComposing) {
          e.stopPropagation();
          if (search && e.target === searchField.current) {
            e.preventDefault();
            setSearch("");
          } else {
            onClose();
          }
        }
      }}
    >
      <header className="tool-title">
        <button ref={back} type="button" className="settings-back-btn" disabled={modelBusy} onClick={onClose}>
          <UiIcon name="back" size="sm" />
          <span>{t("返回")}</span>
        </button>
        <h3>{t("设置")}</h3>
        <span className="settings-header-crumb" aria-hidden="true">
          / {pageName(tab)}
        </span>
      </header>
      <aside className="settings-navigation">
        <label className="settings-search">
          <UiIcon name="search" size="sm" />
          <input
            ref={searchField}
            type="search"
            aria-label={t("搜索设置")}
            placeholder={t("搜索设置")}
            value={search}
            onChange={e => setSearch(e.target.value)}
            onKeyDown={e => {
              if (e.key === "Enter" && !e.nativeEvent.isComposing && words.length && matches.length) {
                e.preventDefault();
                go(matches[0][0], matches[0][1]);
              }
            }}
          />
        </label>
        <nav className="settings-tabs" aria-label={t("设置分类")} hidden={!!words.length}>
          {groups.map(([group, items]) => (
            <section key={group}>
              <h4>{group === "Agent" ? group : t(group)}</h4>
              {items.map(([id, label, icon]) => (
                <button
                  key={id}
                  type="button"
                  aria-current={tab === id ? "page" : undefined}
                  aria-controls={"settings-" + id}
                  id={"tab-" + id}
                  onClick={() => go(id)}
                >
                  <UiIcon name={icon} size="md" />
                  <span>{t(label)}</span>
                </button>
              ))}
            </section>
          ))}
        </nav>
        {!!words.length && (
          <div className="settings-search-results">
            <p role="status">
              {matches.length ? t("匹配项：{count}", { count: matches.length }) : t("没有匹配的设置。")}
            </p>
            {matches.map(([page, item, itemName]) => (
              <button key={item} type="button" onClick={() => go(page, item)}>
                <span>{labelOf(itemName)}</span>
                <small>{pageName(page)}</small>
              </button>
            ))}
          </div>
        )}
      </aside>
      <main ref={content} className="settings-content">
        <button
          type="button"
          className="settings-categories-back"
          onClick={() => {
            setListOpen(true);
            requestAnimationFrame(() => searchField.current?.focus({ preventScroll: true }));
          }}
        >
          <UiIcon name="back" size="sm" />
          {t("设置分类")}
        </button>
        <h2 ref={heading} tabIndex={-1}>
          {pageName(tab)}
        </h2>

        <section id="settings-general" hidden={tab !== "general"}>
          <p className="settings-intro">{t("配置界面语言、窗口驻留方式和新建项目的默认工作目录。")}</p>
          <div className="settings-card">
            <div className="settings-line-block" data-setting-item="language" data-highlight={highlight("language")}>
              <label className="settings-line">
                <span className="settings-line-copy">
                  <strong>{t("界面语言")}</strong>
                  <small>{t("切换界面展示语言，不影响已有对话记录。")}</small>
                </span>
                <select
                  id="display-language"
                  value={preference}
                  disabled={savingLanguage}
                  onChange={e => void choose(e.currentTarget.value as LanguageChoice)}
                >
                  <option value="system">{t("跟随系统")}</option>
                  <option value="zh-CN" lang="zh-CN">简体中文</option>
                  <option value="en" lang="en">English</option>
                </select>
              </label>
              {languageError && (
                <InlineAlert
                  tone="danger"
                  title={t("无法读取或保存语言设置。")}
                  action={<Button variant="secondary" size="sm" onClick={() => void choose(preference)}>{t("重试")}</Button>}
                />
              )}
            </div>
            {tab === "general" && <WindowCloseSetting />}
          </div>
          <div className="settings-card" data-setting-item="work-folders" data-highlight={highlight("work-folders")}>{tab === "general" && <WorkFolderSettings />}</div>
          <div className="settings-card" data-setting-item="voice-stt" data-highlight={highlight("voice-stt")}>{tab === "general" && <VoiceSttSettings />}</div>
          <div className="settings-card" data-setting-item="app-update" data-highlight={highlight("app-update")}>{tab === "general" && <AppUpdateSettings />}</div>
          <MacAppUpdateCard visible={tab === "general"} highlighted={highlight("mac-app-update")} />
        </section>

        <section id="settings-conversation" role="tabpanel" aria-labelledby="tab-conversation" hidden={tab !== "conversation"}>
          <p className="settings-intro">{t("调整流式输出节奏、思考过程展开策略以及新会话的默认执行配置。")}</p>
          <div className="settings-card" data-setting-item="execution" data-highlight={highlight("execution")}>
            {tab === "conversation" && (
              <ConversationSettings
                key={conversationId}
                id={conversationId}
                defaults={defaults}
                onDefaults={onDefaults}
                display={display}
                onDisplay={onDisplay}
              />
            )}
          </div>
        </section>

        <section id="settings-resources" role="tabpanel" aria-labelledby="tab-resources" hidden={tab !== "resources"}>
          <p className="settings-intro">{t("查看当前会话的运行记录、交付验收与底层状态（日常使用无需手动配置）。")}</p>
          {tab === "resources" &&
            (conversationId ? (
              <div ref={mountWorkflow} data-setting-item="session-diagnostics" data-highlight={highlight("session-diagnostics")} />
            ) : (
              <div className="settings-card">
                <p className="settings-intro">{t("打开一条会话后可查看它的运行诊断与任务记录。")}</p>
              </div>
            ))}
        </section>

        <section id="settings-appearance" role="tabpanel" aria-labelledby="tab-appearance" hidden={tab !== "appearance"}>
          <p className="settings-intro">{t("统一调整对话、设置、代码审查和终端的外观。")}</p>
          <div className="settings-card">
            <label className="settings-line" data-setting-item="interface-mode" data-highlight={highlight("interface-mode")}>
              <span className="settings-line-copy">
                <strong>{t("界面模式")}</strong>
                <small>{t("极简模式保留全部功能，减少动画和重复绘制，适合低配电脑。")}</small>
              </span>
              <select
                aria-label={t("界面模式")}
                value={preferences.interfaceMode}
                onChange={e => onChange({ ...preferences, interfaceMode: e.target.value as Preferences["interfaceMode"] })}
              >
                <option value="normal">{t("正常模式")}</option>
                <option value="minimal">{t("极简模式")}</option>
              </select>
            </label>
            <div className="settings-line-block" data-setting-item="theme" data-highlight={highlight("theme")}>
              <label className="settings-line">
                <span className="settings-line-copy">
                  <strong>{t("主题")}</strong>
                  <small>{t("选择界面配色模式，暖灰深色与浅色纸感均保持高可读对比度。")}</small>
                </span>
                <select
                  aria-label={t("主题")}
                  value={preferences.theme}
                  onChange={e => onChange({ ...preferences, theme: e.target.value as Preferences["theme"] })}
                >
                  <option value="light">{t("浅色")}</option>
                  <option value="dark">{t("深色")}</option>
                  <option value="system">{t("跟随系统")}</option>
                  <option value="contrast">{t("高对比度")}</option>
                </select>
              </label>
              <div className="settings-theme-swatches" role="group" aria-label={t("快捷切换主题")}>
                {themeSwatches.map(item => (
                  <button
                    key={item.value}
                    type="button"
                    className="settings-theme-chip"
                    data-theme-choice={item.value}
                    aria-pressed={preferences.theme === item.value}
                    onClick={() => onChange({ ...preferences, theme: item.value })}
                  >
                    <UiIcon name={item.icon} size="sm" />
                    <span>{t(item.label)}</span>
                  </button>
                ))}
              </div>
            </div>
            <label className="settings-line simple-switch" data-setting-item="density" data-highlight={highlight("density")}>
              <span className="settings-line-copy">
                <strong>{t("紧凑密度")}</strong>
                <small>{t("缩小控件与列表行距，在同屏显示更多信息。")}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                aria-label={t("紧凑密度")}
                checked={preferences.compact}
                onChange={e => onChange({ ...preferences, compact: e.target.checked })}
              />
            </label>
            <label className="settings-line" data-setting-item="sidebar-group" data-highlight={highlight("sidebar-group")}>
              <span className="settings-line-copy">
                <strong>左栏分组方式</strong>
                <small>选择左侧会话栏按项目目录归类，还是按执行引擎（Modot API / AGY / Codex / WorkBuddy）分组。</small>
              </span>
              <select
                aria-label="左栏分组方式"
                value={sidebarGroupMode}
                onChange={e => updateSidebarGroupMode(e.currentTarget.value === "engine" ? "engine" : "project")}
              >
                <option value="project">按项目分组</option>
                <option value="engine">按执行引擎分组</option>
              </select>
            </label>
            <label className="settings-line" data-setting-item="sidebar-density" data-highlight={highlight("sidebar-density")}>
              <span className="settings-line-copy">
                <strong>左栏会话密度</strong>
                <small>双行副标会在标题下方展示执行引擎、代码 Diff 与返工标记；极简单行只保留标题与状态。</small>
              </span>
              <select
                aria-label="左栏会话密度"
                value={sidebarDensity}
                onChange={e => updateSidebarDensity(e.currentTarget.value === "compact" ? "compact" : "dual")}
              >
                <option value="dual">双行副标</option>
                <option value="compact">极简单行</option>
              </select>
            </label>
            <InterfaceZoomControl zoom={zoom} className="settings-line" settingItem="zoom" highlighted={highlight("zoom")} />
          </div>

          <div className="settings-card">
            <div className="settings-card-header">
              <h3>{t("字体与排版")}</h3>
              <Button
                variant="secondary"
                size="sm"
                disabled={zoom.pending !== undefined}
                onClick={() => {
                  onChange({ ...preferences, interfaceMode: "normal", theme: "system", fontSize: 15, codeSize: 13, readingWidth: "standard", compact: false });
                  if (zoom.setting && zoom.setting.percent !== zoom.setting.defaultPercent) {
                    zoom.change(zoom.setting.defaultPercent);
                  }
                }}
              >
                {t("恢复默认外观")}
              </Button>
            </div>
            <div className="settings-line-block" data-setting-item="reading-width" data-highlight={highlight("reading-width")}>
              <label className="settings-line">
                <span className="settings-line-copy">
                  <strong>{t("正文阅读宽度")}</strong>
                  <small>{t("控制宽屏或全屏窗口下对话正文与输入栏的最大排版宽度。")}</small>
                </span>
                <select
                  aria-label={t("正文阅读宽度")}
                  value={preferences.readingWidth ?? "standard"}
                  onChange={e => onChange({ ...preferences, readingWidth: e.target.value as ReadingWidth })}
                >
                  {readingWidthChoices.map(item => (
                    <option key={item.value} value={item.value}>{t(item.label)}</option>
                  ))}
                </select>
              </label>
              <div className="settings-theme-swatches" role="group" aria-label={t("快捷切换正文宽度")}>
                {readingWidthChoices.map(item => (
                  <button
                    key={item.value}
                    type="button"
                    className="settings-theme-chip"
                    data-reading-width-choice={item.value}
                    aria-pressed={(preferences.readingWidth ?? "standard") === item.value}
                    onClick={() => onChange({ ...preferences, readingWidth: item.value })}
                  >
                    <span>{t(item.label)}</span>
                  </button>
                ))}
              </div>
            </div>
            <label className="settings-line" data-setting-item="font" data-highlight={highlight("font")}>
              <span className="settings-line-copy">
                <strong>{t("界面字号")}</strong>
                <small>{t("调整正文阅读与侧栏文字大小。")}</small>
              </span>
              <span className="settings-slider-group">
                <input
                  type="range"
                  aria-label={t("字号")}
                  min={11}
                  max={22}
                  step={1}
                  value={preferences.fontSize}
                  onChange={e => onChange({ ...preferences, fontSize: Number(e.target.value) })}
                />
                <output>{preferences.fontSize} px</output>
              </span>
            </label>
            <label className="settings-line" data-setting-item="code" data-highlight={highlight("code")}>
              <span className="settings-line-copy">
                <strong>{t("代码字号")}</strong>
                <small>{t("调整代码块、代码审查和终端的等宽字体大小。")}</small>
              </span>
              <span className="settings-slider-group">
                <input
                  type="range"
                  aria-label={t("代码字号")}
                  min={11}
                  max={22}
                  step={1}
                  value={preferences.codeSize ?? 12}
                  onChange={e => onChange({ ...preferences, codeSize: Number(e.target.value) })}
                />
                <output>{preferences.codeSize ?? 12} px</output>
              </span>
            </label>
            <div className="settings-type-preview">
              <p>{t("正文预览：Modot 优先展示清晰可控的执行过程与可核验结果。")}</p>
              <code className="settings-code-sample">+ return round(total, 2)</code>
            </div>
          </div>
        </section>

        <section id="settings-shortcuts" hidden={tab !== "shortcuts"}>
          <p className="settings-intro">{t("点击快捷键框后直接按下新的组合键；按 Esc 取消录入。")}</p>
          <div className="settings-card" data-setting-item="shortcuts" data-highlight={highlight("shortcuts")}>
            <div className="settings-card-header">
              <h3>{t("键盘快捷键")}</h3>
              <Button variant="secondary" size="sm" onClick={() => onChange({ ...preferences, shortcuts: {} })}>
                {t("恢复默认快捷键")}
              </Button>
            </div>
            {Object.keys(DEFAULT_SHORTCUTS).map(shortcutName => (
              <label className="settings-row" key={shortcutName}>
                <span>
                  {t(
                    ({
                      files: "文件",
                      commands: "命令",
                      terminal: "终端",
                      send: "发送",
                      save: "保存",
                      previous: "前个会话",
                      next: "下个会话",
                    } as Record<string, UiMessage>)[shortcutName],
                  )}
                </span>
                <input
                  readOnly
                  value={bound(shortcutName as ShortcutName, preferences.shortcuts)}
                  onKeyDown={e => {
                    if (e.key === "Tab" || e.key === "Escape" || (!e.ctrlKey && !e.altKey && !e.metaKey)) return;
                    e.preventDefault();
                    const value = chord(e.nativeEvent);
                    if (!value) return;
                    if (
                      Object.keys(DEFAULT_SHORTCUTS).some(
                        other => other !== shortcutName && bound(other as ShortcutName, preferences.shortcuts) === value,
                      )
                    ) {
                      onError(Error("此组合已分配给其他命令"));
                      return;
                    }
                    onChange({ ...preferences, shortcuts: { ...preferences.shortcuts, [shortcutName]: value } });
                  }}
                />
              </label>
            ))}
          </div>
        </section>

        <section id="settings-storage" hidden={tab !== "storage"}>
          <p className="settings-intro">{t("查看和管理此设备上的 Modot 数据。")}</p>
          {tab === "storage" && (
            <LocalStorageSettings
              onWorktrees={() => go("worktrees", "worktree")}
              onConversationDeleted={onConversationDeleted}
              focusItem={jump?.item}
            />
          )}
        </section>

        <section id="settings-worktrees" hidden={tab !== "worktrees"}>
          <p className="settings-intro">查看托管工作树。初始化脚本、命令和切换从项目会话右侧总览打开。</p>
          {tab === "worktrees" && (
            <LocalStorageSettings
              worktreesOnly
              onWorktrees={() => go("storage", "storage")}
              onConversationDeleted={onConversationDeleted}
              focusItem={jump?.item}
            />
          )}
        </section>

        <section id="settings-extensions" hidden={tab !== "extensions"} data-setting-item="extensions" data-highlight={highlight("extensions")}>
          <p className="settings-intro">{t("集中管理已安装的插件应用、MCP 外部工具、Skills 技能包与 Hooks。")}</p>
          {tab === "extensions" && (
            <div className="settings-card settings-extensions-card">
              <div className="settings-line">
                <span className="settings-line-copy">
                  <strong>{t("插件与外部工具")}</strong>
                  <small>{t("前往插件管理页面查看服务连接状态、安装目录或配置外部 MCP 接入。")}</small>
                </span>
                <Button variant="primary" size="md" icon="extensions" onClick={onOpenPlugins}>
                  {t("打开插件管理")}
                </Button>
              </div>
            </div>
          )}
        </section>

        <section id="settings-permissions" role="tabpanel" aria-labelledby="tab-permissions" hidden={tab !== "permissions"}>
          <p className="settings-intro">{t("控制新建会话的默认工具授权策略，并审查当前待处理或历史授权记录。")}</p>
          <div className="settings-card" data-setting-item="permission" data-highlight={highlight("permission")}>
            <label className="settings-line">
              <span className="settings-line-copy">
                <strong>{t("默认权限")}</strong>
                <small>{t("仅用于之后新建的会话")}</small>
              </span>
              <select
                aria-label={t("默认权限")}
                value={policy.data?.permissions?.sandboxMode === "read-only" ? "read-only" : permissionChoice?.[0] ?? ""}
                disabled={!permissionChoice}
                onChange={e => changePolicy(e.target.value)}
              >
                {!permissionChoice && <option value="">{policy.isFetching ? t("正在读取权限…") : t("权限读取失败")}</option>}
                {policy.data?.permissions?.sandboxMode === "read-only" && (
                  <option value="read-only" disabled>{t("只读")}</option>
                )}
                {permissionOptions.map(([value, label]) => (
                  <option key={value} value={value}>{t(label)}</option>
                ))}
              </select>
            </label>
            <label className="settings-line simple-switch" data-setting-item="sandbox-draft" data-highlight={highlight("sandbox-draft")}>
              <span className="settings-line-copy">
                <strong>{t("默认开启沙箱草稿")}</strong>
                <small>{t(
                  typeof navigator !== "undefined" && navigator.platform.startsWith("Mac")
                    ? "开启后，新会话的文件改动与终端命令默认先落入 macFUSE 隔离暂存，核对后再写回真实目录（默认关闭，直接作用于真实目录以获得原生速度与网络兼容性）。"
                    : typeof navigator !== "undefined" && !navigator.platform.startsWith("Win")
                      ? "开启后，新会话的文件改动与终端命令默认先落入 FUSE 隔离暂存，核对后再写回真实目录（默认关闭，直接作用于真实目录以获得原生速度与网络兼容性）。"
                      : "开启后，新会话的文件改动与终端命令默认先落入 Dokan 隔离暂存，核对后再写回真实目录（默认关闭，直接作用于真实目录以获得原生速度与网络兼容性）。",
                )}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                aria-label={t("默认开启沙箱草稿")}
                checked={!!policy.data?.permissions?.sandboxDraft}
                disabled={!permissionChoice || sandboxDraftBusy}
                onChange={e => void toggleDefaultSandboxDraft(e.currentTarget.checked)}
              />
            </label>
            <label className="settings-line simple-switch" data-setting-item="inherit-parent-permission" data-highlight={highlight("inherit-parent-permission")}>
              <span className="settings-line-copy">
                <strong>{t("跨项目派生会话继承父会话权限")}</strong>
                <small>{t("开启后，不同项目的会话拉起新子会话时可直接继承原会话当前的权限档位与沙箱草稿开关（例如原会话为完全访问权限，跨项目派生出的子会话也会继承完全访问权限；默认关闭，跨项目新建会话仍遵循全局默认权限）。")}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                aria-label={t("跨项目派生会话继承父会话权限")}
                checked={!!policy.data?.permissions?.inheritParentPermission}
                disabled={!permissionChoice || !!permFlagBusy}
                onChange={e => void togglePermissionFlag("inheritParentPermission", e.currentTarget.checked)}
              />
            </label>
            <label className="settings-line simple-switch" data-setting-item="autonomous-cross-project" data-highlight={highlight("autonomous-cross-project")}>
              <span className="settings-line-copy">
                <strong>{t("允许父会话自主跨项目派单（免弹窗审批）")}</strong>
                <small>{t("开启后，处于「帮我批准」或「完全访问权限」的父会话跨项目派生或驱动子会话时不再每次弹出审卡，可直接像项目总控一样调度多项目团队协同（默认关闭）。")}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                aria-label={t("允许父会话自主跨项目派单（免弹窗审批）")}
                checked={!!policy.data?.permissions?.allowAutonomousCrossProject}
                disabled={!permissionChoice || !!permFlagBusy}
                onChange={e => void togglePermissionFlag("allowAutonomousCrossProject", e.currentTarget.checked)}
              />
            </label>
            <label className="settings-line simple-switch" data-setting-item="agent-create-project" data-highlight={highlight("agent-create-project")}>
              <span className="settings-line-copy">
                <strong>{t("允许父会话自主创建新项目（免弹窗审批）")}</strong>
                <small>{t("开启后，处于「帮我批准」或「完全访问权限」的父会话可在 Modot 工作总目录下直接新建项目文件夹并初始化 Git 仓库，随后派发多名子会话并行开发（默认关闭，未开启时调用建项目工具仍需弹窗确认）。")}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                aria-label={t("允许父会话自主创建新项目（免弹窗审批）")}
                checked={!!policy.data?.permissions?.allowAgentCreateProject}
                disabled={!permissionChoice || !!permFlagBusy}
                onChange={e => void togglePermissionFlag("allowAgentCreateProject", e.currentTarget.checked)}
              />
            </label>
            {!permissionChoice && !policy.isFetching && (
              <InlineAlert
                tone="danger"
                title={t("权限读取失败")}
                action={<Button variant="secondary" size="sm" onClick={() => void policy.refetch()}>{t("重试读取权限")}</Button>}
              />
            )}
          </div>
          <MacDesktopPermissionsCard
            visible={tab === "permissions"}
            highlighted={highlight("macos-desktop-permissions")}
          />
          <PermissionReview visible={tab === "permissions"} />
        </section>

        <section id="settings-engines" role="tabpanel" aria-labelledby="tab-engines" hidden={tab !== "engines"}>
          <div data-setting-item="cli-engines" data-highlight={highlight("cli-engines")}>
            {tab === "engines" && (
              <CliEnginesSettings
                onSelectConversation={id => {
                  if (onSelectConversation) onSelectConversation(id);
                  else onClose();
                }}
              />
            )}
          </div>
        </section>

        <section id="settings-models" role="tabpanel" aria-labelledby="tab-models" hidden={tab !== "models"}>
          <p className="settings-intro">{t("管理模型供应商连接、切换默认模型，并为视觉核心与图谱副核心分配独立模型。")}</p>
          <fieldset disabled={modelBusy}>
            {state.data?.error && (
              <InlineAlert tone="danger" title={t("模型配置暂不可读取。")} description={String(state.data.error)} />
            )}

            <div className="settings-card settings-model-form">
              <div className="settings-card-header">
                <h3>{editId ? t("修改连接") : t("连接模型")}</h3>
                {editId && <Badge tone="accent">{t("正在编辑")}</Badge>}
              </div>
              <div className="settings-form-grid" data-custom={custom || undefined}>
                <label>
                  <span>{t("供应商")}</span>
                  <select aria-label={t("模型供应商")} value={providerId} onChange={e => chooseProvider(e.target.value)}>
                    <option value="pick" disabled>{t("选择供应商")}</option>
                    <option value="custom">{t("自定义兼容端点")}</option>
                    {Array.from(new Set(providers.map((p: any) => p.group || "其他服务"))).map(group => (
                      <optgroup
                        key={String(group)}
                        label={typeof group === "string" && isUiMessage(group) ? t(group) : String(group)}
                      >
                        {providers
                          .filter((p: any) => (p.group || "其他服务") === group)
                          .map((p: any) => (
                            <option key={p.id} value={p.id}>
                              {isUiMessage(p.name) ? t(p.name) : p.name}
                            </option>
                          ))}
                      </optgroup>
                    ))}
                  </select>
                </label>
                {custom && <label>
                  <span>{t("API 地址")}</span>
                  {addressField}
                  {editId && !url && <small>{t("留空沿用已保存的地址")} · {saved?.base_url}</small>}
                </label>}
                <label data-setting-item="key" data-highlight={highlight("key")}>
                  <span>API Key</span>
                  <input
                    autoComplete="off"
                    type="password"
                    placeholder={editId ? t("留空沿用已保存的 Key") : t("粘贴 API Key")}
                    value={key}
                    disabled={providerId === "pick" || blockedProvider}
                    onChange={e => { setKey(e.target.value); setNote(""); }}
                  />
                </label>
                {custom ? <div className="model-id-field">
                  <label><span>{t("模型 ID")}</span>{modelField}</label>
                  {modelList}
                </div> : <label>
                  <span>{t("模型")}</span>
                  {modelList}
                </label>}
              </div>
              {custom && <small className="model-connect-tip">{t("可手填模型 ID，或读取目录后选择。")}</small>}
              {discovery && model && !availableModels.includes(model) && (
                <small>{t("原模型已保留，可重新选择。")}</small>
              )}
              {blockedProvider && <InlineAlert tone="warning" title={t("这个接口暂未适配，请选择其他供应商。")} />}
              <div className="settings-form-actions">
                <button
                  type="button"
                  className={custom ? undefined : "primary"}
                  disabled={!canProbe}
                  onClick={() => void write({ act: "probe", base_url: url.trim(), api_key: key.trim(), id: editId || undefined })}
                >
                  {modelPending === "probe" ? t("连接中…") : t("连接并获取模型")}
                </button>
                <button type="button" disabled={!canTest} aria-describedby="chat-test-hint"
                  onClick={() => void write({
                    act: "test_chat", base_url: url.trim(), api_key: key.trim(), id: editId || undefined, model: model.trim(),
                    ...(wireApi ? { wire_api: wireApi } : {}),
                  })}>
                  {modelPending === "test_chat" ? t("测试中…") : t("测试对话")}
                </button>
                <button type="button" disabled={!canTest} onClick={() => saveModel()}>
                  {t("保存模型")}
                </button>
                <button type="button" className="primary" disabled={!canTest} onClick={() => saveModel(true)}>
                  {t("保存并设为默认")}
                </button>
                {editId && (
                  <Button
                    variant="ghost"
                    size="md"
                    onClick={() => {
                      if (!dirty) {
                        resetModelForm();
                        return;
                      }
                      setConfirmState({
                        title: t("取消编辑"),
                        body: t("取消未保存的修改？"),
                        confirmLabel: t("放弃修改"),
                        tone: "danger",
                        onConfirm: () => {
                          setConfirmState(undefined);
                          resetModelForm();
                        },
                      });
                    }}
                  >
                    {t("取消编辑")}
                  </Button>
                )}
              </div>

              <small className="model-connect-tip" id="chat-test-hint">{t("点击「测试对话」会发送一句简短测试，可能产生用量。")}</small>
              {chatTest && <div className="model-chat-status" data-status={chatTest.status}>
                <InlineAlert tone={chatTest.status === "ok" ? "success" : "danger"}
                  title={t(chatTestMessages[chatTest.status], { ms: chatTest.ms ?? 0 })} description={chatTest.detail}/>
              </div>}
              {connectionError && <div className="settings-note">
                <InlineAlert tone="warning" title={t("未读到模型目录，仍可手填模型 ID 测试对话。")} description={connectionError}/>
              </div>}
              {note && <div className="settings-note">
                <InlineAlert tone="info" title={t(note, { count: importCount })} />
              </div>}
              <details className="model-advanced" open={advanced} onToggle={e => setAdvanced(e.currentTarget.open)}>
                <summary>{t("高级连接选项")}</summary>
                <div className="settings-fields">
                  <input
                    autoComplete="off"
                    placeholder={t("档案名称")}
                    aria-label={t("显示名称（可选）")}
                    value={name}
                    onChange={e => setName(e.target.value)}
                  />
                  <select aria-label={t("接口协议")} value={wireApi} onChange={e => setWireApi(e.target.value)}>
                    <option value="">{t("接口协议")}：{t("自动识别（推荐）")}</option>
                    <option value="chat_completions">OpenAI Chat Completions (/chat/completions)</option>
                    <option value="openai_responses">OpenAI Responses API (/responses)</option>
                    <option value="anthropic_messages">Anthropic Messages API (/messages)</option>
                  </select>
                  {!custom && <>{addressField}{modelField}<small>
                    {t("自定义地址或未提供模型目录时使用。")}
                    {selectedProvider?.requires_endpoint && selectedProvider.endpoint_hint}
                  </small></>}
                </div>
              </details>
              <datalist id="settings-model-list">
                {availableModels.map(m => (
                  <option key={m} value={m} />
                ))}
              </datalist>

              {selectedProvider && (
                <details aria-label={t("供应商接入说明")}>
                  <summary>{t("服务信息")}</summary>
                  {selectedProvider.protocol && <p>{t("当前协议")}：{selectedProvider.protocol}</p>}
                  <p>{selectedProvider.note || t("模型以接口返回为准。")}</p>
                  <a href={selectedProvider.docs_url} target="_blank" rel="noreferrer">{t("官方接入说明")}</a>
                </details>
              )}
              {discovery && (
                <details aria-label={t("模型列表来源")}>
                  <summary>{t("模型来源 · {count} 项", { count: availableModels.length })}</summary>
                  <p>
                    {discovery.list_url} · {new Date(discovery.fetched_at * 1000).toLocaleString(locale)}
                  </p>
                  {discovery.provider ? (
                    <a href={discovery.provider.docs_url} target="_blank" rel="noreferrer">{t("官方模型文档")}</a>
                  ) : (
                    <p>{t("自定义网关：尚未核实官方网页。")}</p>
                  )}
                  <p>
                    {isUiMessage(discovery.availability) ? t(discovery.availability) : discovery.availability}
                    {discovery.omitted ? " " + t("{count} 项未展示。", { count: discovery.omitted }) : ""}
                    {discovery.has_more ? " " + t("还有后续目录页。") : ""}
                  </p>
                </details>
              )}
            </div>

            <div className="settings-card settings-saved-models-card" data-setting-item="saved-models">
              <div className="settings-card-header">
                <div className="settings-card-title-group">
                  <h3>{t("已保存连接")}</h3>
                  <Badge tone="neutral">{profiles.length}</Badge>
                </div>
                <div className="settings-card-actions">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() =>
                      setConfirmState({
                        title: t("导入环境模型配置"),
                        body: t("导入本机已有模型配置？"),
                        confirmLabel: t("确认导入"),
                        tone: "primary",
                        onConfirm: () => {
                          setConfirmState(undefined);
                          void write({ act: "import_env" });
                        },
                      })
                    }
                  >
                    {t("导入已有环境配置")}
                  </Button>
                  <Button variant="ghost" size="sm" icon="reload" onClick={() => void state.refetch()}>
                    {t("刷新模型配置")}
                  </Button>
                </div>
              </div>
              {!profiles.length ? (
                <p className="settings-empty-hint">{t("暂无已保存的模型连接。")}</p>
              ) : (
                <div className="settings-saved-models-list">
                  {profiles.map((p: any) => {
                    const isMain = state.data?.main === p.id;
                    const isVision = state.data?.vision === p.id;
                    const isAtlas = state.data?.atlas === p.id;
                    return (
                      <div className="saved-model" key={p.id} data-active={isMain || undefined}>
                        <div className="saved-model-head">
                          <ModelBrandIcon
                            model={p.model}
                            name={p.name}
                            baseUrl={p.base_url}
                            providerName={p.provider_name}
                            size="lg"
                          />
                          <div className="saved-model-meta">
                            <div className="saved-model-name-row">
                              <strong>{p.name}</strong>
                              {isMain && <Badge tone="accent">{t("当前默认")}</Badge>}
                              {isVision && <Badge tone="info">{t("视觉核心")}</Badge>}
                              {isAtlas && <Badge tone="success">{t("图谱副核心")}</Badge>}
                            </div>
                            <small className="saved-model-id">{p.model}</small>
                          </div>
                        </div>
                        <div className="saved-model-actions">
                          {!isMain && (
                            <Button variant="secondary" size="sm" onClick={() => void write({ act: "select", role: "main", id: p.id })}>
                              {t("设为默认")}
                            </Button>
                          )}
                          <Button variant="secondary" size="sm" onClick={() => requestEditProfile(p)}>
                            {t("编辑档案")}
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => requestEditProfile(p, () => void write({ act: "probe", id: p.id }))}
                          >
                            {t("读取该端点模型列表")}
                          </Button>
                          <Button
                            variant="danger"
                            size="sm"
                            onClick={() =>
                              setConfirmState({
                                title: t("删除模型连接"),
                                body: t("删除「{name}」这条模型连接？已有对话历史不会受影响。", { name: p.name || p.model }),
                                confirmLabel: t("确认删除"),
                                tone: "danger",
                                onConfirm: () => {
                                  setConfirmState(undefined);
                                  void write({ act: "del", id: p.id });
                                },
                              })
                            }
                          >
                            {t("删除档案")}
                          </Button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="settings-card" data-setting-item="vision-core" data-highlight={highlight("vision-core")}>
              <div className="settings-card-header">
                <h3>{t("默认与任务核心分配")}</h3>
              </div>
              {!!profiles.length && (
                <label className="settings-line">
                  <span className="settings-line-copy">
                    <strong>{t("L0 默认模型")}</strong>
                    <small>{t("之后所有会话的新运行都用它，不改变已有记录")}</small>
                  </span>
                  <select
                    aria-label={t("L0 默认模型")}
                    value={state.data?.main || ""}
                    onChange={e => void write({ act: "select", role: "main", id: e.target.value })}
                  >
                    <option value="">{t("环境配置")}</option>
                    {profiles.map((p: any) => (
                      <option key={p.id} value={p.id}>{p.name}</option>
                    ))}
                  </select>
                </label>
              )}
              <label className="settings-line">
                <span className="settings-line-copy">
                  <strong>{t("视觉核心模型")}</strong>
                  <small>{t("视觉核心的选图、复核及独立精确读图都使用这里选定的模型。可先连接其他供应商，再返回选择。")}</small>
                </span>
                <select
                  aria-label={t("视觉核心模型")}
                  value={state.data?.vision || ""}
                  disabled={!state.isSuccess}
                  onChange={event => void write({ act: "select", role: "vision", id: event.currentTarget.value })}
                >
                  <option value="">{t("使用环境配置或保持关闭")}</option>
                  {profiles
                    .filter((profile: { has_key: boolean }) => profile.has_key)
                    .map((profile: { id: string; name: string; model: string; provider_name?: string }) => (
                      <option key={profile.id} value={profile.id}>
                        {[profile.provider_name, profile.name, profile.model].filter(Boolean).join(" · ")}
                      </option>
                    ))}
                </select>
              </label>
              {tab === "models" && <VisionCoreSwitch modelRevision={state.data?.revision} />}
              <label className="settings-line" data-setting-item="atlas-core" data-highlight={highlight("atlas-core")}>
                <span className="settings-line-copy">
                  <strong>{t("图谱副核心模型")}</strong>
                  <small>{t("在后台为 4D 架构图谱补充白话解读时使用；留空时默认跟随主核心模型。适合分配更擅长中文归纳与文档写作的模型。")}</small>
                </span>
                <select
                  aria-label={t("图谱副核心模型")}
                  value={state.data?.atlas || ""}
                  disabled={!state.isSuccess}
                  onChange={event => void write({ act: "select", role: "atlas", id: event.currentTarget.value })}
                >
                  <option value="">{t("跟随默认模型（主核心）")}</option>
                  {profiles
                    .filter((profile: { has_key: boolean }) => profile.has_key)
                    .map((profile: { id: string; name: string; model: string; provider_name?: string }) => (
                      <option key={profile.id} value={profile.id}>
                        {[profile.provider_name, profile.name, profile.model].filter(Boolean).join(" · ")}
                      </option>
                    ))}
                </select>
              </label>
            </div>
          </fieldset>
          <div className="settings-card" data-setting-item="cache-metrics" data-highlight={highlight("cache-metrics")}>
            {tab === "models" && <CacheMetricsSettings sessionId={conversationId || undefined} />}
          </div>
        </section>

        {note && tab !== "models" && (
          <div className="settings-note">
            <InlineAlert tone="info" title={t(note, { count: importCount })} />
          </div>
        )}
      </main>

      <UiDialog
        open={!!confirmState}
        title={confirmState?.title || ""}
        onClose={() => setConfirmState(undefined)}
        footer={
          <>
            <Button variant="secondary" onClick={() => setConfirmState(undefined)}>{t("取消")}</Button>
            <Button variant={confirmState?.tone === "danger" ? "danger" : "primary"} onClick={() => confirmState?.onConfirm()}>
              {confirmState?.confirmLabel || t("确认")}
            </Button>
          </>
        }
      >
        <p>{confirmState?.body}</p>
      </UiDialog>
    </section>
  );
}
