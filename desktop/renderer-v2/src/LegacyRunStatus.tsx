// 为会话输入区提供运行状态、实际模型和上下文控制入口。
// 主要引用方包括 `AgentHome.tsx`。
import {useCallback,useEffect,useId,useRef,useState,type CSSProperties} from "react";
import { usePanelQuery } from "./PanelVisibility";
import {api} from "./client";
import type {ContextManualCompactResult,ContextView,EngineBinding} from "./generated";
import {useUiLanguage} from "./UiLanguage";
import "./context-popover.css";

// 滑块的手动选项从 128K 到 1M；`0` 表示自动模式（默认取 256K，受模型上限约束）。
const minimumContext = 128 * 1024;
const autoContextLimit = 256 * 1024;
const largeWindowBoundary = 500 * 1024;
const largeWindowCompactCap = 400 * 1024;
const maxContextLimit = 1024 * 1024;
const limits = [0,minimumContext,autoContextLimit,largeWindowBoundary,maxContextLimit];
const defaultCompactPercent = 80;
const compactTokens = new Intl.NumberFormat("en", {notation:"compact",maximumFractionDigits:1});
const contextRoles = [["planner","规划者"],["executor","执行者"],["reviewer","测试者"]] as const;
const continuationLabels:Record<string,string> = {
  "hot-linear": "线性热续接",
  "scope-isolated": "权限隔离",
  "fresh": "首轮对话",
};
// 将后端请求快照的 `capacity.breakdown` 键合并为界面输入分类（不含未消耗的输出预留与安全余量）。
const contextCategories = [
  ["系统提示词","#7772f2",["system"]],
  ["项目说明","#5f9ea0",["workspaceInstructions"]],
  ["本轮要求","#f4b745",["task"]],
  ["对话与续聊","#d58e26",["dialogue"]],
  ["任务书与验收条件","#4e9ddb",["agreement"]],
  ["规划交接","#659fdf",["plan"]],
  ["执行交接与核查证据","#537db0",["handoff"]],
  ["资料范围与讨论背景","#8099a4",["resources"]],
  ["事实树选层","#13af87",["memoryFacts"]],
  ["习惯树选层（含项目规则）","#36beab",["memoryHabits"]],
  ["会话私有记忆","#279893",["memoryPrivate"]],
  ["长期记忆","#1ca891",["memory"]],
  ["记忆引导","#53a58b",["memoryGuide"]],
  ["总纲与旧规则","#4c9296",["rules"]],
  ["运行状态与工作上下文","#6c8ebf",["runtimeUpdate","pluginFacts"]],
  ["项目动态与子任务回执","#5b8fc7",["projectActivity","subtaskResult"]],
  ["上下文视图索引","#8b7fc4",["contextView"]],
  ["整理后的历史索引","#8376b2",["compactedHistory"]],
  ["工具定义","#a66ac4",["toolDefinitions"]],
  ["工具调用与结果","#9465b4",["toolResults"]],
  ["技能与插件清单","#dd6e9d",["skills","plugins"]],
  ["图片估算","#c56585",["attachments"]],
  ["请求格式与开销","#8b909c",["protocol"]],
] as const;

const windowSourceLabels:Record<string,string> = {
  "cli_reported": "CLI 实报窗口",
  "models_cache": "CLI 缓存窗口",
  "known_model": "模型参考窗口",
};
const cliEngineDisplayNames:Record<string,string> = {
  "agy": "AGY CLI",
  "codex": "Codex CLI",
  "workbuddy": "WorkBuddy CLI",
};

