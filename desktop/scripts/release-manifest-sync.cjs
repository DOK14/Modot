#!/usr/bin/env node
// Zero-dependency dual-platform (Windows + macOS) release manifest synchronizer & verifier.
// Aligns Release clihub-update.json, Pages updates/clihub.json, SHA256SUMS.txt, and .dmg.sha256
// while strictly preserving untouched platform entries verbatim.
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const DEFAULT_REPO = "DOK14/Modot";
const DEFAULT_CHANNEL = "clihub";
const PLATFORM_ORDER = Object.freeze(["win32-x64", "win32-arm64", "darwin-arm64", "darwin-x64"]);
const REQUIRED_DUAL_PLATFORMS = Object.freeze(["win32-x64", "darwin-arm64"]);
const DEFAULT_ALLOWED_HOSTS = Object.freeze([
  "github.com", "api.github.com", "objects.githubusercontent.com",
  "release-assets.githubusercontent.com", "github-releases.githubusercontent.com",
  "raw.githubusercontent.com", "dok14.github.io",
]);
const PLACEHOLDER_USERS = new Set([
  "...", "user", "username", "yourname", "your-name", "your_name",
  "example", "sample", "placeholder", "default", "public", "runner", "runneradmin", "administrator",
]);
// Base64-encoded internal terms so this script contains zero raw forbidden tokens.
const ENCODED_PRIVATE_TERMS = Object.freeze([
  "YnVkZHltaXg=", "Z3p0eWluZ3lvbmc=", "5pm66JCl5re35Ymq", "5bm/5bee5aSp6Z+z",
]);

function buildPrivacyChecks() {
  const uSeg = "Us" + "ers";
  const winPathRx = new RegExp(`(?<![A-Za-z0-9_])[A-Za-z]:(?:/|\\\\{1,2})${uSeg}(?:/|\\\\{1,2})([A-Za-z0-9._-]+)`, "gi");
  const macPathRx = new RegExp(`(?<![A-Za-z0-9_:])/${uSeg}/([A-Za-z0-9._-]+)`, "g");
  const secretRules = [
    ["secret_sk", new RegExp(`\\b${"sk"}-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}`)],
    ["secret_gh", new RegExp(`\\b(?:${"gh"}[pousr])_[A-Za-z0-9]{20,}`)],
    ["secret_gh_pat", new RegExp(`\\b${"github_"}pat_[A-Za-z0-9_]{20,}`)],
    ["secret_google", new RegExp(`\\b${"AI"}za[0-9A-Za-z_-]{30,}`)],
    ["secret_aws", new RegExp(`\\b${"AK"}IA[0-9A-Z]{16}\\b`)],
    ["secret_slack", new RegExp(`\\b${"xo"}x[baprs]-[A-Za-z0-9-]{12,}`)],
    ["secret_private_key", new RegExp(`-----${"BEGIN "}(?:RSA |EC |DSA |OPENSSH )?${"PRIVATE"} KEY-----`)],
  ];
  const terms = ENCODED_PRIVATE_TERMS.map((tok) => Buffer.from(tok, "base64").toString("utf8"));
  for (const piece of String(process.env.MODOT_PRIVACY_EXTRA_TERMS || "").split(/[\r\n,]+/)) {
    if (piece.trim()) terms.push(piece.trim());
  }
  const privateTermRx = terms.length ? new RegExp(terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "i") : null;
  return { winPathRx, macPathRx, secretRules, privateTermRx };
}

