#!/usr/bin/env node
"use strict";
/**
 * Batch 26 M7-4 offline verification suite:
 * - desktop/scripts/macos-sign.cjs (mocked exec, 0 real codesign/notarytool calls)
 * - desktop/scripts/build-macos.cjs (CLI flags, Info.plist usage descriptions, receipt)
 * - desktop/scripts/release-manifest-sync.cjs (dual-platform sync, preservation, --check, fail-closed)
 */
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");

const REPO_ROOT = path.resolve(__dirname, "..");
const SCRIPTS_DIR = path.join(REPO_ROOT, "desktop", "scripts");

const macosSign = require("../desktop/scripts/macos-sign.cjs");
const buildMacos = require("../desktop/scripts/build-macos.cjs");
const manifestSync = require("../desktop/scripts/release-manifest-sync.cjs");

const SYNC_SCRIPT = path.join(SCRIPTS_DIR, "release-manifest-sync.cjs");
const FORBIDDEN_PRIVACY_TOKEN = Buffer.from("YnVkZHltaXg=", "base64").toString("utf8");

let passed = 0;
const failures = [];

function runCase(name, fn) {
  try {
    fn();
    passed += 1;
    console.log(`  [PASS] ${name}`);
  } catch (err) {
    failures.push({ name, err });
    console.error(`  [FAIL] ${name}: ${err && err.stack ? err.stack : err}`);
  }
}

function sha256Buffer(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex").toLowerCase();
}

function makeThinArm64MachO(tag = "macho") {
  const buf = Buffer.alloc(64, 0);
  buf.writeUInt32BE(0xcffaedfe, 0); // MH_MAGIC_64 (arm64 little-endian)
  buf.writeUInt32LE(0x0100000c, 4); // CPU_TYPE_ARM64
  Buffer.from(tag, "utf8").copy(buf, 16, 0, Math.min(tag.length, 40));
  return buf;
}

function makeFatMachO(nArch = 2) {
  const buf = Buffer.alloc(64, 0);
  buf.writeUInt32BE(0xcafebabe, 0);
  buf.writeUInt32BE(nArch, 4);
  return buf;
}

function makeJavaClassFile() {
  const buf = Buffer.alloc(64, 0);
  buf.writeUInt32BE(0xcafebabe, 0);
  buf.writeUInt32BE(0x00000034, 4); // major version 52 >= 32 (not a universal Mach-O)
  return buf;
}

function writeFileEnsure(filePath, content) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, content);
}

function createSyntheticAppBundle(rootDir) {
  const appDir = path.join(rootDir, "Modot CLI Hub.app");
  const mainExe = path.join(appDir, "Contents", "MacOS", "Modot CLI Hub");
  const helperApp = path.join(appDir, "Contents", "Frameworks", "Modot CLI Hub Helper (Renderer).app");
  const helperExe = path.join(helperApp, "Contents", "MacOS", "Modot CLI Hub Helper (Renderer)");
  const frameworkDir = path.join(appDir, "Contents", "Frameworks", "Electron Framework.framework");
  const frameworkBin = path.join(frameworkDir, "Versions", "A", "Electron Framework");
  const binDir = path.join(appDir, "Contents", "Resources", "app.asar.unpacked", "backend", "bin");
  const dylib = path.join(binDir, "libmodot_mac_desktop.dylib");
  const addon = path.join(binDir, "mac-desktop-native.node");
  const javaClass = path.join(appDir, "Contents", "Resources", "Sample.class");
  const plist = path.join(appDir, "Contents", "Info.plist");

  writeFileEnsure(mainExe, makeThinArm64MachO("main"));
  writeFileEnsure(helperExe, makeThinArm64MachO("helper"));
  writeFileEnsure(frameworkBin, makeFatMachO(2));
  writeFileEnsure(dylib, makeThinArm64MachO("dylib"));
  writeFileEnsure(addon, makeThinArm64MachO("addon"));
  writeFileEnsure(javaClass, makeJavaClassFile());
  writeFileEnsure(plist, '<plist version="1.0"><dict/></plist>\n');

  return { appDir, mainExe, helperApp, helperExe, frameworkDir, frameworkBin, dylib, addon, javaClass, plist };
}

function runSyncCli(args, cwd = REPO_ROOT) {
  return spawnSync(process.execPath, [SYNC_SCRIPT, ...args], {
    cwd,
    encoding: "utf8",
    env: { ...process.env },
  });
}

