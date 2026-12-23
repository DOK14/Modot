// 运行记录、选择与预设都按当前检出目录归属，输出交接绑定原进程。
import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, loadJSON, saveJSON } from "./client";
import type { ProcessRun } from "./domain";
import { commandArguments } from "./runCommand";
import { toolExcerpt, type ToolHandoff } from "./ToolHandoff";
import { useWorkspaceState } from "./WorkroomWorkspaceState";

type Preset = { name: string; argv: string[] };
type TransportBlocks = { terminal: string | null; debug: string | null };

export function useWorkroomRunSettings(owner: string) {
  const [bottom, setBottom] = useWorkspaceState(owner, "bottom", () => loadJSON("workroom-bottom:" + owner, "checks"));
  const [selectedRun, setSelectedRun] = useWorkspaceState<ProcessRun | null>(owner, "selectedRun", null);
  useEffect(() => { saveJSON("workroom-bottom:" + owner, bottom); }, [bottom]);
  const [argvText, setArgvText] = useWorkspaceState(owner, "argvText", '["python", "-m", "pytest"]');
  const [presetName, setPresetName] = useWorkspaceState(owner, "presetName", "Python 测试");
  const [presetBaseline, setPresetBaseline] = useWorkspaceState(owner, "presetBaseline",
    { name: "Python 测试", argv: '["python", "-m", "pytest"]', saved: false });
  const [pendingPreset, setPendingPreset] = useWorkspaceState<Preset | null>(owner, "pendingPreset", null);
  const [commandLocks] = useWorkspaceState(owner, "commandLocks", () => new Set<string>());
  const [runPending, setRunPending] = useWorkspaceState(owner, "runPending", false);
  const [presetPending, setPresetPending] = useWorkspaceState(owner, "presetPending", false);
  const [commandStatus, setCommandStatus] = useWorkspaceState(owner, "commandStatus", "");
  const configDirty = !presetBaseline.saved || presetName !== presetBaseline.name || argvText !== presetBaseline.argv;
  let argvError = "";
  try { commandArguments(argvText); } catch (error) { argvError = (error as Error).message; }

  return {
    bottom, setBottom, selectedRun, setSelectedRun, argvText, setArgvText, presetName, setPresetName,
    setPresetBaseline, pendingPreset, setPendingPreset, commandLocks,
    runPending, setRunPending, presetPending, setPresetPending, commandStatus, setCommandStatus, configDirty, argvError,
  };
}

type RuntimeOptions = {
  owner: string;
  workspaceId: string;
  workspace?: string;
  base: string;
  visible: boolean;
  settings: ReturnType<typeof useWorkroomRunSettings>;
  bottomOpen: boolean;
  configOpen: boolean;
  setBottomOpen: (value: boolean) => void;
  setConfigOpen: (value: boolean) => void;
  transportBlocks?: TransportBlocks;
  policyError: boolean;
  handoffBusy: boolean;
  setHandoffBusy: (value: boolean) => void;
  setHandoffPreview: (value: ToolHandoff) => void;
  refresh: () => Promise<unknown>;
  fail: (error: unknown) => void;
};

