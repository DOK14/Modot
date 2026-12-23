// 独立的 Modot CLI Hub 打包与更新清单生成脚本（仅存于私有 modot-cli-hub 仓库）。
// 复用共享的 scripts/build-release.cjs，通过 --product-config clihub/product.json 注入品牌与更新频道，
// 构建完成后自动校验元数据并生成 SHA256SUMS.txt、updates/clihub.json（GitHub Pages）与 clihub-update.json（Release 附件）。
const fs = require("node:fs");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { buildManifest, sha256File } = require("../scripts/generate-update-manifest.cjs");

const clihubDir = __dirname;
const desktop = path.resolve(clihubDir, "..");
const productConfigPath = path.join(clihubDir, "product.json");

function parseArgs(argv) {
  const opts = {
    mode: "nsis",
    outDir: process.env.HARNESS_RELEASE_DIR || "",
    notesFile: "",
    mergeManifest: "",
    tag: "",
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = () => {
      if (i + 1 >= argv.length) throw Error(`Missing value for ${arg}`);
      return argv[++i];
    };
    if (arg === "--nsis") opts.mode = "nsis";
    else if (arg === "--dir") opts.mode = "dir";
    else if (arg === "--out-dir") opts.outDir = next();
    else if (arg === "--notes-file") opts.notesFile = next();
    else if (arg === "--merge-manifest") opts.mergeManifest = next();
    else if (arg === "--tag") opts.tag = next();
    else throw Error(`Unknown argument: ${arg}`);
  }
  return opts;
}

function parseBuildSummaryFromStdout(stdout) {
  const lines = String(stdout || "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    if (lines[i].startsWith("{") && lines[i].endsWith("}")) {
      try {
        const parsed = JSON.parse(lines[i]);
        if (parsed && typeof parsed.output === "string" && typeof parsed.stage === "string") {
          return parsed;
        }
      } catch {}
    }
  }
  return null;
}

function main() {
  const opts = parseArgs(process.argv.slice(2));
  const product = JSON.parse(fs.readFileSync(productConfigPath, "utf8"));
  const overrides = product.packageOverrides || {};
  const version = String(overrides.version || "").trim();
  const channel = String(overrides.updateChannel || "clihub").trim();
  const repo = String(overrides.updateConfig?.repo || "DOK14/Modot").trim();
  const productName = String(overrides.productName || "Modot CLI Hub").trim();
  if (!version) throw Error("clihub/product.json 缺少 packageOverrides.version");
  if (channel !== "clihub") throw Error(`clihub/product.json 的 updateChannel 必须为 clihub，实际为: ${channel}`);

  const buildScript = path.join(desktop, "scripts", "build-release.cjs");
  const buildArgs = [
    buildScript,
    "--product-config",
    path.relative(desktop, productConfigPath),
    opts.mode === "nsis" ? "--nsis" : "--dir",
  ];

  // 使用 pipe 收集最后一行 JSON 输出，同时原样回显到终端方便排查构建日志。
  const run = spawnSync(process.execPath, buildArgs, {
    cwd: desktop,
    env: process.env,
    encoding: "utf8",
    windowsHide: true,
    maxBuffer: 64 * 1024 * 1024,
  });
  if (run.stdout) process.stdout.write(run.stdout);
  if (run.stderr) process.stderr.write(run.stderr);
  if (run.error) throw run.error;
  if (run.status !== 0) process.exit(run.status || 1);

  const buildInfo = parseBuildSummaryFromStdout(run.stdout);
  if (!buildInfo) throw Error("无法从 scripts/build-release.cjs 输出解析构建目录");

  // 强校验暂存区 package.json 中的版本号与更新频道，避免发错包或串频道。
  const stagedPkg = JSON.parse(fs.readFileSync(path.join(buildInfo.stage, "package.json"), "utf8"));
  if (stagedPkg.version !== version) {
    throw Error(`暂存区版本不一致: expected=${version}, actual=${stagedPkg.version}`);
  }
  if (stagedPkg.updateChannel !== "clihub") {
    throw Error(`暂存区更新频道错误: expected=clihub, actual=${stagedPkg.updateChannel}`);
  }
  if (!fs.existsSync(path.join(buildInfo.stage, "app-updater.cjs"))) {
    throw Error("暂存区缺少 app-updater.cjs");
  }

  if (opts.mode !== "nsis") {
    console.log(JSON.stringify({ mode: "dir", version, channel, stage: buildInfo.stage, output: buildInfo.output }, null, 2));
    return;
  }

  const expectedExeName = `Modot-CLI-Hub-${version}-x64-Setup.exe`;
  const builtExePath = path.join(buildInfo.output, expectedExeName);
  if (!fs.existsSync(builtExePath)) {
    throw Error(`未找到构建产物安装包: ${builtExePath}`);
  }

  const releaseDir = opts.outDir ? path.resolve(opts.outDir) : buildInfo.output;
  fs.mkdirSync(releaseDir, { recursive: true });

  const finalExePath = path.join(releaseDir, expectedExeName);
  if (path.resolve(builtExePath) !== path.resolve(finalExePath)) {
    fs.copyFileSync(builtExePath, finalExePath);
  }

  const stat = fs.statSync(finalExePath);
  const sha256 = sha256File(finalExePath);
  const shaFilePath = path.join(releaseDir, "SHA256SUMS.txt");
  fs.writeFileSync(shaFilePath, `${sha256}  ${expectedExeName}\n`, "utf8");

  const notes = opts.notesFile ? fs.readFileSync(path.resolve(opts.notesFile), "utf8") : "";
  const existingManifest =
    opts.mergeManifest && fs.existsSync(path.resolve(opts.mergeManifest))
      ? JSON.parse(fs.readFileSync(path.resolve(opts.mergeManifest), "utf8"))
      : null;

  const manifest = buildManifest({
    channel,
    version,
    tag: opts.tag || `clihub-v${version}`,
    repo,
    productName,
    notes,
    artifacts: {
      "win32-x64": { filePath: finalExePath },
    },
    existingManifest,
  });

  const manifestJson = JSON.stringify(manifest, null, 2) + "\n";
  const pagesManifestPath = path.join(releaseDir, "updates", "clihub.json");
  const releaseManifestPath = path.join(releaseDir, "clihub-update.json");
  fs.mkdirSync(path.dirname(pagesManifestPath), { recursive: true });
  fs.writeFileSync(pagesManifestPath, manifestJson, "utf8");
  fs.writeFileSync(releaseManifestPath, manifestJson, "utf8");

  const summary = {
    productName,
    channel,
    version,
    tag: manifest.tag,
    repo,
    installer: {
      fileName: expectedExeName,
      path: finalExePath,
      size: stat.size,
      sha256,
    },
    manifests: {
      pages: pagesManifestPath,
      releaseAsset: releaseManifestPath,
    },
    sha256Sums: shaFilePath,
    stage: buildInfo.stage,
    buildOutput: buildInfo.output,
    builtAt: new Date().toISOString(),
  };
  const summaryPath = path.join(releaseDir, "build-summary.json");
  fs.writeFileSync(summaryPath, JSON.stringify(summary, null, 2) + "\n", "utf8");
  console.log("\n=== Modot CLI Hub Release Ready ===");
  console.log(JSON.stringify(summary, null, 2));
}

if (require.main === module) {
  main();
}
