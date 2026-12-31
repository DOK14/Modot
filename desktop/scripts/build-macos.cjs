// Source-only Apple Silicon build. The checkout and installed applications are
// never used as staging areas. Everything except the result lives in a fresh root.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const {execFileSync} = require("node:child_process");
const {loadProductConfig, stageAtlasCompiler, stageWorkroomTypes} = require("./prepare-python.cjs");
const {defaultUpdateConfig} = require("../app-updater.cjs");
const {verifyReleaseBackend} = require("./verify-release-backend.cjs");
const {sign, verify, signDmg, notarizeAndStaple} = require("./macos-sign.cjs");

const desktop = path.resolve(__dirname, "..");
const repo = path.dirname(desktop);
const pkg = require("../package.json");
const manifest = require("../release-files.json");
const pythonArchive = {
  url: "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-aarch64-apple-darwin-install_only_stripped.tar.gz",
  sha256: "d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8",
};
const run = (cmd, args, opts = {}) => execFileSync(cmd, args, {stdio: "inherit", ...opts});

function parseBuildArgs(argv = process.argv.slice(2)) {
  const opts = {
    productConfigPath: "",
    stable: false,
    noRelaunch: false,
    dmg: false,
    dmgOutDir: "",
    ci: false,
    noInstall: false,
    notarize: false,
    entitlementsPath: "",
    receiptOutPath: "",
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = () => {
      if (i + 1 >= argv.length) throw Error(`Missing value for ${arg}`);
      return argv[++i];
    };
    if (arg === "--product-config") opts.productConfigPath = next();
    else if (arg === "--stable") opts.stable = true;
    else if (arg === "--no-relaunch") opts.noRelaunch = true;
    else if (arg === "--dmg") opts.dmg = true;
    else if (arg === "--dmg-out") {
      opts.dmg = true;
      opts.dmgOutDir = next();
    } else if (arg === "--ci") {
      opts.ci = true;
      opts.noInstall = true;
      opts.noRelaunch = true;
    } else if (arg === "--no-install") opts.noInstall = true;
    else if (arg === "--notarize") opts.notarize = true;
    else if (arg === "--entitlements") opts.entitlementsPath = next();
    else if (arg === "--receipt-out") opts.receiptOutPath = next();
    else throw Error(`未知构建参数: ${arg}`);
  }
  return opts;
}

function resolveMacProductMeta(productConfigPath = "") {
  if (!productConfigPath) {
    const updateChannel = "harness";
    return {
      isCliHub: false,
      pkgName: "modot-local",
      productName: "Modot",
      appId: "org.modot.desktop.local",
      version: pkg.version,
      defaultPort: 8788,
      description: "Modot desktop",
      author: "Modot contributors",
      license: "SEE LICENSE IN LICENSE",
      updateChannel,
      updateConfig: defaultUpdateConfig(updateChannel),
      extraVerifyModules: [],
      appBundleName: "Modot.app",
      slug: "Modot",
      legacyPrefix: "Modot-local-",
      dmgPrefix: "Modot-v",
    };
  }
  const desktopCandidate = path.resolve(desktop, productConfigPath);
  const repoCandidate = path.resolve(repo, productConfigPath);
  const resolvedConfigPath =
    !fs.existsSync(desktopCandidate) && fs.existsSync(repoCandidate)
      ? repoCandidate
      : productConfigPath;
  const cfg = loadProductConfig(resolvedConfigPath);
  const overrides = cfg.packageOverrides || {};
  const productName = String(overrides.productName || "Modot CLI Hub").trim();
  const slug = productName.replace(/\s+/g, "-");
  const updateChannel = String(overrides.updateChannel || "clihub").trim();
  const defaultPort = Number.isInteger(overrides.defaultPort) && overrides.defaultPort > 0
    ? overrides.defaultPort : 8795;
  const rawLicense = String(overrides.license || "SEE LICENSE IN LICENSE");
  const normalizedLicense = rawLicense === "SEE LICENSE IN ../LICENSE" ? "SEE LICENSE IN LICENSE" : rawLicense;
  return {
    isCliHub: updateChannel === "clihub" || productName.toLowerCase().includes("cli hub"),
    pkgName: String(overrides.name || "modot-cli-hub").trim(),
    productName,
    appId: String(overrides.appId || "org.modot.clihub.desktop").trim(),
    version: String(overrides.version || pkg.version).trim(),
    defaultPort,
    description: String(overrides.description || `${productName} desktop`),
    author: String(overrides.author || "Modot contributors"),
    license: normalizedLicense,
    updateChannel,
    updateConfig: overrides.updateConfig || defaultUpdateConfig(updateChannel),
    extraVerifyModules: Array.isArray(cfg.extraVerifyModules) ? cfg.extraVerifyModules.slice() : [],
    appBundleName: `${productName}.app`,
    slug,
    legacyPrefix: `${slug}-local-`,
    dmgPrefix: `${slug}-v`,
  };
}

