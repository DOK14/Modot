// Sign from leaves to root. Never follow framework aliases or Python symlinks.
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const DEFAULT_LOCAL_CERT = "Modot Local Dev Signing";
const DEFAULT_ENTITLEMENTS_PATH = path.join(__dirname, "macos-entitlements.plist");

function isMachO(file) {
  const header = Buffer.alloc(8);
  const fd = fs.openSync(file, "r");
  try {
    if (fs.readSync(fd, header) < 8) return false;
  } finally {
    fs.closeSync(fd);
  }
  const magic = header.readUInt32BE();
  // Thin and universal executables, including .so modules with no execute bit.
  if (magic === 0xcafebabe || magic === 0xcafebabf)
    return header.readUInt32BE(4) < 32; // exclude Java class files
  return magic === 0xcffaedfe || magic === 0xfeedfacf;
}

function signingOrder(appPath) {
  const targets = [];
  function visit(dir) {
    for (const item of fs.readdirSync(dir, { withFileTypes: true })) {
      const file = path.join(dir, item.name);
      if (item.isDirectory()) visit(file);
      else if (item.isFile() && isMachO(file)) targets.push(file);
    }
    if (/\.(app|framework|xpc|appex)$/.test(dir)) targets.push(dir);
  }
  visit(appPath);
  return targets;
}