export function useWorkroomRuntime({
  owner, workspaceId, workspace, base, visible, settings, bottomOpen, configOpen, setBottomOpen, setConfigOpen,
  transportBlocks, policyError, handoffBusy, setHandoffBusy, setHandoffPreview, refresh, fail,
}: RuntimeOptions) {
  const {
    bottom, setBottom, selectedRun, setSelectedRun, argvText, setArgvText, presetName, setPresetName,
    setPresetBaseline, pendingPreset, setPendingPreset, commandLocks,
    runPending, setRunPending, presetPending, setPresetPending, commandStatus, setCommandStatus, configDirty, argvError,
  } = settings;
  // 缺少可核对的宿主策略时保留阻断提示。
  const unknownTransport = policyError ? "暂时无法确认运行权限。" : "正在核对运行权限…";
  const terminalBlock = policyError || !transportBlocks ? unknownTransport : transportBlocks.terminal;
  const debugBlock = policyError || !transportBlocks ? unknownTransport : transportBlocks.debug;
  const checks = useQuery<{ processes: ProcessRun[] }>({
    queryKey: ["checks", workspace],
    queryFn: () => api(base + "/checks"),
    enabled: visible && !!workspace,
    staleTime: 2000,
    placeholderData: (prev) => prev,
    refetchInterval: visible ? 2000 : false,
  });
  const currentRun = selectedRun?.workspaceId === workspaceId
    ? checks.data?.processes.find(run => run.id === selectedRun.id) || selectedRun : null;
  useEffect(() => {
    if (currentRun) saveJSON("selected-run-" + workspaceId, currentRun.id);
  }, [currentRun?.id, workspaceId]);
  useEffect(() => {
    if (!currentRun && checks.data) {
      const saved = loadJSON("selected-run-" + workspaceId, "");
      const found = checks.data.processes.find(run => run.id === saved);
      if (found) setSelectedRun(found);
    }
  }, [checks.data, workspaceId]);
  const presets = useQuery<{ presets: Preset[] }>({
    queryKey: ["presets", workspace],
    queryFn: () => api(base + "/presets"),
    enabled: visible && !!workspace && (bottomOpen || configOpen),
  });
  const selectedChecks = checks.data?.processes || [];

  function showTool(value: string) {
    setBottom(value);
    setBottomOpen(true);
  }

  async function runCheck() {
    if (commandLocks.has("run")) return;
    try {
      const argv = commandArguments(argvText);
      commandLocks.add("run");
      setRunPending(true);
      setCommandStatus("正在提交运行…");
      const run = await api<ProcessRun>(base + "/checks", { argv });
      setSelectedRun(run);
      showTool("checks");
      setCommandStatus("已提交运行 · " + presetName);
      void refresh();
    } catch (error) {
      setCommandStatus(error instanceof Error ? error.message : String(error));
      showTool("checks");
      if (argvError) setConfigOpen(true);
    } finally {
      commandLocks.delete("run");
      setRunPending(false);
    }
  }

  function stopRun() {
    if (!currentRun) return;
    void api("/api/v2/processes/" + encodeURIComponent(currentRun.id) + "/stop", {})
      .then(() => checks.refetch()).catch(fail);
  }

  async function savePreset() {
    if (commandLocks.has("preset")) return;
    const snapshot = { name: presetName, argv: argvText };
    try {
      const argv = commandArguments(snapshot.argv);
      if (!snapshot.name.trim()) throw Error("请输入预设名称。");
      if (!presets.data || presets.error) throw Error("请先成功读取现有预设，再保存配置。");
      commandLocks.add("preset");
      setPresetPending(true);
      setCommandStatus("正在保存配置…");
      await api(base + "/presets", {
        presets: [...presets.data.presets.filter(preset => preset.name !== snapshot.name), { name: snapshot.name, argv }],
      });
      setPresetBaseline({ ...snapshot, saved: true });
      setCommandStatus("配置已保存 · " + snapshot.name);
      void refresh();
    } catch (error) {
      setCommandStatus(error instanceof Error ? error.message : String(error));
    } finally {
      commandLocks.delete("preset");
      setPresetPending(false);
    }
  }

  function applyPreset(preset: Preset) {
    const argv = JSON.stringify(preset.argv);
    setPresetName(preset.name);
    setArgvText(argv);
    setPresetBaseline({ name: preset.name, argv, saved: true });
    setPendingPreset(null);
  }

  function choosePreset(preset: Preset) {
    if (configDirty) setPendingPreset(preset);
    else applyPreset(preset);
  }

  async function terminal() {
    if (terminalBlock) {
      showTool("terminal");
      return;
    }
    try {
      const run = await api<ProcessRun>(base + "/terminals", { confirm: true });
      setSelectedRun(run);
      showTool("terminal");
      await refresh();
    } catch (error) {
      // 若工作区已有运行中终端，刷新并自动切回该活跃终端，避免用户被拦在空白面板。
      try {
        const res = await api<{ processes?: (ProcessRun & { started?: number })[] }>(base + "/terminals");
        const active = (res.processes ?? [])
          .filter(p => p.kind === "terminal" && (p.state === "running" || p.state === "starting"))
          .sort((a, b) => (b.started ?? 0) - (a.started ?? 0))[0];
        if (active) {
          setSelectedRun(active);
          showTool("terminal");
          await refresh();
          return;
        }
      } catch {}
      fail(error);
    }
  }

  // 保留本次输出位置、退出状态及截断信息。
  async function previewRun() {
    if (!currentRun || handoffBusy) return;
    const run = currentRun;
    setHandoffBusy(true);
    try {
      const result = await api("/api/v2/processes/" + encodeURIComponent(run.id) + "/output?after=0");
      setHandoffPreview(toolExcerpt("运行结果：" + run.argv.join(" "),
        { workspace: run.workspaceId, runId: run.id, revision: run.revision, state: result.process.state,
          exitCode: result.process.exitCode, outputBytesThrough: result.next, outputNotice: result.outputNotice || null },
        result.text, !!result.hasMore || result.process.state === "running" || !!result.outputNotice));
    } catch (error) {
      fail(error);
    } finally {
      setHandoffBusy(false);
    }
  }

  function attachLog(text: string) {
    setHandoffPreview(toolExcerpt("运行输出", { workspace: owner, processId: currentRun?.id, revision: currentRun?.revision }, text, true));
  }

  return {
    bottom, setBottom, currentRun, selectedChecks, setSelectedRun, checks, presets, terminalBlock, debugBlock,
    argvError, argvText, setArgvText, presetName, setPresetName, pendingPreset, setPendingPreset,
    configDirty, runPending, presetPending, commandStatus,
    showTool, runCheck, stopRun, savePreset, applyPreset, choosePreset, terminal, previewRun, attachLog,
  };
}
