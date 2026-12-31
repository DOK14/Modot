// 展示当前工作区的运行配置、记录、输出以及终端和调试入口。
import type { ReactNode } from "react";
import type { GitState, ProcessRun, WorkspaceSummary } from "./domain";
import { useUiLanguage } from "./UiLanguage";
import { UiIcon } from "./UiIcon";
import { TerminalPane, DebugPane } from "./Panels";
import { ProblemsPane } from "./ProblemsPane";
import { WorkroomPresetSelect } from "./WorkroomPresetSelect";
import type { useWorkroomRuntime } from "./useWorkroomRuntime";

const panelOptions = [
  ["checks", "输出"], ["problems", "问题位置"], ["evidence", "历史证据"],
  ["terminal", "交互终端"], ["debug", "Python 调试"], ["jobs", "旧任务记录"],
];
const runStateLabels: Record<string, string> = {
  running: "运行中", completed: "已结束", failed: "未成功", stopped: "已停止", cancelled: "已取消", timed_out: "已超时",
};

type RunPanelProps = {
  runtime: ReturnType<typeof useWorkroomRuntime>;
  visible: boolean;
  w?: WorkspaceSummary;
  git?: Pick<GitState, "revision">;
  activePath?: string;
  bottomOpen: boolean;
  setBottomOpen: (value: boolean) => void;
  configOpen: boolean;
  setConfigOpen: (value: boolean) => void;
  breakLine: number;
  setBreakLine: (value: number) => void;
  fail: (error: unknown) => void;
  openFile: (path: string, line?: number) => Promise<boolean>;
  navigateStack: (path: string, line: number) => void;
  children: ReactNode;
};

