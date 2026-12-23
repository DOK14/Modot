// 管理当前会话的版本化交付要求、证据覆盖、发现与人工验收决定。
// 主要引用方包括 `AgentHome.tsx`。
import { useState } from "react";
import { usePanelQuery } from "./PanelVisibility";
import { api, APIError, loadJSON, saveJSON } from "./client";
import { UiIcon } from "./UiIcon";
import type {
  Artifact,
  ConversationScope,
  DeliveryOverview,
  DeliveryTarget,
  DeliveryRequirement,
  EvidencePage,
} from "./generated";

const executionStateLabels: Record<string, string> = {
  completed: "已结束",
  running: "运行中",
  idle: "空闲",
  failed: "异常结束",
  stopped: "已停止",
  cancelled: "已取消",
  unknown: "状态未知",
};

// 由交付状态面板提供要求和证据候选，维护当前要提交的关联选择。
function CoverageEditor({
  row,
  actions,
  disabled,
  onRecord,
}: {
  row: DeliveryRequirement;
  actions: EvidencePage | undefined;
  disabled: boolean;
  onRecord: (fields: Record<string, unknown>) => Promise<void>;
}) {
  const [kind, setKind] = useState("human"),
    [note, setNote] = useState(""),
    [action, setAction] = useState("");
  return (
    <div className="delivery-coverage-form">
      <div className="delivery-inline-row">
        <label className="delivery-field">
          <span>核验方式</span>
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="human">我的人工确认</option>
            <option value="automatic">关联自动检查记录</option>
          </select>
        </label>
        {kind === "automatic" && (
          <label className="delivery-field">
            <span>自动检查动作</span>
            <select
              aria-label="关联检查动作"
              value={action}
              onChange={(e) => setAction(e.target.value)}
            >
              <option value="">选择当前会话检查动作</option>
              {actions?.actions
                .filter((a) => a.tool === "run_project_check")
                .map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.tool} · {a.state} · {a.id.slice(0, 8)}
                  </option>
                ))}
            </select>
          </label>
        )}
      </div>
      <textarea
        aria-label="覆盖依据"
        rows={2}
        placeholder="填写核验说明或检查范围…"
        value={note}
        maxLength={2000}
        onChange={(e) => setNote(e.target.value)}
      />
      <div className="delivery-form-footer">
        <button
          type="button"
          className={!disabled && note.trim() && (kind !== "automatic" || !!action) ? "primary" : undefined}
          disabled={disabled || !note.trim() || (kind === "automatic" && !action)}
          onClick={async () => {
            await onRecord({
              operation: "coverage",
              requirementId: row.id,
              kind,
              note,
              ...(kind === "automatic" ? { actionId: action } : {}),
            });
            setNote("");
          }}
        >
          保存核验记录
        </button>
      </div>
    </div>
  );
}