function main() {
  console.log("=== Batch 26 M7-4 macOS Release Pipeline Offline Tests ===");
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "modot-m7-4-test-"));

  try {
    // -----------------------------------------------------------------------
    // 1. desktop/scripts/macos-sign.cjs (mocked exec, 0 real codesign/notarytool)
    // -----------------------------------------------------------------------
    runCase("macos-sign exports, DEFAULT_ENTITLEMENTS_PATH, and parseCodesignIdentities", () => {
      assert.equal(macosSign.DEFAULT_LOCAL_CERT, "Modot Local Dev Signing");
      assert.equal(
        path.resolve(macosSign.DEFAULT_ENTITLEMENTS_PATH),
        path.join(SCRIPTS_DIR, "macos-entitlements.plist"),
      );
      assert.ok(fs.existsSync(macosSign.DEFAULT_ENTITLEMENTS_PATH), "macos-entitlements.plist must exist");
      for (const fnName of [
        "parseCodesignIdentities", "resolveSigningIdentity", "signingOrder",
        "isDeveloperIdIdentity", "sign", "verify", "signDmg",
        "resolveNotaryAuth", "notarizeAndStaple",
      ]) {
        assert.equal(typeof macosSign[fnName], "function", `missing export: ${fnName}`);
      }

      const ids = macosSign.parseCodesignIdentities([
        '  1) 0123456789ABCDEF0123456789ABCDEF01234567 "Modot Local Dev Signing"',
        '  2) FEDCBA9876543210FEDCBA9876543210FEDCBA98 "Developer ID Application: Example Org (TEAM123456)"',
      ].join("\n"));
      assert.equal(ids.length, 2);
      assert.equal(ids[0].name, "Modot Local Dev Signing");
      assert.equal(ids[1].name, "Developer ID Application: Example Org (TEAM123456)");
    });

    runCase("macos-sign isDeveloperIdIdentity detects Developer ID, explicit flag, and env", () => {
      assert.equal(macosSign.isDeveloperIdIdentity("Developer ID Application: Example Org (TEAM123456)"), true);
      assert.equal(macosSign.isDeveloperIdIdentity("ABCDEF123456", "developer id application: Example (T1)"), true);
      assert.equal(macosSign.isDeveloperIdIdentity("-", "ad-hoc", { env: {} }), false);
      assert.equal(macosSign.isDeveloperIdIdentity("0123456789ABCDEF", "Modot Local Dev Signing", { env: {} }), false);
      assert.equal(macosSign.isDeveloperIdIdentity("-", "ad-hoc", { hardenedRuntime: true, env: {} }), true);
      assert.equal(
        macosSign.isDeveloperIdIdentity("Developer ID Application: Example Org (TEAM123456)", "", {
          hardenedRuntime: false, env: {},
        }),
        false,
      );
      assert.equal(
        macosSign.isDeveloperIdIdentity("0123456789ABCDEF", "Custom Cert", { env: { MODOT_CODESIGN_HARDENED: "1" } }),
        true,
      );
    });

    runCase("macos-sign local dev / ad-hoc signing preserves --timestamp=none and omits --options runtime", () => {
      const bundle = createSyntheticAppBundle(path.join(tmpRoot, "sign-adhoc"));
      const calls = [];
      const mockExec = (cmd, args) => { calls.push({ cmd, args: [...args] }); return ""; };

      for (const spec of [
        { identity: "-", label: "ad-hoc", expectAdhoc: true },
        { identity: "0123456789ABCDEF0123456789ABCDEF01234567", label: "Modot Local Dev Signing", expectAdhoc: false },
      ]) {
        calls.length = 0;
        const expectedOrder = macosSign.signingOrder(bundle.appDir);
        assert.ok(!expectedOrder.includes(bundle.javaClass), "Java .class must not be treated as Mach-O");
        assert.ok(!expectedOrder.includes(bundle.plist), "Info.plist must not be signed as a binary");
        assert.equal(expectedOrder[expectedOrder.length - 1], bundle.appDir);

        const res = macosSign.sign(bundle.appDir, {
          identity: spec.identity, label: spec.label, env: {}, exec: mockExec,
        });
        assert.equal(res.identity, spec.identity);
        assert.equal(res.adhoc, spec.expectAdhoc);
        assert.equal(res.hardenedRuntime, false);

        assert.equal(calls.length, expectedOrder.length + 1);
        for (let i = 0; i < expectedOrder.length; i += 1) {
          assert.equal(calls[i].cmd, "/usr/bin/codesign");
          assert.deepEqual(calls[i].args, ["--force", "--sign", spec.identity, "--timestamp=none", expectedOrder[i]]);
          assert.ok(!calls[i].args.includes("--options"), "local dev must omit --options");
          assert.ok(!calls[i].args.includes("runtime"), "local dev must omit runtime");
          assert.ok(!calls[i].args.includes("--entitlements"), "local dev must omit --entitlements");
        }
        assert.equal(calls[calls.length - 1].cmd, "/usr/bin/codesign");
        assert.deepEqual(calls[calls.length - 1].args, ["--verify", "--deep", "--strict", "--verbose=2", bundle.appDir]);
      }
    });

    runCase("macos-sign Developer ID / hardenedRuntime passes --options runtime --timestamp --entitlements leaves-to-root", () => {
      const bundle = createSyntheticAppBundle(path.join(tmpRoot, "sign-devid"));
      const customEnt = path.join(tmpRoot, "custom-entitlements.plist");
      fs.writeFileSync(customEnt, '<plist version="1.0"><dict/></plist>\n', "utf8");

      const calls = [];
      const mockExec = (cmd, args) => { calls.push({ cmd, args: [...args] }); return ""; };

      const devId = "Developer ID Application: Modot Example Org (TEAM987654)";
      const res = macosSign.sign(bundle.appDir, {
        identity: devId, entitlementsPath: customEnt, env: {}, exec: mockExec,
      });
      assert.equal(res.identity, devId);
      assert.equal(res.adhoc, false);
      assert.equal(res.hardenedRuntime, true);
      assert.equal(path.resolve(res.entitlementsPath), path.resolve(customEnt));

      const order = macosSign.signingOrder(bundle.appDir);
      assert.ok(order.indexOf(bundle.helperExe) < order.indexOf(bundle.helperApp));
      assert.ok(order.indexOf(bundle.frameworkBin) < order.indexOf(bundle.frameworkDir));
      assert.ok(order.indexOf(bundle.dylib) < order.indexOf(bundle.appDir));
      assert.ok(order.indexOf(bundle.addon) < order.indexOf(bundle.appDir));
      assert.ok(order.indexOf(bundle.helperApp) < order.indexOf(bundle.appDir));
      assert.ok(order.indexOf(bundle.frameworkDir) < order.indexOf(bundle.appDir));
      assert.equal(order[order.length - 1], bundle.appDir);

      assert.equal(calls.length, order.length + 1);
      for (let i = 0; i < order.length; i += 1) {
        assert.equal(calls[i].cmd, "/usr/bin/codesign");
        assert.deepEqual(calls[i].args, [
          "--force", "--sign", devId, "--options", "runtime", "--timestamp", "--entitlements", customEnt, order[i],
        ]);
      }
      assert.equal(calls[calls.length - 1].cmd, "/usr/bin/codesign");
      assert.deepEqual(calls[calls.length - 1].args, ["--verify", "--deep", "--strict", "--verbose=2", bundle.appDir]);

      // Explicit hardenedRuntime: true uses DEFAULT_ENTITLEMENTS_PATH when none passed
      calls.length = 0;
      const resExplicit = macosSign.sign(bundle.appDir, {
        identity: "FEDCBA9876543210FEDCBA9876543210FEDCBA98", hardenedRuntime: true, env: {}, exec: mockExec,
      });
      assert.equal(resExplicit.hardenedRuntime, true);
      assert.equal(path.resolve(resExplicit.entitlementsPath), path.resolve(macosSign.DEFAULT_ENTITLEMENTS_PATH));
      assert.ok(calls[0].args.includes("--options") && calls[0].args.includes("runtime"));
      assert.ok(calls[0].args.includes("--timestamp") && calls[0].args.includes("--entitlements"));
    });

    runCase("macos-sign signDmg signs .dmg with --timestamp (and ad-hoc --timestamp=none) and verifies", () => {
      const dmgPath = path.join(tmpRoot, "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg");
      fs.writeFileSync(dmgPath, Buffer.from("SYNTHETIC-DMG-CONTENT"));
      const calls = [];
      const mockExec = (cmd, args) => { calls.push({ cmd, args: [...args] }); return ""; };

      const devId = "Developer ID Application: Modot Example Org (TEAM987654)";
      const devRes = macosSign.signDmg(dmgPath, { identity: devId, env: {}, exec: mockExec });
      assert.equal(devRes.identity, devId);
      assert.equal(devRes.adhoc, false);
      assert.equal(devRes.timestamp, true);
      assert.equal(calls.length, 2);
      assert.deepEqual(calls[0], { cmd: "/usr/bin/codesign", args: ["--force", "--sign", devId, "--timestamp", dmgPath] });
      assert.deepEqual(calls[1], { cmd: "/usr/bin/codesign", args: ["--verify", "--verbose=2", dmgPath] });

      calls.length = 0;
      const adhocRes = macosSign.signDmg(dmgPath, { identity: "-", env: {}, exec: mockExec });
      assert.equal(adhocRes.adhoc, true);
      assert.equal(adhocRes.timestamp, false);
      assert.equal(calls.length, 2);
      assert.deepEqual(calls[0], { cmd: "/usr/bin/codesign", args: ["--force", "--sign", "-", "--timestamp=none", dmgPath] });
      assert.deepEqual(calls[1], { cmd: "/usr/bin/codesign", args: ["--verify", "--verbose=2", dmgPath] });
    });

    runCase("macos-sign resolveNotaryAuth validates all 3 modes and rejects incomplete env without leaking secrets", () => {
      const apiKeyPath = path.join(tmpRoot, "AuthKey_TEST123456.p8");
      fs.writeFileSync(apiKeyPath, "SYNTHETIC_API_KEY_PAYLOAD_NO_PEM_HEADER\n", "utf8");

      const m1 = macosSign.resolveNotaryAuth({
        APPLE_API_KEY_PATH: apiKeyPath,
        APPLE_API_KEY_ID: "KEYID12345",
        APPLE_API_ISSUER: "11111111-2222-3333-4444-555555555555",
      });
      assert.equal(m1.mode, "api-key");
      assert.deepEqual(m1.args, [
        "--key", apiKeyPath, "--key-id", "KEYID12345", "--issuer", "11111111-2222-3333-4444-555555555555",
      ]);

      const m2 = macosSign.resolveNotaryAuth({ APPLE_NOTARY_PROFILE: "modot-notary-profile" });
      assert.equal(m2.mode, "keychain-profile");
      assert.deepEqual(m2.args, ["--keychain-profile", "modot-notary-profile"]);

      const m2kc = macosSign.resolveNotaryAuth({
        APPLE_NOTARY_PROFILE: "modot-notary-profile",
        APPLE_NOTARY_KEYCHAIN: "/tmp/ci-notary.keychain-db",
      });
      assert.equal(m2kc.mode, "keychain-profile");
      assert.deepEqual(m2kc.args, [
        "--keychain-profile", "modot-notary-profile", "--keychain", "/tmp/ci-notary.keychain-db",
      ]);

      const m3 = macosSign.resolveNotaryAuth({
        APPLE_ID: "release-bot@example.invalid",
        APPLE_APP_SPECIFIC_PASSWORD: "dummy-app-pass-abcd-efgh",
        APPLE_TEAM_ID: "TEAM123456",
      });
      assert.equal(m3.mode, "apple-id");
      assert.deepEqual(m3.args, [
        "--apple-id", "release-bot@example.invalid",
        "--password", "dummy-app-pass-abcd-efgh",
        "--team-id", "TEAM123456",
      ]);

      // Incomplete Mode 1 must not leak key ID or key path
      const secretKeyId = "SENSITIVE_KEY_ID_99999";
      assert.throws(
        () => macosSign.resolveNotaryAuth({ APPLE_API_KEY_PATH: apiKeyPath, APPLE_API_KEY_ID: secretKeyId }),
        (err) => {
          assert.match(err.message, /APPLE_API_ISSUER/);
          assert.ok(!err.message.includes(secretKeyId), "error must not leak APPLE_API_KEY_ID");
          assert.ok(!err.message.includes(apiKeyPath), "error must not leak APPLE_API_KEY_PATH");
          return true;
        },
      );

      // Incomplete Mode 3 must not leak password or Apple ID
      const secretPw = "ultra-secret-notary-password-7777";
      const secretAppleId = "private-release-acct@example.invalid";
      assert.throws(
        () => macosSign.resolveNotaryAuth({ APPLE_ID: secretAppleId, APPLE_APP_SPECIFIC_PASSWORD: secretPw }),
        (err) => {
          assert.match(err.message, /APPLE_TEAM_ID/);
          assert.ok(!err.message.includes(secretPw), "error must not leak APPLE_APP_SPECIFIC_PASSWORD");
          assert.ok(!err.message.includes(secretAppleId), "error must not leak APPLE_ID");
          return true;
        },
      );

      // Empty env rejects with env var names
      assert.throws(
        () => macosSign.resolveNotaryAuth({}),
        (err) => { assert.match(err.message, /APPLE_API_KEY_PATH|APPLE_NOTARY_PROFILE|APPLE_ID/); return true; },
      );
    });

    runCase("macos-sign notarizeAndStaple accepts Accepted (-> staple+validate+spctl) and rejects Invalid without stapling", () => {
      const dmgPath = path.join(tmpRoot, "NotaryTarget.dmg");
      const appPath = path.join(tmpRoot, "NotaryTarget.app");
      fs.writeFileSync(dmgPath, Buffer.from("DMG-FOR-NOTARY"));
      fs.mkdirSync(appPath, { recursive: true });
      const authEnv = { APPLE_NOTARY_PROFILE: "ci-notary-profile" };

      const calls = [];
      const acceptedExec = (cmd, args) => {
        calls.push({ cmd, args: [...args] });
        if (cmd === "/usr/bin/xcrun" && args[0] === "notarytool") {
          return JSON.stringify({ id: "sub-accepted-112233", status: "Accepted", message: "Processing complete" });
        }
        return "";
      };

      const okDmg = macosSign.notarizeAndStaple(dmgPath, { env: authEnv, exec: acceptedExec });
      assert.equal(okDmg.ok, true);
      assert.equal(okDmg.id, "sub-accepted-112233");
      assert.equal(okDmg.status, "Accepted");
      assert.equal(okDmg.mode, "keychain-profile");
      assert.equal(okDmg.stapled, true);
      assert.equal(okDmg.spctlChecked, true);

      assert.equal(calls.length, 4);
      assert.deepEqual(calls[0], {
        cmd: "/usr/bin/xcrun",
        args: ["notarytool", "submit", dmgPath, "--wait", "--output-format", "json", "--keychain-profile", "ci-notary-profile"],
      });
      assert.deepEqual(calls[1], { cmd: "/usr/bin/xcrun", args: ["stapler", "staple", dmgPath] });
      assert.deepEqual(calls[2], { cmd: "/usr/bin/xcrun", args: ["stapler", "validate", dmgPath] });
      assert.deepEqual(calls[3], {
        cmd: "/usr/sbin/spctl",
        args: ["--assess", "--type", "open", "--context", "context:primary-signature", "-v", dmgPath],
      });

      // .app uses spctl --type execute; skipSpctl skips spctl
      calls.length = 0;
      const okApp = macosSign.notarizeAndStaple(appPath, { env: authEnv, exec: acceptedExec });
      assert.equal(okApp.spctlChecked, true);
      assert.deepEqual(calls[3], { cmd: "/usr/sbin/spctl", args: ["--assess", "--type", "execute", "-v", appPath] });

      calls.length = 0;
      const okSkip = macosSign.notarizeAndStaple(dmgPath, { env: authEnv, skipSpctl: true, exec: acceptedExec });
      assert.equal(okSkip.spctlChecked, false);
      assert.equal(calls.length, 3);

      // Invalid status throws with submission ID and NEVER invokes stapler or spctl
      calls.length = 0;
      const invalidExec = (cmd, args) => {
        calls.push({ cmd, args: [...args] });
        return JSON.stringify({ id: "sub-invalid-998877", status: "Invalid", message: "Package Invalid" });
      };
      assert.throws(
        () => macosSign.notarizeAndStaple(dmgPath, { env: authEnv, exec: invalidExec }),
        (err) => {
          assert.match(err.message, /sub-invalid-998877/);
          assert.match(err.message, /Invalid/i);
          return true;
        },
      );
      assert.equal(calls.length, 1, "Invalid notarization MUST NOT call stapler or spctl");
      assert.equal(calls[0].cmd, "/usr/bin/xcrun");
      assert.equal(calls[0].args[0], "notarytool");
    });

    // -----------------------------------------------------------------------
    // 2. desktop/scripts/build-macos.cjs
    // -----------------------------------------------------------------------
    runCase("build-macos parseBuildArgs covers CI, notarize, entitlements, receipt-out, dmg-out, and backwards-compat", () => {
      const ciOpts = buildMacos.parseBuildArgs([
        "--product-config", "desktop/clihub/product.json",
        "--ci", "--notarize",
        "--entitlements", "/tmp/custom.plist",
        "--receipt-out", "/tmp/receipt.json",
        "--dmg-out", "/tmp/release-out",
      ]);
      assert.equal(ciOpts.productConfigPath, "desktop/clihub/product.json");
      assert.equal(ciOpts.ci, true);
      assert.equal(ciOpts.noInstall, true, "--ci must imply --no-install");
      assert.equal(ciOpts.noRelaunch, true, "--ci must imply --no-relaunch");
      assert.equal(ciOpts.notarize, true);
      assert.equal(ciOpts.entitlementsPath, "/tmp/custom.plist");
      assert.equal(ciOpts.receiptOutPath, "/tmp/receipt.json");
      assert.equal(ciOpts.dmg, true, "--dmg-out must enable dmg");
      assert.equal(ciOpts.dmgOutDir, "/tmp/release-out");

      const noInstallOnly = buildMacos.parseBuildArgs(["--no-install", "--dmg"]);
      assert.equal(noInstallOnly.ci, false);
      assert.equal(noInstallOnly.noInstall, true);
      assert.equal(noInstallOnly.dmg, true);

      const compat = buildMacos.parseBuildArgs(["--product-config", "clihub/product.json", "--stable", "--dmg"]);
      assert.equal(compat.productConfigPath, "clihub/product.json");
      assert.equal(compat.stable, true);
      assert.equal(compat.dmg, true);
      assert.equal(compat.ci, false);
      assert.equal(compat.noInstall, false);
      assert.equal(compat.notarize, false);

      assert.throws(() => buildMacos.parseBuildArgs(["--unknown-flag"]));
      assert.throws(() => buildMacos.parseBuildArgs(["--entitlements"]));
      assert.throws(() => buildMacos.parseBuildArgs(["--receipt-out"]));

      const metaShort = buildMacos.resolveMacProductMeta("clihub/product.json");
      const metaFull = buildMacos.resolveMacProductMeta("desktop/clihub/product.json");
      assert.equal(metaFull.productName, metaShort.productName);
      assert.equal(metaFull.appId, metaShort.appId);
      assert.equal(metaFull.version, metaShort.version);
      assert.equal(metaFull.updateChannel, metaShort.updateChannel);
    });

    runCase("build-macos Info.plist extendInfo includes NSMicrophoneUsageDescription and NSSpeechRecognitionUsageDescription", () => {
      assert.equal(typeof buildMacos.buildMacExtendInfo, "function");
      for (const cfg of ["", "clihub/product.json"]) {
        const meta = buildMacos.resolveMacProductMeta(cfg);
        const info = buildMacos.buildMacExtendInfo(meta);
        for (const key of [
          "NSScreenCaptureUsageDescription",
          "NSAccessibilityUsageDescription",
          "NSMicrophoneUsageDescription",
          "NSSpeechRecognitionUsageDescription",
        ]) {
          assert.equal(typeof info[key], "string", `missing Info.plist key ${key}`);
          assert.ok(info[key].trim().length > 10, `Info.plist key ${key} must be descriptive`);
          assert.ok(info[key].includes(meta.productName), `Info.plist key ${key} should reference productName`);
        }
      }
      const src = fs.readFileSync(path.join(SCRIPTS_DIR, "build-macos.cjs"), "utf8");
      assert.match(src, /extendInfo:\s*buildMacExtendInfo\(meta\)/);
      assert.match(src, /NSMicrophoneUsageDescription/);
      assert.match(src, /NSSpeechRecognitionUsageDescription/);
    });

    runCase("build-macos writeBuildReceipt persists complete pure-LF JSON receipt", () => {
      assert.equal(typeof buildMacos.writeBuildReceipt, "function");
      const receiptPath = path.join(tmpRoot, "receipts", "macos-receipt.json");
      const payload = {
        version: "1.1.16",
        dmgPath: "/tmp/out/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg",
        dmgName: "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg",
        sha256: "a".repeat(64),
        sizeBytes: 239516154,
        signedBy: "Developer ID Application: Modot Example Org (TEAM987654)",
        hardenedRuntime: true,
        notarized: true,
        commitSha: "f6809b0639b859efac80d7140172cb6a714a5cbf",
        builtAt: "2026-12-31T10:00:00Z",
      };
      buildMacos.writeBuildReceipt(receiptPath, payload);
      const raw = fs.readFileSync(receiptPath, "utf8");
      assert.ok(!raw.includes("\r"), "receipt must use pure LF");
      assert.deepEqual(JSON.parse(raw), payload);
    });

    // -----------------------------------------------------------------------
    // 3. desktop/scripts/release-manifest-sync.cjs
    // -----------------------------------------------------------------------
    const syncDir = path.join(tmpRoot, "manifest-sync");
    const winArtifact = path.join(syncDir, "artifacts", "Modot-CLI-Hub-1.1.16-x64-Setup.exe");
    const macArtifact = path.join(syncDir, "artifacts", "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg");
    const updateJson = path.join(syncDir, "release", "clihub-update.json");
    const pagesJson = path.join(syncDir, "pages", "updates", "clihub.json");
    const sumsFile = path.join(syncDir, "release", "SHA256SUMS.txt");
    const macShaFile = path.join(syncDir, "release", "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg.sha256");

    const winBytesV1 = Buffer.from("MODOT-SYNTHETIC-WIN-INSTALLER-V1-" + "W".repeat(4096));
    const macBytesV1 = Buffer.from("MODOT-SYNTHETIC-MAC-DMG-V1-" + "M".repeat(8192));
    const winShaV1 = sha256Buffer(winBytesV1);
    const macShaV1 = sha256Buffer(macBytesV1);

    runCase("release-manifest-sync dual-platform generation from scratch aligns all 4 outputs and --check exits 0", () => {
      for (const fnName of [
        "validatePlatformEntry", "syncManifests", "formatSha256Sums", "checkConsistency", "parseSyncArgs", "main",
      ]) {
        assert.equal(typeof manifestSync[fnName], "function", `missing export: ${fnName}`);
      }

      writeFileEnsure(winArtifact, winBytesV1);
      writeFileEnsure(macArtifact, macBytesV1);

      const proc = runSyncCli([
        "--version", "1.1.16", "--tag", "clihub-v1.1.16", "--repo", "DOK14/Modot",
        "--release-date", "2026-12-31", "--notes", "Dual-platform release v1.1.16",
        "--win-artifact", winArtifact, "--mac-artifact", macArtifact,
        "--update-json", updateJson, "--pages-json", pagesJson,
        "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
      ]);
      assert.equal(proc.status, 0, `sync CLI failed: ${proc.stdout}\n${proc.stderr}`);

      for (const f of [updateJson, pagesJson, sumsFile, macShaFile]) {
        assert.ok(fs.existsSync(f), `missing output file: ${f}`);
        assert.ok(!fs.readFileSync(f, "utf8").includes("\r"), `output must be pure LF: ${f}`);
      }

      const upd = JSON.parse(fs.readFileSync(updateJson, "utf8"));
      const pgs = JSON.parse(fs.readFileSync(pagesJson, "utf8"));
      assert.deepEqual(pgs, upd, "clihub-update.json and updates/clihub.json must match");
      assert.equal(upd.version, "1.1.16");
      assert.equal(upd.tag, "clihub-v1.1.16");
      assert.equal(upd.channel, "clihub");
      assert.equal(upd.platforms["win32-x64"].fileName, "Modot-CLI-Hub-1.1.16-x64-Setup.exe");
      assert.equal(upd.platforms["win32-x64"].sha256, winShaV1);
      assert.equal(upd.platforms["win32-x64"].size, winBytesV1.length);
      assert.equal(upd.platforms["darwin-arm64"].fileName, "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg");
      assert.equal(upd.platforms["darwin-arm64"].sha256, macShaV1);
      assert.equal(upd.platforms["darwin-arm64"].size, macBytesV1.length);

      const expectedSums = `${winShaV1}  Modot-CLI-Hub-1.1.16-x64-Setup.exe\n${macShaV1}  Modot-CLI-Hub-v1.1.16-macos-arm64.dmg\n`;
      assert.equal(fs.readFileSync(sumsFile, "utf8"), expectedSums);
      assert.equal(manifestSync.formatSha256Sums(upd.platforms), expectedSums);
      assert.equal(fs.readFileSync(macShaFile, "utf8"), `${macShaV1}  Modot-CLI-Hub-v1.1.16-macos-arm64.dmg\n`);

      const checkProc = runSyncCli([
        "--check", "--update-json", updateJson, "--pages-json", pagesJson,
        "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
      ]);
      assert.equal(checkProc.status, 0, `--check failed: ${checkProc.stdout}\n${checkProc.stderr}`);

      const apiCheck = manifestSync.checkConsistency({ updateJson, pagesJson, sumsFile, macShaFile });
      assert.equal(apiCheck.ok, true, JSON.stringify(apiCheck));
      assert.deepEqual(apiCheck.errors, []);
    });

    runCase("release-manifest-sync Mac-only update preserves Windows entry verbatim (URL, SHA-256, size, date)", () => {
      const before = JSON.parse(fs.readFileSync(updateJson, "utf8"));
      before.platforms["win32-x64"].mirrors = [
        "https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/Modot-CLI-Hub-1.1.16-x64-Setup.exe",
      ];
      before.platforms["win32-x64"].publishedAt = "2026-12-30T08:15:00Z";
      const seededJson = JSON.stringify(before, null, 2) + "\n";
      fs.writeFileSync(updateJson, seededJson, "utf8");
      fs.writeFileSync(pagesJson, seededJson, "utf8");
      const originalWinEntry = JSON.parse(JSON.stringify(before.platforms["win32-x64"]));

      const macBytesV2 = Buffer.from("MODOT-SYNTHETIC-MAC-DMG-V2-SIGNED-" + "N".repeat(10240));
      const macShaV2 = sha256Buffer(macBytesV2);
      fs.writeFileSync(macArtifact, macBytesV2);

      const proc = runSyncCli([
        "--version", "1.1.16", "--tag", "clihub-v1.1.16", "--release-date", "2026-12-31",
        "--mac-artifact", macArtifact,
        "--update-json", updateJson, "--pages-json", pagesJson,
        "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
      ]);
      assert.equal(proc.status, 0, `Mac-only sync failed: ${proc.stdout}\n${proc.stderr}`);

      const afterUpd = JSON.parse(fs.readFileSync(updateJson, "utf8"));
      const afterPgs = JSON.parse(fs.readFileSync(pagesJson, "utf8"));
      assert.deepEqual(afterUpd.platforms["win32-x64"], originalWinEntry, "clihub-update.json must preserve Win verbatim");
      assert.deepEqual(afterPgs.platforms["win32-x64"], originalWinEntry, "updates/clihub.json must preserve Win verbatim");
      assert.equal(afterUpd.platforms["darwin-arm64"].sha256, macShaV2);
      assert.equal(afterUpd.platforms["darwin-arm64"].size, macBytesV2.length);
      assert.equal(afterPgs.platforms["darwin-arm64"].sha256, macShaV2);
      assert.equal(afterPgs.platforms["darwin-arm64"].size, macBytesV2.length);

      const sums = fs.readFileSync(sumsFile, "utf8");
      assert.ok(sums.includes(`${winShaV1}  Modot-CLI-Hub-1.1.16-x64-Setup.exe\n`));
      assert.ok(sums.includes(`${macShaV2}  Modot-CLI-Hub-v1.1.16-macos-arm64.dmg\n`));
      assert.equal(fs.readFileSync(macShaFile, "utf8"), `${macShaV2}  Modot-CLI-Hub-v1.1.16-macos-arm64.dmg\n`);

      assert.equal(
        runSyncCli([
          "--check", "--update-json", updateJson, "--pages-json", pagesJson,
          "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
        ]).status,
        0,
      );
    });

    runCase("release-manifest-sync Win-only update preserves Mac entry verbatim", () => {
      const before = JSON.parse(fs.readFileSync(updateJson, "utf8"));
      before.platforms["darwin-arm64"].publishedAt = "2026-12-31T09:00:00Z";
      const seededJson = JSON.stringify(before, null, 2) + "\n";
      fs.writeFileSync(updateJson, seededJson, "utf8");
      fs.writeFileSync(pagesJson, seededJson, "utf8");
      const originalMacEntry = JSON.parse(JSON.stringify(before.platforms["darwin-arm64"]));

      const winBytesV2 = Buffer.from("MODOT-SYNTHETIC-WIN-INSTALLER-V2-" + "X".repeat(6144));
      const winShaV2 = sha256Buffer(winBytesV2);
      fs.writeFileSync(winArtifact, winBytesV2);

      const proc = runSyncCli([
        "--version", "1.1.16", "--tag", "clihub-v1.1.16", "--release-date", "2026-12-31",
        "--win-artifact", winArtifact,
        "--update-json", updateJson, "--pages-json", pagesJson,
        "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
      ]);
      assert.equal(proc.status, 0, `Win-only sync failed: ${proc.stdout}\n${proc.stderr}`);

      const afterUpd = JSON.parse(fs.readFileSync(updateJson, "utf8"));
      const afterPgs = JSON.parse(fs.readFileSync(pagesJson, "utf8"));
      assert.deepEqual(afterUpd.platforms["darwin-arm64"], originalMacEntry, "clihub-update.json must preserve Mac verbatim");
      assert.deepEqual(afterPgs.platforms["darwin-arm64"], originalMacEntry, "updates/clihub.json must preserve Mac verbatim");
      assert.equal(afterUpd.platforms["win32-x64"].sha256, winShaV2);
      assert.equal(afterUpd.platforms["win32-x64"].size, winBytesV2.length);

      assert.equal(
        runSyncCli([
          "--check", "--update-json", updateJson, "--pages-json", pagesJson,
          "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
        ]).status,
        0,
      );
    });

    runCase("release-manifest-sync --check fails non-zero when manifests or checksum files diverge on SHA-256 or size", () => {
      const origUpd = fs.readFileSync(updateJson, "utf8");
      const origPgs = fs.readFileSync(pagesJson, "utf8");
      const origSums = fs.readFileSync(sumsFile, "utf8");
      const origMacSha = fs.readFileSync(macShaFile, "utf8");
      const restoreAll = () => {
        fs.writeFileSync(updateJson, origUpd, "utf8");
        fs.writeFileSync(pagesJson, origPgs, "utf8");
        fs.writeFileSync(sumsFile, origSums, "utf8");
        fs.writeFileSync(macShaFile, origMacSha, "utf8");
      };
      const checkArgs = [
        "--check", "--update-json", updateJson, "--pages-json", pagesJson,
        "--sums-file", sumsFile, "--mac-sha-file", macShaFile,
      ];

      // 1. Divergent SHA-256 in updates/clihub.json
      const badPgsSha = JSON.parse(origPgs);
      badPgsSha.platforms["win32-x64"].sha256 = "0".repeat(64);
      fs.writeFileSync(pagesJson, JSON.stringify(badPgsSha, null, 2) + "\n", "utf8");
      assert.notEqual(runSyncCli(checkArgs).status, 0, "must fail when pages JSON SHA diverges");
      restoreAll();

      // 2. Divergent size in updates/clihub.json
      const badPgsSize = JSON.parse(origPgs);
      badPgsSize.platforms["darwin-arm64"].size += 1;
      fs.writeFileSync(pagesJson, JSON.stringify(badPgsSize, null, 2) + "\n", "utf8");
      assert.notEqual(runSyncCli(checkArgs).status, 0, "must fail when pages JSON size diverges");
      restoreAll();

      // 3. Divergent SHA-256 in SHA256SUMS.txt
      const flippedSums = origSums.replace(/^([0-9a-f])/, (_, ch) => (ch === "0" ? "1" : "0"));
      fs.writeFileSync(sumsFile, flippedSums, "utf8");
      assert.notEqual(runSyncCli(checkArgs).status, 0, "must fail when SHA256SUMS.txt diverges");
      restoreAll();

      // 4. Divergent .dmg.sha256
      fs.writeFileSync(macShaFile, `${"f".repeat(64)}  Modot-CLI-Hub-v1.1.16-macos-arm64.dmg\n`, "utf8");
      assert.notEqual(runSyncCli(checkArgs).status, 0, "must fail when .dmg.sha256 diverges");
      restoreAll();

      // 5. Divergent size in clihub-update.json
      const badUpdSize = JSON.parse(origUpd);
      badUpdSize.platforms["win32-x64"].size = 999999999;
      fs.writeFileSync(updateJson, JSON.stringify(badUpdSize, null, 2) + "\n", "utf8");
      assert.notEqual(runSyncCli(checkArgs).status, 0, "must fail when clihub-update.json size diverges");
      restoreAll();

      assert.equal(runSyncCli(checkArgs).status, 0);
    });

    runCase("release-manifest-sync fails closed on invalid SHA-256, zero/NaN size, path traversal, and privacy token", () => {
      const validSha = "a".repeat(64);
      const validUrl = "https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg";

      // Short & non-hex SHA-256
      for (const badSha of ["abcdef1234", "g".repeat(64), ""]) {
        assert.throws(() => manifestSync.validatePlatformEntry("darwin-arm64", {
          fileName: "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg", url: validUrl, sha256: badSha, size: 1024,
        }));
      }
      // Zero, negative, NaN, float, string sizes
      for (const badSize of [0, -1, Number.NaN, 12.5, "not-a-number"]) {
        assert.throws(() => manifestSync.validatePlatformEntry("darwin-arm64", {
          fileName: "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg", url: validUrl, sha256: validSha, size: badSize,
        }));
      }
      // Path traversal filename
      assert.throws(() => manifestSync.validatePlatformEntry("darwin-arm64", {
        fileName: "../escape.dmg", url: validUrl, sha256: validSha, size: 1024,
      }));

      const negDir = path.join(tmpRoot, "manifest-negative");
      const negUpd = path.join(negDir, "clihub-update.json");
      const negPgs = path.join(negDir, "updates", "clihub.json");
      const negSums = path.join(negDir, "SHA256SUMS.txt");

      assert.notEqual(runSyncCli([
        "--version", "1.1.16", "--tag", "clihub-v1.1.16",
        "--mac-file", "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg",
        "--mac-sha256", "deadbeef", "--mac-size", "12345",
        "--update-json", negUpd, "--pages-json", negPgs, "--sums-file", negSums,
      ]).status, 0, "CLI must reject short SHA-256");

      assert.notEqual(runSyncCli([
        "--version", "1.1.16", "--tag", "clihub-v1.1.16",
        "--mac-file", "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg",
        "--mac-sha256", validSha, "--mac-size", "0",
        "--update-json", negUpd, "--pages-json", negPgs, "--sums-file", negSums,
      ]).status, 0, "CLI must reject zero size");

      assert.notEqual(runSyncCli([
        "--version", "1.1.16", "--tag", "clihub-v1.1.16",
        "--notes", `Release note leaking ${FORBIDDEN_PRIVACY_TOKEN} token`,
        "--mac-file", "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg",
        "--mac-sha256", validSha, "--mac-size", "12345",
        "--update-json", negUpd, "--pages-json", negPgs, "--sums-file", negSums,
      ]).status, 0, "CLI must fail closed on privacy-forbidden token in notes");

      // --check also fails closed when manifest contains a forbidden privacy token
      const leakDir = path.join(tmpRoot, "manifest-privacy-check");
      fs.mkdirSync(leakDir, { recursive: true });
      const leakUpd = path.join(leakDir, "clihub-update.json");
      const leakPgs = path.join(leakDir, "clihub.json");
      const leakSums = path.join(leakDir, "SHA256SUMS.txt");
      const cleanCopy = JSON.parse(fs.readFileSync(updateJson, "utf8"));
      cleanCopy.notes = `Internal ${FORBIDDEN_PRIVACY_TOKEN} leak`;
      const leakedText = JSON.stringify(cleanCopy, null, 2) + "\n";
      fs.writeFileSync(leakUpd, leakedText, "utf8");
      fs.writeFileSync(leakPgs, leakedText, "utf8");
      fs.copyFileSync(sumsFile, leakSums);

      assert.notEqual(runSyncCli([
        "--check", "--update-json", leakUpd, "--pages-json", leakPgs, "--sums-file", leakSums,
      ]).status, 0, "--check must fail closed on privacy-forbidden token");
    });
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }

  if (failures.length > 0) {
    console.error(`\nFAILED ${failures.length} of ${passed + failures.length} test(s).`);
    process.exit(1);
  }
  console.log(`\nPASS all ${passed}/${passed} M7-4 macOS release pipeline offline tests`);
}

main();