function copy(from, to, include = () => true) {
  fs.cpSync(from, to, {
    recursive: true, force: false, errorOnExist: true,
    filter: file => {
      if (fs.lstatSync(file).isSymbolicLink()) throw Error("源文件指向了链接 " + file);
      return path.basename(file) !== ".DS_Store" && include(file);
    },
  });
}

function buildFrontend(work) {
  const dev = path.join(work, "desktop");
  const renderer = path.join(dev, "renderer-v2");
  for (const dir of [dev, renderer]) {
    const source = dir === dev ? desktop : path.join(desktop, "renderer-v2");
    for (const name of ["package.json", "package-lock.json"])
      copy(path.join(source, name), path.join(dir, name));
    run("npm", ["ci", "--include=dev", "--ignore-scripts", "--no-audit", "--no-fund"], {cwd: dir});
  }
  run(process.execPath, ["node_modules/electron/install.js"], {cwd: dev});
  // An unpacked Electron distribution otherwise ships its sample launcher
  // and includes it in ElectronAsarIntegrity alongside our app.
  fs.rmSync(path.join(dev, "node_modules/electron/dist/Electron.app/Contents/Resources/default_app.asar"), {force: true});
  for (const name of ["src", "tsconfig.json", "vite.config.ts", "index.html"])
    copy(path.join(desktop, "renderer-v2", name), path.join(renderer, name));
  // Vite copies public/ verbatim. Stage the fonts and the bundled artwork notice.
  copy(path.join(desktop, "renderer-v2/public/github-assets-NOTICE.txt"),
    path.join(renderer, "public/github-assets-NOTICE.txt"));
  copy(path.join(desktop, "renderer-v2/public/fonts"), path.join(renderer, "public/fonts"),
    file => fs.statSync(file).isDirectory() || /\.(woff2|css)$|^LICENSE$/i.test(path.basename(file)));
  for (const name of ["viewer.js", "viewer.css", "viewer.d.ts"])
    copy(path.join(repo, "atlas-ui", name), path.join(work, "atlas-ui", name));
  run("npm", ["run", "build"], {cwd: renderer});
  return dev;
}

function stage(work, dev, meta = resolveMacProductMeta()) {
  const app = path.join(work, "app");
  const unpacked = path.join(work, "app.asar.unpacked");
  const backendFiles = Array.from(new Set([...manifest.backend, ...(manifest.backendMac || [])]));
  const desktopFiles = Array.from(new Set([...manifest.desktop, ...(manifest.desktopMac || [])]));
  for (const file of backendFiles)
    copy(path.join(repo, file), path.join(unpacked, "backend", file));
  for (const file of desktopFiles) {
    const target = file === "typescript-language-worker.cjs" ? unpacked : app;
    copy(path.join(desktop, file), path.join(target, file));
  }
  stageAtlasCompiler(unpacked, dev);
  stageWorkroomTypes(unpacked, dev);
  copy(path.join(dev, "renderer-v2/dist"), path.join(app, "renderer-v2/dist"));
  for (const file of ["LICENSE", "LICENSE.zh-CN.md", "docs/licenses/previous-modot-mit.txt"]) {
    if (fs.existsSync(path.join(repo, file))) copy(path.join(repo, file), path.join(app, file));
  }
  const renderer = path.join(dev, "renderer-v2");
  const lock = JSON.parse(fs.readFileSync(path.join(renderer, "package-lock.json"), "utf8"));
  for (const [rel, info] of Object.entries(lock.packages)) {
    if (!rel.startsWith("node_modules/") || info.dev || !fs.existsSync(path.join(renderer, rel))) continue;
    for (const name of fs.readdirSync(path.join(renderer, rel))) {
      if (/^(licen[cs]e|copying|notice)(\.|$)/i.test(name))
        copy(path.join(renderer, rel, name), path.join(app, "licenses", rel.replaceAll("node_modules/", ""), name));
    }
  }
  fs.writeFileSync(path.join(app, "package.json"), JSON.stringify({
    name: meta.pkgName,
    productName: meta.productName,
    appId: meta.appId,
    defaultPort: meta.defaultPort,
    version: meta.version,
    main: "main.js",
    author: meta.author,
    license: meta.license,
    description: meta.description,
    updateChannel: meta.updateChannel,
    updateConfig: meta.updateConfig,
  }, null, 2));
  return {app, unpacked};
}

