// Check an assembled .app on Linux or macOS without starting a user's profile.
// On Apple Silicon also verify the real signature and exercise the installed app.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const {execFileSync, spawnSync} = require("node:child_process");
const {signingOrder, verify} = require("../desktop/scripts/macos-sign.cjs");
const {checkRuntime, resolveMacProductMeta} = require("../desktop/scripts/build-macos.cjs");

if (!process.argv[2]) throw Error("Usage: node tools/test_macos_build.cjs /path/to/Modot.app|Modot\\ CLI\\ Hub.app");
const app = fs.realpathSync(process.argv[2]);
const isCliHub = path.basename(app).toLowerCase().includes("cli hub");
const meta = resolveMacProductMeta(isCliHub ? "clihub/product.json" : "");
const contents = path.join(app, "Contents");
const resources = path.join(contents, "Resources");
const root = path.join(resources, "app.asar.unpacked");
const executable = path.join(contents, "MacOS", meta.productName);
const info = path.join(contents, "Info.plist");
const plist = process.platform === "darwin"
  ? execFileSync("/usr/bin/plutil", ["-convert", "xml1", "-o", "-", info], {encoding: "utf8"})
  : fs.readFileSync(info, "utf8");
const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
assert.match(plist, new RegExp(`<key>CFBundleIdentifier<\\/key>\\s*<string>${escRe(meta.appId)}<\\/string>`));
assert.match(plist, new RegExp(`<key>CFBundleExecutable<\\/key>\\s*<string>${escRe(meta.productName)}<\\/string>`));
assert.ok(!fs.existsSync(path.join(resources, "default_app.asar")));
const icon = plist.match(/<key>CFBundleIconFile<\/key>\s*<string>([^<]+)<\/string>/);
assert.ok(icon);
assert.equal(fs.readFileSync(path.join(resources, icon[1])).toString("ascii", 0, 4), "icns");
assert.match(plist, /<key>LSMinimumSystemVersion<\/key>\s*<string>14\.0<\/string>/);
assert.match(plist, /<key>NSScreenCaptureUsageDescription<\/key>\s*<string>[^<]+<\/string>/);
assert.match(plist, /<key>NSAccessibilityUsageDescription<\/key>\s*<string>[^<]+<\/string>/);
for (const name of ["electron-LICENSE", "electron-LICENSES.chromium.html"])
  assert.ok(fs.statSync(path.join(resources, name)).size > 0);
fs.accessSync(executable, fs.constants.X_OK);

// ASAR header is a length-prefixed JSON string. Its digest is sealed in Info.plist.
const asar = fs.readFileSync(path.join(resources, "app.asar"));
const header = asar.subarray(16, 16 + asar.readUInt32LE(12));
assert.ok(plist.includes(crypto.createHash("sha256").update(header).digest("hex")));
const tree = JSON.parse(header);
function entry(file) {
  return file.split("/").reduce((node, name) => node?.files?.[name], tree);
}
for (const file of ["main.js", "find-python.cjs", "preload-v2.cjs", "renderer-v2/dist/index.html", "LICENSE",
  "renderer-v2/dist/github-assets-NOTICE.txt", "renderer-v2/dist/fonts/inter/LICENSE",
  "renderer-v2/dist/fonts/noto-sans-sc/LICENSE"])
  assert.ok(entry(file), file);
for (const file of ["python-path.txt", "models.json", "credentials.env", "runs", "node_modules", "renderer-v2/src"])
  assert.ok(!entry(file), file);
const releaseManifest = require("../desktop/release-files.json");
for (const relative of [...releaseManifest.backend, ...(releaseManifest.backendMac || [])])
  assert.ok(fs.statSync(path.join(root, "backend", relative)).isFile());
for (const relative of ["typescript-language-worker.cjs", "backend/atlas-core/compiler/lib/typescript.js",
  "workroom-typescript-libs/node/index.d.ts", "python/bin/python3"])
  fs.accessSync(path.join(root, relative));
