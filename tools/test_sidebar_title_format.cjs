// 侧栏方案 C：子任务行去掉与引擎徽章重复的标题前缀（仅展示层，原标题保留在 tooltip / 重命名）。
// 用法：node tools/test_sidebar_title_format.cjs
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "..");
const ts = require(path.join(root, "desktop", "renderer-v2", "node_modules", "typescript"));
const src = fs.readFileSync(path.join(root, "desktop", "renderer-v2", "src", "conversationSidebarGroups.ts"), "utf8");
const js = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const mod = { exports: {} };
new Function("require", "module", "exports", js)(
  (id) => (id === "./cliEnginesApi" ? { engineBadgeMeta: () => ({}) } : require(id)),
  mod,
  mod.exports,
);
const { formatSidebarThreadTitle: f } = mod.exports;

assert.equal(f("Codex: 渲染 v2 商业宣传片", "Codex", "codex", true), "渲染 v2 商业宣传片");
assert.equal(f("WorkBuddy: 生成分镜图", "WorkBuddy", "workbuddy", true), "生成分镜图");
assert.equal(f("Grok: 端到端验收幻灯片", "Grok", "grok", true), "端到端验收幻灯片");
assert.equal(f("[AGY] 架构总控", "AGY", "agy", true), "架构总控");
assert.equal(f("Antigravity：前端界面", "AGY", "agy", true), "前端界面");
// 前缀与实际引擎不一致时保留原文，避免误导。
assert.equal(f("Codex: 渲染 v2", "AGY", "agy", true), "Codex: 渲染 v2");
// 普通中文冒号标题不受影响。
assert.equal(f("只做规划不改文件: 如何实现", "AGY", "agy", true), "只做规划不改文件: 如何实现");
// 未展示徽章时不做裁剪。
assert.equal(f("Codex: 渲染 v2", "Codex", "codex", false), "Codex: 渲染 v2");
// 前缀后为空时保留原文。
assert.equal(f("Codex:", "Codex", "codex", true), "Codex:");

console.log("PASS sidebar title prefix formatting (9/9)");