// 汇集当前目标下的交付要求、证据、发现和人工决定。审阅过的目标与版本单独保留，供提交时校验。
export function DeliveryReview({
  conversationId,
  scope,
  onInspect,
}: {
  conversationId: string;
  scope?: ConversationScope;
  onInspect: (id: string) => void;
}) {
  const [open, setOpen] = useState(false),
    [selection, setSelection] = useState(""),
    [before, setBefore] = useState<number | null>(null);
  const [findingBefore, setFindingBefore] = useState<number | null>(null),
    [decisionBefore, setDecisionBefore] = useState<number | null>(null);
  const [text, setText] = useState(""),
    [required, setRequired] = useState(false),
    [reason, setReason] = useState(""),
    [finding, setFinding] = useState(""),
    [acknowledge, setAcknowledge] = useState(false),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const [reviewed, setReviewed] = useState<{
    target: DeliveryTarget;
    revision: number;
  } | null>(null);
  const base = `/api/v2/conversations/threads/${conversationId}`;
  const pendingKey = "delivery-pending-" + conversationId;
  const [pending, setPending] = useState<Record<string, unknown> | null>(() =>
    loadJSON(pendingKey, null),
  );
  const outputs = usePanelQuery<{ artifacts: Artifact[] }>({
    queryKey: ["delivery-artifacts", conversationId],
    queryFn: () => api(base + "/artifacts"),
    enabled: open,
    refetchInterval: open ? 5000 : false,
  });
  const [kind, id] = selection.split(":");
  const query = usePanelQuery<DeliveryOverview>({
    queryKey: [
      "delivery",
      conversationId,
      selection,
      before,
      findingBefore,
      decisionBefore,
    ],
    queryFn: () =>
      api(
        base +
          "/delivery?" +
          new URLSearchParams({
            ...(id ? { kind, target: id } : {}),
            ...(before ? { before: String(before) } : {}),
            ...(findingBefore ? { finding_before: String(findingBefore) } : {}),
            ...(decisionBefore
              ? { decision_before: String(decisionBefore) }
              : {}),
          }),
      ),
    enabled: open,
    refetchInterval: open ? 5000 : false,
  });
  const actions = usePanelQuery<EvidencePage>({
    queryKey: ["delivery-actions", conversationId],
    queryFn: () => api(base + "/evidence?tool=run_project_check"),
    enabled: open && !!id,
    refetchInterval: open ? 5000 : false,
  });
  const state = query.error ? undefined : query.data;
  const changed =
    !!reviewed &&
    (!state ||
      JSON.stringify(state.target) !== JSON.stringify(reviewed.target) ||
      state.revision !== reviewed.revision);
  const disabled = busy || !reviewed || changed || !!query.error || !!pending;
  // 发送前保留完整动作身份和参数。明确拒绝后清除待处理请求，超时或结果不明时留给原请求继续核对。
  async function execute(body: Record<string, unknown>) {
    setPending(body);
    saveJSON(pendingKey, body);
    setBusy(true);
    setError("");
    try {
      await api(base + "/delivery", body);
      setPending(null);
      saveJSON(pendingKey, null);
      await query.refetch();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      if (
        e instanceof APIError &&
        e.status >= 400 &&
        e.status < 500 &&
        e.status !== 408
      ) {
        setPending(null);
        saveJSON(pendingKey, null);
      }
    } finally {
      setBusy(false);
    }
  }
  // 依据动作类型决定是否必须绑定已审阅的目标；首次发送时分配可追踪的请求 ID。
  async function command(
    fields: Record<string, unknown>,
    requireReview = true,
  ) {
    if (!state || pending || (requireReview && disabled)) return;
    await execute({
      id: crypto.randomUUID(),
      expectedRevision: requireReview ? reviewed!.revision : state.revision,
      ...(requireReview ? { target: reviewed!.target } : {}),
      ...fields,
    });
  }
  const labels: Record<string, string> = {
    passed: "检查通过",
    failed: "检查未通过",
    unknown: "无法核实",
    stale: "已过期",
    opinion: "模型自评",
    confirmed: "人工确认",
    target_unselected: "待选定版本",
  };
  const hasGap = !!(state && (state.gaps || state.gapsProvisional));
  const showGapAlert = hasGap && !!state && ((state.totalRequirements ?? 0) > 0 || (state.openFindings ?? 0) > 0);
  const execStateText = state
    ? (state.execution.active
        ? "运行中"
        : executionStateLabels[state.execution.state] || state.execution.state)
    : "";
  const latestDecision = state?.decisions?.[0];
  const latestDecisionLabel = latestDecision
    ? (latestDecision.decision === "accept" ? "已通过" : "已退回")
    : "待验收";
  const targetVersion = state?.target ? (state.target.versionId || state.target.revision || "") : "";
  const targetLocked = !!reviewed && !changed && !!state?.target;
  return (
    <details
      className="delivery-review"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary>
        <span>需求与版本验收</span>
        {state && (
          <span className="delivery-summary-badges">
            {(state.totalRequirements ?? 0) > 0 && (
              <span className="delivery-chip">{state.totalRequirements} 项清单</span>
            )}
            {(state.openFindings ?? 0) > 0 && (
              <span className="delivery-chip is-warn">{state.openFindings} 个待修问题</span>
            )}
          </span>
        )}
      </summary>
      <div className="delivery-body">
        <p className="delivery-lead">
          为本轮成果整理检查项、锁定代码或产物版本，并记录最终通过或退回结论。
        </p>

        <div className="delivery-target-bar">
          <label className="delivery-target-picker">
            <span>验收目标</span>
            <select
              aria-label="验收目标"
              value={selection}
              onChange={(e) => {
                setSelection(e.target.value);
                setReviewed(null);
                setBefore(null);
                setFindingBefore(null);
                setDecisionBefore(null);
                setAcknowledge(false);
              }}
            >
              <option value="">选择成果或代码目录…</option>
              {outputs.data?.artifacts.map((a) => (
                <option key={a.id} value={"artifact:" + a.id}>
                  成果：{a.title}
                </option>
              ))}
              {scope?.resources
                .filter((r) => r.kind === "code" && r.permission === "read")
                .map((r) => (
                  <option key={r.id} value={"code:" + r.id}>
                    代码：{r.name}
                  </option>
                ))}
            </select>
          </label>
          {state && (
            <span className={"delivery-status-pill" + (state.execution.active ? " is-live" : "")}>
              {execStateText}
            </span>
          )}
        </div>

        {state?.target && (
          <div className="delivery-version-strip" aria-label="当前验收版本">
            <span className="delivery-version-meta">
              <small>目标版本</small>
              <code>{targetVersion.length > 16 ? targetVersion.slice(0, 16) : targetVersion}</code>
            </span>
            <button
              type="button"
              className={targetLocked ? undefined : "primary"}
              disabled={busy}
              onClick={() => {
                setReviewed({
                  target: state.target!,
                  revision: state.revision,
                });
                setAcknowledge(false);
              }}
            >
              <UiIcon name="check" size="sm" />
              {targetLocked ? "已锁定此版本" : "锁定此版本开始验收"}
            </button>
          </div>
        )}

        {query.error && <p role="alert">{query.error.message}</p>}
        {outputs.error && <p role="alert">{outputs.error.message}</p>}
        {error && <p role="alert">{error}</p>}
        {pending && (
          <p className="delivery-banner is-warn" role="status">
            上次提交结果待确认，可点此核对。
            <button type="button" disabled={busy} onClick={() => execute(pending)}>
              核对提交状态
            </button>
          </p>
        )}
        {changed && (
          <p className="delivery-banner is-warn" role="alert">
            代码或检查记录已更新，请重新点击上方「锁定此版本开始验收」。
          </p>
        )}

        {state && (
          <>
            <div className="delivery-stats">
              <div className="delivery-stat-item">
                <small>验收清单</small>
                <strong>{state.requirements.length}/{state.totalRequirements ?? 0}</strong>
              </div>
              <div className="delivery-stat-item">
                <small>待关闭问题</small>
                <strong>{state.openFindings ?? 0}</strong>
              </div>
              <div className="delivery-stat-item">
                <small>当前结论</small>
                <strong data-decision={latestDecision?.decision || "none"}>{latestDecisionLabel}</strong>
              </div>
            </div>

            <section className="delivery-section">
              <div className="delivery-section-head">
                <h4>验收清单</h4>
                <small>添加交付前需要逐条核对的标准</small>
              </div>
              <div className="delivery-composer">
                <textarea
                  aria-label="新增验收要求"
                  rows={2}
                  placeholder="输入一条具体验收标准，例如：首次进入工作间无闪烁且有平滑过渡…"
                  value={text}
                  maxLength={2000}
                  onChange={(e) => setText(e.target.value)}
                />
                <div className="delivery-form-footer">
                  <label className="delivery-checkbox">
                    <input
                      type="checkbox"
                      checked={required}
                      onChange={(e) => setRequired(e.target.checked)}
                    />
                    <span>交付前必检</span>
                  </label>
                  <button
                    type="button"
                    className={text.trim() && !(required && !state.target) ? "primary" : undefined}
                    disabled={busy || !!pending || !text.trim() || (required && !state.target)}
                    onClick={() =>
                      command(
                        {
                          operation: "requirement",
                          text,
                          ...(required ? { required: true, target: state.target } : {}),
                        },
                        false,
                      )
                    }
                  >
                    <UiIcon name="plus" size="sm" />
                    添加检查项
                  </button>
                </div>
              </div>

              {state.requirements.length === 0 ? (
                <p className="delivery-empty-hint">
                  暂无检查项。日常对话无需强制填写；重要交付可按条登记，方便逐项核验。
                </p>
              ) : (
                <ol className="delivery-req-list">
                  {state.requirements.map((row) => (
                    <li key={row.id} className="delivery-req-card">
                      <div className="delivery-req-top">
                        <strong>{row.text}</strong>
                        <span className="delivery-req-tags">
                          {row.required && <span className="delivery-chip is-accent">必检</span>}
                          <span className="delivery-chip">{row.actor === "agent" ? "AI 提出" : "你提出"}</span>
                          {row.uncovered && <span className="delivery-chip is-warn">待核验</span>}
                        </span>
                      </div>
                      {row.coverage.length > 0 && (
                        <ul className="delivery-coverage-list">
                          {row.coverage.map((c) => (
                            <li key={c.id} data-status={c.status}>
                              <span className="delivery-chip">{labels[c.status] || c.status}</span>
                              <span>{c.note}</span>
                              {c.actionId && (
                                <button type="button" onClick={() => onInspect(c.actionId!)}>
                                  查看证据
                                </button>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                      <details className="delivery-sub-disclosure">
                        <summary>补充核验记录</summary>
                        <CoverageEditor
                          row={row}
                          actions={actions.data}
                          disabled={disabled}
                          onRecord={(fields) => command(fields)}
                        />
                      </details>
                    </li>
                  ))}
                </ol>
              )}

              {(state.hasMore || before) && (
                <div className="delivery-pager">
                  {state.hasMore && (
                    <button type="button" onClick={() => setBefore(state.nextBefore)}>
                      查看更早检查项
                    </button>
                  )}
                  {before && (
                    <button type="button" onClick={() => setBefore(null)}>
                      返回最新检查项
                    </button>
                  )}
                </div>
              )}

              {showGapAlert && (
                <p className="delivery-banner is-warn" role="status">
                  仍有未核验、未通过的检查项或待关闭问题；如需直接放行，请在下方勾选确认。
                </p>
              )}
            </section>

            <section className="delivery-section">
              <div className="delivery-section-head">
                <h4>最终结论</h4>
                {!targetLocked && (
                  <small>{state.target ? "先点击上方「锁定此版本」即可提交结论" : "请先选择上方验收目标"}</small>
                )}
              </div>
              <div className="delivery-composer">
                <textarea
                  aria-label="验收决定依据"
                  rows={2}
                  placeholder="写一句验收结论或退回修改意见（例如：实测通过，可封版）…"
                  value={reason}
                  maxLength={2000}
                  onChange={(e) => setReason(e.target.value)}
                />
                {hasGap && (
                  <label className="delivery-checkbox">
                    <input
                      type="checkbox"
                      checked={acknowledge}
                      onChange={(e) => setAcknowledge(e.target.checked)}
                    />
                    <span>我已知悉当前仍有未覆盖或待核验项，仍决定通过</span>
                  </label>
                )}
                <div className="delivery-form-footer">
                  <button
                    type="button"
                    className="primary"
                    disabled={
                      disabled ||
                      state.execution.active ||
                      state.execution.state === "unknown" ||
                      !reason.trim() ||
                      (hasGap && !acknowledge)
                    }
                    onClick={() =>
                      command({
                        operation: "accept",
                        reason,
                        confirm: true,
                        acknowledgeGaps: acknowledge,
                      })
                    }
                  >
                    <UiIcon name="check-circle" size="sm" />
                    确认通过
                  </button>
                  <button
                    type="button"
                    disabled={disabled || state.execution.active || !reason.trim()}
                    onClick={() =>
                      command({ operation: "reject", reason, confirm: true })
                    }
                  >
                    <UiIcon name="x-circle" size="sm" />
                    退回修改
                  </button>
                </div>
              </div>

              {state.decisions.length > 0 && (
                <ul className="delivery-history-list" aria-label="用户验收历史">
                  {state.decisions.map((d) => (
                    <li key={d.id}>
                      <span className={"delivery-chip" + (d.decision === "accept" ? " is-ok" : " is-warn")}>
                        {d.decision === "accept" ? "已通过" : "已退回"}
                      </span>
                      <span className="delivery-history-text">{d.reason}</span>
                      <small>
                        {d.scopeUnknown
                          ? "未绑定目标"
                          : d.stale
                            ? "旧版本"
                            : "当前版本"}
                      </small>
                    </li>
                  ))}
                </ul>
              )}
              {(state.decisionsHasMore || decisionBefore) && (
                <div className="delivery-pager">
                  {state.decisionsHasMore && (
                    <button type="button" onClick={() => setDecisionBefore(state.decisionsNextBefore!)}>
                      更早结论
                    </button>
                  )}
                  {decisionBefore && (
                    <button type="button" onClick={() => setDecisionBefore(null)}>
                      最新结论
                    </button>
                  )}
                </div>
              )}
            </section>

            <details className="delivery-sub-disclosure delivery-findings-disclosure" open={(state.openFindings ?? 0) > 0}>
              <summary>
                <span>问题记录</span>
                <span className={"delivery-chip" + ((state.openFindings ?? 0) > 0 ? " is-warn" : "")}>
                  {state.findings.length}
                </span>
              </summary>
              <div className="delivery-composer">
                <textarea
                  aria-label="问题发现"
                  rows={2}
                  placeholder="记录本轮发现的缺陷或遗留问题…"
                  value={finding}
                  maxLength={2000}
                  onChange={(e) => setFinding(e.target.value)}
                />
                <div className="delivery-form-footer">
                  <button
                    type="button"
                    disabled={disabled || !finding.trim()}
                    onClick={() => command({ operation: "finding", text: finding })}
                  >
                    记录问题
                  </button>
                </div>
              </div>
              {state.findings.length > 0 && (
                <ul className="delivery-history-list">
                  {state.findings.map((f) => (
                    <li key={f.id}>
                      <span className={"delivery-chip" + (f.state === "open" ? " is-warn" : " is-ok")}>
                        {f.state === "open" ? "未关闭" : "已关闭"}
                      </span>
                      <span className="delivery-history-text">{f.text}</span>
                      <button
                        type="button"
                        disabled={disabled || !reason.trim()}
                        title={!reason.trim() ? "请先在上方「最终结论」中填写关闭或重开说明" : undefined}
                        onClick={() =>
                          command({
                            operation: "finding_state",
                            findingId: f.id,
                            state: f.state === "open" ? "closed" : "open",
                            reason,
                          })
                        }
                      >
                        {f.state === "open" ? "标记已关闭" : "重新打开"}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              {(state.findingsHasMore || findingBefore) && (
                <div className="delivery-pager">
                  {state.findingsHasMore && (
                    <button type="button" onClick={() => setFindingBefore(state.findingsNextBefore!)}>
                      更早问题
                    </button>
                  )}
                  {findingBefore && (
                    <button type="button" onClick={() => setFindingBefore(null)}>
                      最新问题
                    </button>
                  )}
                </div>
              )}
            </details>
          </>
        )}
      </div>
    </details>
  );
}