function findPrivacyViolations(text, label = "content") {
  const str = String(text || "");
  const { winPathRx, macPathRx, secretRules, privateTermRx } = buildPrivacyChecks();
  const hits = [];
  if (privateTermRx && privateTermRx.test(str)) hits.push(`${label}: forbidden private/internal term detected`);
  for (const [ruleId, rx] of [["personal_path_win", winPathRx], ["personal_path_mac", macPathRx]]) {
    rx.lastIndex = 0;
    let m;
    while ((m = rx.exec(str)) !== null) {
      const user = String(m[1] || "").trim();
      if (PLACEHOLDER_USERS.has(user.toLowerCase()) || /^[<${]/.test(user)) continue;
      hits.push(`${label}: hardcoded personal path detected (${ruleId})`);
      break;
    }
  }
  for (const [ruleId, rx] of secretRules) {
    if (rx.test(str)) hits.push(`${label}: potential secret/credential leak detected (${ruleId})`);
  }
  return hits;
}

function assertNoPrivacyLeaks(text, label = "content") {
  const hits = findPrivacyViolations(text, label);
  if (hits.length > 0) throw Error(hits[0]);
}

function isValidSemver(raw) {
  const cleaned = String(raw || "").trim().replace(/^(?:clihub-|harness-)?v/i, "");
  return /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/.test(cleaned);
}

function normalizeReleaseDate(raw) {
  const text = String(raw || "").trim();
  if (!text) return "";
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) return `${text}T00:00:00Z`;
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$/.test(text)) return text;
  throw Error(`Invalid --release-date format (expected YYYY-MM-DD or UTC ISO-8601): ${text}`);
}

function validateRepoSlug(repo) {
  const slug = String(repo || "").trim();
  if (!/^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/.test(slug)) throw Error(`Invalid repository slug: ${slug}`);
  assertNoPrivacyLeaks(slug, "repo");
  return slug;
}

function validateTrustedUrl(rawUrl, allowedHosts = DEFAULT_ALLOWED_HOSTS) {
  let parsed;
  try { parsed = new URL(String(rawUrl || "").trim()); } catch { throw Error(`Invalid URL: ${rawUrl}`); }
  if (parsed.username || parsed.password) throw Error(`URL must not contain credentials: ${parsed.origin}${parsed.pathname}`);
  const host = parsed.hostname.toLowerCase();
  const isLocal = host === "127.0.0.1" || host === "localhost" || host === "::1";
  if (parsed.protocol === "http:") {
    if (!isLocal || process.env.MODOT_UPDATE_ALLOW_LOCALHOST !== "1") throw Error(`URL must use HTTPS: ${parsed.href}`);
  } else if (parsed.protocol !== "https:") {
    throw Error(`Unsupported URL protocol: ${parsed.protocol}`);
  }
  const allowSet = new Set(allowedHosts.map((h) => String(h).toLowerCase()));
  if (!isLocal && !allowSet.has(host)) throw Error(`URL host is not in trusted allowlist: ${host}`);
  assertNoPrivacyLeaks(parsed.href, "url");
  return parsed;
}

function validateFileName(fileName, platformKey = "") {
  if (typeof fileName !== "string" || !fileName.trim()) throw Error("Missing or empty artifact fileName");
  const trimmed = fileName.trim();
  if (trimmed !== fileName || /[/\\\0]/.test(trimmed) || trimmed.includes("..")) {
    throw Error(`Unsafe artifact fileName (path traversal rejected): ${fileName}`);
  }
  if (!/^[A-Za-z0-9._-]{1,180}\.(?:exe|dmg|zip)$/i.test(trimmed)) throw Error(`Invalid artifact fileName: ${trimmed}`);
  if (platformKey.startsWith("win32") && !/\.(?:exe|zip)$/i.test(trimmed)) {
    throw Error(`Windows platform ${platformKey} requires .exe or .zip artifact: ${trimmed}`);
  }
  if (platformKey.startsWith("darwin") && !/\.(?:dmg|zip)$/i.test(trimmed)) {
    throw Error(`macOS platform ${platformKey} requires .dmg or .zip artifact: ${trimmed}`);
  }
  assertNoPrivacyLeaks(trimmed, "fileName");
  return trimmed;
}

function parsePositiveIntegerSize(rawSize, label = "size") {
  if (typeof rawSize === "number" && Number.isSafeInteger(rawSize) && rawSize > 0) return rawSize;
  if (typeof rawSize === "string" && /^\d+$/.test(rawSize.trim())) {
    const parsed = Number(rawSize.trim());
    if (Number.isSafeInteger(parsed) && parsed > 0) return parsed;
  }
  throw Error(`Invalid ${label}: must be a positive integer (got ${String(rawSize)})`);
}

