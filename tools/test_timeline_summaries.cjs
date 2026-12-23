// 验证高信息熵思考标题、工具批目标外露、最近 3 步探索归并与 MOSS 活体核心状态推导。
const assert = require("node:assert/strict");
const path = require("node:path");
const vm = require("node:vm");
const { buildSync } = require("../desktop/renderer-v2/node_modules/esbuild");

function loadTsModule(relPath) {
  const entry = path.join(__dirname, "..", relPath);
  const built = buildSync({
    entryPoints: [entry],
    bundle: true,
    format: "cjs",
    platform: "node",
    write: false,
    loader: { ".css": "empty" },
  });
  const mod = { exports: {} };
  vm.runInNewContext(built.outputFiles[0].text, {
    module: mod,
    exports: mod.exports,
    require,
    console,
    process,
    URL,
  });
  return mod.exports;
}

const summaries = loadTsModule("desktop/renderer-v2/src/timelineSummaries.ts");
const { translator } = loadTsModule("desktop/renderer-v2/src/uiMessages.ts");
const tZh = translator("zh-CN");
const tEn = translator("en");

// 1. 思考标题提炼：Markdown 小标题、去口水前缀、保护文件名里的点号
assert.equal(
  summaries.extractThoughtHeadline("**定位流中断原因**\n先检查 provider.py\n\n**确认重连计时逻辑**\n最后核对状态栏"),
  "定位流中断原因",
);
assert.equal(
  summaries.extractThoughtHeadline("**定位流中断原因**\n先检查 provider.py\n\n**确认重连计时逻辑**\n最后核对状态栏", {
    live: true,
  }),
  "确认重连计时逻辑",
);
assert.equal(
  summaries.extractThoughtHeadline("好的，接下来检查 provider.py 的 1.0.11 超时链路。然后看日志。"),
  "检查 provider.py 的 1.0.11 超时链路",
);
assert.equal(summaries.extractThoughtHeadline("先看本轮原文"), "先看本轮原文");
assert.equal(
  summaries.extractThoughtHeadline("```ts\nconst x = 1;\n```\n确认 ComposerRunStatus.tsx 的状态切换"),
  "确认 ComposerRunStatus.tsx 的状态切换",
);

// 2. 实时思考尾部视窗清洗
const liveTail = summaries.extractThoughtLiveTail("**阶段一**\n先检查 `provider.py` 与\n\n\n`provider_recovery.py`");
assert.equal(liveTail, "阶段一\n先检查 provider.py 与\nprovider_recovery.py");

// 3. 工具批处理目标外露与语义图标分类
const readCalls = [
  { id: "c1", kind: "activity", role: "executor", text: "查看 loop/provider.py", event: { seq: 1, act: "action", tool: "read_project_file", args: { relative_path: "loop/provider.py" }, state: "completed" } },
  { id: "c2", kind: "activity", role: "executor", text: "查看 loop/provider_recovery.py", event: { seq: 2, act: "action", tool: "read_project_file", args: { relative_path: "loop/provider_recovery.py" }, state: "completed" } },
  { id: "c3", kind: "activity", role: "executor", text: "搜索 request_deadline", event: { seq: 3, act: "action", tool: "search_project_code", args: { query: "request_deadline" }, state: "completed" } },
];
const readBatch = summaries.summarizeToolBatch(readCalls, tZh);
assert.equal(readBatch.title, "查阅");
assert.equal(readBatch.icon, "search");
assert.equal(readBatch.category, "read");
assert.equal(readBatch.targetPreview, "provider.py、provider_recovery.py 等 3 处");

const editCalls = [
  { id: "e1", kind: "activity", role: "executor", text: "修改 src/index.ts", event: { seq: 4, act: "action", tool: "edit_project_file", args: { relative_path: "desktop/src/index.ts" }, state: "completed" } },
  { id: "e2", kind: "activity", role: "executor", text: "修改 uiMessages.ts", event: { seq: 5, act: "action", tool: "edit_project_file", args: { relative_path: "desktop/uiMessages.ts" }, state: "completed" } },
];
const editBatch = summaries.summarizeToolBatch(editCalls, tZh);
assert.equal(editBatch.title, "修改文件");
assert.equal(editBatch.icon, "compose");
assert.equal(editBatch.category, "edit");
assert.equal(editBatch.targetPreview, "src/index.ts、uiMessages.ts");

