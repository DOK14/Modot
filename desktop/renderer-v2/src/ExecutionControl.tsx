// 编辑会话下一次运行所用的执行与预算配置，同时显示当前运行记录。
// 主要引用方包括 `ApplicationSettings.tsx` 和 `ConversationSettings.tsx`。

import {useExecutionDraft} from "./useExecutionDraft";
import type {ExecutionConfig,ExecutionView} from "./generated";
import './l0-run-presentation.css';
import {executorConfig,needsExecutor} from './executorEntry';
export const conversationCrews = [
  ["l0", "执行者"],
] as const;

export const defaultExecution:ExecutionConfig={revision:1,crew:'l0',maxTurns:0,modelCalls:0,charter:'off',compactThresholdPercent:80};
const guards={
  unlimited:{name:'不限制（推荐）',maxTurns:0,modelCalls:0},
  short:{name:'轻量（最多 10 轮）',maxTurns:10,modelCalls:16},
  standard:{name:'标准（最多 20 轮）',maxTurns:20,modelCalls:32},
  extended:{name:'长任务（最多 40 轮）',maxTurns:40,modelCalls:120},
};
const crewLabel=(crew:ExecutionConfig['crew'])=>({l0:'标准执行',l4:'持续委托'}[crew]);
const limits=(config:ExecutionConfig)=>(config.maxTurns>0?`${config.maxTurns} 轮 / ${config.modelCalls} 次调用`:'步数与调用不限');
// 使用 `useExecutionDraft.ts` 保存下一次运行偏好；当前运行状态只从后端运行记录读出。
export function ExecutionControl({view,initial,onSave,disabled,draftKey}:{view?:ExecutionView;initial:ExecutionConfig;onSave:(config:ExecutionConfig)=>Promise<ExecutionConfig>;disabled:boolean;draftKey?:string}){
  const {form:recorded,dirty,saving,error,change,discard,save}=useExecutionDraft(draftKey,initial,config=>onSave(executorConfig(config)));
  const form=executorConfig(recorded),migration=needsExecutor(initial);
  const stale=!!view&&form.revision!==view.next.revision;
  const selected=Object.entries(guards).find(([,p])=>p.maxTurns===form.maxTurns&&p.modelCalls===form.modelCalls)?.[0]||'custom';
  const current=view?.current;
  return <section className="execution-control l0-run-presentation">
    <fieldset className="settings-plain-fieldset" disabled={disabled||saving}>
      <label className="settings-line">
        <span className="settings-line-copy">
          <strong>单轮步数上限</strong>
          <small>控制 AI 单次任务最多自动推进多少轮，避免复杂任务无限循环或过度消耗额度。</small>
        </span>
        <select aria-label="任务推进范围" value={selected} onChange={e=>{const p=guards[e.target.value as keyof typeof guards];if(p)change({...form,maxTurns:p.maxTurns,modelCalls:p.modelCalls});}}>
          {selected==='custom'&&<option value="custom">自定义（{limits(form)}）</option>}
          {Object.entries(guards).map(([id,p])=><option key={id} value={id}>{p.name}</option>)}
        </select>
      </label>
      <label className="settings-line">
        <span className="settings-line-copy">
          <strong>后台子任务汇报方式</strong>
          <small>当本轮派出后台子任务时，决定主回复结束后如何接收结果。</small>
        </span>
        <select aria-label="委派存续方式" value={form.workerContinuation??'parent-run'} onChange={e=>change({...form,workerContinuation:e.target.value as ExecutionConfig['workerContinuation']})}>
          <option value="parent-run">随本轮一同结束</option>
          <option value="manual">后台跑完，下次对话时汇总</option>
          <option value="wake">后台跑完后自动提醒我</option>
        </select>
      </label>
      {form.workerContinuation==='wake'&&(form.maxTurns>0||form.modelCalls>0)&&<p className="settings-sub-hint">设置了步数上限时，后台成果会保留到下次你主动继续时再汇总。</p>}
      {migration&&<p className="settings-sub-hint" role="status">下一轮将自动切换到标准执行模式。</p>}
      {stale&&<p role="alert">配置已在别处更新，当前未保存的修改已保留，请重新载入后再保存。</p>}
      <div className="settings-inline-actions">
        <button type="button" className={dirty||migration ? "primary" : undefined} disabled={(!dirty&&!migration)||stale} onClick={()=>{if(!dirty)change(form);void save();}}>
          {saving ? '保存中…' : '保存更改'}
        </button>
        {dirty&&<button type="button" onClick={discard}>{stale?'重新载入':'还原修改'}</button>}
        <span className="settings-action-note">
          {dirty ? '有未保存更改 · 保存后从下一轮生效' : (view ? '保存后仅影响本会话后续轮次' : '保存后将应用于之后新建的对话')}
        </span>
      </div>
    </fieldset>
    {current&&<details className="l0-recorded-config"><summary>查看上一轮实际运行配置</summary>
      {current?.config?<p>{crewLabel(current.config.crew)} · {limits(current.config)}
        {(current.config.backgroundPlanner||current.config.parallelRoles)?`（${current.config.backgroundPlanner?'后台规划 ':''}${current.config.parallelRoles?'独立复核':''}）`:''}</p>:
        <p>{current?.reason||'暂无已记录的运行配置。'}</p>}
    </details>}
    {error&&<p role="alert">{error}</p>}
    {!!current?.reviewerReserve&&<p className="settings-sub-hint">上一轮复核已使用 {current.byRole?.reviewer??0} / {current.reviewerReserve} 次独立调用。</p>}
    {current?.state==='exhausted'&&<p className="settings-sub-hint" role="status">上一轮运行已达到设定的调用上限。</p>}
  </section>;
}
