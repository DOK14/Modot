// macOS 本地更新与旧版 Modot-local-* 清理器：
// 1. 核验候选 .app 的 Bundle ID（org.modot.desktop.local）与 strict codesign；
// 2. 对比签名指纹（固定证书优先，避免临时 ad-hoc 覆盖固定证书导致 TCC 权限失效）；
// 3. 在独立后台脚本中等当前进程退出，使用 ditto 原子替换到目标路径，清理旧版 Modot-local-* 目录并自动重启。
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync, spawn, spawnSync } = require("node:child_process");

const EXPECTED_BUNDLE_ID = "org.modot.desktop.local";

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

function inspectBundle(appPath) {
  const resolved = path.resolve(String(appPath || ""));
  const plistPath = path.join(resolved, "Contents/Info.plist");
  if (!resolved.endsWith(".app") || !fs.existsSync(plistPath)) {
    return { ok: false, errorCode: "invalid_bundle", error: "所选路径不是有效的 macOS .app 应用包。" };
  }
  if (process.platform !== "darwin") {
    return {
      ok: true,
      appPath: resolved,
      bundleId: EXPECTED_BUNDLE_ID,
      version: "0.0.0",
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
  if (bundleId !== EXPECTED_BUNDLE_ID) {
    return {
      ok: false,
      errorCode: "bundle_id_mismatch",
      bundleId,
      error: `所选应用不是 Modot 本地包（Bundle ID 为 ${bundleId || "未知"}，期望 ${EXPECTED_BUNDLE_ID}）。`,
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

function listLegacyApps({ homeDir = os.homedir(), currentApp = null } = {}) {
  const appsDir = path.join(homeDir, "Applications");
  if (!fs.existsSync(appsDir)) return [];
  const curReal = currentApp && fs.existsSync(currentApp) ? fs.realpathSync(currentApp) : "";
  const out = [];
  for (const entry of fs.readdirSync(appsDir, { withFileTypes: true })) {
    if (!entry.isDirectory() || !entry.name.startsWith("Modot-local-")) continue;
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

function cleanupLegacyApps({ homeDir = os.homedir(), currentApp = null } = {}) {
  const targets = listLegacyApps({ homeDir, currentApp });
  const removed = [];
  const failed = [];
  for (const dir of targets) {
    if (process.platform === "darwin") {
      const running = spawnSync("/usr/bin/pgrep", ["-f", path.join(dir, "Modot.app/Contents/MacOS/Modot")], {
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
    'APPS_DIR="$(dirname "$TARGET_APP")"',
    'STAGED="$APPS_DIR/.Modot-updating-$$.app"',
    'BACKUP="$APPS_DIR/.Modot-previous-$$.app"',
    'SELF="$0"',
    'cleanup() { rm -rf "$STAGED" "$SELF" 2>/dev/null || true; }',
    "trap cleanup EXIT",
    "i=0",
    'while kill -0 "$OLD_PID" 2>/dev/null && [ "$i" -lt 150 ]; do',
    "  sleep 0.1",
    "  i=$((i + 1))",
    "done",
    'mkdir -p "$APPS_DIR"',
    'rm -rf "$STAGED" "$BACKUP"',
    '/usr/bin/ditto "$SRC_APP" "$STAGED"',
    '/usr/bin/codesign --verify --deep --strict "$STAGED"',
    'if [ -e "$TARGET_APP" ]; then mv "$TARGET_APP" "$BACKUP"; fi',
    'if mv "$STAGED" "$TARGET_APP"; then',
    '  rm -rf "$BACKUP"',
    "else",
    '  if [ -e "$BACKUP" ] && [ ! -e "$TARGET_APP" ]; then mv "$BACKUP" "$TARGET_APP"; fi',
    "  exit 1",
    "fi",
    'if [ "$CLEANUP_LEGACY" = "1" ]; then',
    '  for d in "$APPS_DIR"/Modot-local-*; do',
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
    '/usr/bin/open -a "$TARGET_APP"',
  ].join("\n") + "\n";
}

function getStatus({ execPath = process.execPath, homeDir = os.homedir(), userDataDir = "" } = {}) {
  const currentApp = findCurrentAppBundle(execPath);
  const stableApp = path.join(homeDir, "Applications", "Modot.app");
  const legacyApps = listLegacyApps({ homeDir, currentApp });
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
  const inspected = inspectBundle(sourceApp);
  if (!inspected.ok) return inspected;

  const currentApp = findCurrentAppBundle(execPath);
  const targetApp = path.join(homeDir, "Applications", "Modot.app");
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
    [scriptPath, String(pid), inspected.appPath, targetApp, String(userDataDir || ""), cleanupLegacy ? "1" : "0"],
    { detached: true, stdio: "ignore" },
  );
  child.unref();

  return {
    ok: true,
    restarting: true,
    sourceApp: inspected.appPath,
    targetApp,
    version: inspected.version,
    signaturePreserved,
  };
}

module.exports = {
  EXPECTED_BUNDLE_ID,
  findCurrentAppBundle,
  readDesignatedRequirement,
  inspectBundle,
  listLegacyApps,
  cleanupLegacyApps,
  buildUpdateHelperScript,
  getStatus,
  scheduleLocalUpdate,
};