export function WorkroomRunPanel({
  runtime, visible, w, git, activePath, bottomOpen, setBottomOpen, configOpen, setConfigOpen,
  breakLine, setBreakLine, fail, openFile, navigateStack, children,
}: RunPanelProps) {
  const { t } = useUiLanguage();
  const {
    bottom, setBottom, currentRun, selectedChecks, setSelectedRun, presets, terminalBlock, debugBlock,
    argvError, argvText, setArgvText, presetName, setPresetName, configDirty, runPending, presetPending,
    commandStatus, stopRun, savePreset, choosePreset, terminal, attachLog,
  } = runtime;
  const isHistorical = (run: ProcessRun) => !!(run.revision && git?.revision && run.revision !== git.revision);
  const runStatus = currentRun ? [
    runStateLabels[currentRun.state] || currentRun.state,
    currentRun.exitCode !== null && "退出 " + currentRun.exitCode,
    isHistorical(currentRun) && "历史版本",
  ].filter(Boolean).join(" · ") : t(selectedChecks.some(run => run.state === "running")
    ? "有进程运行中，可展开选择记录" : "尚无选中的运行记录");

  return <section className={'bottom-panel'+(bottomOpen?'':' is-collapsed')} aria-label={t("运行与输出")}>
    <div className="workroom-run-bar">
      <button type="button" aria-label={t(bottomOpen?'收起运行区':'展开运行区')} aria-expanded={bottomOpen} onClick={()=>setBottomOpen(!bottomOpen)}><UiIcon name="terminal" size="md"/>{t("运行与输出")} <UiIcon name={bottomOpen?'chevron-down':'chevron-up'} size="sm"/></button>
      <span className={"run-result" + (currentRun?.state === "running" || currentRun?.exitCode ? " run-attention" : "")}
        role="status">{runStatus}</span>
      {bottomOpen&&<button type="button" onClick={()=>{setConfigOpen(!(configOpen&&bottom==='checks'));setBottom('checks');}} aria-expanded={configOpen&&bottom==='checks'}>{t("配置")}</button>}
      {runPending&&<small role="status">正在提交运行…</small>}{argvError&&<small>命令配置有误</small>}
    </div>
    <div className="workroom-run-content" hidden={!bottomOpen}>
    <div className="workroom-run-controls">
      <select aria-label="运行面板" value={bottom} onChange={event=>setBottom(event.target.value)}>
        {panelOptions.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select>
      <WorkroomPresetSelect presets={presets.data?.presets} current={presetName} dirty={configDirty} onChoose={choosePreset}/>
      <select className="run-record" aria-label="选择运行" value={currentRun?.id || ""}
        onChange={event => setSelectedRun(selectedChecks.find(run => run.id === event.target.value) || null)}>
        <option value="">选择运行记录</option>
        {selectedChecks.map(run => <option key={run.id} value={run.id}>
          {run.argv.join(" ")} · {run.state}{isHistorical(run) ? " · 历史版本" : ""}
        </option>)}
      </select>
      {currentRun?.pid&&<small>PID {currentRun.pid}</small>}
      {currentRun?.state==="running"&&<button type="button" onClick={stopRun}>{t("停止此命令")}</button>}
    </div>
    {commandStatus&&<p className="command-feedback" role="status">{commandStatus}</p>}
    {presets.error&&<p className="command-feedback" role="alert">运行预设读取失败。<button type="button" onClick={()=>void presets.refetch()}>重试预设</button></p>}
    {bottom === "problems" && (
      <ProblemsPane
        run={currentRun}
        visible={visible&&bottomOpen}
        onOpen={navigateStack}
        onError={fail}
      />
    )}
    {bottom === "checks" && (
      <>
        {configOpen&&<div className="run-config" aria-label="运行命令配置">
          <label>预设名称<input aria-label="运行配置名称" value={presetName} onChange={event=>setPresetName(event.target.value)}/></label>
          <label className="command-arguments">命令参数（JSON 数组）<input aria-label="运行命令 argv" value={argvText} onChange={event=>setArgvText(event.target.value)}/></label>
          {argvError&&<p role="alert">{argvError}</p>}
          {!presetName.trim()&&<p role="alert">请输入预设名称。</p>}
          <small role="status">{configDirty?'配置有未保存的编辑。':'使用已保存预设。'}</small>
          <button type="button" disabled={presetPending||!!argvError||!presetName.trim()||!presets.data||!!presets.error} onClick={()=>void savePreset()}>{presetPending?'保存配置中…':'保存配置'}</button>
          <button type="button" onClick={()=>setConfigOpen(false)}>完成配置</button>
        </div>}
        {currentRun ? (
          <TerminalPane
            key={currentRun.id}
            run={currentRun}
            visible={visible&&bottomOpen}
            onError={fail}
            onAttach={attachLog}
            attachLabel="交给会话"
            onNavigate={navigateStack}
          />
        ) : (
          <p className="muted">
            选择预设或配置运行命令后开始。输出保留代码版本和退出状态。
          </p>
        )}
      </>
    )}
    {bottom === "terminal" && (
      <>
        <div className="tool-title">
          <span>用户交互终端 · 使用当前用户权限</span>
          <button disabled={!w?.capabilities.pty||!!terminalBlock} onClick={terminal}>
            新建真实终端
          </button>
          {terminalBlock && <small role="status">{terminalBlock}</small>}
          {!terminalBlock && !w?.capabilities.pty && (
            <small>{navigator.platform.startsWith("Win") ? "需要后端 pywinpty / Windows ConPTY"
              : t("当前后端没有可用的交互终端运行时。")}</small>
          )}
        </div>
        {currentRun?.kind === "terminal" && (
          <TerminalPane
            key={currentRun.id}
            run={currentRun}
            visible={visible&&bottomOpen}
            onError={fail}
            onAttach={attachLog}
            attachLabel="交给会话"
            onNavigate={navigateStack}
          />
        )}
      </>
    )}
    {bottom === "debug" && w && (
      <>
        <label>
          断点行{" "}
          <input
            aria-label="断点行"
            type="number"
            min={1}
            value={breakLine}
            onChange={(e) => setBreakLine(Number(e.target.value))}
          />
        </label>
        <DebugPane
          key={w.id}
          workspace={w}
          blockedReason={debugBlock}
          file={activePath || ""}
          line={breakLine}
          onOpen={openFile}
          onError={fail}
        />
      </>
    )}
      {children}
    </div>
  </section>;
}
