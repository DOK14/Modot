// Sign from leaves to root. Never follow framework aliases or Python symlinks.
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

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

const DEFAULT_LOCAL_CERT = "Modot Local Dev Signing";

function parseCodesignIdentities(stdout) {
  const found = [];
  for (const line of String(stdout || "").split(/\r?\n/)) {
    const m = line.match(/^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"/);
    if (m) found.push({ hash: m[1].toUpperCase(), name: m[2] });
  }
  return found;
}

function resolveSigningIdentity() {
  const explicit = String(process.env.MODOT_CODESIGN_IDENTITY || "").trim();
  if (explicit) {
    return {
      identity: explicit,
      label: explicit === "-" ? "ad-hoc" : explicit,
      adhoc: explicit === "-",
    };
  }
  if (process.platform === "darwin") {
    try {
      const out = execFileSync("/usr/bin/security", ["find-identity", "-v", "-p", "codesigning"], {
        encoding: "utf8",
        stdio: ["ignore", "pipe", "ignore"],
      });
      const hit = parseCodesignIdentities(out).find(item => item.name === DEFAULT_LOCAL_CERT);
      if (hit) {
        return { identity: hit.hash, label: hit.name, adhoc: false };
      }
    } catch {
      // Fall back cleanly to ad-hoc signing when keychain query is unavailable.
    }
  }
  return { identity: "-", label: "ad-hoc", adhoc: true };
}

function sign(appPath, opts = {}) {
  const resolved = opts.identity
    ? { identity: opts.identity, label: opts.identity === "-" ? "ad-hoc" : opts.identity, adhoc: opts.identity === "-" }
    : resolveSigningIdentity();
  const targets = signingOrder(appPath);
  for (const file of targets)
    execFileSync("/usr/bin/codesign", ["--force", "--sign", resolved.identity, "--timestamp=none", file], {stdio: "inherit"});
  verify(appPath);
  return resolved;
}

function verify(appPath) {
  execFileSync("/usr/bin/codesign", ["--verify", "--deep", "--strict", "--verbose=2", appPath], {stdio: "inherit"});
}

module.exports = { DEFAULT_LOCAL_CERT, parseCodesignIdentities, resolveSigningIdentity, signingOrder, sign, verify };
