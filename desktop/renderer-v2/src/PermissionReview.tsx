// 查询待处理权限请求，呈现动作范围并记录用户的授权决定（支持「批准这一次 / 本会话允许 / 拒绝并附理由」）。
// 主要引用方包括 `AgentHome.tsx`、`Settings.tsx` 和 `WorkroomConversation.tsx`。
import type { UiMessage } from "./uiMessages";
import { useUiLanguage } from "./UiLanguage";
import {useEffect, useState} from 'react';
import {createPortal} from 'react-dom';
import {useConversationDock} from './ConversationDock';
import {useCliEngines} from './cliEnginesApi';
import {permissionOptions} from './ComposerPermissions';
import {UiIcon} from './UiIcon';
import {useQuery, useQueryClient} from '@tanstack/react-query';
import {api, APIError} from './client';
import './repository-import.css';
import './desktop-activity.css';
import './scheduled-tasks-preview.css';

// 后端权限队列返回原申请。
// `sessionId` 和 `runId` 定位申请的运行，`fingerprint` 将用户的决定绑定到看到的具体动作；
// `sessionScope` 标识该动作是否可按目录/命令类型授予「本会话允许」临时白名单。
type SessionScope = { kind: string; target: string; label?: string };
type ApprovalRiskLevel = "low" | "medium" | "high" | "critical";
type HumanApprovalTarget = { label: string; value: string; emphasis?: "danger" | "warn" | "normal" };
type HumanApprovalView = {
  riskLevel: ApprovalRiskLevel;
  riskBadge: string;
  headline: string;
  summary: string;
  riskReasons: string[];
  targets: HumanApprovalTarget[];
  reversible: boolean;
  aiNote?: string;
  rawLabel: string;
  rawContent: string;
};
type HumanApprovalSummary = {
  headline: string;
  riskLevel: ApprovalRiskLevel;
  riskBadge?: string;
};
type Request = {
  id: string;
  fingerprint: string;
  sessionId: string;
  runId: string;
  state: string;
  reviewer: string;
  reason: string;
  action: unknown;
  sessionScope?: SessionScope;
  humanView?: HumanApprovalView;
  humanSummary?: HumanApprovalSummary;
};
const labels:Partial<Record<string,UiMessage>>={pending:'等待批准',reviewing:'安全审查中',consumed:'已批准并使用',denied:'已拒绝',expired:'已过期',revoked:'已撤销',approved:'已批准'};

const KIND_FALLBACK_TITLES: Record<string, string> = {
  "host-shell": "运行本机终端命令",
  "cli-tool-approval": "外部 CLI 工具调用",
  "remote-plugin": "调用插件/MCP 写入工具",
  "export-artifact": "导出产物到项目目录",
  "plugin-install": "安装内置目录插件",
  "plugin-install-local": "安装本地插件包",
  "plugin-enable": "启用插件组件",
  "local-write": "写入项目外文件",
  "local-edit": "修改项目外文件",
  "local-read": "读取项目外文件",
  "local-search": "搜索项目外目录",
  "open-local-file": "打开本机文件",
  "project-download": "下载外部文件到项目",
  "repository-import": "导入外部 Git 仓库",
};

function currentOsLabel(): string {
  if (typeof navigator !== "undefined") {
    const plat = `${navigator.platform || ""} ${navigator.userAgent || ""}`.toLowerCase();
    if (plat.includes("mac")) return "macOS";
    if (plat.includes("win")) return "Windows";
  }
  return "当前系统";
}

function buildFallbackHumanView(action: Record<string, unknown> | undefined, rowReason?: string): HumanApprovalView | undefined {
  if (!action) return undefined;
  const kind = typeof action.kind === "string" ? action.kind : "";
  if (kind === "remote-plugin") {
    const server = typeof action.server === "string" ? action.server : "";
    const pluginName = typeof action.pluginName === "string" ? action.pluginName : "";
    const pluginId = typeof action.pluginId === "string" ? action.pluginId : "";
    const tool = typeof action.tool === "string" ? action.tool : "未知工具";
    const toolTitle = typeof action.toolTitle === "string" ? action.toolTitle : "";
    const toolDesc = typeof action.toolDescription === "string" ? action.toolDescription : "";
    const destructive = action.destructive === true;
    const source = server || pluginName || pluginId || "MCP 插件";
    const targets: HumanApprovalTarget[] = [
      { label: "插件 / 服务", value: pluginName && server && pluginName !== server ? `${pluginName}（${server}）` : source },
      { label: "调用工具", value: tool, emphasis: destructive ? "danger" : "normal" },
    ];
    if (typeof action.destination === "string" && action.destination && action.destination !== source) {
      targets.push({ label: "目标端点", value: action.destination });
    }
    const args = action.arguments && typeof action.arguments === "object" ? (action.arguments as Record<string, unknown>) : undefined;
    if (args) {
      for (const [k, v] of Object.entries(args).slice(0, 6)) {
        if (v === undefined || v === null || v === "") continue;
        targets.push({
          label: k,
          value: typeof v === "string" ? v.slice(0, 160) : JSON.stringify(v).slice(0, 160),
        });
      }
    }
    return {
      riskLevel: destructive ? "high" : "medium",
      riskBadge: destructive ? "高危写入 · 谨慎确认" : "受控写入",
      headline: `${destructive ? "调用插件高危写入" : "调用插件写入"}：${source} · ${toolTitle || tool}`,
      summary: toolDesc || `将调用「${source}」的工具 ${tool} 执行写入操作，请核对下方关键参数。`,
      riskReasons: [
        destructive
          ? "该工具声明为破坏性/高影响写入操作，可能发送外部消息、修改业务数据或删除记录"
          : "该工具属于写入型插件调用，会对插件对应的数据或业务产生变更",
      ],
      targets,
      reversible: false,
      rawLabel: "查看原始插件调用参数 (JSON)",
      rawContent: JSON.stringify(action, null, 2),
    };
  }
  if (kind === "host-shell") {
    const argv = Array.isArray(action.argv) ? action.argv.map(String) : [];
    const cmd = argv.join(" ");
    const targets: HumanApprovalTarget[] = [];
    if (typeof action.cwd === "string" && action.cwd) {
      targets.push({ label: "工作目录", value: action.cwd });
    }
    return {
      riskLevel: "medium",
      riskBadge: "受控操作",
      headline: "运行本机终端命令",
      summary: `将以当前 ${currentOsLabel()} 用户身份运行该命令，可访问项目外文件和网络。`,
      riskReasons: [rowReason || "该命令不在自动放行只读白名单内，请核对后放行"],
      targets,
      reversible: false,
      rawLabel: "查看原始终端命令",
      rawContent: cmd || JSON.stringify(action, null, 2),
    };
  }
  if (kind === "cli-tool-approval") {
    const engineLabel = typeof action.engineLabel === "string" ? action.engineLabel : (typeof action.engine === "string" ? action.engine.toUpperCase() : "外部 CLI");
    const cmd = typeof action.command === "string" ? action.command : "";
    const targets: HumanApprovalTarget[] = [{ label: "外部引擎", value: engineLabel }];
    if (typeof action.path === "string" && action.path) targets.push({ label: "目标路径", value: action.path });
    if (typeof action.cwd === "string" && action.cwd) targets.push({ label: "工作目录", value: action.cwd });
    return {
      riskLevel: "medium",
      riskBadge: "受控操作",
      headline: `${engineLabel}：${typeof action.title === "string" && action.title ? action.title : "请求执行工具操作"}`,
      summary: "外部 CLI 在当前权限档位下请求执行受控操作，请核对影响范围。",
      riskReasons: [rowReason || "当前权限档位要求对外部 CLI 工具操作进行确认"],
      targets,
      reversible: false,
      aiNote: typeof action.reason === "string" && action.reason ? action.reason : undefined,
      rawLabel: cmd ? "查看原始终端命令" : "查看原始工具调用参数 (JSON)",
      rawContent: cmd || JSON.stringify(action, null, 2),
    };
  }
  return {
    riskLevel: "medium",
    riskBadge: "安全确认",
    headline: KIND_FALLBACK_TITLES[kind] || "确认高风险操作",
    summary: rowReason || "该操作不在自动放行范围内，需要你核对后批准。",
    riskReasons: [rowReason || "当前安全策略要求人工确认"],
    targets: [],
    reversible: false,
    rawLabel: "查看原始技术参数 (JSON)",
    rawContent: JSON.stringify(action, null, 2),
  };
}

