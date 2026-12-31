const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { parseBuildArgs, resolveMacProductMeta } = require("../desktop/scripts/build-macos.cjs");
const macUpdater = require("../desktop/mac-updater.cjs");
const manifest = require("../desktop/release-files.json");

const repo = path.resolve(__dirname, "..");
const desktop = path.join(repo, "desktop");

// 1. Classic Modot vs Modot CLI Hub product metadata isolation
const classic = resolveMacProductMeta("");
assert.equal(classic.isCliHub, false);
assert.equal(classic.productName, "Modot");
assert.equal(classic.appId, "org.modot.desktop.local");
assert.equal(classic.defaultPort, 8788);
assert.equal(classic.updateChannel, "harness");
assert.equal(classic.appBundleName, "Modot.app");
assert.equal(classic.legacyPrefix, "Modot-local-");

const clihub = resolveMacProductMeta("clihub/product.json");
assert.equal(clihub.isCliHub, true);
assert.equal(clihub.productName, "Modot CLI Hub");
assert.equal(clihub.appId, "org.modot.clihub.desktop");
assert.equal(clihub.defaultPort, 8795);
assert.equal(clihub.updateChannel, "clihub");
assert.equal(clihub.appBundleName, "Modot CLI Hub.app");
assert.equal(clihub.legacyPrefix, "Modot-CLI-Hub-local-");
assert.equal(clihub.dmgPrefix, "Modot-CLI-Hub-v");
assert.equal(clihub.license, "SEE LICENSE IN LICENSE");
for (const mod of ["cli_engines", "cli_warm_pool", "codex_app_server_pool", "agy_warm_pool", "modot_mcp_server"]) {
  assert.ok(clihub.extraVerifyModules.includes(mod), `missing extraVerifyModule: ${mod}`);
}

// 2. CLI arg parser
const parsed = parseBuildArgs([
  "--product-config", "clihub/product.json",
  "--stable",
  "--no-relaunch",
  "--dmg-out", "/tmp/modot-dmg",
]);
assert.equal(parsed.productConfigPath, "clihub/product.json");
assert.equal(parsed.stable, true);
assert.equal(parsed.noRelaunch, true);
assert.equal(parsed.dmg, true);
assert.equal(parsed.dmgOutDir, "/tmp/modot-dmg");

// 3. mac-updater.cjs keeps Modot.app and Modot CLI Hub.app strictly isolated
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "modot-clihub-updater-"));
try {
  const appsDir = path.join(tmp, "Applications");
  const modotApp = path.join(appsDir, "Modot.app");
  const cliHubApp = path.join(appsDir, "Modot CLI Hub.app");
  const legacyModot = path.join(appsDir, "Modot-local-abc123");
  const legacyCliHub = path.join(appsDir, "Modot-CLI-Hub-local-xyz789");
  fs.mkdirSync(path.join(modotApp, "Contents"), { recursive: true });
  fs.mkdirSync(path.join(cliHubApp, "Contents"), { recursive: true });
  fs.mkdirSync(legacyModot, { recursive: true });
  fs.mkdirSync(legacyCliHub, { recursive: true });
  fs.writeFileSync(
    path.join(modotApp, "Contents/Info.plist"),
    "<plist><dict><key>CFBundleIdentifier</key><string>org.modot.desktop.local</string><key>CFBundleExecutable</key><string>Modot</string></dict></plist>",
  );
  fs.writeFileSync(
    path.join(cliHubApp, "Contents/Info.plist"),
    "<plist><dict><key>CFBundleIdentifier</key><string>org.modot.clihub.desktop</string><key>CFBundleExecutable</key><string>Modot CLI Hub</string></dict></plist>",
  );

  const cliStatus = macUpdater.getStatus({
    execPath: path.join(cliHubApp, "Contents/MacOS/Modot CLI Hub"),
    homeDir: tmp,
  });
  assert.equal(cliStatus.bundleId, "org.modot.clihub.desktop");
  assert.equal(cliStatus.productName, "Modot CLI Hub");
  assert.equal(cliStatus.stableApp, cliHubApp);
  assert.equal(cliStatus.atStablePath, true);
  assert.deepEqual(cliStatus.legacyApps, [legacyCliHub]);

  // Cleanup on CLI Hub MUST NOT delete classic Modot-local-* directories
  const cleaned = macUpdater.cleanupLegacyApps({
    homeDir: tmp,
    currentApp: cliHubApp,
  });
  assert.deepEqual(cleaned.removed, [legacyCliHub]);
  assert.ok(fs.existsSync(legacyModot), "CLI Hub cleanup must not touch Modot-local-*");

  // Strict bundle ID inspection rejects cross-product .app
  const badInspect = macUpdater.inspectBundle(modotApp, {
    expectedBundleId: "org.modot.clihub.desktop",
    strictBundleId: true,
  });
  assert.equal(badInspect.ok, false);
  assert.equal(badInspect.errorCode, "bundle_id_mismatch");

  const helper = macUpdater.buildUpdateHelperScript();
  assert.match(helper, /LEGACY_PREFIX="\$\{6:-Modot-local-\}"/);
  assert.match(helper, /unset ELECTRON_RUN_AS_NODE NODE_OPTIONS/);
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}

// 4. Every file listed in desktop/release-files.json (Win + Mac build-switch keys) exists on disk
const allBackend = [...manifest.backend, ...(manifest.backendMac || [])];
const allDesktop = [...manifest.desktop, ...(manifest.desktopMac || [])];
assert.ok(Array.isArray(manifest.backendMac) && manifest.backendMac.length > 0, "backendMac must be populated");
assert.ok(Array.isArray(manifest.desktopMac) && manifest.desktopMac.length > 0, "desktopMac must be populated");
assert.equal(new Set(allBackend).size, allBackend.length, "backend and backendMac must not overlap");
assert.equal(new Set(allDesktop).size, allDesktop.length, "desktop and desktopMac must not overlap");
for (const rel of allBackend) {
  const full = path.join(repo, rel);
  assert.ok(fs.existsSync(full), `Missing release backend file: ${rel}`);
}
for (const rel of allDesktop) {
  const full = path.join(desktop, rel);
  assert.ok(fs.existsSync(full), `Missing release desktop file: ${rel}`);
}

// 5. .command launch scripts must exist and use Unix LF line endings (no CRLF)
for (const name of ["Build-Modot.command", "Build-Modot-CLI-Hub.command"]) {
  const content = fs.readFileSync(path.join(repo, name), "utf8");
  assert.ok(content.startsWith("#!/bin/bash\n"), `${name} must start with LF shebang`);
  assert.ok(!content.includes("\r"), `${name} must not contain CRLF`);
}
const cliHubCmd = fs.readFileSync(path.join(repo, "Build-Modot-CLI-Hub.command"), "utf8");
assert.match(cliHubCmd, /--product-config clihub\/product\.json "\$@"/);

console.log("PASS CLI Hub macOS packaging, isolation, release manifest, and command scripts");