function installPython(work, unpacked) {
  const archive = path.join(work, "python.tar.gz");
  run("/usr/bin/curl", ["-fsSL", "--retry", "2", "-o", archive, pythonArchive.url]);
  const digest = crypto.createHash("sha256").update(fs.readFileSync(archive)).digest("hex");
  if (digest !== pythonArchive.sha256) throw Error("CPython 下载与发行校验值不一致");
  // The upstream pip wheel records a temporary path from its own build host.
  run("/usr/bin/tar", ["-xzf", archive, "-C", unpacked,
    "--exclude", "*/__pycache__/*", "--exclude", "*/direct_url.json"]);
  const python = path.join(unpacked, "python/bin/python3");
  run(python, ["-I", "-B", "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
    "--only-binary=:all:", "--no-compile", "-r", path.join(desktop, "requirements-macos.txt")]);
}

function buildMacExtendInfo(meta = resolveMacProductMeta()) {
  return {
    NSScreenCaptureUsageDescription: `${meta.productName} 需要屏幕录制权限以抓取目标应用单窗画面、进行 Apple Vision 本地文字识别与小窗实时监看。`,
    NSAccessibilityUsageDescription: `${meta.productName} 需要辅助功能权限以读取目标应用控件树并在后台执行点击与输入（不抢占您的鼠标与键盘焦点）。`,
    NSMicrophoneUsageDescription: `${meta.productName} 需要麦克风权限以支持语音输入与本地语音转文字。`,
    NSSpeechRecognitionUsageDescription: `${meta.productName} 需要语音识别权限以将您的语音转写为对话文本。`,
  };
}

// Electron Builder supplies the renamed helpers, bundle IDs and Info.plist.
// The Python distribution is placed beside ASAR afterwards to keep native
// extension modules and relative interpreter symlinks intact.
function makeBundle(work, dev, dist, staged, meta = resolveMacProductMeta()) {
  const out = path.join(work, "output");
  const config = {
    appId: meta.appId,
    productName: meta.productName,
    electronVersion: require(path.join(dev, "node_modules/electron/package.json")).version,
    electronDist: dist, npmRebuild: false,
    directories: {app: staged.app, output: out},
    files: ["**/*"], asar: true,
    mac: {
      identity: null,
      hardenedRuntime: false,
      minimumSystemVersion: "14.0",
      icon: path.join(repo, "docs/images/modot-mark.svg"),
      extendInfo: buildMacExtendInfo(meta),
    },
  };
  const filename = path.join(work, "electron-builder.json");
  fs.writeFileSync(filename, JSON.stringify(config));
  const env = {...process.env, CSC_IDENTITY_AUTO_DISCOVERY: "false"};
  for (const key of Object.keys(env)) if (/^(CSC_LINK|CSC_KEY_PASSWORD|APPLE_|MAC_CSC_)/.test(key)) delete env[key];
  run(process.execPath, [path.join(dev, "node_modules/electron-builder/out/cli/cli.js"),
    "--mac", "--arm64", "--dir", "--publish", "never", "--config", filename], {cwd: dev, env});
  const app = path.join(out, "mac-arm64", meta.appBundleName);
  const res = path.join(app, "Contents/Resources");
  fs.renameSync(staged.unpacked, path.join(res, "app.asar.unpacked"));
  for (const name of ["LICENSE", "LICENSES.chromium.html"])
    fs.copyFileSync(path.join(dist, name), path.join(res, "electron-" + name));
  return app;
}