// 4. 探索轨迹归并：保留最近 3 步高熵明细，更早纯读取压成 1 行，高价值里程碑永不吞并
const makeThoughtGroup = n => ({
  id: `th-${n}`,
  batch: false,
  items: [{
    id: `th-${n}`,
    kind: "activity",
    role: "executor",
    text: "梳理当前步骤",
    thoughtOnly: true,
    pendingExplanation: false,
    explanation: `检查第 ${n} 处模块逻辑`,
    event: { seq: n * 10, act: "think" },
  }],
});
const makeReadGroup = n => ({
  id: `rd-${n}`,
  batch: true,
  items: [{
    id: `rd-${n}-a`,
    kind: "activity",
    role: "executor",
    text: `查看 mod_${n}.ts`,
    event: { seq: n * 10 + 1, act: "action", tool: "read_project_file", args: { relative_path: `src/mod_${n}.ts` }, state: "completed" },
  }],
});
const editMilestone = {
  id: "edit-1",
  batch: false,
  items: [{
    id: "edit-1",
    kind: "activity",
    role: "executor",
    text: "修改 provider.py",
    event: { seq: 900, act: "action", tool: "edit_project_file", args: { relative_path: "loop/provider.py" }, state: "completed" },
  }],
};

// 少于 5 组时不折叠
const shortSpan = [makeThoughtGroup(1), makeReadGroup(1), makeThoughtGroup(2), makeReadGroup(2)];
assert.equal(summaries.partitionExplorationTrail(shortSpan, { allowThoughtFold: true }).length, 4);
assert.ok(summaries.partitionExplorationTrail(shortSpan, { allowThoughtFold: true }).every(e => e.kind === "group"));

// 16 组连续交替思考 + 读取（模拟用户截图里的斑马线） -> 1 条更早探索（含 13 组）+ 最近 3 步可见
const zebra16 = [];
for (let i = 1; i <= 8; i++) {
  zebra16.push(makeThoughtGroup(i), makeReadGroup(i));
}
const folded16 = summaries.partitionExplorationTrail(zebra16, { allowThoughtFold: true, keepRecent: 3 });
assert.equal(folded16.length, 4);
assert.equal(folded16[0].kind, "exploration");
assert.equal(folded16[0].groups.length, 13);
assert.deepEqual(
  Array.from(folded16.slice(1), e => e.group.id),
  ["rd-7", "th-8", "rd-8"],
);
const cluster = summaries.summarizeExplorationCluster(folded16[0].groups, tZh);
assert.equal(cluster.title, "更早探索");
assert.equal(cluster.readSteps, 6);
assert.equal(cluster.thoughtRounds, 7);
assert.match(cluster.targetPreview, /mod_1\.ts/);
assert.match(cluster.meta, /6 步查阅/);
assert.match(cluster.meta, /7 轮思考/);

// 中间穿插高价值改动里程碑时，里程碑独立保留不吞并
const withMilestone = [...zebra16.slice(0, 10), editMilestone, makeThoughtGroup(9), makeReadGroup(9)];
const parted = summaries.partitionExplorationTrail(withMilestone, { allowThoughtFold: true, keepRecent: 3 });
assert.equal(parted[0].kind, "exploration");
assert.equal(parted[0].groups.length, 7);
assert.equal(parted[4].kind, "group");
assert.equal(parted[4].group.id, "edit-1");
assert.equal(parted.length, 7);

// expand 模式下不折叠思考
const noThoughtFold = summaries.partitionExplorationTrail(zebra16, { allowThoughtFold: false });
assert.ok(noThoughtFold.every(e => e.kind === "group"));

