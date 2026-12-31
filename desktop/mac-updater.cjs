// macOS 本地更新与旧版 *-local-* 清理器（同时兼容 Modot.app 与 Modot CLI Hub.app，彼此严格隔离）：
// 1. 核验候选 .app 的 Bundle ID 与 strict codesign；
// 2. 对比签名指纹（固定证书优先，避免临时 ad-hoc 覆盖固定证书导致 TCC 权限失效）；
// 3. 在独立后台脚本中等当前进程退出，使用 ditto 原子替换到目标路径，清理同产品旧版 *-local-* 目录并自动重启。
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync, spawn, spawnSync } = require("node:child_process");

const EXPECTED_BUNDLE_ID = "org.modot.desktop.local";
const CLIHUB_BUNDLE_ID = "org.modot.clihub.desktop";
const KNOWN_BUNDLE_IDS = new Set([EXPECTED_BUNDLE_ID, CLIHUB_BUNDLE_ID]);

function findCurrentAppBundle(execPath = process.execPath) {
  let cur = path.resolve(String(execPath || ""));
  while (cur && cur !== path.dirname(cur)) {
    if (cur.endsWith(".app") && fs.existsSync(path.join(cur, "Contents/Info.plist"))) {
      return cur;
    }
    cur = path.dirname(cur);
  }
  return null;
}

function readBundlePlist(appPath) {
  if (!appPath) return null;
  const plistPath = path.join(path.resolve(String(appPath)), "Contents/Info.plist");
  if (!fs.existsSync(plistPath)) return null;
  if (process.platform === "darwin") {
    try {
      const json = execFileSync("/usr/bin/plutil", ["-convert", "json", "-o", "-", plistPath], { encoding: "utf8" });
      return JSON.parse(json);
    } catch {
      return null;
    }
  }
  try {
    const raw = fs.readFileSync(plistPath, "utf8");
    const pick = (key) => {
      const m = raw.match(new RegExp(`<key>${key}<\\/key>\\s*<string>([^<]*)<\\/string>`));
      return m ? m[1] : "";
    };
    return {
      CFBundleIdentifier: pick("CFBundleIdentifier"),
      CFBundleExecutable: pick("CFBundleExecutable"),
      CFBundleName: pick("CFBundleName"),
      CFBundleShortVersionString: pick("CFBundleShortVersionString"),
    };
  } catch {
    return null;
  }
}

function resolveProductIdentity({ currentApp = null, execPath = process.execPath, expectedBundleId = "", appBundleName = "", productName = "", legacyPrefix = "" } = {}) {
  const detectedApp = currentApp || findCurrentAppBundle(execPath);
  let bundleId = String(expectedBundleId || "").trim();
  let prodName = String(productName || "").trim();

  if (!bundleId && detectedApp) {
    const info = readBundlePlist(detectedApp);
    if (info?.CFBundleIdentifier) bundleId = String(info.CFBundleIdentifier).trim();
    if (!prodName && (info?.CFBundleExecutable || info?.CFBundleName)) {
      prodName = String(info.CFBundleExecutable || info.CFBundleName).trim();
    }
  }
  if (!bundleId) {
    try {
      const localPkg = JSON.parse(fs.readFileSync(path.join(__dirname, "package.json"), "utf8"));
      if (typeof localPkg?.appId === "string" && localPkg.appId.trim()) bundleId = localPkg.appId.trim();
      if (!prodName && typeof localPkg?.productName === "string" && localPkg.productName.trim()) {
        prodName = localPkg.productName.trim();
      }
    } catch {}
  }
  if (!bundleId && detectedApp && path.basename(detectedApp).toLowerCase().includes("cli hub")) {
    bundleId = CLIHUB_BUNDLE_ID;
  }
  if (!bundleId) bundleId = EXPECTED_BUNDLE_ID;

  const isCliHub = bundleId === CLIHUB_BUNDLE_ID || prodName.toLowerCase().includes("cli hub");
  const finalProductName = prodName || (isCliHub ? "Modot CLI Hub" : "Modot");
  const finalAppBundleName = String(appBundleName || `${finalProductName}.app`).trim();
  const slug = finalProductName.replace(/\s+/g, "-");
  const finalLegacyPrefix = String(legacyPrefix || `${slug}-local-`).trim();

  return {
    bundleId,
    productName: finalProductName,
    appBundleName: finalAppBundleName,
    legacyPrefix: finalLegacyPrefix,
    slug,
  };
}

