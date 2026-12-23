// 准备并运行桌面发布构建，将生成物写入对应打包目录。
// 主要引用或加载入口包括 `desktop/package.json`。
const path = require("node:path");
const fs = require("node:fs");
const { spawnSync } = require("node:child_process");
const { prepare, loadProductConfig } = require("./prepare-python.cjs");
const { verifyReleaseBackend } = require("./verify-release-backend.cjs");
const desktop = path.resolve(__dirname, "..");
const pilot = process.argv.includes("--pilot");
function argValue(flag) {
  const idx = process.argv.indexOf(flag);
  return idx >= 0 && idx + 1 < process.argv.length ? process.argv[idx + 1] : null;
}
const explicitProductPath = argValue("--product-config");
const productConfig = explicitProductPath ? loadProductConfig(explicitProductPath) : null;
const renderer = path.join(desktop, "renderer-v2");
for (const args of [
  [path.join(renderer, "node_modules", "typescript", "bin", "tsc"), "--noEmit"],
  [path.join(renderer, "node_modules", "vite", "bin", "vite.js"), "build"],
]) {
  const result = spawnSync(process.execPath, args, {
    cwd: renderer,
    stdio: "inherit",
    windowsHide: true,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status || 1);
}
const outputParent = process.env.HARNESS_BUILD_ROOT
  ? path.resolve(process.env.HARNESS_BUILD_ROOT)
  : path.join(desktop, "..", "..", "acceptance");
fs.mkdirSync(outputParent, { recursive: true });
const output = fs.mkdtempSync(
  path.join(outputParent, "release-build-"),
);
const stage = prepare({ pilot, productConfig, releaseOutput: output });
const mode = process.argv.includes("--nsis")
  ? ["--win", "nsis", "--x64"]
  : ["--dir", "--win", "--x64"];
const builderCfg = productConfig?.builderConfig
  ? path.resolve(desktop, productConfig.builderConfig)
  : path.join(desktop, pilot ? "electron-builder.pilot.yml" : "electron-builder.yml");
const args = [
  path.join(
    desktop,
    "node_modules",
    "electron-builder",
    "out",
    "cli",
    "cli.js",
  ),
  ...mode,
  "--publish", "never",
  "--config",
  builderCfg,
  "--config.directories.app=" + stage,
  "--config.directories.output=" + output,
];
if (process.env.HARNESS_ELECTRON_DIST)
  args.push(
    "--config.electronDist=" + path.resolve(process.env.HARNESS_ELECTRON_DIST),
  );
const exeName = productConfig?.exeName || (pilot ? "Modot Pilot.exe" : "Harness.exe");
const result = spawnSync(process.execPath, ["--require", path.join(__dirname, "windows-package-io.cjs"), ...args], {
  cwd: desktop,
  env: {
    ...process.env,
    PATH:
      path.dirname(process.execPath) +
      path.delimiter +
      (process.env.PATH || ""),
    CSC_IDENTITY_AUTO_DISCOVERY: "false",
    HARNESS_BUILD_EXE: path.join(output, "win-unpacked", exeName),
  },
  stdio: "inherit",
  windowsHide: true,
});
if (result.status === 0)
  verifyReleaseBackend(path.join(output, "win-unpacked", "resources", "app.asar.unpacked"), undefined, {
    extraLoopModules: productConfig?.extraVerifyModules || [],
  });
fs.writeFileSync(
  path.join(output, "build-source.json"),
  JSON.stringify({ stage, exitCode: result.status }, null, 2),
);
console.log(JSON.stringify({ stage, output, exitCode: result.status }));
process.exitCode = result.status || (result.error ? 1 : 0);