function compileMacDesktopHelper(unpacked) {
  const binDir = path.join(unpacked, "backend/bin");
  const swiftSrc = path.join(binDir, "modot-mac-desktop.swift");
  const swiftOut = path.join(binDir, "modot-mac-desktop");
  const dylibOut = path.join(binDir, "libmodot_mac_desktop.dylib");
  const addonOut = path.join(binDir, "mac-desktop-native.node");
  const bridgeSrc = path.join(desktop, "native/modot-mac-bridge.c");
  if (!fs.existsSync(swiftSrc)) throw Error("缺少 macOS 原生桌面助手源码: " + swiftSrc);
  if (!fs.existsSync(bridgeSrc)) throw Error("缺少 macOS N-API 桥接源码: " + bridgeSrc);

  const swiftFrameworks = [
    "-framework", "Foundation", "-framework", "AppKit", "-framework", "ApplicationServices",
    "-framework", "CoreGraphics", "-framework", "CoreImage", "-framework", "CoreMedia",
    "-framework", "CoreVideo", "-framework", "ImageIO", "-framework", "QuartzCore",
    "-framework", "ScreenCaptureKit", "-framework", "UniformTypeIdentifiers", "-framework", "Vision",
  ];

  // 1. Build in-process Swift shared library hosted directly inside Modot.app Electron main process.
  run("/usr/bin/swiftc", [
    "-swift-version", "5", "-O", "-target", "arm64-apple-macos14.0",
    "-parse-as-library", "-D", "MODOT_DYLIB", "-emit-library",
    "-Xlinker", "-install_name", "-Xlinker", "@loader_path/libmodot_mac_desktop.dylib",
    ...swiftFrameworks,
    "-o", dylibOut, swiftSrc,
  ]);
  fs.chmodSync(dylibOut, 0o755);

  // 2. Build ultra-thin pure-C Node-API v8 bridge linking @loader_path/libmodot_mac_desktop.dylib (zero node-gyp).
  const nodeIncludeCandidates = [
    path.resolve(path.dirname(process.execPath), "../include/node"),
    "/opt/homebrew/include/node",
    "/usr/local/include/node",
  ];
  const nodeInclude = nodeIncludeCandidates.find(dir => fs.existsSync(path.join(dir, "node_api.h")));
  const clangArgs = [
    "-arch", "arm64", "-mmacosx-version-min=14.0",
    "-bundle", "-undefined", "dynamic_lookup", "-O2", "-Wall", "-Wextra",
    "-I", path.dirname(bridgeSrc),
  ];
  if (nodeInclude) {
    clangArgs.push("-DMODOT_HAS_NODE_API_H", "-I", nodeInclude);
  }
  clangArgs.push(
    bridgeSrc,
    "-L", binDir, "-lmodot_mac_desktop",
    "-Wl,-rpath,@loader_path",
    "-o", addonOut,
  );
  run("/usr/bin/clang", clangArgs);
  fs.chmodSync(addonOut, 0o755);

  // 3. Also build standalone CLI binary for --permissions / --list-targets / headless unit tests.
  //    Keep modot-mac-desktop.swift strictly declaration-only (for -parse-as-library dylib builds)
  //    and supply a tiny ephemeral main.swift entry point solely for the CLI executable.
  const cliTmp = fs.mkdtempSync(path.join(os.tmpdir(), "modot-cli-main-"));
  const cliMain = path.join(cliTmp, "main.swift");
  try {
    fs.writeFileSync(cliMain, "runMacDesktopCLI()\n");
    run("/usr/bin/swiftc", [
      "-swift-version", "5", "-O", "-target", "arm64-apple-macos14.0",
      ...swiftFrameworks,
      "-o", swiftOut, swiftSrc, cliMain,
    ]);
  } finally {
    fs.rmSync(cliTmp, { recursive: true, force: true });
  }
  fs.chmodSync(swiftOut, 0o755);
}