// 5. 已完成过程统计标签
const metrics = Array.from(summaries.summarizeCompletedProcess([...zebra16.slice(0, 4), editMilestone], tZh));
assert.deepEqual(metrics, ["查阅 2 处", "修改 1 处"]);

// 6. 常驻 MOSS 活体核心推导
const runningRead = [
  { id: "t0", kind: "activity", role: "executor", thoughtOnly: true, pendingExplanation: false, explanation: "定位超时配置位置", text: "梳理当前步骤", event: { seq: 1, act: "think", at: 100 } },
  { id: "r1", kind: "activity", role: "executor", text: "读取 loop/provider.py", event: { seq: 2, act: "action", tool: "read_project_file", args: { relative_path: "loop/provider.py" }, state: "running", at: 101 } },
];
const liveScan = summaries.deriveLiveCoreActivity(runningRead, tZh);
assert.equal(liveScan.eyeMode, "scanning");
assert.equal(liveScan.title, "正在查阅 provider.py");
assert.equal(liveScan.ticker, "定位超时配置位置");

const liveEdit = summaries.deriveLiveCoreActivity([
  { id: "e1", kind: "activity", role: "executor", text: "修改 ComposerRunStatus.tsx", event: { seq: 3, act: "action", tool: "edit_project_file", args: { relative_path: "src/ComposerRunStatus.tsx" }, state: "running", at: 102 } },
], tEn);
assert.equal(liveEdit.eyeMode, "editing");
assert.equal(liveEdit.title, "Editing ComposerRunStatus.tsx");

const liveRecovery = summaries.deriveLiveCoreActivity([
  { id: "rec", kind: "activity", role: "executor", text: "响应输出中断，正在重试，任务进度保留", event: { seq: 4, act: "provider_recovery", state: "waiting", modelName: "gemini-4-neon", at: 103 } },
], tZh);
assert.equal(liveRecovery.eyeMode, "recovery");
assert.equal(liveRecovery.ticker, "当前模型：gemini-4-neon");

// 流式思考或流式正文（非过渡语）正在展示时不重复叠加第二个活体核心
assert.equal(
  summaries.deriveLiveCoreActivity([
    { id: "th", kind: "activity", role: "executor", thoughtOnly: true, pendingExplanation: true, explanation: "思考中", text: "正在梳理当前步骤", event: { seq: 1, act: "delta" } },
    runningRead[1],
  ], tZh),
  null,
);
assert.equal(
  summaries.deriveLiveCoreActivity([
    runningRead[1],
    { id: "m1", kind: "message", role: "executor", streaming: true, text: "已修复", event: { seq: 3, act: "delta" } },
  ], tZh),
  null,
);

// 7. 终端命令高信息熵摘要与敏感参数脱敏
const makeShellItem = (id, argv, state = "completed") => ({
  id,
  kind: "activity",
  role: "executor",
  text: "运行终端命令：git",
  event: { seq: 50, act: "action", tool: "run_project_shell", args: { argv }, state, at: 105 },
});
assert.equal(
  summaries.formatShellCommandLabel(makeShellItem("s1", ["git", "status", "--short"])),
  "git status --short",
);
assert.equal(
  summaries.formatShellCommandLabel(makeShellItem("s2", ["cmd.exe", "/c", "git", "commit", "-m", "feat: very long commit body here"])),
  "git commit -m",
);
assert.equal(
  summaries.formatShellCommandLabel(makeShellItem("s3", ["powershell.exe", "-NoProfile", "-Command", "dir /a"])),
  "dir /a",
);
assert.equal(
  summaries.formatShellCommandLabel(makeShellItem("s4", ["gh", "auth", "login", "--with-token", "ghp_secret123456"])),
  "gh auth login …",
);

// 运行中的 run_project_shell 活体锚点直出具体命令名
const liveShell = summaries.deriveLiveCoreActivity([makeShellItem("s5", ["git", "status", "--short"], "running")], tZh);
assert.equal(liveShell.eyeMode, "running");
assert.equal(liveShell.title, "正在运行 git status --short");