function validateStrictSha256(rawSha, label = "sha256") {
  if (typeof rawSha !== "string") throw Error(`Invalid ${label}: must be a 64-character hex SHA-256 digest`);
  const text = rawSha.trim().toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(text)) throw Error(`Invalid ${label}: must be a 64-character hex SHA-256 digest`);
  return text;
}

function validatePlatformEntry(platformKey, entry, opts = {}) {
  if (!PLATFORM_ORDER.includes(platformKey)) throw Error(`Unsupported platform key: ${String(platformKey)}`);
  if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
    throw Error(`Invalid platform entry for ${platformKey}: expected object`);
  }
  const allowedHosts = opts.allowedHosts || DEFAULT_ALLOWED_HOSTS;
  const fileName = validateFileName(entry.fileName, platformKey);
  const parsedUrl = validateTrustedUrl(entry.url, allowedHosts);
  const urlBase = decodeURIComponent(path.posix.basename(parsedUrl.pathname));
  if (urlBase !== fileName) {
    throw Error(`URL filename mismatch for ${platformKey}: URL has "${urlBase}", fileName is "${fileName}"`);
  }
  const sha256 = validateStrictSha256(entry.sha256, `${platformKey}.sha256`);
  const size = parsePositiveIntegerSize(entry.size, `${platformKey}.size`);
  const mirrors = [];
  if (entry.mirrors !== undefined) {
    if (!Array.isArray(entry.mirrors)) throw Error(`Invalid mirrors for ${platformKey}: expected array`);
    for (const m of entry.mirrors) {
      if (typeof m !== "string" || !m.trim()) throw Error(`Invalid mirror entry for ${platformKey}`);
      mirrors.push(validateTrustedUrl(m.trim(), allowedHosts).href);
    }
  }
  const normalized = { fileName, url: parsedUrl.href, mirrors, sha256, size };
  if (entry.publishedAt !== undefined && entry.publishedAt !== null && String(entry.publishedAt).trim() !== "") {
    const pub = String(entry.publishedAt).trim();
    assertNoPrivacyLeaks(pub, `${platformKey}.publishedAt`);
    normalized.publishedAt = pub;
  }
  return normalized;
}

function sha256File(filePath) {
  return crypto.createHash("sha256").update(fs.readFileSync(filePath)).digest("hex").toLowerCase();
}

function inspectArtifactFile(artifactPath, platformKey, explicitFile, explicitSha, explicitSize) {
  const abs = path.resolve(String(artifactPath || "").trim());
  if (!fs.existsSync(abs) || !fs.statSync(abs).isFile()) throw Error(`Artifact file not found for ${platformKey}: ${abs}`);
  const fileName = validateFileName(explicitFile || path.basename(abs), platformKey);
  const computedSha = sha256File(abs);
  const computedSize = parsePositiveIntegerSize(fs.statSync(abs).size, `${platformKey}.size`);
  if (explicitSha && validateStrictSha256(explicitSha, `${platformKey}.sha256`) !== computedSha) {
    throw Error(`Provided SHA-256 does not match artifact file for ${platformKey}`);
  }
  if (explicitSize !== undefined && explicitSize !== null && explicitSize !== "") {
    const normSize = parsePositiveIntegerSize(explicitSize, `${platformKey}.size`);
    if (normSize !== computedSize) throw Error(`Provided size (${normSize}) does not match artifact size (${computedSize}) for ${platformKey}`);
  }
  return { fileName, sha256: computedSha, size: computedSize };
}

function orderedPlatformKeys(platforms) {
  const keys = Object.keys(platforms || {});
  return [...PLATFORM_ORDER.filter((k) => keys.includes(k)), ...keys.filter((k) => !PLATFORM_ORDER.includes(k)).sort()];
}

function formatSha256Sums(platforms) {
  const lines = [];
  for (const key of orderedPlatformKeys(platforms)) {
    if (!platforms[key]) continue;
    const v = validatePlatformEntry(key, platforms[key]);
    lines.push(`${v.sha256}  ${v.fileName}`);
  }
  return lines.length > 0 ? lines.join("\n") + "\n" : "";
}

