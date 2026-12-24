// 多引擎总控驾驶舱与常驻暖池可观测面板（KPI 总览 + 引擎编组矩阵 + 团队/活跃会话实时看板 + 安全降温监控）。
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Badge, Button, InlineAlert, UiDialog, useToast } from "./ui";
import {
  applyRosterPreset,
  releaseWarmPool,
  useTeamCockpit,
  type CockpitEngineOverview,
  type TeamCockpitNode,
  type WarmPoolSession,
} from "./cliEnginesApi";
import "./cli-engines-settings.css";

function stateBadge(state: TeamCockpitNode["state"]): { label: string; tone: "success" | "warning" | "danger" | "neutral" | "info" } {
  switch (state) {
    case "running":
      return { label: "运行中", tone: "success" };
    case "attention":
      return { label: "待处理", tone: "warning" };
    case "failed":
      return { label: "失败", tone: "danger" };
    case "completed":
      return { label: "已完成", tone: "neutral" };
    default:
      return { label: "空闲", tone: "neutral" };
  }
}

function engineShort(engine: string, kind: string): string {
  const e = (engine || "").toLowerCase();
  if (kind === "api" || !e || e === "modot") return "API";
  const labels: Record<string, string> = {
    agy: "AGY",
    codex: "Codex",
    workbuddy: "WorkBuddy",
    grok: "Grok",
    claude: "Claude",
    cursor: "Cursor",
    gemini: "Gemini",
    copilot: "Copilot",
    kimi: "Kimi",
    qwen: "Qwen",
    opencode: "OpenCode",
    qoder: "Qoder",
  };
  return labels[e] || engine;
}

function costTierLabel(tier: CockpitEngineOverview["costTier"]): { text: string; tone: "success" | "info" | "warning" | "neutral" } {
  if (tier === "low") return { text: "低成本", tone: "success" };
  if (tier === "medium") return { text: "中等", tone: "info" };
  if (tier === "high") return { text: "高成本", tone: "warning" };
  return { text: "未设档位", tone: "neutral" };
}

