// Source-native acceptance groups. Each uses a fresh profile and local SSE;
// process families are closed before the next group. No desktop input.
const fs = require("node:fs"),
  path = require("node:path"),
  cp = require("node:child_process");
const root = process.env.HARNESS_TEST_ROOT,
  exe = process.env.HARNESS_ELECTRON;
if (!root || !exe || !process.env.HARNESS_PYTHON || !process.env.HARNESS_GIT)
  throw Error(
    "HARNESS_TEST_ROOT/HARNESS_ELECTRON/HARNESS_PYTHON/HARNESS_GIT required",
  );
const groups = {
  general: ["ATTACHMENTS", "DOCUMENTS", "ARTIFACTS", "IMAGES", "DELIVERY"],
  output: ["CODE", "OUTPUT_LIMITS"],
  evidence: ["CODE", "EVIDENCE", "CORRECTIONS", "QUESTIONS"],
  restoration: ["CODE", "EVIDENCE", "RESTORATIONS"],
  runtime: ["CODE", "DEBUG", "PREVIEWS"],
  delivery: ["CODE", "EVIDENCE", "DELIVERY"],
  delegation: ["CODE", "DELEGATIONS", "DELEGATION_EDIT"],
  parallel: ["SUBTASKS", "INTEGRATIONS"],
  context_children: ["SUBTASKS", "INTEGRATIONS", "CONTEXT_CHILDREN"],
  discussion: ["ARTIFACTS", "DISCUSSIONS"],
  stages: ["CODE", "STAGES"],
  streaming: ["STREAMING"],
  role_layout: ["ROLE_LAYOUT"],
  thought_context: ["THOUGHT_CONTEXT"],
  presentation_approval: ["PRESENTATION_APPROVAL"],
  review: ["CODE", "CODE_FEEDBACK"],
  bootstrap: ["CODE", "BOOTSTRAP"],
  sidebar: ["SIDEBAR"],
  sidebar_layout:["SIDEBAR_LAYOUT"],
  plugins: ["PLUGINS"],
  compact_activity: ["COMPACT_ACTIVITY"],
  tools: ["TOOL_HANDOFF"],
  restore_ui: ["RESTORE_UI"],
  surfaces:["SURFACES"],
  memory_v3:["MEMORY_V3"],
  model_discovery: ["MODEL_DISCOVERY"],
  simple_controls: ["SIMPLE_CONTROLS"],
  context: ["CONTEXT"],
  migration: ["CONTEXT", "MIGRATION"],
};
const selected = process.argv.slice(2);
for (const name of selected)
  if (!groups[name]) throw Error("Unknown group " + name);
fs.mkdirSync(root, { recursive: true });
const stamp = Date.now(),
  results = [],
  report = path.join(root, "native-suite-" + stamp + ".json");
(async () => {
  for (const [name, flags] of Object.entries(groups)) {
    if (selected.length && !selected.includes(name)) continue;
    const env = Object.fromEntries(
      Object.entries(process.env).filter(
        ([key]) =>
          !key.startsWith("HARNESS_") && key !== "ELECTRON_RUN_AS_NODE",
      ),
    );
    Object.assign(env, {
      HARNESS_TEST_ROOT: root,
      HARNESS_PYTHON: process.env.HARNESS_PYTHON,
      ...(process.env.HARNESS_SANDBOX_PYTHON_ROOT ? {HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT} : {}),
      HARNESS_GIT: process.env.HARNESS_GIT,
      HARNESS_START_HIDDEN: "1",
      ...(process.env.HARNESS_TEST_PORT ? {HARNESS_TEST_PORT:process.env.HARNESS_TEST_PORT} : {}),
    });
    for (const flag of flags) env["HARNESS_TEST_" + flag] = "1";
    const prefix = path.join(root, "native-" + stamp + "-" + name),
      stdout = fs.openSync(prefix + ".out", "w"),
      stderr = fs.openSync(prefix + ".err", "w");
    const started = Date.now();
    const child = cp.spawn(exe, ["tools/test_conversations_electron.cjs"], {
      cwd: path.resolve(__dirname, ".."),
      env,
      windowsHide: true,
      stdio: ["ignore", stdout, stderr],
    });
    fs.closeSync(stdout);
    fs.closeSync(stderr);
    const code = await new Promise((resolve) => {
      const timer = setTimeout(() => {
        child.kill();
      }, 480000);
      child.once("error", () => {
        clearTimeout(timer);
        resolve(-1);
      });
      child.once("exit", (code) => {
        clearTimeout(timer);
        resolve(code);
      });
    });
    const lines = fs.readFileSync(prefix + ".out", "utf8").split(/\r?\n/);
    let summary;
    for (const line of lines) {
      try {
        const value = JSON.parse(line);
        if (value.out && Array.isArray(value.passed)) summary = value;
      } catch {}
    }
    const ok =
      code === 0 && summary?.error === null && summary?.errors?.length === 0;
    results.push({
      name,
      flags,
      exitCode: code,
      seconds: (Date.now() - started) / 1000,
      ok,
      summary: summary || null,
      stdout: path.basename(prefix + ".out"),
      stderr: path.basename(prefix + ".err"),
    });
    fs.writeFileSync(
      report,
      JSON.stringify(
        {
          kind: "hidden-electron-local-replay",
          realModelCalls: 0,
          humanExperience: "not-assessed",
          results,
        },
        null,
        2,
      ),
    );
    console.log(
      JSON.stringify({
        name,
        ok,
        seconds: results.at(-1).seconds,
        passed: summary?.passed.length,
        error: summary?.error || null,
        report,
      }),
      true,
    );
  }
  process.exitCode = results.some((r) => !r.ok) ? 1 : 0;
})().catch((e) => {
  console.error(e.stack);
  process.exitCode = 1;
});