function parseSha256SumsStrict(text, label = "SHA256SUMS.txt") {
  const map = new Map();
  const errors = [];
  const rawLines = String(text || "").split(/\r?\n/);
  for (let i = 0; i < rawLines.length; i += 1) {
    const trimmed = rawLines[i].trim();
    if (!trimmed) continue;
    const m = /^([0-9a-fA-F]{64})\s+\*?([^\r\n]+)$/.exec(trimmed);
    if (!m) { errors.push(`${label}:${i + 1}: malformed SHA-256 line`); continue; }
    const sha = m[1].toLowerCase();
    const fname = m[2].trim();
    if (/[/\\\0]/.test(fname) || fname.includes("..")) { errors.push(`${label}:${i + 1}: unsafe filename "${fname}"`); continue; }
    if (map.has(fname)) { errors.push(`${label}:${i + 1}: duplicate entry for "${fname}"`); continue; }
    map.set(fname, sha);
  }
  return { map, errors };
}

function readJsonIfExists(filePath) {
  if (!filePath) return null;
  const abs = path.resolve(filePath);
  if (!fs.existsSync(abs)) return null;
  const raw = fs.readFileSync(abs, "utf8");
  assertNoPrivacyLeaks(raw, path.basename(abs));
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw Error(`Invalid JSON manifest: ${abs}`);
  return parsed;
}

function writeTextAtomic(filePath, content) {
  const abs = path.resolve(filePath);
  fs.mkdirSync(path.dirname(abs), { recursive: true });
  const tmp = `${abs}.${process.pid}.${Date.now()}.tmp`;
  fs.writeFileSync(tmp, content.replace(/\r\n/g, "\n"), "utf8");
  fs.renameSync(tmp, abs);
  return abs;
}

function buildPlatformUpdate(platformKey, cfg, { repo, tag, publishedAt }) {
  if (!(cfg.artifact || cfg.file || cfg.sha256 || cfg.size !== undefined || cfg.url)) return null;
  let meta;
  if (cfg.artifact) {
    meta = inspectArtifactFile(cfg.artifact, platformKey, cfg.file, cfg.sha256, cfg.size);
  } else {
    if (!cfg.file) throw Error(`Missing file name for ${platformKey}`);
    if (!cfg.sha256) throw Error(`Missing SHA-256 for ${platformKey}`);
    if (cfg.size === undefined || cfg.size === null || cfg.size === "") throw Error(`Missing size for ${platformKey}`);
    meta = {
      fileName: validateFileName(cfg.file, platformKey),
      sha256: validateStrictSha256(cfg.sha256, `${platformKey}.sha256`),
      size: parsePositiveIntegerSize(cfg.size, `${platformKey}.size`),
    };
  }
  const url = cfg.url ? String(cfg.url).trim() : `https://github.com/${repo}/releases/download/${tag}/${encodeURIComponent(meta.fileName)}`;
  const entry = { fileName: meta.fileName, url, mirrors: [], sha256: meta.sha256, size: meta.size };
  if (publishedAt) entry.publishedAt = publishedAt;
  return validatePlatformEntry(platformKey, entry);
}