function repositoryAction(action: unknown) {
  if (!action || typeof action !== "object") return;
  const value = action as { kind?: unknown; url?: unknown; destination?: unknown; sshFingerprint?: unknown };
  if (value.kind === "repository-import") return value;
}

function repositoryScope(action: unknown) {
  const value = repositoryAction(action);
  if (typeof value?.url !== "string" || typeof value.destination !== "string") return;
  return { url: value.url, destination: value.destination, ssh: /^(?:git@|ssh:\/\/git@)/.test(value.url),
    fingerprint: typeof value.sshFingerprint === "string" ? value.sshFingerprint : undefined };
}

function reviewerLabel(reviewer: string): UiMessage {
  if (reviewer === "safety-agent") return "安全审查";
  if (reviewer === "rule-engine") return "规则引擎";
  if (reviewer === "session-grant") return "本会话白名单";
  return "用户";
}

export function permissionPath(owner = "") {
 return owner ? "/api/v2/conversations/threads/" + encodeURIComponent(owner) + "/permissions" : "/api/v2/permissions";
}
export function usePermissionProfile(owner:string){
 return useQuery<{mode:string;sandboxMode:string;sandboxDraft?:boolean;revision:number}>({
   queryKey:['permission-profile',owner],queryFn:()=>api(permissionPath(owner)+"?view=profile"),
   retry:false,refetchOnWindowFocus:true,
   refetchInterval:query=>query.state.status==="error"?5000:false});
}
export function usePermissionRequests(watch=true, owner=""){
 return useQuery<{requests:Request[]}>({
   queryKey:['permission-requests',owner],queryFn:()=>api(permissionPath(owner)+"?view=requests"),
   enabled:watch,retry:false,refetchInterval:query=>query.state.status==="error"?5000:750,
   refetchIntervalInBackground:true});
}
function usePermissionDecision(refetch:()=>Promise<unknown>){
 const { t } = useUiLanguage();
 const queryClient = useQueryClient();
 const [busy,setBusy]=useState(''),[error,setError]=useState('');
 async function decide(row:Request,decision:string,note?:string,extra?:Record<string,unknown>){
  setBusy(row.id);setError('');
  try{
    const payload: Record<string, unknown> = { decision, fingerprint: row.fingerprint, ...(extra ?? {}) };
    if (decision === 'deny' && note?.trim()) payload.note = note.trim();
    await api(`/api/v2/permissions/${row.id}`, payload);
    const kind = row.action && typeof row.action === 'object' ? (row.action as {kind?: unknown}).kind : undefined;
    if (decision === 'allow' && typeof kind === 'string' && kind.startsWith('scheduled-task-')) {
      void queryClient.invalidateQueries({ queryKey: ['scheduled-tasks'] });
      void queryClient.invalidateQueries({ queryKey: ['conversations'] });
    }
  }
  catch(e){
    setError(repositoryAction(row.action) && e instanceof APIError && e.status === 409
      ? t("这次导入批准已失效，请发起新的导入请求。") : String(e));
  }
  finally{await refetch();setBusy('');}
 }
 return {busy,error,decide};
}
function RequestAction({row,enabled,busy,onDecide,composer=false}:{row:Request;enabled:boolean;busy:boolean;onDecide:(row:Request,decision:string,note?:string,extra?:Record<string,unknown>)=>void;composer?:boolean}){
  const { t, locale } = useUiLanguage();
  const copy = (zh: string, en: string) => (locale === "en" ? en : zh);
 const [denyNote, setDenyNote] = useState("");
 const [chosenModelId, setChosenModelId] = useState<string | undefined>(undefined);
 const [chosenDeleteConv, setChosenDeleteConv] = useState<boolean | undefined>(undefined);
 const [chosenEnabled, setChosenEnabled] = useState<boolean | undefined>(undefined);
 const [chosenWorkingDir, setChosenWorkingDir] = useState<string | undefined>(undefined);
 const [pickingDir, setPickingDir] = useState(false);
 const [chosenAuthority, setChosenAuthority] = useState<
   Partial<{ mode: "ask" | "auto" | "full"; write: boolean; execute: boolean; independent: boolean }> | undefined
 >(undefined);
 useEffect(() => {
   setDenyNote("");
   setChosenModelId(undefined);
   setChosenDeleteConv(undefined);
   setChosenEnabled(undefined);
   setChosenWorkingDir(undefined);
   setPickingDir(false);
   setChosenAuthority(undefined);
 }, [row.id, row.fingerprint]);
 const detail=useQuery<Request>({queryKey:['permission-request',row.id,row.state,row.fingerprint],queryFn:()=>api(`/api/v2/permissions/${row.id}`),enabled});
 // 详情查询独立于列表轮询，三项身份都匹配后才开放批准，以免列表已经更新而用户确认了旧动作。
 const checked=detail.data?.fingerprint===row.fingerprint && detail.data?.sessionId===row.sessionId && detail.data?.runId===row.runId;
 const action = checked ? detail.data?.action as Record<string, unknown> | undefined : undefined;
 const kind = typeof action?.kind === "string" ? action.kind : "";
 const scope = checked ? repositoryScope(detail.data?.action) : undefined;
 const download = checked ? detail.data?.action as {kind?:string;url?:string;destination?:string;replaceExisting?:boolean} | undefined : undefined;
 const media = kind === 'generate-image' || kind === 'generate-video'
   ? detail.data?.action as {kind:string; model?:string; prompt?:string; duration?:number; resolution?:string} : undefined;
 const hostShell = kind === "host-shell"
   ? detail.data?.action as { kind: string; argv?: string[]; cwd?: string } : undefined;
 const cliToolApproval = kind === "cli-tool-approval"
   ? detail.data?.action as {
       kind: string;
       engine?: string;
       engineLabel?: string;
       toolKind?: string;
       toolName?: string;
       title?: string;
       command?: string;
       path?: string;
       cwd?: string;
       reason?: string;
     }
   : undefined;
 const localFile = (kind === "open-local-file" || kind === "local-read" || kind === "local-search" || kind === "local-edit" || kind === "local-write")
   ? detail.data?.action as { kind: string; path?: string; directory?: string } : undefined;
 const desktopAction = (
   kind === "desktop-host-input" ||
   kind === "desktop-inplace-save" ||
   kind === "desktop-elevated-uac" ||
   kind === "desktop-act" ||
   kind === "desktop-read"
 )
   ? detail.data?.action as {
       kind: string;
       target?: string;
       label?: string;
       action?: string;
       stepCount?: number;
       isolatedInput?: boolean;
       destination?: string;
       mayWriteDisk?: boolean;
       reason?: string;
       query?: string;
       capture?: string;
       note?: string;
     }
   : undefined;
 const conversationAction = (kind === "conversation-create" || kind === "conversation-relay")
   ? detail.data?.action as {
       kind: string;
       handoffMode?: string;
       crossProject?: boolean;
       sourceTitle?: string;
       sourceProjectName?: string | null;
       targetTitle?: string;
       targetProjectName?: string | null;
       deliveryMode?: string;
       taskPreview?: string;
       messagePreview?: string;
       engineBinding?: { kind?: string; engine?: string; model?: string; label?: string; effort?: string };
     }
   : undefined;
 const projectCreateAction = kind === "project-create"
   ? detail.data?.action as {
       kind: string;
       name?: string;
       initGit?: boolean;
       description?: string;
       sourceTitle?: string;
     }
   : undefined;
 const scheduledAction = (
   kind === "scheduled-task-create" ||
   kind === "scheduled-task-run" ||
   kind === "scheduled-task-toggle" ||
   kind === "scheduled-task-delete"
 )
   ? detail.data?.action as {
       kind: string;
       title?: string;
       enabled?: boolean;
       deleteConversation?: boolean;
       conversationId?: string | null;
       timing?: {
         frequency?: string;
         eventTopic?: string;
         timezone?: string;
         time?: string;
         date?: string;
         weekday?: number;
       };
       timingSummary?: string;
       targetLabel?: string;
       targetPath?: string | null;
       workingDirectory?: string | null;
       hasProject?: boolean;
       modelProfileId?: string | null;
       modelLabel?: string;
       authority?: { mode?: string; write?: boolean; execute?: boolean; independent?: boolean };
       instructionsPreview?: string;
     }
   : undefined;
 const canPickScheduleModel = kind === "scheduled-task-create" && row.state === "pending";
 const scheduledHasProject = typeof scheduledAction?.hasProject === "boolean"
   ? scheduledAction.hasProject
   : Boolean(
       scheduledAction?.targetPath &&
       (!scheduledAction.targetLabel || !scheduledAction.targetLabel.startsWith("普通会话")),
     );
 const defaultScheduleAuthMode: "ask" | "auto" | "full" =
   scheduledAction?.authority?.mode === "auto" || scheduledAction?.authority?.mode === "full"
     ? scheduledAction.authority.mode
     : "ask";
 const selectedScheduleAuthMode: "ask" | "auto" | "full" = chosenAuthority?.mode ?? defaultScheduleAuthMode;
 const selectedScheduleAuthWrite = chosenAuthority?.write ?? Boolean(scheduledAction?.authority?.write);
 const selectedScheduleAuthExecute = chosenAuthority?.execute ?? Boolean(scheduledAction?.authority?.execute);
 const defaultScheduleAuthIndependent =
   typeof scheduledAction?.authority?.independent === "boolean"
     ? scheduledAction.authority.independent
     : defaultScheduleAuthMode !== "ask";
 const selectedScheduleAuthIndependent =
   selectedScheduleAuthMode === "ask"
     ? false
     : (chosenAuthority?.independent ??
         (chosenAuthority?.mode !== undefined ? true : defaultScheduleAuthIndependent));
 const effectiveScheduleAuthority: {
   mode: "ask" | "auto" | "full";
   write: boolean;
   execute: boolean;
   independent?: boolean;
 } = {
   mode: selectedScheduleAuthMode,
   write: selectedScheduleAuthWrite,
   execute: selectedScheduleAuthExecute,
   ...(selectedScheduleAuthIndependent ? { independent: true } : {}),
 };
 const defaultScheduleEnabled = scheduledAction?.enabled !== false;
 const selectedScheduleEnabled = chosenEnabled !== undefined ? chosenEnabled : defaultScheduleEnabled;
 const defaultScheduleWorkingDir = !scheduledHasProject
   ? (scheduledAction?.workingDirectory ?? scheduledAction?.targetPath ?? "")
   : "";
 const selectedScheduleWorkingDir = chosenWorkingDir !== undefined ? chosenWorkingDir : defaultScheduleWorkingDir;
 const trimmedScheduleWorkingDir = selectedScheduleWorkingDir.trim();
 const canChooseScheduleDir =
   typeof window !== "undefined" && typeof window.workbench?.chooseProject === "function";
 async function pickScheduleWorkingDir() {
   if (busy || pickingDir || !canChooseScheduleDir) return;
   setPickingDir(true);
   try {
     const picked = await window.workbench.chooseProject();
     if (picked) setChosenWorkingDir(picked);
   } catch {
     // Ignore cancelled or unavailable native folder dialog.
   } finally {
     setPickingDir(false);
   }
 }
 const scheduleTimingDisplay = scheduledAction?.timing?.frequency === "event"
   ? (scheduledAction.timing.eventTopic?.trim()
       ? t("事件触发 · {topic}", { topic: scheduledAction.timing.eventTopic.trim() })
       : t("外部事件 / 手动触发"))
   : (scheduledAction?.timingSummary?.trim() || "");
 const canToggleDeleteConv = kind === "scheduled-task-delete" && row.state === "pending" && !!scheduledAction?.conversationId;
 const effectiveDeleteConv = chosenDeleteConv !== undefined ? chosenDeleteConv : (scheduledAction?.deleteConversation ?? true);
 const modelsQuery = useQuery<{
   profiles?: { id: string; name: string; model: string; has_key?: boolean }[];
   effective?: { main?: { model?: string } };
 }>({
   queryKey: ["models"],
   queryFn: () => api("/api/models"),
   enabled: enabled && canPickScheduleModel,
   retry: false,
 });
 const cliEnginesQuery = useCliEngines(enabled && canPickScheduleModel);
 const installedScheduleClis = (cliEnginesQuery.data?.engines ?? []).filter(item => item.installed && item.enabled);
 const readyScheduleModels = (modelsQuery.data?.profiles ?? []).filter(p => p.id && p.model && p.has_key);
 const effectiveMainModel = modelsQuery.data?.effective?.main?.model || "";
 const selectedScheduleModelId = chosenModelId !== undefined ? chosenModelId : (scheduledAction?.modelProfileId ?? "");
 const scheduleModelKnown =
   !selectedScheduleModelId ||
   readyScheduleModels.some(p => p.id === selectedScheduleModelId) ||
   installedScheduleClis.some(cli => `cli:${cli.id}` === selectedScheduleModelId);
 const sessionScope = checked ? detail.data?.sessionScope : undefined;
 const hasBespokeCard = !!(
   media ||
   kind === 'account-balance' ||
   (kind === 'project-download' && download) ||
   scope ||
   localFile ||
   desktopAction ||
   conversationAction ||
   projectCreateAction ||
   scheduledAction
 );
 const humanView: HumanApprovalView | undefined = checked && !hasBespokeCard
   ? (detail.data?.humanView ?? buildFallbackHumanView(action, row.reason))
   : undefined;
 const heading: UiMessage = media
   ? (media.kind === 'generate-image' ? "批准这次 Grok 图片生成" : "批准这次 Grok 视频生成")
   : kind === 'account-balance' ? "查询 DeepSeek 账户余额"
   : kind === 'project-download' ? "批准这次文件下载"
   : kind === 'open-local-file' ? "批准在新标签页打开本机文件"
   : kind === 'local-read' || kind === 'local-search' ? "批准读取项目外本机文件"
   : kind === 'local-edit' || kind === 'local-write' ? "批准修改项目外本机文件"
   : kind === 'desktop-host-input' ? "批准接管主桌面鼠标键盘"
   : kind === 'desktop-inplace-save' ? "沙箱草稿冲突 · 外部应用将直写原件"
   : kind === 'desktop-elevated-uac' ? "批准通过 Windows UAC 临时提权"
   : kind === 'desktop-act' ? "批准操作桌面窗口或内置浏览器"
   : kind === 'desktop-read' ? "批准读取桌面窗口与控件信息"
   : scheduledAction ? (
       kind === 'scheduled-task-create'
         ? "批准创建定时任务"
         : kind === 'scheduled-task-run'
           ? "批准立即运行定时任务"
           : kind === 'scheduled-task-delete'
             ? "批准删除定时任务"
             : (scheduledAction.enabled ? "批准启用定时任务" : "批准暂停定时任务")
     )
   : conversationAction ? (
       kind === 'conversation-create'
         ? (conversationAction.crossProject ? "批准跨项目新建协同会话" : "批准新建协同会话")
         : (conversationAction.crossProject ? "批准跨项目发送协同消息" : "批准向其他会话发送协同消息")
     )
   : projectCreateAction ? "批准创建新项目"
   : cliToolApproval ? (
       cliToolApproval.toolKind === "command"
         ? "批准外部 CLI 运行终端命令"
         : cliToolApproval.toolKind === "file_change"
           ? "批准外部 CLI 修改文件"
           : "批准外部 CLI 调用工具"
     )
   : hostShell ? "批准在宿主终端运行命令"
   : scope?.ssh ? "核对这次私库导入"
   : "等待你的安全批准";
 const canApprove = !busy && checked && !detail.error && detail.data?.state === 'pending';
 const compactCard = !!(scheduledAction || conversationAction || projectCreateAction || humanView);
 const convEngineLabel = conversationAction?.engineBinding
   ? [
       conversationAction.engineBinding.engine?.toUpperCase(),
       conversationAction.engineBinding.label || conversationAction.engineBinding.model,
     ].filter(Boolean).join(" · ")
   : "";
 return <>
  {composer && humanView ? <>
    <div className="schedule-approval-head">
      <div className="approval-human-head-title">
        <span className="approval-risk-badge" data-risk={humanView.riskLevel}>{humanView.riskBadge}</span>
        <strong>{humanView.headline}</strong>
      </div>
    </div>
    <p className="schedule-approval-sub">{humanView.summary}</p>
  </> : composer && scheduledAction ? <>
    <div className="schedule-approval-head">
      <strong>{t(heading)}</strong>
      {kind === "scheduled-task-create" && (
        canPickScheduleModel ? (
          <label
            className={"schedule-approval-badge schedule-approval-checkbox" + (selectedScheduleEnabled ? " is-active" : "")}
            data-schedule-enabled-toggle="true"
          >
            <input
              type="checkbox"
              aria-label={t("立即启用")}
              checked={selectedScheduleEnabled}
              disabled={busy}
              onChange={e => setChosenEnabled(e.target.checked)}
            />
            <span>{t(selectedScheduleEnabled ? "立即启用" : "暂不启用")}</span>
          </label>
        ) : typeof scheduledAction.enabled === "boolean" ? (
          <span className={"schedule-approval-badge" + (scheduledAction.enabled ? " is-active" : "")}>
            {t(scheduledAction.enabled ? "立即启用" : "暂不启用")}
          </span>
        ) : null
      )}
      {kind === "scheduled-task-delete" && (
        <span className="schedule-approval-badge is-danger">{t("永久删除")}</span>
      )}
    </div>
    <p className="schedule-approval-sub">
      {t(
        kind === "scheduled-task-delete"
          ? "请核对要永久删除的定时计划与关联会话处理方式；即使完全访问权限也须由你亲自确认。"
          : "请核对计划时间、任务模型、目录与权限上限；即使完全访问权限也须由你亲自确认。",
      )}
    </p>
  </> : composer && conversationAction ? <>
    <div className="schedule-approval-head">
      <strong>{t(heading)}</strong>
      <span className={"schedule-approval-badge" + (conversationAction.crossProject ? " is-active" : "")}>
        {t(conversationAction.crossProject ? "跨项目" : "同项目")}
      </span>
    </div>
    <p className="schedule-approval-sub">
      {t(
        conversationAction.crossProject
          ? "将跨项目创建或驱动会话，核对后可一键放行（可在「设置 → 权限」开启自主跨项目派单免弹窗）。"
          : "将在当前项目内新建或发送协同消息，请核对目标与任务内容。",
      )}
    </p>
  </> : composer && projectCreateAction ? <>
    <div className="schedule-approval-head">
      <strong>{t(heading)}</strong>
      <span className="schedule-approval-badge is-active">
        {t(projectCreateAction.initGit !== false ? "初始化 Git" : "普通目录")}
      </span>
    </div>
    <p className="schedule-approval-sub">
      {t("将在 Modot 工作总目录创建新项目文件夹并自动绑定（可在「设置 → 权限」开启自主创建新项目免弹窗）。")}
    </p>
  </> : composer && <>
    <strong>{t(heading)}</strong>
    <small>{t(scope?.ssh ? "本机 SSH 身份会读取此仓库。批准仅用于这次导入和下方目标文件夹。"
      : sessionScope ? "当前动作已等待你的决定。可仅批准这一次，或允许本会话同类操作。"
      : "当前动作已等待你的决定。批准只对这一次操作有效。")}</small>
  </>}
  {!(composer && ((scope?.ssh && row.reason === "等待批准") || desktopAction || compactCard)) &&
    <p>{row.reviewer === "human" && (row.reason === "等待批准" || row.reason === "用户批准一次" || row.reason === "用户拒绝") ? t(row.reason) : row.reason}</p>}
  {detail.error&&<p role="alert">{t("具体动作暂不可读取，不能批准")}</p>}
  {hostShell && !humanView && <p>{t(
    typeof navigator !== "undefined" && navigator.platform.startsWith("Mac")
      ? "这条命令将以当前 macOS 用户身份运行，可访问项目外文件和网络。"
      : typeof navigator !== "undefined" && !navigator.platform.startsWith("Win")
        ? "这条命令将以当前本机用户身份运行，可访问项目外文件和网络。"
        : "这条命令将以当前 Windows 用户身份运行，可访问项目外文件和网络。",
  )}</p>}
  {kind === "desktop-host-input" && <p>{t("执行期间请保持双手离开键鼠；移动鼠标或按 Esc 可随时立即刹车并收回控制权。")}</p>}
  {kind === "desktop-inplace-save" && <p>{t("外部应用直写将绕过沙箱草稿，无法由 Modot 回滚。如只需测试，可点拒绝并让它另存到测试目录。")}</p>}
  {kind === "desktop-elevated-uac" && <p>{t("将通过 Windows 原生 UAC 临时拉起高权限操作助手，仅作用于本轮任务，结束后自动退出。")}</p>}
  {!composer && conversationAction?.crossProject && <p>{t("此操作将跨项目创建或驱动另一个项目的会话。即使当前处于完全访问权限，跨项目协同仍需你亲自确认。")}</p>}
  {!composer && scheduledAction && <p>{t("即使当前处于完全访问权限，由模型发起的定时任务创建、立即运行、启停或删除仍须你亲自核对并批准。")}</p>}
  {media ? <dl className="repository-approval-scope">
    <dt>{t("发送给 Grok 的提示词")}</dt><dd style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',maxHeight:220,overflow:'auto'}}>{media.prompt}</dd>
    <dd>{[media.model, media.resolution, media.duration && t("{count} 秒", {count:media.duration})].filter(Boolean).join(" · ")}</dd>
    <dd>{t("生成会消耗当前 Grok 账户额度。")}</dd>
  </dl> : kind === 'account-balance' ? <p>{t("仅向 DeepSeek 查询本轮账户的总余额和币种。")}</p>
  : kind === 'project-download' && download ? <dl className="repository-approval-scope">
    <dt>{t("文件网址")}</dt><dd><code>{download.url}</code></dd>
    <dt>{t("本轮暂存文件")}</dt><dd><code>{download.destination}</code></dd>
    <dd>{t(download.replaceExisting ? "允许替换该文件，验证后写回。" : "新建文件，验证后写回。")}</dd>
  </dl> : scope ? <dl className="repository-approval-scope">
    <dt>{t("仓库地址")}</dt><dd><code>{scope.url}</code></dd>
    <dt>{t("目标文件夹")}</dt><dd><code>{scope.destination}</code></dd>
    {scope.fingerprint && <><dt>{t("公钥指纹")}</dt><dd><code>{scope.fingerprint}</code></dd></>}
  </dl> : localFile ? <dl className="repository-approval-scope">
    <dt>{t(kind === "open-local-file" ? "文件路径" : "目标路径")}</dt>
    <dd><code>{localFile.path || localFile.directory}</code></dd>
    {sessionScope?.label && <><dt>{t("批准范围")}</dt><dd>{sessionScope.label}</dd></>}
  </dl> : humanView ? <div className="approval-human-body">
    {!composer && (
      <div className="approval-human-inline-head">
        <span className="approval-risk-badge" data-risk={humanView.riskLevel}>{humanView.riskBadge}</span>
        <strong>{humanView.headline}</strong>
      </div>
    )}
    {!composer && <p className="approval-human-summary">{humanView.summary}</p>}
    {humanView.riskReasons.length > 0 && (
      <div className="approval-risk-box" data-risk={humanView.riskLevel}>
        <span className="approval-section-label">{t("为什么需要确认")}</span>
        <ul className="approval-risk-list">
          {humanView.riskReasons.map((item, idx) => <li key={idx}>{item}</li>)}
        </ul>
      </div>
    )}
    {(humanView.targets.length > 0 || sessionScope?.label) && (
      <dl className="approval-human-targets">
        {humanView.targets.map((target, idx) => (
          <div key={`${target.label}-${idx}`} className="approval-target-row" data-emphasis={target.emphasis || "normal"}>
            <dt>{target.label}</dt>
            <dd><code>{target.value}</code></dd>
          </div>
        ))}
        {sessionScope?.label && (
          <div className="approval-target-row">
            <dt>{t("本会话放行范围")}</dt>
            <dd>{sessionScope.label}</dd>
          </div>
        )}
      </dl>
    )}
    {humanView.aiNote && (
      <p className="approval-ai-note">
        <strong>{t("AI 说明（仅供参考）")}：</strong>{humanView.aiNote}
      </p>
    )}
    {humanView.rawContent && (
      <details className="approval-raw-details">
        <summary>{humanView.rawLabel || t("查看原始命令 / 技术参数")}</summary>
        <pre>{humanView.rawContent}</pre>
      </details>
    )}
  </div> : desktopAction ? <dl className="desktop-approval-scope">
    {desktopAction.target && <><dt>{t("操作目标")}</dt><dd><code>{desktopAction.target}</code></dd></>}
    <dt>{t("执行通道")}</dt>
    <dd>{t(
      kind === "desktop-host-input"
        ? "主桌面真实键鼠（可随时动鼠/Esc 收回）"
        : desktopAction.isolatedInput
          ? "独立键鼠（不抢主桌面输入）"
          : "原窗口语义接口（不占键鼠）",
    )}</dd>
    {(desktopAction.label || desktopAction.action || desktopAction.query) && <>
      <dt>{t("动作内容")}</dt>
      <dd>
        {desktopAction.label || desktopAction.action || desktopAction.query}
        {typeof desktopAction.stepCount === "number" && desktopAction.stepCount > 0 ? ` · ${t("共 {n} 步", { n: desktopAction.stepCount })}` : ""}
      </dd>
    </>}
    {desktopAction.destination && <>
      <dt>{t("拟写入路径")}</dt><dd><code>{desktopAction.destination}</code></dd>
    </>}
    {desktopAction.reason && <>
      <dt>{t("提权原因")}</dt><dd>{desktopAction.reason}</dd>
    </>}
  </dl> : conversationAction ? <dl className="schedule-approval-grid">
    <div className="schedule-approval-item">
      <dt>{t("目标项目")}</dt>
      <dd><strong>{conversationAction.targetProjectName || t("普通会话（无项目）")}</strong></dd>
    </div>
    {conversationAction.targetTitle && (
      <div className="schedule-approval-item">
        <dt>{t("目标会话")}</dt>
        <dd>{conversationAction.targetTitle}</dd>
      </div>
    )}
    <div className="schedule-approval-item">
      <dt>{t("协同方式")}</dt>
      <dd>{t(
        kind === "conversation-relay"
          ? "跨会话跟进消息"
          : conversationAction.handoffMode === "fork"
            ? "同项目冻结分支"
            : "轻量交接（干净上下文）",
      )}</dd>
    </div>
    {convEngineLabel && (
      <div className="schedule-approval-item">
        <dt>{t("指定引擎")}</dt>
        <dd><code>{convEngineLabel}</code></dd>
      </div>
    )}
    {(conversationAction.taskPreview || conversationAction.messagePreview) && (
      <div className="schedule-approval-item is-full">
        <dt>{t(kind === "conversation-relay" ? "发送消息内容" : "交接任务内容")}</dt>
        <dd className="schedule-approval-instructions">
          {conversationAction.taskPreview || conversationAction.messagePreview}
        </dd>
      </div>
    )}
  </dl> : projectCreateAction ? <dl className="schedule-approval-grid">
    <div className="schedule-approval-item">
      <dt>{t("项目名称")}</dt>
      <dd><strong>{projectCreateAction.name || t("新建项目")}</strong></dd>
    </div>
    <div className="schedule-approval-item">
      <dt>{t("初始化方式")}</dt>
      <dd>{t(projectCreateAction.initGit !== false ? "工作总目录新建 + 初始化 Git" : "工作总目录新建普通文件夹")}</dd>
    </div>
    {projectCreateAction.description && (
      <div className="schedule-approval-item is-full">
        <dt>{t("项目用途")}</dt>
        <dd className="schedule-approval-instructions">{projectCreateAction.description}</dd>
      </div>
    )}
  </dl> : scheduledAction ? <dl className="schedule-approval-grid">
    {scheduledAction.title && (
      <div className="schedule-approval-item">
        <dt>{t("计划标题")}</dt>
        <dd><strong>{scheduledAction.title}</strong></dd>
      </div>
    )}
    {scheduleTimingDisplay && (
      <div className="schedule-approval-item">
        <dt>{t("触发时间")}</dt>
        <dd>{scheduleTimingDisplay}</dd>
      </div>
    )}
    {!composer && canPickScheduleModel && (
      <div className="schedule-approval-item">
        <dt>{copy("创建后状态", "Initial status")}</dt>
        <dd>
          <label className="schedule-approval-checkbox" data-schedule-enabled-toggle="true">
            <input
              type="checkbox"
              aria-label={t("立即启用")}
              checked={selectedScheduleEnabled}
              disabled={busy}
              onChange={e => setChosenEnabled(e.target.checked)}
            />
            <span>{t(selectedScheduleEnabled ? "立即启用" : "暂不启用")}</span>
          </label>
        </dd>
      </div>
    )}
    <div className="schedule-approval-item">
      <dt>{t("任务模型")}</dt>
      <dd>
        {canPickScheduleModel ? (
          <select
            className="schedule-approval-model-select"
            aria-label={t("任务模型")}
            disabled={busy}
            value={selectedScheduleModelId}
            onChange={e => setChosenModelId(e.target.value)}
          >
            <option value="">
              {effectiveMainModel
                ? t("跟随当前主模型（{model}）", { model: effectiveMainModel })
                : t("跟随当前主模型（默认）")}
            </option>
            {selectedScheduleModelId && !scheduleModelKnown && (
              <option value={selectedScheduleModelId}>{scheduledAction.modelLabel || selectedScheduleModelId}</option>
            )}
            {readyScheduleModels.map(p => {
              const nm = (p.name || "").trim();
              const md = (p.model || "").trim();
              const text = nm && md && nm.toLowerCase() !== md.toLowerCase() ? `${nm} · ${md}` : (md || nm || p.id);
              return <option key={p.id} value={p.id}>{text}</option>;
            })}
            {installedScheduleClis.length > 0 && (
              <optgroup label={copy("外部官方 CLI 引擎", "External CLI Engines")}>
                {installedScheduleClis.map(cli => (
                  <option key={`cli:${cli.id}`} value={`cli:${cli.id}`}>
                    {`${cli.name}${cli.defaultModel ? ` · ${cli.defaultModel}` : ""}`}
                  </option>
                ))}
              </optgroup>
            )}
          </select>
        ) : (
          scheduledAction.modelLabel || t("跟随当前主模型")
        )}
      </dd>
    </div>
    {(canPickScheduleModel || scheduledAction.authority) && (
      <div className="schedule-approval-item">
        <dt>{t("权限上限")}</dt>
        <dd>
          {canPickScheduleModel ? (
            <div className="schedule-approval-authority">
              <select
                className="schedule-approval-model-select"
                aria-label={t("权限上限")}
                disabled={busy}
                value={selectedScheduleAuthMode}
                onChange={e =>
                  setChosenAuthority(old => ({
                    ...old,
                    mode: e.target.value as "ask" | "auto" | "full",
                  }))
                }
              >
                {permissionOptions.map(([id, label]) => (
                  <option key={id} value={id}>{t(label)}</option>
                ))}
              </select>
              <div className="schedule-approval-auth-checks">
                <label className="schedule-approval-checkbox">
                  <input
                    type="checkbox"
                    checked={selectedScheduleAuthWrite}
                    disabled={busy}
                    onChange={e =>
                      setChosenAuthority(old => ({ ...old, write: e.target.checked }))
                    }
                  />
                  <span>{t("允许写文件")}</span>
                </label>
                <label className="schedule-approval-checkbox">
                  <input
                    type="checkbox"
                    checked={selectedScheduleAuthExecute}
                    disabled={busy}
                    onChange={e =>
                      setChosenAuthority(old => ({ ...old, execute: e.target.checked }))
                    }
                  />
                  <span>{t("允许运行命令")}</span>
                </label>
              </div>
              {!scheduledHasProject && (
                <small className="schedule-approval-auth-note">
                  {trimmedScheduleWorkingDir
                    ? copy(
                        "普通会话将在下方指定工作目录执行；以上开关控制该目录内的文件写入与命令运行权限。",
                        "Ordinary session runs in the selected folder below; toggles above govern file writes and command execution.",
                      )
                    : copy(
                        "普通会话将在独立定时工作目录执行；以上开关控制该目录内的文件写入与命令运行权限。",
                        "Ordinary session runs in its dedicated scheduled folder; toggles above govern file writes and command execution.",
                      )}
                </small>
              )}
              {selectedScheduleAuthMode === "full" && (
                <small className="schedule-approval-auth-note">
                  {t("独立权限上限：该计划无人值守执行时将以「完全访问权限」运行（高危/破坏性操作仍需人工确认）")}
                </small>
              )}
            </div>
          ) : (
            (() => {
              const modeEntry = permissionOptions.find(([id]) => id === scheduledAction.authority?.mode);
              const modeText = modeEntry ? t(modeEntry[1]) : (scheduledAction.authority?.mode || "");
              return [
                modeText,
                t(scheduledAction.authority?.write ? "允许写入" : "只读"),
                t(scheduledAction.authority?.execute ? "允许命令" : "禁止命令"),
                scheduledAction.authority?.independent ? t("独立上限") : "",
              ].filter(Boolean).join(" · ");
            })()
          )}
        </dd>
      </div>
    )}
    {(scheduledAction.targetLabel || (canPickScheduleModel && !scheduledHasProject)) && (
      <div className="schedule-approval-item is-full">
        <dt>{t("执行目录")}</dt>
        <dd>
          {canPickScheduleModel && !scheduledHasProject ? (
            <div className="schedule-dir-picker">
              <div className="schedule-dir-picker-row">
                <input
                  type="text"
                  className="schedule-approval-model-select"
                  aria-label={copy("执行工作目录", "Working directory")}
                  disabled={busy}
                  placeholder={copy("独立定时工作目录（可选填或选择本地文件夹）", "Dedicated scheduled folder (choose or enter a local folder)")}
                  value={selectedScheduleWorkingDir}
                  onChange={e => setChosenWorkingDir(e.target.value)}
                />
                {canChooseScheduleDir && (
                  <button
                    type="button"
                    className="schedule-dir-picker-btn"
                    disabled={busy || pickingDir}
                    onClick={() => void pickScheduleWorkingDir()}
                  >
                    {copy("选择文件夹", "Choose folder")}
                  </button>
                )}
                {trimmedScheduleWorkingDir && (
                  <button
                    type="button"
                    className="schedule-dir-picker-btn"
                    disabled={busy}
                    onClick={() => setChosenWorkingDir("")}
                  >
                    {copy("清除", "Clear")}
                  </button>
                )}
              </div>
              <small className="schedule-approval-auth-note">
                {trimmedScheduleWorkingDir
                  ? <>
                      {copy("将绑定本地目录：", "Bound local directory: ")}
                      <code>{trimmedScheduleWorkingDir}</code>
                    </>
                  : copy("未指定本地文件夹，将使用「独立定时工作目录」。", "No local folder selected; uses the dedicated scheduled folder.")}
              </small>
            </div>
          ) : (
            <>
              {scheduledAction.targetLabel || copy("独立定时工作目录", "Dedicated scheduled folder")}
              {(scheduledAction.workingDirectory || scheduledAction.targetPath) && (
                <> · <code>{scheduledAction.workingDirectory || scheduledAction.targetPath}</code></>
              )}
            </>
          )}
        </dd>
      </div>
    )}
    {kind === "scheduled-task-delete" && scheduledAction.conversationId && (
      <div className="schedule-approval-item is-full">
        <dt>{t("关联会话")}</dt>
        <dd>
          {canToggleDeleteConv ? (
            <label className="schedule-approval-checkbox">
              <input
                type="checkbox"
                checked={effectiveDeleteConv}
                disabled={busy}
                onChange={e => setChosenDeleteConv(e.target.checked)}
              />
              <span>{t("同时永久删除关联的定时会话与聊天记录")}</span>
            </label>
          ) : (
            t(effectiveDeleteConv ? "同时永久删除关联的定时会话与聊天记录" : "保留关联定时会话为普通历史会话")
          )}
        </dd>
      </div>
    )}
    {scheduledAction.instructionsPreview && (
      <div className="schedule-approval-item is-full">
        <dt>{t("任务说明")}</dt>
        <dd className="schedule-approval-instructions">{scheduledAction.instructionsPreview}</dd>
      </div>
    )}
  </dl> : detail.data && (
    <details className="approval-raw-details">
      <summary>{t("查看原始技术参数 (JSON)")}</summary>
      <pre>{JSON.stringify(detail.data.action, null, 2)}</pre>
    </details>
  )}
  {row.state==='pending' && (
    compactCard ? <div className="schedule-approval-footer">
      <input
        type="text"
        className="composer-approval-note"
        value={denyNote}
        maxLength={400}
        disabled={busy}
        placeholder={t("拒绝原因（可选，模型将据此调整方案）")}
        aria-label={t("拒绝原因（可选，模型将据此调整方案）")}
        onChange={e => setDenyNote(e.target.value)}
      />
      <div className="composer-approval-actions">
        <button
          type="button"
          disabled={!canApprove}
          onClick={() => onDecide(
            row,
            'allow',
            undefined,
            canPickScheduleModel
              ? {
                  overrides: {
                    modelProfileId: selectedScheduleModelId || null,
                    authority: effectiveScheduleAuthority,
                    enabled: selectedScheduleEnabled,
                    ...(!scheduledHasProject && trimmedScheduleWorkingDir
                      ? { workingDirectory: trimmedScheduleWorkingDir }
                      : !scheduledHasProject && chosenWorkingDir !== undefined && defaultScheduleWorkingDir
                        ? { workingDirectory: null }
                        : {}),
                  },
                }
              : canToggleDeleteConv
                ? { deleteConversation: effectiveDeleteConv }
                : undefined,
          )}
        >
          {t("批准这一次")}
        </button>
        {!scheduledAction && sessionScope && (
          <button
            type="button"
            className="approval-allow-session"
            disabled={!canApprove}
            title={sessionScope.label || sessionScope.target}
            onClick={() => onDecide(row, 'allow_session')}
          >
            {t("本会话允许")}
          </button>
        )}
        <button type="button" disabled={busy} onClick={()=>onDecide(row,'deny',denyNote)}>{t("拒绝")}</button>
      </div>
    </div> : <>
      <input
        type="text"
        className="composer-approval-note"
        value={denyNote}
        maxLength={400}
        disabled={busy}
        placeholder={t("拒绝原因（可选，模型将据此调整方案）")}
        aria-label={t("拒绝原因（可选，模型将据此调整方案）")}
        onChange={e => setDenyNote(e.target.value)}
      />
      <div className="composer-approval-actions">
        <button type="button" disabled={!canApprove} onClick={()=>onDecide(row,'allow')}>{t("批准这一次")}</button>
        {sessionScope && (
          <button
            type="button"
            className="approval-allow-session"
            disabled={!canApprove}
            title={sessionScope.label || sessionScope.target}
            onClick={()=>onDecide(row,'allow_session')}
          >
            {t("本会话允许")}
          </button>
        )}
        <button type="button" disabled={busy} onClick={()=>onDecide(row,'deny',denyNote)}>{t("拒绝")}</button>
      </div>
    </>
  )}
 </>;
}
function RequestDetails({row,busy,onDecide}:{row:Request;busy:boolean;onDecide:(row:Request,decision:string,note?:string,extra?:Record<string,unknown>)=>void}){
  const { t } = useUiLanguage();
  const [open,setOpen]=useState(row.state==='pending'||row.state==='reviewing');
  if(row.state==="unavailable")return <p className="permission-review-unavailable" role="status">{t("此会话权限暂不可读取")} · {row.sessionId}</p>;
  const stateLabel = labels[row.state] ? t(labels[row.state]!) : row.state;
  const actionObj = row.action && typeof row.action === "object" ? (row.action as { kind?: unknown; summary?: unknown; title?: unknown }) : undefined;
  const rawKind = typeof actionObj?.kind === "string" ? actionObj.kind : "";
  const actionTitle = row.humanSummary?.headline
    ? row.humanSummary.headline
    : typeof actionObj?.summary === "string" && actionObj.summary.trim()
      ? actionObj.summary.trim()
      : typeof actionObj?.title === "string" && actionObj.title.trim()
        ? actionObj.title.trim()
        : (rawKind && KIND_FALLBACK_TITLES[rawKind]) || rawKind || row.sessionId.slice(0, 10);
  const riskLevel = row.humanSummary?.riskLevel;
  return <details className="permission-review-item" data-state={row.state} open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>
      <span className="permission-state-badge" data-state={row.state}>{stateLabel}</span>
      {(riskLevel === "critical" || riskLevel === "high") && (
        <span className="approval-risk-badge is-compact" data-risk={riskLevel}>
          {row.humanSummary?.riskBadge || (riskLevel === "critical" ? "高危" : "高风险")}
        </span>
      )}
      <span className="permission-review-title">{actionTitle}</span>
      <small className="permission-review-meta">{t(reviewerLabel(row.reviewer))}</small>
    </summary>
    <div className="permission-review-body">
      <RequestAction key={`${row.id}:${row.fingerprint}`} row={row} enabled={open} busy={busy} onDecide={onDecide}/>
    </div>
  </details>;
}
export function ComposerApproval({row,refetch}:{row:Request;refetch:()=>Promise<unknown>}){
  const { t } = useUiLanguage();
 const {busy,error,decide}=usePermissionDecision(refetch);
 const dock=useConversationDock();
 const actionKind = row.action && typeof row.action === "object" ? (row.action as { kind?: unknown }).kind : undefined;
 const isCompactApproval = typeof actionKind === "string" && (
   actionKind.startsWith("scheduled-task-")
   || actionKind === "conversation-create"
   || actionKind === "conversation-relay"
   || actionKind === "project-create"
   || actionKind === "host-shell"
   || actionKind === "cli-tool-approval"
   || actionKind === "remote-plugin"
   || actionKind === "export-artifact"
   || actionKind === "plugin-install"
   || actionKind === "plugin-install-local"
   || actionKind === "plugin-enable"
 );
 const content=<section className={"composer-question composer-approval" + (isCompactApproval ? " composer-approval-schedule" : "")} role="group" aria-label={t("安全批准请求")} aria-live="polite">
  <RequestAction key={`${row.id}:${row.fingerprint}`} row={row} enabled busy={!!busy} onDecide={decide} composer/>
  {error&&<p role="alert">{error}</p>}
 </section>;
 return dock?.owner===row.sessionId ? createPortal(content,dock.approval) : content;
}
export function PermissionReview({visible}:{visible:boolean}){
  const { t } = useUiLanguage();
  const data=usePermissionRequests(visible);
  const {busy,error,decide}=usePermissionDecision(data.refetch);
  const requests = data.data?.requests ?? [];
  const pendingCount = requests.filter((row: Request) => row.state === "pending" || row.state === "reviewing").length;
  return <div className="settings-card permission-review">
    <div className="settings-card-header">
      <span className="settings-card-title-group">
        <UiIcon name="shield" size="sm" />
        <h3>审批记录</h3>
        {pendingCount > 0 ? (
          <span className="permission-count-pill is-pending">{pendingCount} 条待处理</span>
        ) : (
          <span className="permission-count-pill">{requests.length}</span>
        )}
      </span>
      <button type="button" onClick={() => void data.refetch()} disabled={data.isFetching}>
        <UiIcon name="reload" size="sm" />
        {data.isFetching ? "刷新中…" : "刷新"}
      </button>
    </div>
    {data.error&&<p role="alert">{t("批准记录暂不可读取")}</p>}
    {error&&<p role="alert">{error}</p>}
    {data.isPending && !data.data && <p className="permission-review-loading" role="status">正在读取审批记录…</p>}
    {!data.isPending && requests.length === 0 && (
      <div className="permission-review-empty">
        <span className="permission-review-empty-icon" aria-hidden="true">
          <UiIcon name="shield" size="md" />
        </span>
        <strong>{t("暂无批准请求")}</strong>
        <small>当 AI 申请执行高风险命令、修改受限目录或跨项目操作时，待确认与历史审批记录会显示在这里。</small>
      </div>
    )}
    {requests.length > 0 && (
      <div className="permission-review-list">
        {requests.map((row:Request)=><RequestDetails key={row.id} row={row} busy={!!busy} onDecide={(r,d,n,x)=>void decide(r,d,n,x)}/>)}
      </div>
    )}
  </div>;
}