function readDesignatedRequirement(appPath) {
  if (process.platform !== "darwin") return { designated: "", isAdhoc: true };
  const res = spawnSync("/usr/bin/codesign", ["-d", "-r", "-", appPath], { encoding: "utf8" });
  const text = `${res.stdout || ""}\n${res.stderr || ""}`;
  let designated = "";
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed.startsWith("designated =>")) {
      designated = trimmed;
      break;
    }
  }
  const isAdhoc = !designated || designated.includes('cdhash H"');
  return { designated, isAdhoc };
}

function inspectBundle(appPath, opts = {}) {
  const resolved = path.resolve(String(appPath || ""));
  const plistPath = path.join(resolved, "Contents/Info.plist");
  if (!resolved.endsWith(".app") || !fs.existsSync(plistPath)) {
    return { ok: false, errorCode: "invalid_bundle", error: "所选路径不是有效的 macOS .app 应用包。" };
  }
  const expectedId = String(opts.expectedBundleId || resolveProductIdentity(opts).bundleId || EXPECTED_BUNDLE_ID);
  if (process.platform !== "darwin") {
    const info = readBundlePlist(resolved);
    const bundleId = String(info?.CFBundleIdentifier || expectedId);
    if (opts.strictBundleId && bundleId !== expectedId) {
      return {
        ok: false,
        errorCode: "bundle_id_mismatch",
        bundleId,
        error: `所选应用 Bundle ID 不匹配（实际 ${bundleId || "未知"}，期望 ${expectedId}）。`,
      };
    }
    return {
      ok: true,
      appPath: resolved,
      bundleId,
      version: String(info?.CFBundleShortVersionString || "0.0.0"),
      designated: "",
      isAdhoc: true,
    };
  }
  let info;
  try {
    const json = execFileSync("/usr/bin/plutil", ["-convert", "json", "-o", "-", plistPath], { encoding: "utf8" });
    info = JSON.parse(json);
  } catch (err) {
    return { ok: false, errorCode: "invalid_plist", error: `无法读取应用 Info.plist：${err.message}` };
  }
  const bundleId = String(info?.CFBundleIdentifier || "");
  if (bundleId !== expectedId) {
    return {
      ok: false,
      errorCode: "bundle_id_mismatch",
      bundleId,
      error: `所选应用不是当前产品包（Bundle ID 为 ${bundleId || "未知"}，期望 ${expectedId}）。`,
    };
  }
  const verify = spawnSync("/usr/bin/codesign", ["--verify", "--deep", "--strict", resolved], { encoding: "utf8" });
  if (verify.status !== 0) {
    return {
      ok: false,
      errorCode: "invalid_signature",
      error: `新版应用代码签名校验未通过：${(verify.stderr || verify.stdout || "").trim().slice(0, 240)}`,
    };
  }
  const { designated, isAdhoc } = readDesignatedRequirement(resolved);
  return {
    ok: true,
    appPath: resolved,
    bundleId,
    version: String(info?.CFBundleShortVersionString || info?.CFBundleVersion || ""),
    designated,
    isAdhoc,
  };
}

function listLegacyApps({ homeDir = os.homedir(), currentApp = null, legacyPrefix = "" } = {}) {
  const appsDir = path.join(homeDir, "Applications");
  if (!fs.existsSync(appsDir)) return [];
  const prefix = legacyPrefix || resolveProductIdentity({ currentApp }).legacyPrefix;
  const curReal = currentApp && fs.existsSync(currentApp) ? fs.realpathSync(currentApp) : "";
  const out = [];
  for (const entry of fs.readdirSync(appsDir, { withFileTypes: true })) {
    if (!entry.isDirectory() || !entry.name.startsWith(prefix)) continue;
    const full = path.join(appsDir, entry.name);
    let realFull = full;
    try { realFull = fs.realpathSync(full); } catch {}
    if (curReal && (curReal === realFull || curReal.startsWith(realFull + path.sep))) {
      continue;
    }
    out.push(full);
  }
  return out.sort();
}

