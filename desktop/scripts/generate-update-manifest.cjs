// 为 Modot Harness / Modot CLI Hub 发版生成标准静态更新清单（updates/<channel>.json 与 release 附件）。
// 可托管到 DOK14/Modot 的 GitHub Pages 或直接附加到对应 GitHub Release，0 后端服务器。
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { DEFAULT_REPO, parseSemver, validateManifest, DEFAULT_ALLOWED_HOSTS } = require("../app-updater.cjs");

function sha256File(filePath) {
  const hash = crypto.createHash("sha256");
  hash.update(fs.readFileSync(filePath));
  return hash.digest("hex").toLowerCase();
}

function buildManifest({
  channel,
  version,
  tag,
  repo = DEFAULT_REPO,
  productName,
  notes = "",
  publishedAt = new Date().toISOString(),
  artifacts = {}, // { "win32-x64": { filePath, mirrors?: [] }, "darwin-arm64": ... }
  existingManifest = null,
}) {
  if (channel !== "harness" && channel !== "clihub") {
    throw Error(`Invalid channel: ${channel}`);
  }
  if (!parseSemver(version)) {
    throw Error(`Invalid semver version: ${version}`);
  }
  const effectiveTag = tag || (channel === "clihub" ? `clihub-v${version}` : `harness-v${version}`);
  const effectiveName = productName || (channel === "clihub" ? "Modot CLI Hub" : "Modot Harness");
  const releaseUrl = `https://github.com/${repo}/releases/tag/${effectiveTag}`;

  // 同一版本多平台分批构建时（如 Windows 先出、Mac 后出），保留同版本已生成的其他平台条目。
  const platforms =
    existingManifest &&
    existingManifest.channel === channel &&
    existingManifest.version === version &&
    existingManifest.platforms
      ? { ...existingManifest.platforms }
      : {};

  for (const [plat, spec] of Object.entries(artifacts)) {
    if (!spec || !spec.filePath) continue;
    const abs = path.resolve(spec.filePath);
    const stat = fs.statSync(abs);
    if (!stat.isFile()) throw Error(`Artifact is not a file: ${abs}`);
    const fileName = path.basename(abs);
    const url = `https://github.com/${repo}/releases/download/${effectiveTag}/${encodeURIComponent(fileName)}`;
    platforms[plat] = {
      fileName,
      url,
      mirrors: Array.isArray(spec.mirrors) ? spec.mirrors : [],
      sha256: sha256File(abs),
      size: stat.size,
    };
  }

  const manifest = {
    schemaVersion: 1,
    channel,
    productName: effectiveName,
    version,
    tag: effectiveTag,
    publishedAt,
    releaseUrl,
    notes: String(notes || "").trim(),
    platforms,
  };
  return validateManifest(manifest, channel, DEFAULT_ALLOWED_HOSTS);
}

function parseArgs(argv) {
  const opts = { artifacts: {} };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = () => {
      if (i + 1 >= argv.length) throw Error(`Missing value for ${arg}`);
      return argv[++i];
    };
    if (arg === "--channel") opts.channel = next();
    else if (arg === "--version") opts.version = next();
    else if (arg === "--tag") opts.tag = next();
    else if (arg === "--repo") opts.repo = next();
    else if (arg === "--product-name") opts.productName = next();
    else if (arg === "--notes-file") opts.notesFile = next();
    else if (arg === "--win64") opts.artifacts["win32-x64"] = { filePath: next() };
    else if (arg === "--win-arm64") opts.artifacts["win32-arm64"] = { filePath: next() };
    else if (arg === "--mac-arm64") opts.artifacts["darwin-arm64"] = { filePath: next() };
    else if (arg === "--mac-x64") opts.artifacts["darwin-x64"] = { filePath: next() };
    else if (arg === "--merge") opts.mergePath = next();
    else if (arg === "--out") opts.outPath = next();
    else throw Error(`Unknown argument: ${arg}`);
  }
  return opts;
}

if (require.main === module) {
  const opts = parseArgs(process.argv.slice(2));
  const notes = opts.notesFile ? fs.readFileSync(opts.notesFile, "utf8") : "";
  let existingManifest = null;
  if (opts.mergePath && fs.existsSync(opts.mergePath)) {
    existingManifest = JSON.parse(fs.readFileSync(opts.mergePath, "utf8"));
  }
  const manifest = buildManifest({
    channel: opts.channel,
    version: opts.version,
    tag: opts.tag,
    repo: opts.repo,
    productName: opts.productName,
    notes,
    artifacts: opts.artifacts,
    existingManifest,
  });
  const json = JSON.stringify(manifest, null, 2) + "\n";
  if (opts.outPath) {
    fs.mkdirSync(path.dirname(path.resolve(opts.outPath)), { recursive: true });
    fs.writeFileSync(opts.outPath, json, "utf8");
    console.log(`Generated update manifest: ${path.resolve(opts.outPath)}`);
  } else {
    process.stdout.write(json);
  }
}

module.exports = { buildManifest, sha256File };
