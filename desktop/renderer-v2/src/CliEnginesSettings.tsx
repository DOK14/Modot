// 外部官方 CLI 引擎（AGY / Codex / WorkBuddy / 自定义）管理与 Modot Local MCP 能力桥配置页。
import { useEffect, useMemo, useState } from "react";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import { UiIcon } from "./UiIcon";
import { Badge, Button, InlineAlert, UiDialog, useToast } from "./ui";
import {
  applyRosterPreset,
  attachCliLocalSession,
  cliEngineQuotaQueryKey,
  configureCliUserPath,
  deleteRosterPreset,
  engineSupportsQuota,
  fetchCliEngineQuota,
  launchCliOfficialAuth,
  listCliLocalSessions,
  previewCliLocalSession,
  refreshCliEngines,
  resolveCliModelEffortMeta,
  saveCliEnginesConfig,
  saveRosterPreset,
  scheduleCliAuthRefreshOnFocus,
  sortCliEnginesForDisplay,
  useCliEngines,
  useWarmPoolStatus,
  type CliEngineInfo,
  type CliEngineQuotaResponse,
  type CliEnginesSummary,
  type CliLocalSession,
  type CliLocalSessionPreview,
  type CliQuotaBucket,
  type CliQuotaInfo,
  type TeamRosterPreset,
} from "./cliEnginesApi";
import { TeamCockpitDialog } from "./TeamCockpitDialog";
import "./cli-engines-settings.css";