function checkRuntime(root, meta = resolveMacProductMeta()) {
  const python = path.join(root, "python/bin/python3");
  verifyReleaseBackend(root, python, { extraLoopModules: meta.extraVerifyModules });
  run(python, ["-I", "-B", "-c", [
    "import sys, ssl, sqlite3, platform, debugpy, PIL.Image, pypdf, openpyxl, defusedxml, av, yaml, dulwich.client, urllib3",
    "from zoneinfo import ZoneInfo",
    "ZoneInfo('Asia/Hong_Kong')",
    "from pathlib import Path",
    "assert Path(sys.prefix).resolve() == Path(sys.argv[1]).resolve()",
    "if sys.platform == 'darwin': assert platform.machine() == 'arm64'",
    "sys.path.insert(0, str(Path(sys.argv[1]).parent / 'backend'))",
    "from loop import runtime",
    "import os",
    "assert runtime.identity(os.getpid()) not in (None, 'unknown')",
  ].join("\n"), path.join(root, "python")]);
}

function resolveCommitSha() {
  try {
    return execFileSync("/usr/bin/git", ["-C", repo, "rev-parse", "HEAD"], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
  } catch {
    return String(process.env.GITHUB_SHA || "").trim();
  }
}

function writeBuildReceipt(receiptOutPath, receiptData) {
  const target = path.resolve(receiptOutPath);
  const payload = {
    version: String(receiptData.version || ""),
    dmgPath: String(receiptData.dmgPath || ""),
    dmgName: String(receiptData.dmgName || ""),
    sha256: String(receiptData.sha256 || ""),
    sizeBytes: Number.isFinite(Number(receiptData.sizeBytes)) ? Number(receiptData.sizeBytes) : 0,
    signedBy: String(receiptData.signedBy || ""),
    hardenedRuntime: Boolean(receiptData.hardenedRuntime),
    notarized: Boolean(receiptData.notarized),
    commitSha: String(receiptData.commitSha || ""),
    builtAt: String(receiptData.builtAt || new Date().toISOString()),
  };
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, JSON.stringify(payload, null, 2) + "\n", "utf8");
  return payload;
}

function createDmg(productApp, meta, outDir, opts = {}) {
  const targetDir = path.resolve(outDir || path.join(os.homedir(), "Desktop"));
  fs.mkdirSync(targetDir, { recursive: true });
  const dmgName = `${meta.dmgPrefix}${meta.version}-macos-arm64.dmg`;
  const dmgPath = path.join(targetDir, dmgName);
  const shaPath = `${dmgPath}.sha256`;
  const stageDir = fs.mkdtempSync(path.join(os.tmpdir(), `${meta.slug.toLowerCase()}-dmg-`));
  try {
    run("/usr/bin/ditto", [productApp, path.join(stageDir, meta.appBundleName)]);
    fs.symlinkSync("/Applications", path.join(stageDir, "Applications"));
    if (fs.existsSync(dmgPath)) fs.rmSync(dmgPath, { force: true });
    run("/usr/bin/hdiutil", [
      "create",
      "-volname", meta.productName,
      "-srcfolder", stageDir,
      "-ov",
      "-format", "UDZO",
      dmgPath,
    ]);
    run("/usr/bin/hdiutil", ["verify", dmgPath]);
    if (opts.signDmg || opts.notarize) {
      signDmg(dmgPath, {
        identity: opts.identity,
        label: opts.label,
        hardenedRuntime: opts.hardenedRuntime,
      });
    }
    let notarized = false;
    if (opts.notarize) {
      notarizeAndStaple(dmgPath, { skipSpctl: opts.skipSpctl });
      notarized = true;
    }
    const sizeBytes = fs.statSync(dmgPath).size;
    const digest = crypto.createHash("sha256").update(fs.readFileSync(dmgPath)).digest("hex");
    fs.writeFileSync(shaPath, `${digest}  ${dmgName}\n`, "utf8");
    console.log(`DMG 完成  ${dmgPath}`);
    console.log(`SHA-256   ${digest}`);
    return { dmgPath, dmgName, shaPath, sha256: digest, sizeBytes, notarized };
  } finally {
    try {
      fs.rmSync(stageDir, { recursive: true, force: true });
    } catch (cleanErr) {
      console.warn("提示：DMG 临时暂存目录清理受限（可稍后手动删除）：" + stageDir + " (" + cleanErr.message + ")");
    }
  }
}