// 正在流式输出 toolPrelude 过渡语时，光学眼保持在线不断档
const livePrelude = summaries.deriveLiveCoreActivity([
  { id: "t1", kind: "activity", role: "executor", thoughtOnly: true, pendingExplanation: false, explanation: "确认暂存内容后准备提交", text: "梳理当前步骤", event: { seq: 10, act: "think", at: 100 } },
  { id: "p1", kind: "message", role: "executor", streaming: true, text: "暂存内容只有源码和图标，接下来提交。", event: { seq: 11, act: "delta", toolPrelude: true, at: 106 } },
], tZh);
assert.equal(livePrelude.eyeMode, "thinking");
assert.equal(livePrelude.title, "正在衔接下一步操作…");
assert.equal(livePrelude.ticker, "确认暂存内容后准备提交");

// 8. 活跃收揽容器内折叠更早已完成命令（保留最近 2 步，更早压成「更早步骤」）
const shellRunGroups = [
  { id: "g1", batch: false, items: [makeShellItem("g1", ["git", "status", "--short"])] },
  { id: "g2", batch: false, items: [makeShellItem("g2", ["git", "add", "."])] },
  { id: "g3", batch: false, items: [makeShellItem("g3", ["git", "diff", "--cached", "--stat"])] },
  { id: "g4", batch: false, items: [makeShellItem("g4", ["git", "commit", "-m", "init"])] },
];
const compactShells = summaries.partitionExplorationTrail(shellRunGroups, {
  allowThoughtFold: true,
  keepRecent: 2,
  minFoldCount: 2,
  includeAllCompleted: true,
});
assert.equal(compactShells.length, 3);
assert.equal(compactShells[0].kind, "exploration");
assert.equal(compactShells[0].groups.length, 2);
assert.deepEqual(Array.from(compactShells.slice(1), e => e.group.id), ["g3", "g4"]);
const shellCluster = summaries.summarizeExplorationCluster(compactShells[0].groups, tZh);
assert.equal(shellCluster.title, "更早步骤");
assert.match(shellCluster.targetPreview, /git status --short/);
assert.match(shellCluster.meta, /运行 2 次/);

// 9. 运行中尚未标 toolPrelude 的单段短过渡句暂留在收揽容器内且不断档光学眼；结构化长答复提前升出
const provisionalShort = {
  id: "prov-1",
  kind: "message",
  role: "executor",
  streaming: true,
  text: "公开仓库的 README 要以读者能直接用上为准。我先对照现在的说明和软件实际",
  event: { seq: 20, act: "delta", at: 108 },
};
const structuredReply = {
  id: "prov-2",
  kind: "message",
  role: "executor",
  streaming: true,
  text: "### 更新总结\n\n已完成以下三项改动：",
  event: { seq: 21, act: "delta", at: 109 },
};
assert.equal(summaries.isProvisionalPreludeMessage(provisionalShort), true);
assert.equal(summaries.isProvisionalPreludeMessage(structuredReply), false);
const liveWithProvisional = summaries.deriveLiveCoreActivity(
  [
    { id: "t2", kind: "activity", role: "executor", thoughtOnly: true, pendingExplanation: false, explanation: "正在构思 Mreader 项目的 README 写作方案", text: "梳理当前步骤", event: { seq: 19, act: "think", at: 107 } },
    provisionalShort,
  ],
  tZh,
  undefined,
  { holdProvisionalPrelude: true },
);
assert.equal(liveWithProvisional.eyeMode, "thinking");
assert.equal(liveWithProvisional.title, "正在衔接下一步操作…");
assert.equal(
  summaries.deriveLiveCoreActivity([structuredReply], tZh, undefined, { holdProvisionalPrelude: true }),
  null,
);