function formatLocalResetClock(iso?: string): string {
  if (!iso) return "";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

function quotaTone(remaining: number | null): "good" | "warn" | "low" {
  if (remaining === null) return "good";
  if (remaining <= 15) return "low";
  if (remaining <= 35) return "warn";
  return "good";
}

function QuotaRingGauge({ percent }: { percent: number | null }) {
  const pct = typeof percent === "number" ? Math.max(0, Math.min(100, percent)) : 0;
  const r = 7;
  const c = 2 * Math.PI * r;
  const offset = c * (1 - pct / 100);
  return (
    <svg className="cli-quota-ring" data-tone={quotaTone(percent)} viewBox="0 0 18 18" aria-hidden="true">
      <circle className="cli-quota-ring-track" cx="9" cy="9" r={r} />
      <circle
        className="cli-quota-ring-fill"
        cx="9"
        cy="9"
        r={r}
        strokeDasharray={c}
        strokeDashoffset={offset}
        transform="rotate(-90 9 9)"
      />
    </svg>
  );
}

export function CliQuotaCard({
  quota,
  compact = false,
  loading = false,
}: {
  quota?: CliQuotaInfo | null;
  compact?: boolean;
  loading?: boolean;
}) {
  if (loading && !quota?.groups?.length) {
    return <p className="cli-quota-note">正在读取模型余量与重置倒计时…</p>;
  }
  if (!quota) return null;
  const groups = quota.groups?.filter(g => g.buckets?.length) ?? [];
  if (groups.length > 0) {
    if (compact) {
      return (
        <div className="cli-quota-card" data-compact="true">
          {groups.map(group => (
            <div key={group.name} className="cli-quota-compact-group">
              <span className="cli-quota-compact-title" title={group.description || group.name}>{group.name}</span>
              <div className="cli-quota-compact-pills">
                {group.buckets.map((b: CliQuotaBucket) => {
                  const clock = formatLocalResetClock(b.resetAt);
                  const resetLine = b.resetIn
                    ? `${b.resetIn}后重置${clock ? `（${clock}）` : ""}`
                    : clock
                      ? `${clock} 重置`
                      : "满额待使用";
                  const shortLabel = b.window === "5h" ? "5h" : b.window === "weekly" ? "周" : b.label;
                  return (
                    <span
                      key={b.id || b.label}
                      className="cli-quota-compact-pill"
                      data-tone={quotaTone(b.remainingPercent)}
                      title={`${group.name} · ${b.label}：${typeof b.remainingPercent === "number" ? `${b.remainingPercent}% 剩余` : "未知"}（${resetLine}）`}
                    >
                      <small>{shortLabel}</small>
                      <strong>{typeof b.remainingPercent === "number" ? `${b.remainingPercent}%` : "?"}</strong>
                      <QuotaRingGauge percent={b.remainingPercent} />
                    </span>
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      );
    }
    return (
      <div className="cli-quota-card">
        {groups.map(group => (
          <div key={group.name} className="cli-quota-group">
            <div className="cli-quota-group-head" title={group.description || group.name}>
              <strong>{group.name}</strong>
              {group.description && <small>{group.description}</small>}
            </div>
            <div className="cli-quota-buckets">
              {group.buckets.map((b: CliQuotaBucket) => {
                const clock = formatLocalResetClock(b.resetAt);
                const resetLine = b.resetIn
                  ? `${b.resetIn}后重置${clock ? `（${clock}）` : ""}`
                  : clock
                    ? `${clock} 重置`
                    : "满额待使用";
                return (
                  <div key={b.id || b.label} className="cli-quota-row">
                    <div className="cli-quota-row-copy">
                      <span>{b.label}</span>
                      <small title={b.resetAt || undefined}>{resetLine}</small>
                    </div>
                    <div className="cli-quota-row-meter" data-tone={quotaTone(b.remainingPercent)}>
                      <span>{typeof b.remainingPercent === "number" ? `${b.remainingPercent}% 剩余` : "未知"}</span>
                      <QuotaRingGauge percent={b.remainingPercent} />
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        ))}
        {quota.note && <p className="cli-quota-footnote">{quota.note}</p>}
      </div>
    );
  }
  const fallback = formatQuotaSummary(quota);
  return fallback ? <p className="cli-quota-note">{fallback}</p> : null;
}

export function formatCompactQuotaPill(quota?: CliQuotaInfo | null): { text: string; title: string } | null {
  const groups = quota?.groups?.filter(g => g.buckets?.length) ?? [];
  if (!groups.length) return null;
  const first = groups[0];
  const b5h = first.buckets.find(b => b.window === "5h");
  const bWk = first.buckets.find(b => b.window === "weekly");
  const parts: string[] = [];
  if (b5h && typeof b5h.remainingPercent === "number") parts.push(`5h ${b5h.remainingPercent}%`);
  if (bWk && typeof bWk.remainingPercent === "number") parts.push(`周 ${bWk.remainingPercent}%`);
  if (!parts.length) return null;
  const lines = groups.flatMap(g =>
    g.buckets.map(b => {
      const clock = formatLocalResetClock(b.resetAt);
      const reset = b.resetIn ? `（${b.resetIn}后重置${clock ? ` · ${clock}` : ""}）` : "";
      return `${g.name} · ${b.label}：${b.remainingPercent ?? "?"}% 剩余${reset}`;
    }),
  );
  return { text: parts.join(" · "), title: lines.join("\n") };
}

function formatQuotaSummary(q?: CliQuotaInfo): string {
  if (!q) return "";
  if (q.source === "local_rollout_snapshot" && q.available) {
    const p1 = typeof q.primaryUsedPercent === "number" ? `5小时已用 ${q.primaryUsedPercent}%` : "";
    const p2 = typeof q.secondaryUsedPercent === "number" ? `本周已用 ${q.secondaryUsedPercent}%` : "";
    return [p1, p2, q.note].filter(Boolean).join(" · ");
  }
  if (q.available && q.text) return q.text;
  if (q.available && q.raw) {
    try {
      return JSON.stringify(q.raw).slice(0, 260);
    } catch {
      return "已读取官方余量数据";
    }
  }
  return q.note || "当前引擎未返回实时余量数据";
}

export function LocalSessionsAttachDialog({
  open,
  engineId,
  engineName,
  onClose,
  onAttached,
}: {
  open: boolean;
  engineId: string;
  engineName: string;
  onClose: () => void;
  onAttached?: (conversationId: string) => void;
}) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [loading, setLoading] = useState(false);
  const [sessions, setSessions] = useState<CliLocalSession[]>([]);
  const [error, setError] = useState("");
  const [selectedId, setSelectedId] = useState("");
  const [preview, setPreview] = useState<CliLocalSessionPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [attaching, setAttaching] = useState(false);

  useEffect(() => {
    if (!open || !engineId) return;
    let alive = true;
    setLoading(true);
    setError("");
    setSelectedId("");
    setPreview(null);
    listCliLocalSessions(engineId)
      .then(res => {
        if (!alive) return;
        setSessions(res.sessions || []);
        if (res.sessions?.length) {
          setSelectedId(res.sessions[0].id);
        }
      })
      .catch(err => {
        if (!alive) return;
        setError(err instanceof Error ? err.message : "读取本机会话列表失败");
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => { alive = false; };
  }, [open, engineId]);

  useEffect(() => {
    if (!open || !engineId || !selectedId) {
      setPreview(null);
      return;
    }
    let alive = true;
    setPreviewLoading(true);
    previewCliLocalSession(engineId, selectedId)
      .then(res => { if (alive) setPreview(res); })
      .catch(() => { if (alive) setPreview(null); })
      .finally(() => { if (alive) setPreviewLoading(false); });
    return () => { alive = false; };
  }, [open, engineId, selectedId]);

  const current = sessions.find(s => s.id === selectedId);

  async function handleAttach() {
    if (!selectedId || attaching) return;
    setAttaching(true);
    try {
      const created = await attachCliLocalSession(engineId, {
        sessionId: selectedId,
        title: current?.title || undefined,
      });
      await queryClient.invalidateQueries({ queryKey: ["conversations"] });
      toast({ title: `已将 ${engineName} 本机会话挂接到 Modot`, tone: "success", durationMs: 3000 });
      onClose();
      if (created?.id) onAttached?.(created.id);
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "挂接会话失败", tone: "danger", durationMs: 3600 });
    } finally {
      setAttaching(false);
    }
  }

  return (
    <UiDialog
      open={open}
      size="lg"
      title={`挂接 ${engineName} 本机历史会话`}
      onClose={onClose}
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>关闭</Button>
          <Button variant="primary" disabled={!selectedId || attaching} onClick={() => void handleAttach()}>
            {attaching ? "正在挂接…" : "挂接到 Modot 继续聊"}
          </Button>
        </>
      }
    >
      <div className="cli-attach-body">
        <p className="cli-attach-note">
          仅只读扫描本机官方目录（绝不抓云端、绝不改动原记录）；挂接后发送新消息会自动通过官方 resume 接续上下文。
        </p>
        {error && <InlineAlert tone="danger" title={error} />}
        {loading ? (
          <p className="cli-muted">正在扫描本机会话记录…</p>
        ) : !sessions.length ? (
          <p className="cli-muted">暂未在本机找到 {engineName} 的历史会话记录。</p>
        ) : (
          <div className="cli-attach-grid">
            <ul className="cli-attach-list" role="listbox" aria-label="本机会话列表">
              {sessions.map(item => (
                <li key={item.id}>
                  <button
                    type="button"
                    className="cli-attach-item"
                    aria-selected={item.id === selectedId}
                    onClick={() => setSelectedId(item.id)}
                  >
                    <strong>{item.title || item.id.slice(0, 12)}</strong>
                    <small>{item.cwd || item.branch || item.id.slice(0, 12)}</small>
                  </button>
                </li>
              ))}
            </ul>
            <div className="cli-attach-preview">
              {previewLoading ? (
                <p className="cli-muted">正在读取只读预览…</p>
              ) : preview?.ok && preview.messages?.length ? (
                <>
                  <div className="cli-attach-preview-head">
                    <strong>{preview.title || selectedId}</strong>
                    <small>共 {preview.messageCount ?? preview.messages.length} 条记录</small>
                  </div>
                  <div className="cli-attach-messages">
                    {preview.messages.slice(-8).map((m, idx) => (
                      <div key={idx} className="cli-attach-msg" data-role={m.role}>
                        <span>{m.role === "user" ? "你" : engineName}</span>
                        <p>{m.text}</p>
                      </div>
                    ))}
                  </div>
                </>
              ) : (
                <p className="cli-muted">
                  {preview?.error || "选中左侧条目查看本机只读历史摘要（部分 CLI 仅支持挂接会话 ID，续发时由官方 CLI 自行还原上下文）。"}
                </p>
              )}
            </div>
          </div>
        )}
      </div>
    </UiDialog>
  );
}

const ROLE_PRESET_TAGS = ["总控架构", "前端/美术", "后端/脚本", "测试/排Bug", "低成本杂活"] as const;

type RoleDraft = { roleNote: string; costTier: "" | "low" | "medium" | "high" };

export function CliEnginesSettings({
  onSelectConversation,
}: {
  onSelectConversation?: (conversationId: string) => void;
}) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const query = useCliEngines(true);
  const data = query.data;
  const quotaTargetEngines = useMemo(
    () => (data?.engines ?? []).filter(engineSupportsQuota),
    [data?.engines],
  );
  const quotaQueries = useQueries({
    queries: quotaTargetEngines.map(eng => ({
      queryKey: cliEngineQuotaQueryKey(eng.id),
      queryFn: () => fetchCliEngineQuota(eng.id, false),
      staleTime: 120_000,
      gcTime: 10 * 60_000,
      refetchOnWindowFocus: false,
      refetchInterval: (q: { state: { data?: CliEngineQuotaResponse } }) =>
        q.state.data?.refreshing ? 2500 : false,
    })),
  });
  const quotaStateByEngine = useMemo(() => {
    const map = new Map<string, { quota?: CliQuotaInfo | null; loading: boolean }>();
    quotaTargetEngines.forEach((eng, idx) => {
      const q = quotaQueries[idx];
      map.set(eng.id, {
        quota: q?.data?.quota,
        loading: Boolean(q?.isPending),
      });
    });
    return map;
  }, [quotaTargetEngines, quotaQueries]);

  const [pathDrafts, setPathDrafts] = useState<Record<string, string>>({});
  const [cliRoleDrafts, setCliRoleDrafts] = useState<Record<string, RoleDraft>>({});
  const [apiRoleDrafts, setApiRoleDrafts] = useState<Record<string, RoleDraft>>({});
  const [rolesDirty, setRolesDirty] = useState(false);
  const [busyKeys, setBusyKeys] = useState<Set<string>>(() => new Set());
  const isBusy = (key: string) => busyKeys.has(key);
  const isBusyPrefix = (prefix: string) => {
    for (const k of busyKeys) {
      if (k.startsWith(prefix)) return true;
    }
    return false;
  };
  const addBusy = (key: string) =>
    setBusyKeys(prev => {
      if (prev.has(key)) return prev;
      const next = new Set(prev);
      next.add(key);
      return next;
    });
  const removeBusy = (key: string) =>
    setBusyKeys(prev => {
      if (!prev.has(key)) return prev;
      const next = new Set(prev);
      next.delete(key);
      return next;
    });
  const [attachTarget, setAttachTarget] = useState<{ id: string; name: string } | null>(null);
  const [customOpen, setCustomOpen] = useState(false);
  const [customDraft, setCustomDraft] = useState({ id: "", name: "", executablePath: "", promptFlag: "-p", modelFlag: "--model" });
  const [presetNameDraft, setPresetNameDraft] = useState("");
  const [cockpitOpen, setCockpitOpen] = useState(false);
  const [engineFilter, setEngineFilter] = useState<"auto" | "installed" | "uninstalled" | "all">("auto");
  const [engineSearch, setEngineSearch] = useState("");
  const [expandedAdvanced, setExpandedAdvanced] = useState<Record<string, boolean>>({});
  const [showAllRosterCli, setShowAllRosterCli] = useState(false);
  const warmPool = useWarmPoolStatus(true);

  useEffect(() => {
    if (!data?.engines) return;
    setPathDrafts(prev => {
      const next = { ...prev };
      for (const eng of data.engines) {
        if (next[eng.id] === undefined) next[eng.id] = eng.configuredPath || "";
      }
      return next;
    });
    setCliRoleDrafts(prev => {
      if (rolesDirty) return prev;
      const next: Record<string, RoleDraft> = {};
      for (const eng of data.engines) {
        next[eng.id] = { roleNote: eng.roleNote || "", costTier: eng.costTier || "" };
      }
      return next;
    });
  }, [data?.engines, rolesDirty]);

  useEffect(() => {
    if (!data?.apiProfiles) return;
    setApiRoleDrafts(prev => {
      if (rolesDirty) return prev;
      const next: Record<string, RoleDraft> = {};
      for (const prof of data.apiProfiles) {
        next[prof.id] = { roleNote: prof.roleNote || "", costTier: prof.costTier || "" };
      }
      return next;
    });
  }, [data?.apiProfiles, rolesDirty]);

  async function refreshAll() {
    addBusy("refresh");
    try {
      const fresh = await refreshCliEngines(false);
      queryClient.setQueryData(["cli-engines"], fresh);
      const targets = (fresh.engines ?? []).filter(engineSupportsQuota);
      for (const eng of targets) {
        void fetchCliEngineQuota(eng.id, true)
          .then(res => {
            queryClient.setQueryData(cliEngineQuotaQueryKey(eng.id), res);
            if (res.quota) {
              queryClient.setQueryData<CliEnginesSummary>(["cli-engines", "quotas"], old => {
                if (!old?.engines) return old;
                return {
                  ...old,
                  engines: old.engines.map(item =>
                    item.id === eng.id ? { ...item, quota: res.quota ?? undefined } : item,
                  ),
                };
              });
            }
          })
          .catch(() => {});
      }
      toast({ title: "已重新自检外部 CLI 引擎状态", tone: "success", durationMs: 2200 });
    } catch (err) {
      toast({
        title: err instanceof Error ? err.message : "重新自检外部 CLI 状态失败",
        tone: "danger",
        durationMs: 3600,
      });
    } finally {
      removeBusy("refresh");
    }
  }

  async function updateEnginePatch(engineId: string, patch: Record<string, unknown>, successMsg: string) {
    const key = `save:${engineId}`;
    addBusy(key);
    try {
      const updated = await saveCliEnginesConfig({ engines: { [engineId]: patch } });
      queryClient.setQueryData(["cli-engines"], updated);
      toast({ title: successMsg, tone: "success", durationMs: 2200 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "保存失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy(key);
    }
  }

  async function handleTogglePath(engine: CliEngineInfo) {
    const action = engine.inUserPath ? "remove" : "add";
    const key = `path:${engine.id}`;
    addBusy(key);
    try {
      const res = await configureCliUserPath(engine.id, action, engine.executableDir);
      await query.refetch();
      toast({
        title: res.message || (action === "add" ? "已写入用户 PATH" : "已从用户 PATH 移除"),
        tone: res.ok ? "success" : "danger",
        durationMs: 3200,
      });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "配置 PATH 失败", tone: "danger", durationMs: 3600 });
    } finally {
      removeBusy(key);
    }
  }

  async function handleAuth(engine: CliEngineInfo, action: "login" | "logout") {
    const key = `auth:${engine.id}:${action}`;
    addBusy(key);
    try {
      const res = await launchCliOfficialAuth(engine.id, action);
      if (res.ok) scheduleCliAuthRefreshOnFocus(engine.id, queryClient);
      toast({
        title: res.notice || (action === "login" ? "已打开官方登录终端" : "已打开官方退出终端"),
        tone: res.ok ? "info" : "danger",
        durationMs: 4200,
      });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "拉起官方认证失败", tone: "danger", durationMs: 3600 });
    } finally {
      removeBusy(key);
    }
  }

  async function handleProbeQuota(engine: CliEngineInfo) {
    const key = `quota:${engine.id}`;
    addBusy(key);
    try {
      const res = await fetchCliEngineQuota(engine.id, true);
      queryClient.setQueryData(cliEngineQuotaQueryKey(engine.id), res);
      if (res.quota) {
        queryClient.setQueryData<CliEnginesSummary>(["cli-engines", "quotas"], old => {
          if (!old?.engines) return old;
          return {
            ...old,
            engines: old.engines.map(item =>
              item.id === engine.id ? { ...item, quota: res.quota ?? undefined } : item,
            ),
          };
        });
      }
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "查询额度失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy(key);
    }
  }

  async function handleToggleMcpGroup(groupId: string, enabled: boolean) {
    const key = `mcp:${groupId}`;
    addBusy(key);
    try {
      const updated = await saveCliEnginesConfig({ mcpGroups: { [groupId]: enabled } });
      queryClient.setQueryData(["cli-engines"], updated);
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "更新 MCP 能力组失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy(key);
    }
  }

  async function handleExternalMcpPatch(patch: Record<string, unknown>, message: string) {
    addBusy("extmcp");
    try {
      const updated = await saveCliEnginesConfig({ externalMcp: patch });
      queryClient.setQueryData(["cli-engines"], updated);
      toast({ title: message, tone: "success", durationMs: 2400 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "更新外部接入失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy("extmcp");
    }
  }

  async function handleAddCustomEngine() {
    if (!customDraft.id.trim() || !customDraft.executablePath.trim()) return;
    addBusy("custom");
    try {
      const existing = (data?.engines || [])
        .filter(e => e.builtin === false)
        .map(e => ({
          id: e.id,
          name: e.name,
          executablePath: e.configuredPath || e.executablePath,
          enabled: e.enabled,
        }));
      const updated = await saveCliEnginesConfig({
        customEngines: [...existing, {
          id: customDraft.id.trim(),
          name: customDraft.name.trim() || customDraft.id.trim(),
          executablePath: customDraft.executablePath.trim(),
          promptFlag: customDraft.promptFlag.trim() || "-p",
          modelFlag: customDraft.modelFlag.trim() || "--model",
          enabled: true,
        }],
      });
      queryClient.setQueryData(["cli-engines"], updated);
      setCustomDraft({ id: "", name: "", executablePath: "", promptFlag: "-p", modelFlag: "--model" });
      setCustomOpen(false);
      toast({ title: "已添加自定义 CLI 引擎", tone: "success", durationMs: 2400 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "添加失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy("custom");
    }
  }

  async function handleSaveRoleRouting() {
    addBusy("save:roles");
    try {
      const enginesPatch: Record<string, RoleDraft> = {};
      for (const eng of data?.engines || []) {
        const d = cliRoleDrafts[eng.id] ?? { roleNote: eng.roleNote || "", costTier: eng.costTier || "" };
        enginesPatch[eng.id] = { roleNote: d.roleNote.trim(), costTier: d.costTier };
      }
      const apiRolesPatch: Record<string, RoleDraft> = {};
      for (const prof of data?.apiProfiles || []) {
        const d = apiRoleDrafts[prof.id] ?? { roleNote: prof.roleNote || "", costTier: prof.costTier || "" };
        apiRolesPatch[prof.id] = { roleNote: d.roleNote.trim(), costTier: d.costTier };
      }
      const updated = await saveCliEnginesConfig({ engines: enginesPatch, apiRoles: apiRolesPatch });
      queryClient.setQueryData(["cli-engines"], updated);
      setRolesDirty(false);
      toast({ title: "已保存团队分工与成本调度配置", tone: "success", durationMs: 2400 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "保存分工配置失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy("save:roles");
    }
  }

  function appendRoleTag(current: string, tag: string): string {
    const parts = current.split(/[、,，\s]+/).map(s => s.trim()).filter(Boolean);
    if (parts.includes(tag)) return current;
    return current.trim() ? `${current.trim()}、${tag}` : tag;
  }

  async function handleApplyPreset(preset: TeamRosterPreset) {
    const key = `preset:apply:${preset.id}`;
    addBusy(key);
    try {
      const next = await applyRosterPreset(preset.id);
      queryClient.setQueryData(["cli-engines"], next);
      const nextDrafts: Record<string, RoleDraft> = {};
      for (const eng of next.engines || []) {
        nextDrafts[eng.id] = { roleNote: eng.roleNote || "", costTier: eng.costTier || "" };
      }
      setCliRoleDrafts(nextDrafts);
      setRolesDirty(false);
      toast({ title: `已套用编组预设「${preset.name}」`, tone: "success", durationMs: 2600 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "套用编组预设失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy(key);
    }
  }

  async function handleSaveNewPreset() {
    const name = presetNameDraft.trim();
    if (!name) return;
    addBusy("preset:save");
    try {
      const enginesPayload: Record<string, RoleDraft> = {};
      for (const eng of data?.engines || []) {
        enginesPayload[eng.id] = cliRoleDrafts[eng.id] ?? { roleNote: eng.roleNote || "", costTier: eng.costTier || "" };
      }
      await saveRosterPreset({ name, engines: enginesPayload });
      setPresetNameDraft("");
      await queryClient.invalidateQueries({ queryKey: ["cli-engines"] });
      toast({ title: `已保存团队编组预设「${name}」`, tone: "success", durationMs: 2600 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "保存编组预设失败", tone: "danger", durationMs: 3200 });
    } finally {
      removeBusy("preset:save");
    }
  }

  async function handleDeletePreset(preset: TeamRosterPreset) {
    const key = `preset:del:${preset.id}`;
    addBusy(key);
    try {
      await deleteRosterPreset(preset.id);
      await queryClient.invalidateQueries({ queryKey: ["cli-engines"] });
      toast({ title: `已删除自定义预设「${preset.name}」`, tone: "info", durationMs: 2200 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "删除编组预设失败", tone: "danger", durationMs: 3000 });
    } finally {
      removeBusy(key);
    }
  }

  async function copySnippet(text: string, label: string) {
    try {
      await navigator.clipboard.writeText(text);
      toast({ title: `已复制 ${label}`, tone: "success", durationMs: 2000 });
    } catch {
      toast({ title: "复制失败，请手动选中复制", tone: "danger", durationMs: 2600 });
    }
  }

  return (
    <div className="cli-settings-stack">
      <div className="settings-card">
        <div className="settings-card-header">
          <div className="settings-card-title-group">
            <h3>外部官方 CLI 引擎</h3>
            <Badge tone="info">原生子进程 · 合规官方登录</Badge>
          </div>
          <div className="settings-card-actions">
            <Button variant="secondary" size="sm" onClick={() => setCockpitOpen(true)}>
              驾驶舱 / 暖池 ({warmPool.data?.totalCount ?? 0})
            </Button>
            <Button variant="secondary" size="sm" onClick={() => setCustomOpen(v => !v)}>
              {customOpen ? "收起自定义表单" : "接入自定义 CLI"}
            </Button>
            <Button variant="ghost" size="sm" icon="reload" disabled={isBusy("refresh")} onClick={() => void refreshAll()}>
              重新自检
            </Button>
          </div>
        </div>
        <p className="cli-muted">
          Modot 直接以子进程托管本机已安装的 12 款官方/开源 CLI（AGY / Codex / WorkBuddy / Grok / Claude Code / Cursor / Gemini / GitHub Copilot / Kimi / Qwen / OpenCode / Qoder），按各家模型真实规则适配推理强度，并将 Modot 独门能力通过 Local MCP 注入；账号登录态完全由官方 CLI 自行管理，绝不接触、复制或代理任何订阅凭据。
        </p>

        {query.isError && <InlineAlert tone="danger" title="无法读取外部 CLI 引擎状态，请点击重新自检。" />}

        {customOpen && (
          <div className="cli-custom-form">
            <div className="cli-custom-grid">
              <label>
                <span>引擎 ID</span>
                <input placeholder="如 claude / aider" value={customDraft.id} onChange={e => setCustomDraft(d => ({ ...d, id: e.target.value }))} />
              </label>
              <label>
                <span>展示名称</span>
                <input placeholder="如 Claude Code CLI" value={customDraft.name} onChange={e => setCustomDraft(d => ({ ...d, name: e.target.value }))} />
              </label>
              <label className="cli-custom-wide">
                <span>可执行文件路径</span>
                <input
                  placeholder={typeof navigator !== "undefined" && navigator.platform.startsWith("Mac") ? "如 /opt/homebrew/bin/codex" : "如 C:\\Users\\...\\cli.exe"}
                  value={customDraft.executablePath}
                  onChange={e => setCustomDraft(d => ({ ...d, executablePath: e.target.value }))}
                />
              </label>
              <label>
                <span>Prompt 参数</span>
                <input value={customDraft.promptFlag} onChange={e => setCustomDraft(d => ({ ...d, promptFlag: e.target.value }))} />
              </label>
              <label>
                <span>Model 参数</span>
                <input value={customDraft.modelFlag} onChange={e => setCustomDraft(d => ({ ...d, modelFlag: e.target.value }))} />
              </label>
            </div>
            <div className="cli-custom-actions">
              <Button variant="primary" size="sm" disabled={isBusy("custom")} onClick={() => void handleAddCustomEngine()}>
                保存自定义 CLI
              </Button>
            </div>
          </div>
        )}

        {(() => {
          const allEngines = sortCliEnginesForDisplay(data?.engines || []);
          const installedCount = allEngines.filter(e => e.installed).length;
          const uninstalledCount = allEngines.length - installedCount;
          const effectiveFilter = engineFilter === "auto"
            ? (installedCount > 0 ? "installed" : "all")
            : engineFilter;
          const q = engineSearch.trim().toLocaleLowerCase();
          const filteredEngines = allEngines.filter(eng => {
            if (!q) {
              if (effectiveFilter === "installed" && !eng.installed) return false;
              if (effectiveFilter === "uninstalled" && eng.installed) return false;
            }
            if (!q) return true;
            return `${eng.name} ${eng.shortBadge || ""} ${eng.id} ${eng.defaultModel || ""} ${eng.executablePath || ""}`
              .toLocaleLowerCase()
              .includes(q);
          });
          const uninstalledPreviewNames = allEngines
            .filter(e => !e.installed)
            .slice(0, 4)
            .map(e => e.shortBadge || e.id)
            .join("、");
          return (
            <>
              <div className="cli-filter-toolbar">
                <div className="cli-filter-tabs" role="tablist" aria-label="按安装状态筛选外部 CLI">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={effectiveFilter === "installed"}
                    onClick={() => setEngineFilter("installed")}
                  >
                    已安装 ({installedCount})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={effectiveFilter === "uninstalled"}
                    onClick={() => setEngineFilter("uninstalled")}
                  >
                    未安装 ({uninstalledCount})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={effectiveFilter === "all"}
                    onClick={() => setEngineFilter("all")}
                  >
                    全部 ({allEngines.length})
                  </button>
                </div>
                <input
                  type="search"
                  className="cli-filter-search"
                  aria-label="搜索外部 CLI"
                  placeholder="搜索 CLI 名称、ID 或模型…"
                  value={engineSearch}
                  onChange={e => setEngineSearch(e.target.value)}
                />
              </div>

              <div className="cli-engine-cards" data-layout={!q && effectiveFilter === "uninstalled" ? "grid" : "list"}>
                {filteredEngines.length === 0 ? (
                  <p className="cli-muted">
                    {q ? "没有匹配的外部 CLI 引擎。" : effectiveFilter === "installed" ? "当前尚未检测到已安装的外部 CLI，可切换到「未安装」查看安装方式或指定路径。" : "当前分类下暂无 CLI 引擎。"}
                  </p>
                ) : filteredEngines.map(rawEng => {
                  const qState = quotaStateByEngine.get(rawEng.id);
                  const mergedQuota = qState?.quota ?? rawEng.quota;
                  const eng = mergedQuota ? { ...rawEng, quota: mergedQuota } : rawEng;
                  const pathDraft = pathDrafts[eng.id] ?? eng.configuredPath ?? "";
                  const isBuiltIn = eng.builtin !== false;
                  const effortMeta = resolveCliModelEffortMeta(eng, eng.defaultModel);
                  const showQuotaLoading = engineSupportsQuota(eng) && Boolean(qState?.loading) && !eng.quota;
                  const pathMissing = eng.installed && !eng.inProcessPath && !eng.inUserPath;
                  const advancedOpen = !!expandedAdvanced[eng.id] || (eng.installed && pathMissing);
                  return (
                    <article key={eng.id} className="cli-engine-card" data-installed={eng.installed ? "true" : "false"} data-compact={!eng.installed && !advancedOpen ? "true" : undefined}>
                      <div className="cli-engine-card-head">
                        <div className="cli-engine-title">
                          <span className="cli-engine-pill" data-engine={eng.id}>{eng.shortBadge || eng.id}</span>
                          <strong>{eng.name}</strong>
                          {eng.version && <small className="cli-version">{eng.version}</small>}
                        </div>
                        <div className="cli-engine-badges">
                          {eng.installed && eng.authStatus && (
                            <Badge tone={eng.authStatus.authenticated ? "success" : "warning"}>
                              {eng.authStatus.authenticated ? "已登录" : "未登录"}
                            </Badge>
                          )}
                          {eng.installed && !eng.authStatus && (
                            <Badge tone="info">可直接对话</Badge>
                          )}
                          {eng.installed ? (
                            !eng.inProcessPath && !eng.inUserPath ? (
                              <Badge tone="warning">未进 PATH</Badge>
                            ) : eng.authStatus?.authenticated === false ? null : (
                              <Badge tone="success">已就绪</Badge>
                            )
                          ) : (
                            <Badge tone="neutral">未安装</Badge>
                          )}
                          {isBuiltIn && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => setExpandedAdvanced(prev => ({ ...prev, [eng.id]: !prev[eng.id] }))}
                            >
                              {advancedOpen ? "收起路径" : eng.installed ? (eng.authStatus?.authenticated === false ? "路径" : "路径/退出") : "配置路径"}
                            </Button>
                          )}
                        </div>
                      </div>

                      {eng.installed ? (
                        <div className="cli-engine-meta-inline">
                          {eng.authStatus?.detail ? (
                            <span className="cli-auth-detail" data-authenticated={eng.authStatus.authenticated ? "true" : "false"}>
                              {eng.authStatus.detail}
                            </span>
                          ) : eng.id === "workbuddy" ? (
                            <span className="cli-muted">支持 Modot 静默直连；若首次使用或提示 401，点「登录 / 切号」在终端执行 /login</span>
                          ) : null}
                          <span className="cli-engine-path" title={eng.executablePath}>
                            {eng.executablePath}
                          </span>
                        </div>
                      ) : (
                        <p className="cli-muted">{eng.installHint || "请安装官方 CLI 或点击右上角「配置路径」手动指定可执行文件。"}</p>
                      )}

                      {eng.installed && isBuiltIn && (
                        <div className="cli-engine-controls-bar">
                          <div className="cli-engine-row">
                            <label className="cli-inline-field">
                              <span>默认模型</span>
                              <select
                                value={eng.defaultModel}
                                onChange={e => {
                                  const nextModel = e.target.value;
                                  const nextMeta = resolveCliModelEffortMeta(eng, nextModel);
                                  const keepEffort = !nextMeta.embedded && eng.defaultEffort && nextMeta.efforts.includes(eng.defaultEffort)
                                    ? eng.defaultEffort
                                    : "";
                                  const patch: Record<string, unknown> = { defaultModel: nextModel };
                                  if (keepEffort !== eng.defaultEffort) patch.defaultEffort = keepEffort;
                                  void updateEnginePatch(eng.id, patch, `已保存 ${eng.name} 默认模型`);
                                }}
                              >
                                {(eng.models || []).map(m => (
                                  <option key={m.id || "__default"} value={m.id}>{m.label}</option>
                                ))}
                              </select>
                            </label>
                            {effortMeta.supported ? (
                              <label className="cli-inline-field cli-effort-field">
                                <span>推理强度</span>
                                {effortMeta.embedded ? (
                                  <select
                                    value={effortMeta.embeddedEffort}
                                    onChange={e => {
                                      const nextSlug = effortMeta.tierMap[e.target.value];
                                      if (nextSlug) {
                                        void updateEnginePatch(
                                          eng.id,
                                          { defaultModel: nextSlug, defaultEffort: "" },
                                          `已切换 ${eng.name} 思考档为 ${e.target.value}`,
                                        );
                                      }
                                    }}
                                  >
                                    {effortMeta.efforts.map(ef => (
                                      <option key={ef} value={ef}>{ef}</option>
                                    ))}
                                  </select>
                                ) : (
                                  <select
                                    value={effortMeta.efforts.includes(eng.defaultEffort) ? eng.defaultEffort : ""}
                                    onChange={e => void updateEnginePatch(eng.id, { defaultEffort: e.target.value }, `已保存 ${eng.name} 推理强度`)}
                                  >
                                    <option value="">
                                      {effortMeta.defaultEffort ? `跟随默认（${effortMeta.defaultEffort}）` : "跟随默认"}
                                    </option>
                                    {effortMeta.efforts.map(ef => (
                                      <option key={ef} value={ef} title={effortMeta.descriptions[ef] || ""}>
                                        {ef}
                                      </option>
                                    ))}
                                  </select>
                                )}
                              </label>
                            ) : effortMeta.hint ? (
                              <span className="cli-effort-inline-note">{effortMeta.hint}</span>
                            ) : null}
                          </div>

                          <div className="cli-engine-actions">
                            <Button
                              variant="secondary"
                              size="sm"
                              disabled={isBusyPrefix(`auth:${eng.id}`)}
                              onClick={() => void handleAuth(eng, "login")}
                            >
                              {eng.authStatus?.authenticated === true
                                ? "切号"
                                : eng.authStatus?.authenticated === false
                                  ? "官方登录"
                                  : "登录 / 切号"}
                            </Button>
                            {engineSupportsQuota(eng) && (
                              <Button
                                variant="ghost"
                                size="sm"
                                disabled={isBusy(`quota:${eng.id}`)}
                                onClick={() => void handleProbeQuota(eng)}
                              >
                                {isBusy(`quota:${eng.id}`) ? "刷新中…" : "刷新余量"}
                              </Button>
                            )}
                            {eng.supportsLocalSessions && (
                              <Button
                                variant="secondary"
                                size="sm"
                                onClick={() => setAttachTarget({ id: eng.id, name: eng.name })}
                              >
                                挂接会话{eng.localSessionsCount > 0 ? ` (${eng.localSessionsCount})` : ""}
                              </Button>
                            )}
                          </div>
                        </div>
                      )}

                      {advancedOpen && isBuiltIn && (
                        <div className="cli-engine-advanced-drawer">
                          <div className="cli-engine-row">
                            <label className="cli-inline-field cli-grow">
                              <span>自定义路径（留空自动探测）</span>
                              <input
                                value={pathDraft}
                                placeholder={eng.executablePath || "可粘贴可执行文件绝对路径…"}
                                onChange={e => setPathDrafts(prev => ({ ...prev, [eng.id]: e.target.value }))}
                              />
                            </label>
                            <Button
                              variant="secondary"
                              size="sm"
                              disabled={isBusy(`save:${eng.id}`)}
                              onClick={() => void updateEnginePatch(eng.id, { executablePath: pathDraft.trim() }, `已更新 ${eng.name} 路径`)}
                            >
                              保存路径
                            </Button>
                            {eng.installed && eng.executableDir && (
                              <Button
                                variant={eng.inUserPath ? "ghost" : "secondary"}
                                size="sm"
                                disabled={isBusy(`path:${eng.id}`)}
                                onClick={() => void handleTogglePath(eng)}
                              >
                                {eng.inUserPath ? "移出用户 PATH" : "写入用户 PATH"}
                              </Button>
                            )}
                            {eng.installed && eng.authStatus?.authenticated !== false && (
                              <Button
                                variant="ghost"
                                size="sm"
                                disabled={isBusyPrefix(`auth:${eng.id}`)}
                                onClick={() => void handleAuth(eng, "logout")}
                              >
                                官方退出
                              </Button>
                            )}
                          </div>
                        </div>
                      )}

                      {(eng.quota || showQuotaLoading) && (
                        <CliQuotaCard quota={eng.quota} loading={showQuotaLoading} />
                      )}
                    </article>
                  );
                })}
              </div>

              {!q && effectiveFilter === "installed" && uninstalledCount > 0 && (
                <div className="cli-more-uninstalled-banner">
                  <span>
                    还有 {uninstalledCount} 个内置官方 CLI 未安装（{uninstalledPreviewNames}{uninstalledCount > 4 ? " 等" : ""}）
                  </span>
                  <Button variant="ghost" size="sm" onClick={() => setEngineFilter("uninstalled")}>
                    查看未安装 CLI
                  </Button>
                </div>
              )}
            </>
          );
        })()}
      </div>

      <div className="settings-card">
        <div className="settings-card-header">
          <div className="settings-card-title-group">
            <h3>团队分工与调度参考（CLI 与模型 API）</h3>
            <Badge tone={rolesDirty ? "warning" : "info"}>
              {rolesDirty ? "有未保存修改" : "自动注入总控派单参考"}
            </Badge>
          </div>
          <div className="settings-card-actions">
            <Button
              variant="primary"
              size="sm"
              disabled={isBusy("save:roles") || !rolesDirty}
              onClick={() => void handleSaveRoleRouting()}
            >
              {isBusy("save:roles") ? "保存中…" : "保存分工配置"}
            </Button>
          </div>
        </div>
        <p className="cli-muted">
          为各外部 CLI 与内置模型 API 设定成本档位和擅长岗位（例如总控架构、美术/前端、后端脚本、测试排错、低成本杂活）。总控父会话调度员工时会自动读取这份分工表，避免用昂贵主力模型去跑低级任务。
        </p>
        {(data?.rosterPresets?.length ?? 0) > 0 && (
          <div className="cli-preset-bar">
            <div className="cli-preset-chips">
              {(data?.rosterPresets || []).map(preset => {
                const isActive = data?.activeRosterPresetId === preset.id;
                return (
                  <div key={preset.id} className="cli-preset-chip" data-active={isActive ? "true" : "false"} title={preset.description || preset.name}>
                    <button
                      type="button"
                      className="cli-preset-apply"
                      disabled={isBusy(`preset:apply:${preset.id}`)}
                      onClick={() => void handleApplyPreset(preset)}
                    >
                      <span>{preset.name}</span>
                      {isActive && <small>当前</small>}
                    </button>
                    {!preset.builtin && (
                      <button
                        type="button"
                        className="cli-preset-del"
                        aria-label={`删除预设 ${preset.name}`}
                        disabled={isBusy(`preset:del:${preset.id}`)}
                        onClick={() => void handleDeletePreset(preset)}
                      >
                        ×
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
            <div className="cli-preset-save-row">
              <input
                className="cli-preset-input"
                maxLength={40}
                placeholder="把当前分工保存为新预设（如：游戏开发团队）…"
                value={presetNameDraft}
                onChange={e => setPresetNameDraft(e.target.value)}
              />
              <Button
                variant="secondary"
                size="sm"
                disabled={!presetNameDraft.trim() || isBusy("preset:save")}
                onClick={() => void handleSaveNewPreset()}
              >
                存为预设
              </Button>
            </div>
          </div>
        )}
        <div className="cli-roster-list">
          {(() => {
            const sortedRosterClis = sortCliEnginesForDisplay(data?.engines || []);
            const visibleRosterClis = showAllRosterCli
              ? sortedRosterClis
              : sortedRosterClis.filter(eng => {
                  const d = cliRoleDrafts[eng.id];
                  return eng.installed || !!(d?.roleNote?.trim() || d?.costTier);
                });
            const hiddenUninstalledCount = sortedRosterClis.length - visibleRosterClis.length;
            return (
              <>
                {visibleRosterClis.map(eng => {
                  const draft = cliRoleDrafts[eng.id] ?? { roleNote: eng.roleNote || "", costTier: eng.costTier || "" };
                  return (
                    <div key={`cli:${eng.id}`} className="cli-roster-row">
                      <div className="cli-roster-head">
                        <div className="cli-roster-ident">
                          <span className="cli-engine-pill" data-engine={eng.id}>{eng.shortBadge || eng.id}</span>
                          <strong>{eng.name}</strong>
                          {!eng.installed && <Badge tone="neutral">未安装</Badge>}
                        </div>
                        <select
                          className="cli-roster-tier"
                          aria-label={`${eng.name} 成本档位`}
                          value={draft.costTier}
                          onChange={e => {
                            const val = e.target.value as RoleDraft["costTier"];
                            setCliRoleDrafts(prev => ({ ...prev, [eng.id]: { ...draft, costTier: val } }));
                            setRolesDirty(true);
                          }}
                        >
                          <option value="">成本：未设定</option>
                          <option value="low">低成本（杂活/批处理）</option>
                          <option value="medium">中等（常规主力）</option>
                          <option value="high">高成本（架构/攻关）</option>
                        </select>
                      </div>
                      <input
                        className="cli-roster-input"
                        value={draft.roleNote}
                        maxLength={240}
                        placeholder={`描述 ${eng.name} 擅长什么（如：总控架构、复杂调试、前端 UI 审美）…`}
                        onChange={e => {
                          const val = e.target.value;
                          setCliRoleDrafts(prev => ({ ...prev, [eng.id]: { ...draft, roleNote: val } }));
                          setRolesDirty(true);
                        }}
                      />
                      <div className="cli-roster-tags">
                        {ROLE_PRESET_TAGS.map(tag => (
                          <button
                            key={tag}
                            type="button"
                            className="cli-roster-tag"
                            onClick={() => {
                              setCliRoleDrafts(prev => ({
                                ...prev,
                                [eng.id]: { ...draft, roleNote: appendRoleTag(draft.roleNote, tag) },
                              }));
                              setRolesDirty(true);
                            }}
                          >
                            + {tag}
                          </button>
                        ))}
                      </div>
                    </div>
                  );
                })}
                {(hiddenUninstalledCount > 0 || showAllRosterCli) && sortedRosterClis.some(e => !e.installed) && (
                  <div className="cli-roster-toggle-row">
                    <Button variant="ghost" size="sm" onClick={() => setShowAllRosterCli(v => !v)}>
                      {showAllRosterCli ? "收起未安装 CLI 的分工条目" : `展开其余 ${hiddenUninstalledCount} 个未安装 CLI`}
                    </Button>
                  </div>
                )}
              </>
            );
          })()}
          {(data?.apiProfiles || []).map(prof => {
            const draft = apiRoleDrafts[prof.id] ?? { roleNote: prof.roleNote || "", costTier: prof.costTier || "" };
            return (
              <div key={`api:${prof.id}`} className="cli-roster-row">
                <div className="cli-roster-head">
                  <div className="cli-roster-ident">
                    <span className="cli-engine-pill" data-engine="api">API</span>
                    <strong>{prof.name}</strong>
                    {prof.model && prof.model !== prof.name && <small className="cli-version">{prof.model}</small>}
                    {prof.isMain && <Badge tone="accent">默认主模型</Badge>}
                  </div>
                  <select
                    className="cli-roster-tier"
                    aria-label={`${prof.name} 成本档位`}
                    value={draft.costTier}
                    onChange={e => {
                      const val = e.target.value as RoleDraft["costTier"];
                      setApiRoleDrafts(prev => ({ ...prev, [prof.id]: { ...draft, costTier: val } }));
                      setRolesDirty(true);
                    }}
                  >
                    <option value="">成本：未设定</option>
                    <option value="low">低成本（杂活/批处理）</option>
                    <option value="medium">中等（常规主力）</option>
                    <option value="high">高成本（架构/攻关）</option>
                  </select>
                </div>
                <input
                  className="cli-roster-input"
                  value={draft.roleNote}
                  maxLength={240}
                  placeholder={`描述 ${prof.name} 擅长什么（如：便宜快速，适合写文档、生成素材脚本、低级杂活）…`}
                  onChange={e => {
                    const val = e.target.value;
                    setApiRoleDrafts(prev => ({ ...prev, [prof.id]: { ...draft, roleNote: val } }));
                    setRolesDirty(true);
                  }}
                />
                <div className="cli-roster-tags">
                  {ROLE_PRESET_TAGS.map(tag => (
                    <button
                      key={tag}
                      type="button"
                      className="cli-roster-tag"
                      onClick={() => {
                        setApiRoleDrafts(prev => ({
                          ...prev,
                          [prof.id]: { ...draft, roleNote: appendRoleTag(draft.roleNote, tag) },
                        }));
                        setRolesDirty(true);
                      }}
                    >
                      + {tag}
                    </button>
                  ))}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      <div className="settings-card">
        <div className="settings-card-header">
          <div className="settings-card-title-group">
            <h3>Modot Local MCP 能力桥</h3>
            <Badge tone="accent">统一透传 Modot 独门能力</Badge>
          </div>
        </div>
        <p className="cli-muted">
          勾选的能力组会在各内置外部 CLI 运行时自动挂载为本地 MCP 工具，同时复用 Modot 的权限、审批、OAuth 插件凭据与防套娃护栏（max_depth=1）。
        </p>
        <div className="cli-mcp-groups">
          {(data?.mcpGroups || []).map(group => (
            <label key={group.id} className="cli-mcp-group-item">
              <input
                type="checkbox"
                checked={group.enabled}
                disabled={isBusy(`mcp:${group.id}`)}
                onChange={e => void handleToggleMcpGroup(group.id, e.currentTarget.checked)}
              />
              <span>
                <strong>{group.label}</strong>
                <small>{group.description}</small>
              </span>
            </label>
          ))}
        </div>
      </div>

      <div className="settings-card">
        <div className="settings-card-header">
          <div className="settings-card-title-group">
            <h3>外部终端直连 Modot MCP（可选）</h3>
            <Badge tone={data?.externalMcp?.enabled ? "success" : "neutral"}>
              {data?.externalMcp?.enabled ? "已开启" : "已关闭"}
            </Badge>
          </div>
          <div className="settings-card-actions">
            {data?.externalMcp?.enabled && (
              <Button
                variant="ghost"
                size="sm"
                disabled={isBusy("extmcp")}
                onClick={() => void handleExternalMcpPatch({ rotateToken: true }, "已轮换外部终端 MCP 令牌")}
              >
                轮换令牌
              </Button>
            )}
            <Button
              variant={data?.externalMcp?.enabled ? "secondary" : "primary"}
              size="sm"
              disabled={isBusy("extmcp")}
              onClick={() => void handleExternalMcpPatch(
                { enabled: !data?.externalMcp?.enabled },
                data?.externalMcp?.enabled ? "已关闭外部终端 MCP 接入" : "已开启外部终端 MCP 接入",
              )}
            >
              {data?.externalMcp?.enabled ? "关闭外部接入" : "开启外部接入"}
            </Button>
          </div>
        </div>
        <p className="cli-muted">
          开启后，即使你在独立 PowerShell 里直接运行 Codex 或 AGY，也能把 Modot 当成 MCP Server 挂载并调用桌面操控、记忆树与已装插件。
        </p>
        {data?.externalMcp?.enabled && (
          <div className="cli-snippets">
            <div className="cli-snippet-block">
              <div className="cli-snippet-head">
                <strong>Codex CLI 一键挂载命令</strong>
                <Button variant="ghost" size="sm" icon="copy" onClick={() => void copySnippet(data.externalMcp.codexAddCommand, "Codex 挂载命令")}>复制</Button>
              </div>
              <pre><code>{data.externalMcp.codexAddCommand}</code></pre>
            </div>
            <div className="cli-snippet-block">
              <div className="cli-snippet-head">
                <strong>AGY CLI 一键挂载命令</strong>
                <Button variant="ghost" size="sm" icon="copy" onClick={() => void copySnippet(data.externalMcp.agyAddCommand, "AGY 挂载命令")}>复制</Button>
              </div>
              <pre><code>{data.externalMcp.agyAddCommand}</code></pre>
            </div>
            <details className="cli-snippet-details">
              <summary>
                <UiIcon name="chevron-right" size="sm" />
                <span>通用 mcpServers JSON 配置</span>
              </summary>
              <div className="cli-snippet-block">
                <div className="cli-snippet-head">
                  <strong>mcp.json</strong>
                  <Button variant="ghost" size="sm" icon="copy" onClick={() => void copySnippet(data.externalMcp.mcpJson, "MCP JSON")}>复制</Button>
                </div>
                <pre><code>{data.externalMcp.mcpJson}</code></pre>
              </div>
            </details>
          </div>
        )}
      </div>

      <LocalSessionsAttachDialog
        open={!!attachTarget}
        engineId={attachTarget?.id || ""}
        engineName={attachTarget?.name || ""}
        onClose={() => setAttachTarget(null)}
        onAttached={onSelectConversation}
      />
      <TeamCockpitDialog
        open={cockpitOpen}
        initialTab="warm"
        onClose={() => setCockpitOpen(false)}
        onSelectConversation={onSelectConversation}
      />
    </div>
  );
}