// 按会话和当前运行读取请求用量。只有实际记录了多个角色，才提供角色筛选。
// `AgentHome.tsx` 提供会话与运行 ID、执行设置及保存回调，工作间挂载的也是同一个控件。
export function LegacyContextButton({id,runId,limit,compactPercent=defaultCompactPercent,modelWindow,engineBinding,active=false,disabled,onLimitChange,onCompactPercentChange,onExecutionPatch,onDetails}:{
  id:string;runId?:string;limit:number;compactPercent?:number;modelWindow?:number;engineBinding?:EngineBinding|null;active?:boolean;disabled:boolean;
  onLimitChange:(value:number)=>Promise<unknown>;
  onCompactPercentChange?:(value:number)=>Promise<unknown>;
  onExecutionPatch?:(patch:{contextLimit?:number;compactThresholdPercent?:number})=>Promise<unknown>;
  onDetails:()=>void;
}) {
  const {t}=useUiLanguage();
  const clampedLimit=limit>maxContextLimit?maxContextLimit:limit;
  const clampedCompactPct=Math.max(50,Math.min(95,Math.round(compactPercent||defaultCompactPercent)));
  const [open,setOpen]=useState(false), [value,setValue]=useState(clampedLimit);
  const [pctValue,setPctValue]=useState(clampedCompactPct);
  const [compacting,setCompacting]=useState(false), [compactNote,setCompactNote]=useState("");
  const [roleChoice,setRoleChoice]=useState<{runId:string;role:string}>();
  const contextPath=`/api/v2/conversations/threads/${encodeURIComponent(id)}/context`;
  const params=new URLSearchParams(runId?{run:runId}:{});
  // 默认查询持续提供圆环用量和当前轮的候选记录。会话没有当前运行 ID 时，由最新快照确定轮次。
  const latest=usePanelQuery<ContextView>({
    queryKey:['context-usage',id,runId,''],
    queryFn:()=>api(`${contextPath}?${params}`),
    enabled:!!id,refetchInterval:5000,
  });
  const requestRun=runId||latest.data?.snapshot?.runId;
  // 只按所查看轮次中已读取的快照生成角色选项。离开该轮或记录失效后，回到最近请求。
  const recordedRoles=new Set(latest.data?.snapshots.filter(row=>row.runId===requestRun).map(row=>row.role));
  const roleOptions=contextRoles.filter(([key])=>recordedRoles.has(key));
  const showRoles=roleOptions.length>1;
  const role=showRoles&&roleChoice&&roleChoice.runId===requestRun&&roleOptions.some(([key])=>key===roleChoice.role)
    ? roleChoice.role : "";
  // 选择角色时发出独立查询，固定同一轮次。只在菜单打开时轮询该角色。
  const byRole=usePanelQuery<ContextView>({
    queryKey:['context-usage',id,requestRun,'role',role],
    queryFn:()=>api(`${contextPath}?${new URLSearchParams({run:requestRun||"",role})}`),
    enabled:!!id&&!!requestRun&&!!role&&open,refetchInterval:5000,
  });
  const view=role?byRole:latest;
  const [saving,setSaving]=useState(false), [error,setError]=useState("");
  const root=useRef<HTMLDivElement>(null), trigger=useRef<HTMLButtonElement>(null), panel=useRef<HTMLElement>(null);
  const timer=useRef<ReturnType<typeof setTimeout>|null>(null), panelId=useId();
  const pointer=useRef<number|null>(null), pendingLimit=useRef<number|null>(null);
  const pctPointer=useRef<number|null>(null), pendingPct=useRef<number|null>(null);
  const savingRef=useRef(false);
  const writer=useRef({limit:clampedLimit,pct:clampedCompactPct,disabled,onLimitChange,onCompactPercentChange,onExecutionPatch});
  writer.current={limit:clampedLimit,pct:clampedCompactPct,disabled,onLimitChange,onCompactPercentChange,onExecutionPatch};
  useEffect(()=>{if(pendingLimit.current===null&&!savingRef.current)setValue(clampedLimit);},[clampedLimit]);
  useEffect(()=>{if(pendingPct.current===null&&!savingRef.current)setPctValue(clampedCompactPct);},[clampedCompactPct]);
  useEffect(()=>{setCompactNote("");},[id]);
  const flushPending=useCallback(()=>{
    if(timer.current){clearTimeout(timer.current);timer.current=null;}
    if(pointer.current!==null||pctPointer.current!==null||savingRef.current)return;
    const current=writer.current;
    const nextLimit=pendingLimit.current;
    const nextPct=pendingPct.current;
    if(nextLimit===null&&nextPct===null)return;
    pendingLimit.current=null;
    pendingPct.current=null;
    if(current.disabled){
      setValue(current.limit);
      setPctValue(current.pct);
      return;
    }
    const patch:{contextLimit?:number;compactThresholdPercent?:number}={};
    if(nextLimit!==null&&nextLimit!==current.limit)patch.contextLimit=nextLimit;
    if(nextPct!==null&&nextPct!==current.pct)patch.compactThresholdPercent=nextPct;
    if(patch.contextLimit===undefined&&patch.compactThresholdPercent===undefined)return;
    savingRef.current=true;
    setSaving(true);
    const run=async ()=>{
      if(current.onExecutionPatch){
        await current.onExecutionPatch(patch);
      }else{
        if(patch.contextLimit!==undefined)await current.onLimitChange(patch.contextLimit);
        if(patch.compactThresholdPercent!==undefined&&current.onCompactPercentChange){
          await current.onCompactPercentChange(patch.compactThresholdPercent);
        }
      }
    };
    run().catch(error=>{
      if(pendingLimit.current===null)setValue(writer.current.limit);
      if(pendingPct.current===null)setPctValue(writer.current.pct);
      setError(error instanceof Error?error.message:String(error));
    }).finally(()=>{
      savingRef.current=false;
      setSaving(false);
      if(pendingLimit.current!==null||pendingPct.current!==null){
        timer.current=setTimeout(flushPending,50);
      }
    });
  },[]);
  const scheduleFlush=useCallback(()=>{
    if(timer.current)clearTimeout(timer.current);
    timer.current=setTimeout(flushPending,250);
  },[flushPending]);
  useEffect(()=>{
    // Let a native drag finish even when the pointer is released outside the input.
    const finish=()=>{
      let released=false;
      if(pointer.current!==null){pointer.current=null;released=true;}
      if(pctPointer.current!==null){pctPointer.current=null;released=true;}
      if(released&&(pendingLimit.current!==null||pendingPct.current!==null))scheduleFlush();
    };
    const release=(event:PointerEvent)=>{
      let released=false;
      if(event.pointerId===pointer.current){pointer.current=null;released=true;}
      if(event.pointerId===pctPointer.current){pctPointer.current=null;released=true;}
      if(released&&(pendingLimit.current!==null||pendingPct.current!==null))scheduleFlush();
    };
    window.addEventListener("pointerup",release,true);
    window.addEventListener("pointercancel",release,true);
    window.addEventListener("blur",finish);
    return ()=>{
      window.removeEventListener("pointerup",release,true);
      window.removeEventListener("pointercancel",release,true);
      window.removeEventListener("blur",finish);
      if(timer.current)clearTimeout(timer.current);
    };
  },[scheduleFlush]);
  useEffect(()=>{
    if(!open)return;
    panel.current?.focus();
    // 点击面板外部时收起菜单，焦点随用户点击的目标移动。
    const outside=(e:PointerEvent)=>{if(!root.current?.contains(e.target as Node))setOpen(false);};
    document.addEventListener("pointerdown",outside);
    return ()=>document.removeEventListener("pointerdown",outside);
  },[open]);
  // 保留键盘访问顺序，关闭后重新聚焦打开菜单的按钮。
  const close=()=>{setOpen(false);trigger.current?.focus();};
  const request=view.error?undefined:view.data?.snapshot;
  const requestLabel=!role&&request&&(showRoles||request.role!=="executor")
    ? contextRoles.find(([key])=>key===request.role)?.[1] : undefined;
  const capacity=request?.capacity;
  const windowSize=capacity?.capacity;
  const observedPrompt=typeof request?.promptTokens==="number"&&request.promptTokens>0?request.promptTokens:undefined;
  const calibratedEstimate=typeof capacity?.estimatedInputTokens==="number"&&capacity.estimatedInputTokens>0?capacity.estimatedInputTokens:undefined;
  const legacyInputOnly=capacity?Math.max(0,(capacity.inputTokens||0)+(capacity.toolTokens||0)+(capacity.protocolTokens||0)):undefined;
  const usedTokens=observedPrompt??calibratedEstimate??legacyInputOnly??0;
  const isObservedUsage=observedPrompt!==undefined;
  const hasUsage=observedPrompt!==undefined||capacity!==undefined;
  const ratio=windowSize?Math.max(0,usedTokens/windowSize):0;
  const usageTone=ratio>=0.9?"danger":ratio>=0.6?"warn":"ok";
  const ringCircumference=47.124;
  const visibleArc=ratio>0?Math.max(0.06,Math.min(1,ratio)):0;
  const cacheHitRate=typeof request?.cacheHitRate==="number"?request.cacheHitRate:undefined;
  const continuationLabel=request?.continuationMode?continuationLabels[request.continuationMode]||request.continuationMode:undefined;
  const isCliMode=engineBinding?.kind==="cli"||request?.engineKind==="cli";
  const cliEngineKey=(request?.cliEngine||engineBinding?.engine||"").toLowerCase();
  const cliEngineName=cliEngineDisplayNames[cliEngineKey]||(cliEngineKey?`${cliEngineKey.toUpperCase()} CLI`:"外部 CLI");
  const windowSourceLabel=request?.contextWindowSource?windowSourceLabels[request.contextWindowSource]:undefined;
  const cliOutputTokens=typeof request?.outputTokens==="number"&&request.outputTokens>0?request.outputTokens:0;
  const cliReasoningTokens=typeof request?.reasoningTokens==="number"&&request.reasoningTokens>0?request.reasoningTokens:0;
  // 优先展示模型接口返回的实测输入 token，未返回前使用校准纯输入估算；输出预留与安全垫单独说明，不混入已占上文。
  const percent=(n:number)=>`${(n*100).toFixed(1)}%`;
  const usageLabel=isObservedUsage?"实际占用":"估算占用";
  const text=windowSize?`${usageLabel} ${percent(ratio)}，${compactTokens.format(usedTokens)} / ${compactTokens.format(windowSize)} token${cacheHitRate!==undefined?`（KV 缓存命中 ${(cacheHitRate*100).toFixed(0)}%）`:""}`:'上下文用量';
  const raw=capacity?.breakdown;
  const rawBreakdown=raw?contextCategories.map(([name,color,keys])=>({
    name,color,rawAmount:keys.reduce<number>((sum,key)=>sum+(raw[key]??0),0),
  })).filter(item=>item.rawAmount>0):isCliMode&&usedTokens>0?[
    {name:"本轮上下文输入",rawAmount:usedTokens,color:"var(--accent)"},
  ]:capacity?[
    {name:"请求消息（旧记录）",rawAmount:capacity.inputTokens,color:"#e6a129"},
    {name:"工具定义",rawAmount:capacity.toolTokens,color:"#12ae87"},
    {name:"请求格式与开销",rawAmount:capacity.protocolTokens,color:"#8b909c"},
  ].filter(item=>item.rawAmount>0):[];
  const rawInputSum=rawBreakdown.reduce((sum,item)=>sum+item.rawAmount,0);
  const breakdownScale=rawInputSum>0&&usedTokens>0?usedTokens/rawInputSum:1;
  const breakdown=rawBreakdown.map(item=>({
    name:item.name,
    color:item.color,
    amount:Math.round(item.rawAmount*breakdownScale),
  }));
  const basis=windowSize||usedTokens||0;
  const barBasis=windowSize?Math.max(windowSize,usedTokens):usedTokens||0;
  const options=limits.includes(clampedLimit)||clampedLimit<minimumContext?limits:[...limits,clampedLimit].sort((a,b)=>a-b);
  const maxIndex=options.length-1;
  const index=Math.max(0,options.indexOf(value));
  const formatCompactCap=(n:number)=>n%(1024*1024)===0?`${n/(1024*1024)}M`:n>=1000000?compactTokens.format(n):n%1024===0?`${n/1024}K`:compactTokens.format(n);
  const capacityLabel=formatCompactCap(value);
  const effectiveWindow=modelWindow&&modelWindow>0?modelWindow:undefined;
  const effectiveAutoCap=effectiveWindow?Math.min(effectiveWindow,autoContextLimit):autoContextLimit;
  const effectiveActiveCap=value>0?(effectiveWindow?Math.min(value,effectiveWindow):value):effectiveAutoCap;
  const isLargeWindow=effectiveActiveCap>largeWindowBoundary;
  const triggerTokens=isLargeWindow
    ? Math.min(largeWindowCompactCap,Math.floor(effectiveActiveCap*pctValue/100))
    : Math.floor(effectiveActiveCap*pctValue/100);
  const snapshotTrigger=capacity?.budget?.historyThreshold&&capacity.budget.historyThreshold>0
    ? capacity.budget.historyThreshold
    : (windowSize?Math.min(windowSize,triggerTokens):0);
  const triggerTickPct=windowSize&&snapshotTrigger>0&&snapshotTrigger<windowSize
    ? (snapshotTrigger/windowSize)*100 : undefined;
  const budgetClamped=value>0&&!!effectiveWindow&&value>effectiveWindow;
  // 鼠标拖动时只更新显示，松手后合并写入；快速连调两个滑块不会丢弃第二项改动。
  const change=(next:number)=>{
    setValue(next);
    setError("");
    pendingLimit.current=next;
    if(pointer.current===null)scheduleFlush();
  };
  const changePct=(next:number)=>{
    setPctValue(next);
    setError("");
    pendingPct.current=next;
    if(pctPointer.current===null)scheduleFlush();
  };
  const runManualCompact=async()=>{
    if(!id||active||disabled||compacting)return;
    setCompacting(true);
    setError("");
    setCompactNote("");
    try{
      const result=await api<ContextManualCompactResult>(`${contextPath}/compact`,{});
      setCompactNote(result.note);
      await latest.refetch();
    }catch(cause){
      setError(cause instanceof Error?cause.message:String(cause));
    }finally{
      setCompacting(false);
    }
  };
  return <div className="composer-context" ref={root} onKeyDown={e=>{if(open&&e.key==="Escape"){e.stopPropagation();close();}}}>
    <button ref={trigger} type="button" id="ctxbtn" className="cring" data-usage-tone={usageTone}
      data-usage-empty={ratio===0?"true":undefined} onClick={()=>setOpen(!open)} title={text}
      aria-label="上下文用量" aria-expanded={open} aria-controls={panelId}>
      <svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true"><circle className="cring-bg" cx="10" cy="10" r="7.5"/><circle className="cring-fg" cx="10" cy="10" r="7.5" strokeDasharray={`${visibleArc*ringCircumference} ${ringCircumference}`}/></svg>
    </button>
    {open&&<section id={panelId} ref={panel} tabIndex={-1} className="context-popover" role="dialog" aria-label="上下文用量">
      <header><strong>上下文用量</strong><button type="button" onClick={close} aria-label="关闭上下文用量">×</button></header>
      {(showRoles||request)&&<div className="context-request-picker">
        {showRoles&&<select aria-label="查看角色上下文" value={role}
          onChange={e=>setRoleChoice(requestRun&&e.target.value?{runId:requestRun,role:e.target.value}:undefined)}>
          <option value="">最近请求</option>
          {roleOptions.map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select>}
        {request&&<small>{requestLabel??'最近请求'} · {request.model.name}</small>}
      </div>}
      {(cacheHitRate!==undefined||continuationLabel||windowSourceLabel||cliOutputTokens>0||cliReasoningTokens>0)&&<div className="context-cache-row">
        {isCliMode&&<span className="context-cache-pill">{cliEngineName}</span>}
        {windowSourceLabel&&<span className="context-cache-pill">{windowSourceLabel}</span>}
        {continuationLabel&&<span className="context-cache-pill">{continuationLabel}</span>}
        {cacheHitRate!==undefined&&<span className="context-cache-pill" title={request?.cacheHitTokens!==undefined&&request?.promptTokens!==undefined?`缓存命中 ${request.cacheHitTokens.toLocaleString()} / ${request.promptTokens.toLocaleString()} token`:undefined}>KV 缓存命中 {(cacheHitRate*100).toFixed(0)}%</span>}
        {cliOutputTokens>0&&<span className="context-cache-pill">输出 {compactTokens.format(cliOutputTokens)}</span>}
        {cliReasoningTokens>0&&<span className="context-cache-pill">思考 {compactTokens.format(cliReasoningTokens)}</span>}
      </div>}
      {windowSize?<><div className="context-total"><b>{percent(ratio)}</b><small>{usageLabel} {compactTokens.format(usedTokens)} / {compactTokens.format(windowSize)}</small></div>
      </>:<small role={view.error?"alert":"status"}>{view.error?"暂时无法读取用量":view.isFetching?"正在读取用量…":hasUsage?`${usageLabel} ${compactTokens.format(usedTokens)}，模型窗口未知`:role?"当前轮次暂无该角色的模型请求":isCliMode?`${cliEngineName} 完成一轮对话后显示实测上下文占用与窗口大小`:"发送消息后显示用量"}</small>}
      {!!basis&&<><div className="context-usage-track">
        <div className="context-usage-bar" role="img" aria-label={text}>{breakdown.map(item=><span key={item.name} style={{background:item.color,width:percent(item.amount/barBasis)}}/>)}</div>
        {!isCliMode&&triggerTickPct!==undefined&&<i className="context-usage-trigger-tick" style={{left:`${triggerTickPct.toFixed(1)}%`}}
          title={`自动整理触发线：${compactTokens.format(snapshotTrigger)} token (${Math.round(triggerTickPct)}%)`} aria-hidden="true"/>}
      </div>
        {!isCliMode&&<ul>{breakdown.map(item=><li key={item.name}><i aria-hidden="true" style={{background:item.color}}/>{item.name}<span title={isObservedUsage?`约 ${item.amount.toLocaleString()} token（按结构占比折算）`:`${item.amount.toLocaleString()} 估算 token`}>{item.amount/basis<.001?"<0.1%":percent(item.amount/basis)}</span></li>)}</ul>}
        <small className="context-usage-footnote">
          {isCliMode
            ? `实测输入来自 ${cliEngineName} 本轮返回账单；上下文窗口与自动压缩由外部 CLI 自行管理。`
            : isObservedUsage?"总用量来自接口实测输入，分项按请求结构折算":windowSize?"请求前校准估算，模型返回账单后切为实测":"占本次输入用量的比例"}
          {!isCliMode&&capacity&&(capacity.outputReservationKnown||capacity.safetyReserve>0)
            ? ` · 另预留输出 ${capacity.outputReservationKnown?compactTokens.format(capacity.reservedOutput):"未知"}${capacity.safetyReserve>0?`、安全垫 ${compactTokens.format(capacity.safetyReserve)}`:""}（不计入已占上文）`
            : ""}
        </small>
      </>}
      {isCliMode ? (
        <div className="context-cli-footer">
          <small>{`外部 CLI（${cliEngineName}）的上下文长度与自动压缩策略由官方 CLI 原生控制，不使用 Modot API 预算滑块。`}</small>
          {id&&<div className="context-popover-actions">
            <button type="button" className="context-details-link" onClick={()=>{close();onDetails();}}>{t("查看详细记录")}</button>
          </div>}
        </div>
      ) : (
      <div className="context-limit-control">
        <label htmlFor={panelId+"-limit"}>{value?t("{capacity} 上下文",{capacity:capacityLabel}):t("自动 · {capacity}",{capacity:formatCompactCap(effectiveAutoCap)})}</label>
        <input id={panelId+"-limit"} type="range" aria-label={t("上下文上限")} aria-valuetext={value?`${value} token`:t("自动 · {capacity}",{capacity:formatCompactCap(effectiveAutoCap)})}
          title={t("仅作用于下一轮，实际窗口受模型限制")} min={0} max={maxIndex} value={index}
          style={{"--context-limit-progress":`${index/maxIndex*100}%`} as CSSProperties} disabled={disabled||saving}
          onPointerDown={event=>{if(event.isPrimary&&event.button===0)pointer.current=event.pointerId;}}
          onChange={event=>change(options[Number(event.target.value)])}/>
        <div className="context-limit-scale" aria-hidden="true"><span>{t("自动 (256K)")}</span><span>{formatCompactCap(options[maxIndex])}</span></div>
        {budgetClamped&&<div className="context-limit-clamped" role="status">
          <small>{t("当前模型上限为 {capacity}，实际运行将自动收紧",{capacity:formatCompactCap(effectiveWindow)})}</small>
          <button type="button" className="context-limit-reset" disabled={disabled||saving} onClick={()=>change(0)}>{t("恢复自动")}</button>
        </div>}
        <div className="context-compact-control">
          {isLargeWindow?<>
            <div className="context-compact-header">
              <span>{t("自动压缩触发点")}</span>
              <strong>{t("400K 上限封顶")}</strong>
            </div>
            <small>{t("窗口超过 500K 时默认 400K（409,600 token）触发无损整理，保护长上下文推理质量。")}</small>
          </>:<>
            <div className="context-compact-header">
              <label htmlFor={panelId+"-compact-pct"}>{t("自动压缩触发点")}</label>
              <strong>{pctValue}% · {compactTokens.format(triggerTokens)}</strong>
            </div>
            <input id={panelId+"-compact-pct"} type="range" aria-label={t("自动压缩触发比例")}
              aria-valuetext={`${pctValue}% (${triggerTokens} token)`}
              min={50} max={95} step={5} value={pctValue}
              style={{"--context-limit-progress":`${(pctValue-50)/45*100}%`} as CSSProperties}
              disabled={disabled||saving||(!onCompactPercentChange&&!onExecutionPatch)}
              onPointerDown={event=>{if(event.isPrimary&&event.button===0)pctPointer.current=event.pointerId;}}
              onChange={event=>changePct(Number(event.target.value))}/>
            <div className="context-limit-scale" aria-hidden="true"><span>50%</span><span>80% 默认</span><span>95%</span></div>
          </>}
        </div>
        <small>{t("范围 128K—1M，自动默认 256K；仅作用于下一轮，原历史证据完整留档。")}</small>
        {compactNote&&<small className="context-compact-note" role="status">{compactNote}</small>}
        {error&&<small role="alert">{error}</small>}
        {id&&<div className="context-popover-actions">
          <button type="button" className="context-compact-btn" disabled={active||disabled||compacting}
            title={active?t("运行中暂不可手动整理"):t("立即无损折叠较早的大体积工具输出，原始证据完整保留")}
            onClick={()=>void runManualCompact()}>{compacting?t("正在整理…"):t("整理上下文")}</button>
          <button type="button" className="context-details-link" onClick={()=>{close();onDetails();}}>{t("查看详细记录")}</button>
        </div>}
      </div>
      )}
    </section>}
  </div>;
}

// 按运行标识查实际模型。当前配置可变，显示值要与原运行匹配。
export function RuntimeModelBadge({id,runId}:{id:string;runId?:string}){
  const view=usePanelQuery<ContextView>({queryKey:['context-usage',id],queryFn:()=>api(`/api/v2/conversations/threads/${encodeURIComponent(id)}/context`),enabled:!!id,refetchInterval:5000});
  // 用实际快照的运行 ID 绑定徽标。刚切换运行时，旧快照的模型不会显示在新一轮上。
  const request=view.data?.snapshot;
  if(!request||request.runId!==runId)return null;
  const names:Record<string,string>={planner:'规划者',executor:'执行者',reviewer:'测试者'};
  return <span id="mdl" className="pill" title="来自实际已保留请求，区别于输入区的下一轮模型配置">最近请求 · {names[request.role]||request.role} <b>{request.model.name}</b></span>;
}