// 10. 方案 B 硬上限焦点窗 + 完整事件生命周期可探索抽屉（抽屉 ID 稳定不因新步骤顶合）
const stageNarration = {
  id: "narr-1",
  batch: false,
  items: [{
    id: "narr-1",
    kind: "message",
    role: "executor",
    text: "现有说明把怎么用和怎么编译混在一起，我再核对边界。",
    event: { seq: 1, act: "say", toolPrelude: true, at: 100 },
    progressThought: {
      id: "pt-1",
      kind: "activity",
      role: "executor",
      text: "梳理当前步骤",
      thoughtOnly: true,
      pendingExplanation: false,
      explanation: "先理清 README 结构",
      event: { seq: 0, act: "think" },
    },
  }],
};
const failedGit = {
  id: "g-fail",
  batch: false,
  items: [{
    id: "g-fail",
    kind: "activity",
    role: "executor",
    text: "运行命令：git commit",
    event: { seq: 55, act: "action", tool: "run_project_shell", state: "failed", ok: false },
  }],
};
const activeStage10 = [
  stageNarration,
  makeShellItem("g-status", ["git", "status", "--short"]),
  makeThoughtGroup(1),
  makeShellItem("g-add", ["git", "add", "."]),
  failedGit,
  makeThoughtGroup(2),
  { id: "g-commit-ok", batch: false, items: [{ id: "g-commit-ok", kind: "activity", role: "executor", text: "运行命令：git commit", event: { seq: 60, act: "action", tool: "run_project_shell", state: "completed" } }] },
  { id: "g-push-ok", batch: false, items: [{ id: "g-push-ok", kind: "activity", role: "executor", text: "运行命令：git push origin main", event: { seq: 61, act: "action", tool: "run_project_shell", state: "completed" } }] },
].map(entry => (entry.items ? entry : { id: entry.id, batch: false, items: [entry] }));

const optionB = summaries.partitionActiveStageTrail(activeStage10, { maxVisibleActions: 2 });
// 输出应严格只有：1 条高亮阶段正文 + 1 条完整历史抽屉 + 2 条最近硬动作（绝不被失败重试或思考打断）
assert.equal(optionB.entries.length, 4);
assert.equal(optionB.entries[0].kind, "group");
assert.equal(optionB.entries[0].group.id, "narr-1");
assert.equal(optionB.foldedProgressThoughtOwners.has("narr-1"), true);
assert.equal(optionB.entries[1].kind, "exploration");
// 完整历史抽屉内按原始时间序保留全部 6 步（含 pt-1、git status、th-1、git add、失败的 git commit、th-2）
assert.deepEqual(
  Array.from(optionB.entries[1].groups, g => g.id),
  ["pt-1", "g-status", "th-1", "g-add", "g-fail", "th-2"],
);
assert.deepEqual(
  Array.from(optionB.entries.slice(2), e => e.group.id),
  ["g-commit-ok", "g-push-ok"],
);
const optionBCluster = summaries.summarizeExplorationCluster(optionB.entries[1].groups, tZh, { showStepCountTitle: true });
assert.equal(optionBCluster.title, "更早 6 步");
assert.match(optionBCluster.meta, /运行 3 次/);
assert.match(optionBCluster.meta, /3 轮思考/);

// 新增一步后，抽屉 ID 保持不变（用户展开查看期间不会被顶合）
const optionBNext = summaries.partitionActiveStageTrail(
  [...activeStage10, { id: "g-tag", batch: false, items: [{ id: "g-tag", kind: "activity", role: "executor", text: "运行命令：git tag v1", event: { seq: 62, act: "action", tool: "run_project_shell", state: "completed" } }] }],
  { maxVisibleActions: 2 },
);
assert.equal(optionBNext.entries[1].id, optionB.entries[1].id);

// 用户在顶层手动展开的思考保持置顶不被折叠
const pinnedThought = summaries.partitionActiveStageTrail(activeStage10, {
  maxVisibleActions: 2,
  keepOpenIds: new Set(["th-1"]),
});
assert.ok(pinnedThought.entries.some(e => e.kind === "group" && e.group.id === "th-1"));