function main() {
  if (process.platform !== "darwin" || process.arch !== "arm64")
    throw Error("请在 Apple Silicon 的 Mac 上用 arm64 版 Node.js 运行。");
  const [major, minor] = process.versions.node.split(".").map(Number);
  if (major < 22 || (major === 22 && minor < 12)) throw Error("需要 Node.js 22.12 或以上版本");
  if (parseInt(os.release(), 10) < 23) throw Error("当前 PyAV 的 arm64 依赖需要 macOS 14 或以上版本");
  const opts = parseBuildArgs(process.argv.slice(2));
  const meta = resolveMacProductMeta(opts.productConfigPath);
  run("/usr/bin/git", ["--version"]);
  const work = fs.mkdtempSync(path.join(os.tmpdir(), `${meta.slug.toLowerCase()}-mac-`));
  try {
    console.log(`目标产物  ${meta.appBundleName} (appId=${meta.appId}, version=${meta.version}, port=${meta.defaultPort}, channel=${meta.updateChannel})`);
    console.log("1/4  在临时目录安装锁定的依赖并编译界面");
    const dev = buildFrontend(work);
    const staged = stage(work, dev, meta);
    console.log("2/4  准备 Apple Silicon Python 和应用资源");
    installPython(work, staged.unpacked);
    compileMacDesktopHelper(staged.unpacked);
    checkRuntime(staged.unpacked, meta);
    console.log(`3/4  组装 ${meta.appBundleName} 并在本机签名`);
    const app = makeBundle(work, dev, path.join(dev, "node_modules/electron/dist"), staged, meta);
    const sig = sign(app, {
      hardenedRuntime: opts.notarize ? true : undefined,
      entitlementsPath: opts.entitlementsPath || undefined,
    });
    if (opts.notarize && sig.adhoc) {
      throw Error("--notarize requires a Developer ID Application signing identity (cannot notarize ad-hoc build)");
    }
    if (sig.adhoc) {
      console.log("签名方式  ad-hoc（每次重打包需在系统设置重新勾选辅助功能/屏幕录制；运行一次 bash desktop/scripts/setup-macos-local-cert.sh 可创建固定本机证书以永久保留授权）");
    } else if (sig.hardenedRuntime) {
      console.log(`签名方式  Developer ID / Hardened Runtime ${sig.label}（${sig.identity}）`);
    } else {
      console.log(`签名方式  固定证书 ${sig.label}（${sig.identity}，重打包保留辅助功能/屏幕录制授权）`);
    }
    console.log("4/4  复核运行时及最终签名");
    checkRuntime(path.join(app, "Contents/Resources/app.asar.unpacked"), meta);
    verify(app);

    const dmgOpts = {
      signDmg: Boolean(sig.hardenedRuntime || opts.notarize),
      notarize: Boolean(opts.notarize),
      identity: sig.identity,
      label: sig.label,
      hardenedRuntime: Boolean(sig.hardenedRuntime),
    };
    let dmgInfo = null;
    if (opts.noInstall) {
      console.log("CI/无安装模式：跳过 ~/Applications 安装与重启流程");
      if (opts.dmg) {
        dmgInfo = createDmg(app, meta, opts.dmgOutDir, dmgOpts);
      }
    } else {
      const dest = path.join(os.homedir(), "Applications");
      fs.mkdirSync(dest, {recursive: true});
      const useStablePath =
        (!sig.adhoc && process.env.MODOT_ISOLATED_APP_DIR !== "1") ||
        process.env.MODOT_STABLE_APP_PATH === "1" ||
        opts.stable;
      let product;
      let wasRunningAtStable = false;
      if (useStablePath) {
        product = path.join(dest, meta.appBundleName);
        const {spawnSync} = require("node:child_process");
        const exePath = path.join(product, "Contents/MacOS", meta.productName);
        const isRunning = () => {
          const probe = spawnSync("/usr/bin/pgrep", ["-f", exePath], {encoding: "utf8"});
          return probe.status === 0 && Boolean(probe.stdout.trim());
        };
        if (isRunning()) {
          wasRunningAtStable = true;
          console.log(`检测到 ~/Applications/${meta.appBundleName} 正在运行，正在礼貌请求退出以便原地更新…`);
          spawnSync("/usr/bin/osascript", ["-e", `tell application id "${meta.appId}" to quit`], {stdio: "ignore"});
          const deadline = Date.now() + 6000;
          while (Date.now() < deadline && isRunning()) {
            Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 150);
          }
          if (isRunning()) {
            throw Error(`检测到 ~/Applications/${meta.appBundleName} 仍在运行未能自动退出，请先按 ⌘Q 退出后再重新构建覆盖。`);
          }
        }
        const stagedProduct = path.join(dest, `.${meta.slug}-installing-${process.pid}.app`);
        const backupProduct = path.join(dest, `.${meta.slug}-previous-${process.pid}.app`);
        fs.rmSync(stagedProduct, {recursive: true, force: true});
        fs.rmSync(backupProduct, {recursive: true, force: true});
        run("/usr/bin/ditto", [app, stagedProduct]);
        verify(stagedProduct);
        if (fs.existsSync(product)) fs.renameSync(product, backupProduct);
        try {
          fs.renameSync(stagedProduct, product);
          try {
            fs.rmSync(backupProduct, {recursive: true, force: true});
          } catch (cleanErr) {
            console.warn(`提示：已成功替换到最新版 ${meta.appBundleName}，旧备份目录清理受限（可稍后手动删除）：` + backupProduct + " (" + cleanErr.message + ")");
          }
        } catch (err) {
          if (fs.existsSync(backupProduct) && !fs.existsSync(product)) fs.renameSync(backupProduct, product);
          throw err;
        }
        // 自动清理旧的 *-local-* 目录（跳过仍在运行中的旧实例），避免系统隐私列表堆积重复条目
        const macUpdater = require(path.join(desktop, "mac-updater.cjs"));
        const cleaned = macUpdater.cleanupLegacyApps({
          homeDir: os.homedir(),
          currentApp: product,
          legacyPrefix: meta.legacyPrefix,
          appBundleName: meta.appBundleName,
          productName: meta.productName,
        });
        if (cleaned.removed.length > 0) {
          console.log(`已自动清理 ${cleaned.removed.length} 个旧版 ${meta.legacyPrefix}* 目录`);
        }
      } else {
        product = path.join(fs.mkdtempSync(path.join(dest, meta.legacyPrefix)), meta.appBundleName);
        run("/usr/bin/ditto", [app, product]);
      }
      verify(product);
      console.log("构建完成  " + product);
      if (opts.dmg) {
        dmgInfo = createDmg(product, meta, opts.dmgOutDir, dmgOpts);
      }
      const noRelaunch = opts.noRelaunch || process.env.MODOT_NO_RELAUNCH === "1";
      const openEnv = {...process.env};
      delete openEnv.ELECTRON_RUN_AS_NODE;
      delete openEnv.NODE_OPTIONS;
      if (wasRunningAtStable && !noRelaunch) {
        console.log("正在自动重新启动已更新的 " + product);
        run("/usr/bin/open", ["-a", product], {env: openEnv});
      } else if (!noRelaunch) {
        run("/usr/bin/open", ["-R", product], {env: openEnv});
      }
    }

    if (opts.receiptOutPath) {
      const receipt = writeBuildReceipt(opts.receiptOutPath, {
        version: meta.version,
        dmgPath: dmgInfo ? dmgInfo.dmgPath : "",
        dmgName: dmgInfo ? dmgInfo.dmgName : "",
        sha256: dmgInfo ? dmgInfo.sha256 : "",
        sizeBytes: dmgInfo ? dmgInfo.sizeBytes : 0,
        signedBy: sig.label,
        hardenedRuntime: Boolean(sig.hardenedRuntime),
        notarized: Boolean(dmgInfo && dmgInfo.notarized),
        commitSha: resolveCommitSha(),
        builtAt: new Date().toISOString(),
      });
      console.log(`构建回执  ${path.resolve(opts.receiptOutPath)} (version=${receipt.version}, notarized=${receipt.notarized})`);
    }
  } finally {
    try {
      fs.rmSync(work, {recursive: true, force: true});
    } catch (cleanErr) {
      console.warn("提示：临时构建目录清理受限（可稍后手动删除）：" + work + " (" + cleanErr.message + ")");
    }
  }
}

module.exports = {
  parseBuildArgs,
  resolveMacProductMeta,
  buildMacExtendInfo,
  writeBuildReceipt,
  stage,
  makeBundle,
  checkRuntime,
  createDmg,
  buildFrontend,
  pythonArchive,
};
if (require.main === module) {
  try { main(); }
  catch (error) { console.error("构建失败  " + error.message); process.exitCode = 1; }
}