function cleanupLegacyApps({ homeDir = os.homedir(), currentApp = null, legacyPrefix = "", appBundleName = "", productName = "" } = {}) {
  const id = resolveProductIdentity({ currentApp, legacyPrefix, appBundleName, productName });
  const targets = listLegacyApps({ homeDir, currentApp, legacyPrefix: id.legacyPrefix });
  const removed = [];
  const failed = [];
  for (const dir of targets) {
    if (process.platform === "darwin") {
      const running = spawnSync("/usr/bin/pgrep", ["-f", path.join(dir, id.appBundleName, "Contents/MacOS", id.productName)], {
        encoding: "utf8",
      });
      if (running.status === 0 && running.stdout.trim()) {
        failed.push({ path: dir, reason: "running" });
        continue;
      }
    }
    try {
      fs.rmSync(dir, { recursive: true, force: true });
      removed.push(dir);
    } catch (err) {
      failed.push({ path: dir, reason: err.message });
    }
  }
  return { ok: true, removed, failed };
}

function buildUpdateHelperScript() {
  return [
    "#!/bin/sh",
    "set -eu",
    'OLD_PID="$1"',
    'SRC_APP="$2"',
    'TARGET_APP="$3"',
    'USER_DATA="$4"',
    'CLEANUP_LEGACY="$5"',
    'LEGACY_PREFIX="${6:-Modot-local-}"',
    'APPS_DIR="$(dirname "$TARGET_APP")"',
    'STAGED="$APPS_DIR/.Modot-updating-$$.app"',
    'BACKUP="$APPS_DIR/.Modot-previous-$$.app"',
    'SELF="$0"',
    'cleanup() { rm -rf "$STAGED" "$SELF" 2>/dev/null || true; }',
    "trap cleanup EXIT",
    "i=0",
    'while kill -0 "$OLD_PID" 2>/dev/null && [ "$i" -lt 360 ]; do',
    "  sleep 0.1",
    "  i=$((i + 1))",
    "done",
    'if kill -0 "$OLD_PID" 2>/dev/null; then',
    "  exit 1",
    "fi",
    'mkdir -p "$APPS_DIR"',
    'rm -rf "$STAGED" "$BACKUP" 2>/dev/null || true',
    '/usr/bin/ditto "$SRC_APP" "$STAGED"',
    '/usr/bin/codesign --verify --deep --strict "$STAGED"',
    'if [ -e "$TARGET_APP" ]; then mv "$TARGET_APP" "$BACKUP"; fi',
    'if mv "$STAGED" "$TARGET_APP"; then',
    '  rm -rf "$BACKUP" 2>/dev/null || true',
    "else",
    '  if [ -e "$BACKUP" ] && [ ! -e "$TARGET_APP" ]; then mv "$BACKUP" "$TARGET_APP"; fi',
    "  exit 1",
    "fi",
    'if [ "$CLEANUP_LEGACY" = "1" ]; then',
    '  for d in "$APPS_DIR"/"$LEGACY_PREFIX"*; do',
    '    [ -d "$d" ] || continue',
    '    if [ "$d" != "$(dirname "$SRC_APP")" ] || [ "$TARGET_APP" != "$SRC_APP" ]; then',
    '      rm -rf "$d" 2>/dev/null || true',
    "    fi",
    "  done",
    "fi",
    'if [ -n "$USER_DATA" ]; then',
    '  mkdir -p "$USER_DATA"',
    '  printf \'{"updatedAt":%s,"targetApp":"%s"}\\n\' "$(date +%s)" "$TARGET_APP" > "$USER_DATA/last-update.json"',
    "fi",
    'unset ELECTRON_RUN_AS_NODE NODE_OPTIONS',
    '/usr/bin/open -a "$TARGET_APP"',
  ].join("\n") + "\n";
}