// 图片查看卡等中间事件卡不劈裂容器，同样按硬上限并入「更早 N 步」或保留在最近 2 步内
const imgCardGroup = {
  id: "img-1",
  batch: false,
  items: [{
    id: "img-1",
    kind: "activity",
    role: "executor",
    text: "查看图片：128x128.png",
    event: { seq: 58, act: "action", tool: "read_project_resource", eventCard: "imageView", args: { path: "icons/128x128.png" }, state: "completed" },
  }],
};
const withImageStage = [
  { id: "rd-idx", batch: false, items: [{ id: "rd-idx", kind: "activity", role: "executor", text: "查看代码：index.html", event: { seq: 57, act: "action", tool: "inspect_code", args: { relative_path: "index.html" }, state: "completed" } }] },
  imgCardGroup,
  { id: "rd-welcome", batch: false, items: [{ id: "rd-welcome", kind: "activity", role: "executor", text: "查看代码：welcome.md", event: { seq: 59, act: "action", tool: "inspect_code", args: { relative_path: "welcome.md" }, state: "completed" } }] },
];
const imgPartition = summaries.partitionActiveStageTrail(withImageStage, { maxVisibleActions: 2 });
assert.equal(imgPartition.entries.length, 3);
assert.equal(imgPartition.entries[0].kind, "exploration");
assert.deepEqual(Array.from(imgPartition.entries[0].groups, g => g.id), ["rd-idx"]);
assert.deepEqual(Array.from(imgPartition.entries.slice(1), e => e.group.id), ["img-1", "rd-welcome"]);

// 11. 子 Agent 任务目标提炼为简短摘要，剥离目录清单与约束尾注
const sub1 = summaries.summarizeSubtaskTitle(
  "只读审查 Mreader Rust 后端是否还有用户会碰到的 bug。目录：Mreader/src-tauri/src、Mreader/src-tauri/tauri.conf.json。不要改代码。",
  20,
);
assert.ok(!sub1.includes("目录"), "subtask summary must strip directory list: " + sub1);
assert.ok(!sub1.includes("不要改"), "subtask summary must strip constraint suffix: " + sub1);
assert.ok(sub1.startsWith("审查 Mreader Rust 后端"), "subtask summary should preserve core intent: " + sub1);
assert.ok(Array.from(sub1).length <= 20, "subtask summary should stay compact: " + sub1);

const sub2 = summaries.summarizeSubtaskTitle("排查登录页 token 刷新死循环，代码在 auth/refresh.ts", 22);
assert.equal(sub2, "排查登录页 token 刷新死循环");

// 12. 正式总结回复已落盘（say 到来但 end 尚未落盘）时，活体锚点必须保持关闭，绝不复现光学眼
const finalizedReply = {
  id: "say-final-1",
  kind: "message",
  role: "executor",
  streaming: false,
  roleSummary: true,
  text: "已经完成排查，以下是完整结论。",
  event: { seq: 80, act: "say", at: 200 },
};
assert.equal(
  summaries.deriveLiveCoreActivity(
    [
      { id: "act-1", kind: "activity", role: "executor", text: "查阅代码", event: { seq: 78, act: "action", tool: "inspect_code", state: "completed", at: 195 } },
      finalizedReply,
    ],
    tZh,
    undefined,
    { holdProvisionalPrelude: true },
  ),
  null,
);

// 13. 插话等待态文案：收到用户插话时显示温和响应文案，且不覆盖正在停止状态
const waitingMod = loadTsModule("desktop/renderer-v2/src/AgentWaitingPresence.tsx");
assert.equal(
  waitingMod.formatWaitingPrimaryCopy({ phase: "continuing", interjected: true }, tZh),
  "已收到插话，正在结合调整…",
);
assert.equal(
  waitingMod.formatWaitingPrimaryCopy({ phase: "waiting_model", modelLabel: "grok-4.7", interjected: true }, tZh),
  "已收到插话，等待 grok-4.7 调整…",
);
assert.equal(
  waitingMod.formatWaitingPrimaryCopy({ phase: "stopping", interjected: true }, tZh),
  "正在停止本轮运行…",
);
assert.equal(
  waitingMod.formatWaitingPrimaryCopy({ phase: "continuing", interjected: true }, tEn),
  "Interjection received, adjusting…",
);

console.log("PASS timelineSummaries unit tests (all assertions green)");