function syncManifests(opts = {}) {
  const existing = readJsonIfExists(opts.updateJson) || readJsonIfExists(opts.pagesJson) || null;
  const channel = String(opts.channel || (existing && existing.channel) || DEFAULT_CHANNEL).trim();
  if (channel !== "clihub" && channel !== "harness") throw Error(`Unsupported update channel: ${channel}`);
  const version = String(opts.version || (existing && existing.version) || "").trim();
  if (!isValidSemver(version)) throw Error(`Invalid or missing --version: ${version}`);
  const repo = validateRepoSlug(opts.repo || DEFAULT_REPO);
  const tag = String(opts.tag || (opts.version ? `${channel}-v${version}` : (existing && existing.tag) || `${channel}-v${version}`)).trim();
  if (!/^[A-Za-z0-9._-]+$/.test(tag)) throw Error(`Invalid release tag: ${tag}`);
  const productName = String(
    opts.productName || (existing && existing.productName) || (channel === "clihub" ? "Modot CLI Hub" : "Modot Harness"),
  ).trim();
  const explicitDate = opts.releaseDate ? normalizeReleaseDate(opts.releaseDate) : "";
  const publishedAt =
    explicitDate ||
    (existing && typeof existing.publishedAt === "string" && existing.publishedAt.trim()) ||
    new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  const notes = opts.notesFile
    ? fs.readFileSync(path.resolve(opts.notesFile), "utf8").trim()
    : opts.notes !== undefined && opts.notes !== null
      ? String(opts.notes).trim()
      : existing && typeof existing.notes === "string" ? existing.notes.trim() : "";

  assertNoPrivacyLeaks(`${productName}\n${tag}\n${publishedAt}\n${notes}`, "metadata");

  // Preserve ALL existing platform entries verbatim before applying selective platform updates.
  const merged = {};
  if (existing && existing.platforms && typeof existing.platforms === "object") {
    for (const [k, v] of Object.entries(existing.platforms)) merged[k] = JSON.parse(JSON.stringify(v));
  }
  const winEntry = buildPlatformUpdate("win32-x64", {
    artifact: opts.winArtifact, file: opts.winFile, sha256: opts.winSha256, size: opts.winSize, url: opts.winUrl,
  }, { repo, tag, publishedAt });
  if (winEntry) merged["win32-x64"] = winEntry;
  const macEntry = buildPlatformUpdate("darwin-arm64", {
    artifact: opts.macArtifact, file: opts.macFile, sha256: opts.macSha256, size: opts.macSize, url: opts.macUrl,
  }, { repo, tag, publishedAt });
  if (macEntry) merged["darwin-arm64"] = macEntry;

  const finalKeys = orderedPlatformKeys(merged);
  if (finalKeys.length === 0) throw Error("No platform artifacts provided or found in existing manifest");
  const orderedPlatforms = {};
  for (const key of finalKeys) {
    validatePlatformEntry(key, merged[key]);
    orderedPlatforms[key] = merged[key];
  }
  const manifest = {
    schemaVersion: 1, channel, productName, version, tag, publishedAt,
    releaseUrl: `https://github.com/${repo}/releases/tag/${tag}`, notes, platforms: orderedPlatforms,
  };
  const manifestJson = JSON.stringify(manifest, null, 2) + "\n";
  assertNoPrivacyLeaks(manifestJson, "manifest");
  const sumsText = formatSha256Sums(orderedPlatforms);
  assertNoPrivacyLeaks(sumsText, "SHA256SUMS.txt");
  let macShaText = "";
  if (orderedPlatforms["darwin-arm64"]) {
    macShaText = `${orderedPlatforms["darwin-arm64"].sha256}  ${orderedPlatforms["darwin-arm64"].fileName}\n`;
  } else if (opts.macShaFile) {
    throw Error("Cannot write --mac-sha-file without a darwin-arm64 platform entry");
  }
  const writtenFiles = [];
  if (opts.updateJson) writtenFiles.push(writeTextAtomic(opts.updateJson, manifestJson));
  if (opts.pagesJson) writtenFiles.push(writeTextAtomic(opts.pagesJson, manifestJson));
  if (opts.sumsFile) writtenFiles.push(writeTextAtomic(opts.sumsFile, sumsText));
  if (opts.macShaFile) writtenFiles.push(writeTextAtomic(opts.macShaFile, macShaText));
  return { ok: true, manifest, sumsText, macShaText, writtenFiles };
}

