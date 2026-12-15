// 按运行身份显示阶段事实、交付进度并连接原始证据入口。
// 主要引用方包括 `AgentHome.tsx`。
import { usePanelQuery } from "./PanelVisibility";
import { api } from "./client";
import type { RoleProgress, Runtime, StageOverview } from "./generated";
import {CompletionSummary} from './CompletionSummary';
import type {EvidenceGap} from './checkEvidence';
import {presentRun, roleName, roleStatus} from './runPresentation';
import { UiIcon } from "./UiIcon";
import './l0-run-presentation.css';
import './turn-progress.css';

// 从已匹配运行的角色进展记录提取状态，同时保留其来源供核对。
function RoleRecord({role,phase,runtime}:{role:string;phase:RoleProgress;runtime:Runtime}){
  const status=roleStatus(role,phase,runtime);
  return <article data-role={role} data-state={status.state}>
    <div className="stage-role-head">
      <strong className="stage-role-title">
        <span className="stage-role-dot" aria-hidden="true" />
        <span>{roleName(role)} · {status.label}</span>
      </strong>
      <span className="stage-role-attempts">启动 {phase.attempts} 次</span>
    </div>
    {phase.reason && <p className="stage-role-reason">{phase.reason}</p>}
    <details className="stage-progress-disclosure"><summary>来源事实</summary><pre>{JSON.stringify(phase.source||'缺少关联事件',null,2)}</pre></details>
  </article>;
}
// 按会话与可选运行读后端进展，显示前由 `runPresentation.ts` 核对记录与当前运行。
export function StageProgress({
  conversationId,
  onInspect,
}: {
  conversationId: string;
  onInspect: (run: string, gap?: EvidenceGap) => void;
}) {
  const overview = usePanelQuery<StageOverview>({
    queryKey: ["stage-progress", conversationId],
    queryFn: () =>
      api("/api/v2/conversations/threads/" + conversationId + "/progress"),
    // 同一进度弹窗里的 RoleHeartbeat 已按运行状态刷新这份查询。
  });
  const data = overview.data;
  const view=presentRun(data,{loading:overview.isPending,error:!!overview.error,empty:!conversationId});
  if(view.state!=='ready')return <section className="stage-progress l0-run-presentation" aria-label="运行进展">
    <p className="stage-progress-summary" role={view.state==='disconnected'?'alert':'status'}>{view.message}</p>
    {view.previousRunId&&<button type="button" className="stage-progress-evidence-btn" onClick={()=>onInspect(view.previousRunId!)}>查看上次已记录轮次</button>}
  </section>;
  if(!data)return null;
  const {run}=view;
  return (
    <section className="stage-progress l0-run-presentation" aria-label="运行、检查与交付记录">
      <div className="stage-progress-header">
        <div className="stage-progress-title-group">
          <h2>{view.historical?'上次运行记录':'本轮进展'}</h2>
          <div className="stage-progress-stats">
            <span className="stage-progress-stat">{run.actionCount} 步动作</span>
            {run.failedActions > 0 && (
              <span className="stage-progress-stat" data-tone="danger">{run.failedActions} 步失败</span>
            )}
            {run.unknownActions > 0 && (
              <span className="stage-progress-stat" data-tone="warning">{run.unknownActions} 项未知</span>
            )}
          </div>
        </div>
        <button type="button" className="stage-progress-evidence-btn" onClick={() => onInspect(run.id)}>
          <UiIcon name="search" size="sm" />
          <span>{view.historical?'查看该轮证据':'查看本轮证据'}</span>
        </button>
      </div>
      {run.goal && (
        <p className="stage-progress-goal" title={run.goal}>
          <strong>目标{run.goalExcerpt ? "（节选）" : ""}</strong>
          {run.goal}
        </p>
      )}
      {!data.completion && data.summary?.text && <p className="stage-progress-summary">{data.summary.text}</p>}
      <CompletionSummary data={data.completion} onInspectGap={gap=>onInspect(run.id,gap)}/>
      {data.evidenceIncomplete && (
        <p className="stage-progress-notice" role="status">
          概览包含未补齐或尚未逐项核验的记录，可按需审查具体步骤。
        </p>
      )}
      {run.blocker && <p className="stage-progress-notice" role="status">当前阻塞：{run.blocker}</p>}
      {data.runtime.state === "stopping" && (
        <p className="stage-progress-notice" role="status">已请求停止，正在等待当前步骤结束或确认终止。</p>
      )}
      <div className="stage-roles">
        {view.roles.map(([role,phase])=><RoleRecord key={role} role={role} phase={phase} runtime={view.runtime}/>)}
      </div>
      <div className="stage-progress-meta">
        {data.previousSummaryStale && (
          <small className="stage-progress-summary">旧摘要已过期，现已按新记录更新。</small>
        )}
        {data.checksMissing && !data.completion && <small className="stage-progress-summary">仍有检查未完成或证据待核对。</small>}
        {!!view.inactive.length&&<details className="stage-progress-disclosure l0-inactive-roles"><summary>查看未启用角色 · {view.inactive.length}</summary>
          <div className="stage-roles">{view.inactive.map(([role,phase])=><RoleRecord key={role} role={role} phase={phase} runtime={view.runtime}/>)}</div>
        </details>}
        <details className="stage-progress-disclosure"><summary>查看进展记录范围</summary>
          <small>记录 {data.evidenceRange.fromPosition}—{data.evidenceRange.throughPosition} · {run.id}</small>
        </details>
        {!!run.judgments.length && (
          <details className="stage-progress-disclosure">
            <summary>Agent 的判断（原文节选，不能代替验证）</summary>
            {run.judgments.map((j, i) => (
              <blockquote className="stage-progress-judgment" key={i}>
                <small>{roleName(j.role)}</small>
                <p>{j.text}</p>
              </blockquote>
            ))}
          </details>
        )}
      </div>
    </section>
  );
}