function getStatus({ execPath = process.execPath, homeDir = os.homedir(), userDataDir = "" } = {}) {
  const currentApp = findCurrentAppBundle(execPath);
  const id = resolveProductIdentity({ currentApp, execPath });
  const stableApp = path.join(homeDir, "Applications", id.appBundleName);
  const legacyApps = listLegacyApps({ homeDir, currentApp, legacyPrefix: id.legacyPrefix });
  const sig = currentApp ? readDesignatedRequirement(currentApp) : { designated: "", isAdhoc: true };
  let lastUpdate = null;
  if (userDataDir) {
    const marker = path.join(userDataDir, "last-update.json");
    if (fs.existsSync(marker)) {
      try { lastUpdate = JSON.parse(fs.readFileSync(marker, "utf8")); } catch {}
    }
  }
  return {
    ok: true,
    platform: process.platform,
    packaged: Boolean(currentApp),
    bundleId: id.bundleId,
    productName: id.productName,
    currentApp,
    stableApp,
    atStablePath: Boolean(currentApp && path.resolve(currentApp) === path.resolve(stableApp)),
    isAdhoc: sig.isAdhoc,
    signingMode: sig.isAdhoc ? "adhoc" : "certificate",
    designatedRequirement: sig.designated,
    legacyApps,
    legacyCount: legacyApps.length,
    lastUpdate,
  };
}

function scheduleLocalUpdate({
  sourceApp,
  execPath = process.execPath,
  homeDir = os.homedir(),
  userDataDir = "",
  pid = process.pid,
  allowSignatureChange = false,
  cleanupLegacy = true,
}) {
  if (process.platform !== "darwin") {
    return { ok: false, errorCode: "unsupported_platform", error: "仅 macOS 支持本地 .app 原地更新。" };
  }
  const currentApp = findCurrentAppBundle(execPath);
  const id = resolveProductIdentity({ currentApp, execPath });
  const inspected = inspectBundle(sourceApp, { expectedBundleId: id.bundleId });
  if (!inspected.ok) return inspected;

  const targetApp = path.join(homeDir, "Applications", id.appBundleName);
  if (path.resolve(inspected.appPath) === path.resolve(targetApp)) {
    return { ok: false, errorCode: "same_app", error: "所选应用与当前已安装路径相同，无需重复替换。" };
  }

  let signaturePreserved = !inspected.isAdhoc;
  if (currentApp) {
    const curSig = readDesignatedRequirement(currentApp);
    if (!curSig.isAdhoc && (inspected.isAdhoc || (curSig.designated && inspected.designated !== curSig.designated))) {
      signaturePreserved = false;
      if (!allowSignatureChange) {
        return {
          ok: false,
          errorCode: "signature_mismatch",
          sourceApp: inspected.appPath,
          currentDesignated: curSig.designated,
          newDesignated: inspected.designated,
          error:
            "新版应用的签名证书与当前固定证书不一致（可能是临时 ad-hoc 包），替换后将需要重新授予系统辅助功能/屏幕录制权限；请确认用同一固定证书重新打包，或再次确认强制替换。",
        };
      }
    }
  }

  const scriptPath = path.join(os.tmpdir(), `modot-apply-update-${pid}-${Date.now()}.sh`);
  fs.writeFileSync(scriptPath, buildUpdateHelperScript(), { mode: 0o700 });
  const child = spawn(
    "/bin/sh",
    [scriptPath, String(pid), inspected.appPath, targetApp, String(userDataDir || ""), cleanupLegacy ? "1" : "0", id.legacyPrefix],
    { detached: true, stdio: "ignore" },
  );
  child.unref();

  return {
    ok: true,
    restarting: true,
    sourceApp: inspected.appPath,
    targetApp,
    bundleId: id.bundleId,
    version: inspected.version,
    signaturePreserved,
  };
}

module.exports = {
  EXPECTED_BUNDLE_ID,
  CLIHUB_BUNDLE_ID,
  KNOWN_BUNDLE_IDS,
  findCurrentAppBundle,
  resolveProductIdentity,
  readDesignatedRequirement,
  inspectBundle,
  listLegacyApps,
  cleanupLegacyApps,
  buildUpdateHelperScript,
  getStatus,
  scheduleLocalUpdate,
};