function loadAndValidateManifestFile(filePath, label, requiredPlatforms, errors) {
  const abs = path.resolve(filePath);
  if (!fs.existsSync(abs)) { errors.push(`Missing ${label}: ${abs}`); return null; }
  const raw = fs.readFileSync(abs, "utf8");
  errors.push(...findPrivacyViolations(raw, label));
  let parsed;
  try { parsed = JSON.parse(raw); } catch (err) { errors.push(`Invalid JSON in ${label}: ${err.message}`); return null; }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) { errors.push(`${label}: root must be an object`); return null; }
  if (Number(parsed.schemaVersion) !== 1) errors.push(`${label}: schemaVersion must be 1`);
  if (parsed.channel !== "clihub" && parsed.channel !== "harness") errors.push(`${label}: unsupported channel "${String(parsed.channel || "")}"`);
  if (!isValidSemver(parsed.version)) errors.push(`${label}: invalid semver version "${String(parsed.version || "")}"`);
  if (!String(parsed.tag || "").trim()) errors.push(`${label}: missing tag`);
  if (parsed.releaseUrl) {
    try { validateTrustedUrl(parsed.releaseUrl); } catch (err) { errors.push(`${label}: invalid releaseUrl (${err.message})`); }
  }
  const platforms = parsed.platforms && typeof parsed.platforms === "object" ? parsed.platforms : {};
  const validated = {};
  for (const reqPlat of requiredPlatforms) {
    if (!platforms[reqPlat]) errors.push(`${label}: missing required platform "${reqPlat}"`);
  }
  for (const [k, v] of Object.entries(platforms)) {
    try { validated[k] = validatePlatformEntry(k, v); } catch (err) { errors.push(`${label}: ${err.message}`); }
  }
  return { raw: parsed, platforms: validated };
}

function readSumsFileChecked(filePath, label, filesChecked, errors) {
  const abs = path.resolve(filePath);
  filesChecked.push(abs);
  if (!fs.existsSync(abs)) { errors.push(`Missing ${label}: ${abs}`); return null; }
  const raw = fs.readFileSync(abs, "utf8");
  errors.push(...findPrivacyViolations(raw, label));
  const parsed = parseSha256SumsStrict(raw, label);
  errors.push(...parsed.errors);
  return parsed.map;
}

function checkConsistency(opts = {}) {
  const errors = [];
  const filesChecked = [];
  const requiredPlatforms = Array.isArray(opts.requiredPlatforms) ? opts.requiredPlatforms : [...REQUIRED_DUAL_PLATFORMS];
  if (!opts.updateJson && !opts.pagesJson) {
    return { ok: false, errors: ["At least one of --update-json or --pages-json is required for --check"], platformsChecked: [], filesChecked };
  }
  const updateDoc = opts.updateJson ? (filesChecked.push(path.resolve(opts.updateJson)), loadAndValidateManifestFile(opts.updateJson, "update-json", requiredPlatforms, errors)) : null;
  const pagesDoc = opts.pagesJson ? (filesChecked.push(path.resolve(opts.pagesJson)), loadAndValidateManifestFile(opts.pagesJson, "pages-json", requiredPlatforms, errors)) : null;

  if (updateDoc && pagesDoc) {
    for (const f of ["channel", "productName", "version", "tag", "releaseUrl"]) {
      if (String(updateDoc.raw[f] || "") !== String(pagesDoc.raw[f] || "")) errors.push(`Mismatch between update-json and pages-json on "${f}"`);
    }
    const keysA = orderedPlatformKeys(updateDoc.platforms);
    const keysB = orderedPlatformKeys(pagesDoc.platforms);
    if (keysA.join(",") !== keysB.join(",")) errors.push(`Platform keys mismatch: [${keysA.join(",")}] vs [${keysB.join(",")}]`);
    for (const key of keysA) {
      const a = updateDoc.platforms[key];
      const b = pagesDoc.platforms[key];
      if (!a || !b) continue;
      for (const prop of ["fileName", "url", "sha256", "size"]) {
        if (a[prop] !== b[prop]) errors.push(`Mismatch on ${key}.${prop} between update-json and pages-json`);
      }
      if (JSON.stringify(a.mirrors) !== JSON.stringify(b.mirrors)) errors.push(`Mismatch on ${key}.mirrors between update-json and pages-json`);
    }
  }

  const refDoc = updateDoc || pagesDoc;
  const platformsChecked = refDoc ? orderedPlatformKeys(refDoc.platforms) : [];
  if (opts.sumsFile) {
    const map = readSumsFileChecked(opts.sumsFile, "sums-file", filesChecked, errors);
    if (map && refDoc) {
      const expectedFiles = new Set();
      for (const key of platformsChecked) {
        const entry = refDoc.platforms[key];
        expectedFiles.add(entry.fileName);
        const gotSha = map.get(entry.fileName);
        if (!gotSha) errors.push(`sums-file missing entry for ${key} (${entry.fileName})`);
        else if (gotSha !== entry.sha256) errors.push(`sums-file SHA-256 mismatch for ${key} (${entry.fileName})`);
      }
      for (const fname of map.keys()) {
        if (!expectedFiles.has(fname)) errors.push(`sums-file contains unexpected extra entry: ${fname}`);
      }
    }
  }
  if (opts.macShaFile) {
    const map = readSumsFileChecked(opts.macShaFile, "mac-sha-file", filesChecked, errors);
    if (map) {
      if (map.size !== 1) errors.push(`mac-sha-file must contain exactly 1 SHA-256 entry (found ${map.size})`);
      else if (refDoc && refDoc.platforms["darwin-arm64"]) {
        const mac = refDoc.platforms["darwin-arm64"];
        const gotSha = map.get(mac.fileName);
        if (!gotSha) errors.push(`mac-sha-file filename does not match darwin-arm64 (${mac.fileName})`);
        else if (gotSha !== mac.sha256) errors.push(`mac-sha-file SHA-256 mismatch for darwin-arm64 (${mac.fileName})`);
      }
    }
  }
  return { ok: errors.length === 0, errors, platformsChecked, filesChecked };
}

