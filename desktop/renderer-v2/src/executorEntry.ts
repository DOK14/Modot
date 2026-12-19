// 将执行设置编辑为普通会话的原生执行者偏好。
// 主要引用方包括 `ApplicationSettings.tsx` 和 `ExecutionControl.tsx`。
import type {ExecutionConfig} from './generated';

const MAX_CONTEXT_LIMIT = 1024 * 1024;
const DEFAULT_COMPACT_PERCENT = 80;

export function needsExecutor(config:ExecutionConfig){
  return config.crew!=='l0'||!!config.parallelRoles||!!config.backgroundPlanner
    ||(typeof config.contextLimit==='number'&&config.contextLimit>MAX_CONTEXT_LIMIT);
}
/** Only future execution preferences change; recorded runs and limits stay intact. */
export function executorConfig(config:ExecutionConfig):ExecutionConfig{
  const contextLimit=typeof config.contextLimit==='number'&&config.contextLimit>MAX_CONTEXT_LIMIT
    ? MAX_CONTEXT_LIMIT : config.contextLimit;
  return needsExecutor(config)?{...config,crew:'l0',parallelRoles:false,backgroundPlanner:false,
    ...(typeof contextLimit==='number'?{contextLimit}:{})}:config;
}
export function executorBody(config:ExecutionConfig){
  const value=executorConfig(config);
  const compactThresholdPercent=typeof value.compactThresholdPercent==='number'
    ? Math.max(50,Math.min(95,Math.round(value.compactThresholdPercent)))
    : DEFAULT_COMPACT_PERCENT;
  return {crew:value.crew,maxTurns:value.maxTurns,modelCalls:value.modelCalls,charter:value.charter,
    parallelRoles:false,backgroundPlanner:false,workerContinuation:value.workerContinuation??'parent-run',
    ...(typeof value.contextLimit==='number'?{contextLimit:value.contextLimit}:{}),
    compactThresholdPercent,
    expectedRevision:value.revision};
}