function parseCodesignIdentities(stdout) {
  const found = [];
  for (const line of String(stdout || "").split(/\r?\n/)) {
    const m = line.match(/^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"/);
    if (m) found.push({ hash: m[1].toUpperCase(), name: m[2] });
  }
  return found;
}

function resolveSigningIdentity(opts = {}) {
  const env = (opts && opts.env) || process.env;
  const exec = opts && typeof opts.exec === "function" ? opts.exec : execFileSync;
  const platform = (opts && opts.platform) || process.platform;
  const explicit = String(env.MODOT_CODESIGN_IDENTITY || "").trim();
  if (explicit) {
    return {
      identity: explicit,
      label: explicit === "-" ? "ad-hoc" : explicit,
      adhoc: explicit === "-",
    };
  }
  if (platform === "darwin") {
    try {
      const out = exec("/usr/bin/security", ["find-identity", "-v", "-p", "codesigning"], {
        encoding: "utf8",
        stdio: ["ignore", "pipe", "ignore"],
      });
      const hit = parseCodesignIdentities(out).find((item) => item.name === DEFAULT_LOCAL_CERT);
      if (hit) {
        return { identity: hit.hash, label: hit.name, adhoc: false };
      }
    } catch {
      // Fall back cleanly to ad-hoc signing when keychain query is unavailable.
    }
  }
  return { identity: "-", label: "ad-hoc", adhoc: true };
}

function isDeveloperIdIdentity(identity, label = "", opts = {}) {
  const env = (opts && opts.env) || process.env;
  if (opts && opts.hardenedRuntime === true) return true;
  if (opts && opts.hardenedRuntime === false) return false;
  if (String(env.MODOT_CODESIGN_HARDENED || "").trim() === "1") return true;
  const idText = String(identity || "").trim();
  const labelText = String(label || "").trim();
  return (
    /^Developer ID Application:/i.test(labelText) ||
    /^Developer ID Application:/i.test(idText)
  );
}

function resolveEffectiveIdentity(opts = {}, exec = execFileSync) {
  if (opts && opts.identity) {
    const id = String(opts.identity).trim();
    const adhoc = id === "-";
    return {
      identity: id,
      label: opts.label ? String(opts.label).trim() : adhoc ? "ad-hoc" : id,
      adhoc,
    };
  }
  return resolveSigningIdentity({ env: opts.env, exec, platform: opts.platform });
}

function sign(appPath, opts = {}) {
  const exec = typeof opts.exec === "function" ? opts.exec : execFileSync;
  const resolved = resolveEffectiveIdentity(opts, exec);
  const hardenedRuntime = isDeveloperIdIdentity(resolved.identity, resolved.label, {
    hardenedRuntime: opts.hardenedRuntime,
    env: opts.env,
  });
  const entitlementsPath = hardenedRuntime
    ? path.resolve(opts.entitlementsPath || DEFAULT_ENTITLEMENTS_PATH)
    : null;
  if (hardenedRuntime && !opts.skipEntitlementsCheck && !fs.existsSync(entitlementsPath)) {
    throw Error(`Hardened runtime entitlements plist not found: ${entitlementsPath}`);
  }
  const targets = signingOrder(appPath);
  for (const file of targets) {
    const args = hardenedRuntime
      ? [
          "--force",
          "--sign",
          resolved.identity,
          "--options",
          "runtime",
          "--timestamp",
          "--entitlements",
          entitlementsPath,
          file,
        ]
      : ["--force", "--sign", resolved.identity, "--timestamp=none", file];
    exec("/usr/bin/codesign", args, { stdio: "inherit" });
  }
  verify(appPath, { exec });
  return { ...resolved, hardenedRuntime, entitlementsPath };
}

function verify(appPath, opts = {}) {
  const exec = typeof opts.exec === "function" ? opts.exec : execFileSync;
  exec("/usr/bin/codesign", ["--verify", "--deep", "--strict", "--verbose=2", appPath], { stdio: "inherit" });
}

function signDmg(dmgPath, opts = {}) {
  const exec = typeof opts.exec === "function" ? opts.exec : execFileSync;
  const resolved = resolveEffectiveIdentity(opts, exec);
  const useTimestamp =
    opts.timestamp !== undefined
      ? Boolean(opts.timestamp)
      : isDeveloperIdIdentity(resolved.identity, resolved.label, {
          hardenedRuntime: opts.hardenedRuntime,
          env: opts.env,
        });
  const args = [
    "--force",
    "--sign",
    resolved.identity,
    useTimestamp ? "--timestamp" : "--timestamp=none",
    dmgPath,
  ];
  exec("/usr/bin/codesign", args, { stdio: "inherit" });
  exec("/usr/bin/codesign", ["--verify", "--verbose=2", dmgPath], { stdio: "inherit" });
  return { ...resolved, timestamp: useTimestamp };
}

function resolveNotaryAuth(env = process.env) {
  const read = (key) => String((env && env[key]) || "").trim();

  // 1. App Store Connect API key (preferred for headless CI)
  const apiKeyPath = read("APPLE_API_KEY_PATH");
  const apiKeyId = read("APPLE_API_KEY_ID");
  const apiIssuer = read("APPLE_API_ISSUER");
  if (apiKeyPath || apiKeyId || apiIssuer) {
    const missing = [];
    if (!apiKeyPath) missing.push("APPLE_API_KEY_PATH");
    if (!apiKeyId) missing.push("APPLE_API_KEY_ID");
    if (!apiIssuer) missing.push("APPLE_API_ISSUER");
    if (missing.length > 0) {
      throw Error(`Incomplete App Store Connect API key notarization auth; missing: ${missing.join(", ")}`);
    }
    return {
      mode: "api-key",
      args: ["--key", apiKeyPath, "--key-id", apiKeyId, "--issuer", apiIssuer],
    };
  }

  // 2. Keychain profile stored via `xcrun notarytool store-credentials`
  const profile = read("APPLE_NOTARY_PROFILE");
  if (profile) {
    const args = ["--keychain-profile", profile];
    const keychain = read("APPLE_NOTARY_KEYCHAIN");
    if (keychain) args.push("--keychain", keychain);
    return { mode: "keychain-profile", args };
  }

  // 3. Apple ID + app-specific password + Team ID
  const appleId = read("APPLE_ID");
  const appPassword = read("APPLE_APP_SPECIFIC_PASSWORD");
  const teamId = read("APPLE_TEAM_ID");
  if (appleId || appPassword || teamId) {
    const missing = [];
    if (!appleId) missing.push("APPLE_ID");
    if (!appPassword) missing.push("APPLE_APP_SPECIFIC_PASSWORD");
    if (!teamId) missing.push("APPLE_TEAM_ID");
    if (missing.length > 0) {
      throw Error(`Incomplete Apple ID notarization auth; missing: ${missing.join(", ")}`);
    }
    return {
      mode: "apple-id",
      args: ["--apple-id", appleId, "--password", appPassword, "--team-id", teamId],
    };
  }

  throw Error(
    "Missing Apple notarization credentials. Configure one of: " +
      "(1) APPLE_API_KEY_PATH + APPLE_API_KEY_ID + APPLE_API_ISSUER, " +
      "(2) APPLE_NOTARY_PROFILE, or " +
      "(3) APPLE_ID + APPLE_APP_SPECIFIC_PASSWORD + APPLE_TEAM_ID.",
  );
}

function parseNotaryJson(rawOutput) {
  const text = Buffer.isBuffer(rawOutput) ? rawOutput.toString("utf8") : String(rawOutput || "");
  const trimmed = text.trim();
  if (!trimmed) {
    throw Error("Apple notarytool returned empty output");
  }
  try {
    const direct = JSON.parse(trimmed);
    if (direct && typeof direct === "object" && !Array.isArray(direct)) return direct;
  } catch {
    // Fall through to scan for embedded JSON object.
  }
  const start = trimmed.indexOf("{");
  const end = trimmed.lastIndexOf("}");
  if (start !== -1 && end > start) {
    try {
      const embedded = JSON.parse(trimmed.slice(start, end + 1));
      if (embedded && typeof embedded === "object" && !Array.isArray(embedded)) return embedded;
    } catch {
      // Fall through to throw clear error.
    }
  }
  throw Error("Apple notarytool returned invalid JSON output");
}

function notarizeAndStaple(artifactPath, opts = {}) {
  const exec = typeof opts.exec === "function" ? opts.exec : execFileSync;
  const auth = opts.auth || resolveNotaryAuth(opts.env || process.env);
  const raw = exec(
    "/usr/bin/xcrun",
    ["notarytool", "submit", artifactPath, "--wait", "--output-format", "json", ...auth.args],
    { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] },
  );
  const parsed = parseNotaryJson(raw);
  const status = String(parsed.status || "").trim();
  const id = String(parsed.id || parsed.submissionId || "unknown").trim();
  if (status !== "Accepted") {
    const detail = String(parsed.message || parsed.statusSummary || "").trim();
    throw Error(
      `Apple notarization failed (status=${status || "unknown"}, id=${id})` +
        (detail ? `: ${detail}` : ""),
    );
  }

  exec("/usr/bin/xcrun", ["stapler", "staple", artifactPath], { stdio: "inherit" });
  exec("/usr/bin/xcrun", ["stapler", "validate", artifactPath], { stdio: "inherit" });

  let spctlChecked = false;
  if (!opts.skipSpctl) {
    const lower = String(artifactPath || "").toLowerCase();
    if (lower.endsWith(".dmg")) {
      exec(
        "/usr/sbin/spctl",
        ["--assess", "--type", "open", "--context", "context:primary-signature", "-v", artifactPath],
        { stdio: "inherit" },
      );
      spctlChecked = true;
    } else if (lower.endsWith(".app")) {
      exec("/usr/sbin/spctl", ["--assess", "--type", "execute", "-v", artifactPath], { stdio: "inherit" });
      spctlChecked = true;
    }
  }

  return {
    ok: true,
    id,
    status: "Accepted",
    mode: auth.mode,
    stapled: true,
    spctlChecked,
  };
}

module.exports = {
  DEFAULT_LOCAL_CERT,
  DEFAULT_ENTITLEMENTS_PATH,
  parseCodesignIdentities,
  resolveSigningIdentity,
  isDeveloperIdIdentity,
  signingOrder,
  sign,
  verify,
  signDmg,
  resolveNotaryAuth,
  notarizeAndStaple,
};