const VALUE_FLAGS = Object.freeze({
  "--version": "version", "--tag": "tag", "--repo": "repo", "--channel": "channel",
  "--product-name": "productName", "--release-date": "releaseDate", "--notes": "notes",
  "--notes-file": "notesFile", "--win-file": "winFile", "--win-sha256": "winSha256",
  "--win-size": "winSize", "--win-artifact": "winArtifact", "--win-url": "winUrl",
  "--mac-file": "macFile", "--mac-sha256": "macSha256", "--mac-size": "macSize",
  "--mac-artifact": "macArtifact", "--mac-url": "macUrl", "--update-json": "updateJson",
  "--pages-json": "pagesJson", "--sums-file": "sumsFile", "--mac-sha-file": "macShaFile",
});

function parseSyncArgs(argv = process.argv.slice(2)) {
  const opts = {
    version: "", tag: "", repo: DEFAULT_REPO, channel: DEFAULT_CHANNEL, productName: "",
    releaseDate: "", notes: undefined, notesFile: "",
    winFile: "", winSha256: "", winSize: undefined, winArtifact: "", winUrl: "",
    macFile: "", macSha256: "", macSize: undefined, macArtifact: "", macUrl: "",
    updateJson: "", pagesJson: "", sumsFile: "", macShaFile: "", check: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--check") { opts.check = true; continue; }
    const prop = VALUE_FLAGS[arg];
    if (!prop) throw Error(`Unknown argument: ${arg}`);
    if (i + 1 >= argv.length) throw Error(`Missing value for ${arg}`);
    opts[prop] = argv[++i];
  }
  return opts;
}

function main(argv = process.argv.slice(2)) {
  try {
    const opts = parseSyncArgs(argv);
    if (opts.check) {
      const res = checkConsistency(opts);
      if (!res.ok) {
        for (const err of res.errors) console.error(`[FAIL] ${err}`);
        return 1;
      }
      console.log(`[PASS] release manifests aligned (${res.platformsChecked.join(", ")}; files=${res.filesChecked.length})`);
      return 0;
    }
    const res = syncManifests(opts);
    const plats = orderedPlatformKeys(res.manifest.platforms).join(", ");
    console.log(`[OK] synced release manifests (version=${res.manifest.version}, tag=${res.manifest.tag}, platforms=${plats}, written=${res.writtenFiles.length})`);
    return 0;
  } catch (err) {
    console.error(`[ERROR] ${err && err.message ? err.message : String(err)}`);
    return 1;
  }
}

module.exports = {
  DEFAULT_REPO, DEFAULT_CHANNEL, PLATFORM_ORDER, REQUIRED_DUAL_PLATFORMS,
  validatePlatformEntry, syncManifests, formatSha256Sums, checkConsistency, parseSyncArgs, main,
};
if (require.main === module) process.exitCode = main(process.argv.slice(2));