for (const dirent of fs.readdirSync(root, {recursive: true, withFileTypes: true})) {
  assert.ok(!["__pycache__", "direct_url.json", "credentials.env", "api-token"].includes(dirent.name), dirent.name);
  if (dirent.isSymbolicLink()) {
    const file = path.join(dirent.parentPath, dirent.name);
    assert.ok(!path.isAbsolute(fs.readlinkSync(file)) && fs.realpathSync(file).startsWith(root + "/"), file);
  }
}

function hasArm64(file) {
  const fd = fs.openSync(file);
  const buf = Buffer.alloc(1024);
  try { fs.readSync(fd, buf); } finally { fs.closeSync(fd); }
  const arm64 = 0x0100000c;
  const magic = buf.readUInt32BE();
  if (magic === 0xcffaedfe) return buf.readUInt32LE(4) === arm64;
  const stride = magic === 0xcafebabf ? 32 : 20;
  for (let i = 0; i < buf.readUInt32BE(4); i++)
    if (buf.readUInt32BE(8 + i * stride) === arm64) return true;
  return false;
}

const targets = signingOrder(app);
assert.equal(targets.at(-1), app);
assert.ok(targets.includes(executable));
assert.ok(targets.includes(fs.realpathSync(path.join(root, "python/bin/python3"))));
assert.ok(targets.includes(fs.realpathSync(path.join(root, "backend/bin/libmodot_mac_desktop.dylib"))));
assert.ok(targets.includes(fs.realpathSync(path.join(root, "backend/bin/mac-desktop-native.node"))));
const bundles = targets.filter(file => fs.statSync(file).isDirectory());
const binaries = targets.filter(file => !bundles.includes(file));
assert.ok(bundles.some(file => file.endsWith(`${meta.productName} Helper (Renderer).app`)));
assert.ok(bundles.some(file => file.endsWith("Electron Framework.framework")));
for (const file of binaries) assert.ok(hasArm64(file), file);
for (const bundle of bundles)
  for (const target of targets.filter(file => file.startsWith(bundle + "/")))
    assert.ok(targets.indexOf(target) < targets.indexOf(bundle), target);
console.log("PASS bundle metadata, ASAR, backend, arm64 binaries and signing order", {product:meta.productName, appId:meta.appId, binaries:binaries.length, bundles:bundles.length});

if (process.platform === "darwin") {
  verify(app);
  const signature = spawnSync("/usr/bin/codesign", ["--display", "--verbose=2", app], {encoding: "utf8"});
  assert.equal(signature.status, 0, signature.stderr);
  assert.match(signature.stderr, /Signature=adhoc|flags=.*adhoc|Authority=/i);
  checkRuntime(root, meta);
  // Use the installed backend and interpreter, keeping the fixture outside signed resources.
  function testBackend(script) {
    execFileSync(path.join(root, "python/bin/python3"), [
      "-I", "-B", "-c", "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_path(sys.argv.pop(1),run_name='__main__')",
      path.join(root, "backend"), path.join(__dirname, script),
    ], {stdio:"inherit", env:{...process.env, HARNESS_APP:path.join(root, "backend"), HARNESS_GIT:"/usr/bin/git"}});
  }
  testBackend("test_posix_sandbox.py");
  if (process.argv.includes("--draft")) testBackend("test_posix_mount.py");
  else console.log("Draft mounts not tested. Use --draft with macFUSE installed.");
  execFileSync(process.execPath, [path.join(__dirname, "test_desktop_source_electron.cjs"), executable], {stdio:"inherit"});
  execFileSync(process.execPath, [path.join(__dirname, "test_posix_workroom_electron.cjs"), executable], {stdio:"inherit"});
  execFileSync(process.execPath, [path.join(__dirname, "test_workroom_file_preview.cjs")], {
    stdio:"inherit", env:{...process.env, HARNESS_PACKAGED_EXE:executable,
      MODOT_FIXTURE_PYTHON:path.join(root, "python/bin/python3")},
  });
  verify(app);
  console.log("PASS native signed app and post-launch verification");
} else {
  console.log("macOS required for codesign, the native Python runtime and the Apple Silicon desktop.");
}