function formatIdleSec(sec: number): string {
  const s = Math.max(0, Math.round(sec || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return r > 0 ? `${m}m ${r}s` : `${m}m`;
}

export function TeamCockpitDialog({
  open,
  initialTab = "teams",
  onClose,
  onSelectConversation,
}: {
  open: boolean;
  initialTab?: "teams" | "warm";
  onClose: () => void;
  onSelectConversation?: (conversationId: string) => void;
}) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [tab, setTab] = useState<"teams" | "warm">(initialTab);
  const [showUninstalledMatrix, setShowUninstalledMatrix] = useState(false);
  const [busyKey, setBusyKey] = useState("");
  const cockpit = useTeamCockpit(open);

  useEffect(() => {
    if (open) setTab(initialTab);
  }, [open, initialTab]);

  const data = cockpit.data;
  const teams = data?.teams ?? [];
  const activeSessions = data?.activeSessions ?? [];
  const engineOverview = data?.engineOverview ?? [];
  const presets = data?.rosterPresets ?? [];
  const warm = data?.warmPool;
  const warmSessions = warm?.sessions ?? [];
  const warmBusy = warm?.busyCount ?? warmSessions.filter(s => s.busy).length;
  const warmIdle = warm?.idleCount ?? Math.max(0, (warm?.totalCount ?? 0) - warmBusy);
  const totals = data?.totals;

  async function handleSafeRelease(
    payload: { conversationId?: string; engineId?: string; idleOnly?: boolean; force?: boolean },
    key: string,
  ) {
    setBusyKey(key);
    try {
      const next = await releaseWarmPool({ ...payload, force: false });
      await queryClient.invalidateQueries({ queryKey: ["cli-engines", "warm-pool"] });
      await queryClient.invalidateQueries({ queryKey: ["cli-engines", "team-cockpit"] });
      toast({
        title: next.notice || `已安全回收 ${next.released ?? 0} 个空闲暖进程`,
        tone: (next.released ?? 0) > 0 ? "success" : "info",
        durationMs: 3000,
      });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "回收暖进程失败", tone: "danger", durationMs: 3200 });
    } finally {
      setBusyKey("");
    }
  }

  async function handleSwitchPreset(presetId: string) {
    if (!presetId) return;
    setBusyKey(`preset:${presetId}`);
    try {
      const next = await applyRosterPreset(presetId);
      queryClient.setQueryData(["cli-engines"], next);
      await queryClient.invalidateQueries({ queryKey: ["cli-engines", "team-cockpit"] });
      const chosen = presets.find(p => p.id === presetId);
      toast({ title: `已切换团队编组「${chosen?.name || presetId}」`, tone: "success", durationMs: 2400 });
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "切换编组失败", tone: "danger", durationMs: 3200 });
    } finally {
      setBusyKey("");
    }
  }

  function jumpTo(cid: string) {
    onClose();
    onSelectConversation?.(cid);
  }

  return (
    <UiDialog
      open={open}
      size="lg"
      title="多引擎总控驾驶舱与暖池监控"
      onClose={onClose}
      footer={
        <>
          <Button variant="secondary" size="sm" onClick={() => void cockpit.refetch()} disabled={cockpit.isFetching}>
            {cockpit.isFetching ? "刷新中…" : "刷新状态"}
          </Button>
          <Button variant="primary" size="sm" onClick={onClose}>
            完成
          </Button>
        </>
      }
    >
      <div className="cockpit-root">
        {/* 顶部 4 格 KPI 概览带 */}
        <div className="cockpit-kpi-grid">
          <div className="cockpit-kpi-card">
            <span className="cockpit-kpi-label">外部 CLI 引擎</span>
            <strong className="cockpit-kpi-value">
              {totals?.installedEngines ?? engineOverview.filter(e => e.installed).length}
              <small> / {totals?.totalEngines ?? (engineOverview.length || 4)} 就绪</small>
            </strong>
            <span className="cockpit-kpi-sub">
              {engineOverview.filter(e => e.installed).map(e => e.shortBadge).join(" · ") || "检测中…"}
            </span>
          </div>
          <div className="cockpit-kpi-card">
            <span className="cockpit-kpi-label">实时执行</span>
            <strong className="cockpit-kpi-value">
              {totals?.runningSessions ?? activeSessions.filter(s => s.state === "running").length}
              <small> 运行中</small>
            </strong>
            <span className="cockpit-kpi-sub">
              {teams.length > 0 ? `${teams.length} 个总控树 · ${totals?.totalWorkers ?? 0} 名员工` : `共 ${totals?.activeSessionCount ?? activeSessions.length} 条活跃会话`}
            </span>
          </div>
          <div className="cockpit-kpi-card">
            <span className="cockpit-kpi-label">常驻暖池资源</span>
            <strong className="cockpit-kpi-value">
              {Math.round(warm?.totalRamMb ?? 0)}
              <small> MB ({warm?.totalCount ?? 0}/{warm?.maxTotal ?? 9})</small>
            </strong>
            <span className="cockpit-kpi-sub">
              执行中 {warmBusy}（受保护）· 空闲 {warmIdle}
            </span>
          </div>
          <div className="cockpit-kpi-card">
            <span className="cockpit-kpi-label">团队编组预设</span>
            <select
              className="cockpit-preset-select"
              aria-label="切换团队编组预设"
              disabled={!!busyKey || presets.length === 0}
              value={data?.activeRosterPresetId || ""}
              onChange={e => void handleSwitchPreset(e.target.value)}
            >
              <option value="">自定义分工</option>
              {presets.map(p => (
                <option key={p.id} value={p.id}>{p.name}</option>
              ))}
            </select>
            <span className="cockpit-kpi-sub">总控派单自动读取分工参考</span>
          </div>
        </div>

        {/* 视图切换 + 安全降温操作栏 */}
        <div className="cockpit-topbar">
          <div className="cockpit-tabs" role="tablist" aria-label="驾驶舱视图">
            <button
              type="button"
              role="tab"
              aria-selected={tab === "teams"}
              className="cockpit-tab"
              data-active={tab === "teams" ? "true" : "false"}
              onClick={() => setTab("teams")}
            >
              总控全局 ({activeSessions.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "warm"}
              className="cockpit-tab"
              data-active={tab === "warm" ? "true" : "false"}
              onClick={() => setTab("warm")}
            >
              常驻暖池 ({warm?.totalCount ?? 0}/{warm?.maxTotal ?? 9})
            </button>
          </div>
          <div className="cockpit-top-actions">
            <Button
              variant="secondary"
              size="sm"
              disabled={!!busyKey || warmIdle === 0}
              title={
                warmIdle > 0
                  ? `安全降温：仅回收 ${warmIdle} 个空闲暖进程，绝不打断正在运行的任务`
                  : warmBusy > 0
                    ? `当前 ${warmBusy} 个暖进程均在执行中，已自动保护（不会误杀）`
                    : "当前没有可回收的空闲暖进程"
              }
              onClick={() => void handleSafeRelease({ idleOnly: true, force: false }, "release:idle")}
            >
              {warmIdle > 0 ? `安全降温（回收 ${warmIdle} 个空闲）` : warmBusy > 0 ? `运行中受保护 (${warmBusy})` : "暖池已清空"}
            </Button>
          </div>
        </div>

        {cockpit.error && (
          <InlineAlert tone="danger" title="读取驾驶舱状态失败" description={cockpit.error instanceof Error ? cockpit.error.message : String(cockpit.error)} />
        )}

        {tab === "teams" ? (
          <div className="cockpit-overview-stack">
            {/* 区块 A：多引擎团队委派树（存在时置顶） */}
            {teams.length > 0 && (
              <div className="cockpit-section">
                <div className="cockpit-section-head">
                  <h4>多引擎团队委派树</h4>
                  <small>{teams.length} 个总控 · {totals?.totalWorkers ?? 0} 名派生员工</small>
                </div>
                <div className="cockpit-team-list">
                  {teams.map(group => {
                    const ctrl = group.controller;
                    const ctrlBadge = stateBadge(ctrl.state);
                    return (
                      <section key={ctrl.id} className="cockpit-team-card">
                        <header className="cockpit-team-head">
                          <div className="cockpit-team-title-wrap">
                            <span className="cockpit-status-dot" data-state={ctrl.state} aria-hidden="true" />
                            <span className="cli-engine-pill" data-engine={ctrl.engine || "api"}>
                              {engineShort(ctrl.engine, ctrl.engineKind)}
                            </span>
                            <strong className="cockpit-team-title" title={ctrl.title}>{ctrl.title}</strong>
                            <Badge tone={ctrlBadge.tone}>{ctrlBadge.label}</Badge>
                          </div>
                          <div className="cockpit-team-meta">
                            <span>{group.summary.total} 员工</span>
                            {group.summary.running > 0 && <Badge tone="success">{group.summary.running} 运行中</Badge>}
                            {(group.summary.totalAdded > 0 || group.summary.totalRemoved > 0) && (
                              <span className="cockpit-diff-pill">
                                <span className="cockpit-diff-add">+{group.summary.totalAdded}</span>
                                <span className="cockpit-diff-del">-{group.summary.totalRemoved}</span>
                              </span>
                            )}
                            {onSelectConversation && (
                              <Button variant="secondary" size="sm" onClick={() => jumpTo(ctrl.id)}>
                                进入总控
                              </Button>
                            )}
                          </div>
                        </header>

                        <div className="cockpit-worker-grid">
                          {group.children.map(child => {
                            const sb = stateBadge(child.state);
                            return (
                              <article key={child.id} className="cockpit-worker-card" data-state={child.state}>
                                <div className="cockpit-worker-top">
                                  <span className="cockpit-status-dot" data-state={child.state} aria-hidden="true" />
                                  <span className="cli-engine-pill" data-engine={child.engine || "api"}>
                                    {engineShort(child.engine, child.engineKind)}
                                  </span>
                                  <span className="cockpit-worker-title" title={child.title}>{child.title}</span>
                                  <Badge tone={sb.tone}>{sb.label}</Badge>
                                </div>
                                <div className="cockpit-worker-sub">
                                  {child.projectName && <span>项目：{child.projectName}</span>}
                                  {child.branch && <span>分支：{child.branch}</span>}
                                  {(child.added > 0 || child.removed > 0) && (
                                    <span className="cockpit-diff-pill">
                                      <span className="cockpit-diff-add">+{child.added}</span>
                                      <span className="cockpit-diff-del">-{child.removed}</span>
                                    </span>
                                  )}
                                  {child.warm?.active && (
                                    <span className="cockpit-warm-chip" data-busy={child.warm.busy ? "true" : "false"}>
                                      暖池 · {Math.round(child.warm.ramMb)} MB · {child.warm.busy ? "执行中" : `${child.warm.turnsServed}轮`}
                                    </span>
                                  )}
                                </div>
                                <div className="cockpit-worker-actions">
                                  {onSelectConversation && (
                                    <Button variant="secondary" size="sm" onClick={() => jumpTo(child.id)}>
                                      打开会话
                                    </Button>
                                  )}
                                  {child.warm?.active && !child.warm.busy && (
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      disabled={busyKey === `rel:${child.id}`}
                                      onClick={() => void handleSafeRelease(
                                        { conversationId: child.id, engineId: child.engine },
                                        `rel:${child.id}`,
                                      )}
                                    >
                                      回收空闲暖池
                                    </Button>
                                  )}
                                </div>
                              </article>
                            );
                          })}
                        </div>
                      </section>
                    );
                  })}
                </div>
              </div>
            )}

            {/* 区块 B：全工作台活跃与最近会话（始终可见，不让单会话用户看到空面板） */}
            <div className="cockpit-section">
              <div className="cockpit-section-head">
                <h4>活跃与最近会话</h4>
                <small>运行中与持有暖池的会话优先置顶</small>
              </div>
              {activeSessions.length === 0 ? (
                <p className="cli-muted">暂无活跃会话，在主界面新建任意 CLI 或 API 会话后将实时出现在这里。</p>
              ) : (
                <div className="cockpit-worker-grid">
                  {activeSessions.slice(0, 8).map(sess => {
                    const sb = stateBadge(sess.state);
                    return (
                      <article key={sess.id} className="cockpit-worker-card" data-state={sess.state}>
                        <div className="cockpit-worker-top">
                          <span className="cockpit-status-dot" data-state={sess.state} aria-hidden="true" />
                          <span className="cli-engine-pill" data-engine={sess.engine || "api"}>
                            {engineShort(sess.engine, sess.engineKind)}
                          </span>
                          <span className="cockpit-worker-title" title={sess.title}>{sess.title}</span>
                          <Badge tone={sb.tone}>{sb.label}</Badge>
                        </div>
                        <div className="cockpit-worker-sub">
                          {sess.projectName && <span>项目：{sess.projectName}</span>}
                          {sess.branch && <span>分支：{sess.branch}</span>}
                          {(sess.added > 0 || sess.removed > 0) && (
                            <span className="cockpit-diff-pill">
                              <span className="cockpit-diff-add">+{sess.added}</span>
                              <span className="cockpit-diff-del">-{sess.removed}</span>
                            </span>
                          )}
                          {sess.warm?.active && (
                            <span className="cockpit-warm-chip" data-busy={sess.warm.busy ? "true" : "false"}>
                              暖池 · {Math.round(sess.warm.ramMb)} MB · {sess.warm.busy ? "执行中" : "待命"}
                            </span>
                          )}
                        </div>
                        <div className="cockpit-worker-actions">
                          {onSelectConversation && (
                            <Button variant="secondary" size="sm" onClick={() => jumpTo(sess.id)}>
                              进入会话
                            </Button>
                          )}
                          {sess.warm?.active && !sess.warm.busy && (
                            <Button
                              variant="ghost"
                              size="sm"
                              disabled={busyKey === `rel:${sess.id}`}
                              onClick={() => void handleSafeRelease(
                                { conversationId: sess.id, engineId: sess.engine },
                                `rel:${sess.id}`,
                              )}
                            >
                              回收暖池
                            </Button>
                          )}
                        </div>
                      </article>
                    );
                  })}
                </div>
              )}
            </div>

            {/* 区块 C：引擎就绪与当前分工矩阵 */}
            {engineOverview.length > 0 && (() => {
              const installedOverview = engineOverview.filter(e => e.installed);
              const uninstalledCount = engineOverview.length - installedOverview.length;
              const shownOverview = showUninstalledMatrix || installedOverview.length === 0
                ? engineOverview
                : installedOverview;
              return (
              <div className="cockpit-section">
                <div className="cockpit-section-head">
                  <h4>已安装引擎与编组分工矩阵</h4>
                  <small>
                    {uninstalledCount > 0 ? (
                      <button
                        type="button"
                        className="cockpit-inline-link"
                        onClick={() => setShowUninstalledMatrix(v => !v)}
                      >
                        {showUninstalledMatrix ? "仅看已安装引擎" : `展开其余 ${uninstalledCount} 个未安装 CLI`}
                      </button>
                    ) : "可在上方下拉框一键切换编组预设"}
                  </small>
                </div>
                <div className="cockpit-engine-matrix">
                  {shownOverview.map(eng => {
                    const tier = costTierLabel(eng.costTier);
                    const pct = eng.warmMax > 0 ? Math.min(100, Math.round((eng.warmCount / eng.warmMax) * 100)) : 0;
                    return (
                      <article key={eng.id} className="cockpit-engine-card" data-installed={eng.installed ? "true" : "false"}>
                        <div className="cockpit-engine-card-head">
                          <span className="cli-engine-pill" data-engine={eng.id}>{eng.shortBadge}</span>
                          <Badge tone={eng.installed ? "success" : "neutral"}>{eng.installed ? "已就绪" : "未安装"}</Badge>
                          <Badge tone={tier.tone}>{tier.text}</Badge>
                        </div>
                        <p className="cockpit-engine-role" title={eng.roleNote || "暂未设定分工说明"}>
                          {eng.roleNote || "尚未设定岗位分工，可在「CLI 与 MCP 设置」填写或上方套用预设"}
                        </p>
                        <div className="cockpit-engine-meter-row">
                          <small>
                            {eng.warmSupported
                              ? `暖池 ${eng.warmCount}/${eng.warmMax} · ${Math.round(eng.warmRamMb)} MB (${eng.warmProtocol})`
                              : "按轮无头模式 (streaming-json)"}
                          </small>
                        </div>
                        {eng.warmSupported && (
                          <div className="cockpit-slot-track" aria-hidden="true">
                            <div className="cockpit-slot-fill" style={{ width: `${pct}%` }} />
                          </div>
                        )}
                      </article>
                    );
                  })}
                </div>
              </div>
              );
            })()}
          </div>
        ) : (
          <div className="cockpit-warm-section">
            <div className="cockpit-warm-summary">
              {Object.values(warm?.engines ?? {}).map(eng => {
                const pct = eng.maxSessions > 0 ? Math.min(100, Math.round((eng.count / eng.maxSessions) * 100)) : 0;
                return (
                  <div key={eng.engineId} className="cockpit-warm-stat">
                    <div className="cockpit-warm-stat-top">
                      <span className="cli-engine-pill" data-engine={eng.engineId}>
                        {engineShort(eng.engineId, "cli")}
                      </span>
                      <strong>{eng.count}/{eng.maxSessions}</strong>
                    </div>
                    <small>{eng.protocol} · {Math.round(eng.totalRamMb)} MB · 忙 {eng.busyCount ?? 0} / 闲 {eng.idleCount ?? 0}</small>
                    <div className="cockpit-slot-track" aria-hidden="true">
                      <div className="cockpit-slot-fill" style={{ width: `${pct}%` }} />
                    </div>
                  </div>
                );
              })}
            </div>
            <p className="cli-muted">
              安全降温机制：仅回收<strong>空闲待命</strong>的常驻暖进程，正在执行任务的会话受自动保护不会被误杀；空闲超过 10 分钟也会自动回收释放内存。
            </p>
            {warmSessions.length === 0 ? (
              <p className="cli-muted">
                当前没有活跃常驻暖进程（AGY / WorkBuddy / Codex / Claude Code 会在首次对话后自动保活）。
              </p>
            ) : (
              <div className="cockpit-warm-list">
                {warmSessions.map((ws: WarmPoolSession) => (
                  <div key={`${ws.engineId}:${ws.conversationId}`} className="cockpit-warm-row" data-busy={ws.busy ? "true" : "false"}>
                    <div className="cockpit-warm-row-main">
                      <span className="cli-engine-pill" data-engine={ws.engineId}>
                        {engineShort(ws.engineId, "cli")}
                      </span>
                      <strong className="cockpit-warm-title" title={ws.title || ws.conversationId}>
                        {ws.title || ws.conversationId}
                      </strong>
                      <Badge tone={ws.busy ? "success" : "neutral"}>{ws.busy ? "执行中 · 受保护" : "空闲待命"}</Badge>
                      <small className="cockpit-warm-meta">
                        {ws.protocol} · PID {ws.pid} · {Math.round(ws.ramMb)} MB · {ws.turnsServed} 轮 · 空闲 {formatIdleSec(ws.idleSec)}
                      </small>
                    </div>
                    <div className="cockpit-warm-row-actions">
                      {onSelectConversation && (
                        <Button variant="secondary" size="sm" onClick={() => jumpTo(ws.conversationId)}>
                          跳转
                        </Button>
                      )}
                      {ws.busy ? (
                        <Button
                          variant="ghost"
                          size="sm"
                          disabled
                          title="该会话正在执行中，为防止误杀已锁定；如需中止请跳转后点会话停止按钮"
                        >
                          执行中
                        </Button>
                      ) : (
                        <Button
                          variant="ghost"
                          size="sm"
                          disabled={busyKey === `ws:${ws.engineId}:${ws.conversationId}`}
                          onClick={() => void handleSafeRelease(
                            { conversationId: ws.conversationId, engineId: ws.engineId },
                            `ws:${ws.engineId}:${ws.conversationId}`,
                          )}
                        >
                          回收
                        </Button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </UiDialog>
  );
}
