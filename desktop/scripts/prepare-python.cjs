// Fresh staging only: no personal Python packages, .pth files or source data.
// 主要引用或加载入口包括 `build-release.cjs` 和 `desktop/package.json`。
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { spawnSync } = require("node:child_process");
const { findPython } = require("../find-python.cjs");
const { defaultUpdateConfig } = require("../app-updater.cjs");
const { verifyReleaseBackend } = require("./verify-release-backend.cjs");
const desktop = path.resolve(__dirname, "..");
const repo = path.resolve(desktop, "..");

function loadProductConfig(configPath) {
  const abs = path.resolve(desktop, configPath);
  const raw = JSON.parse(fs.readFileSync(abs, "utf8"));
  if (!raw || typeof raw !== "object") throw Error("产品打包配置无效: " + abs);
  return { ...raw, _configPath: abs };
}

// 复制发行清单中的文件，遇到链接拒绝打包，避免发行物依赖源机器上的路径。
function copy(from, to, filter = () => true) {
  const stat = fs.lstatSync(from);
  if (stat.isSymbolicLink()) throw Error("发行文件不能是链接: " + from);
  if (!filter(from, stat)) return;
  if (stat.isDirectory()) {
    fs.mkdirSync(to, { recursive: true });
    for (const entry of fs.readdirSync(from))
      copy(path.join(from, entry), path.join(to, entry), filter);
  } else if (stat.isFile()) {
    fs.mkdirSync(path.dirname(to), { recursive: true });
    fs.copyFileSync(from, to, fs.constants.COPYFILE_EXCL);
  } else throw Error("不支持的发行文件类型: " + from);
}
// 保留运行所需的 Python 包内容，剔除测试、缓存和非目标组件。
function packageFilter(file, stat) {
  if (stat.isDirectory())
    return !["__pycache__", "tests", "test", ".git"].includes(
      path.basename(file),
    );
  return (
    !/\.(pyc|pth|env)$/i.test(file) &&
    !["RECORD", "direct_url.json"].includes(path.basename(file))
  );
}
// Ship only the optional TS/JS plugin's declaration data, package metadata and original licenses.
function stageWorkroomTypes(stage, sourceDesktop = desktop) {
  const pins = require("../package.json").devDependencies;
  for (const name of ["@types/node", "undici-types"]) {
    const source = path.join(sourceDesktop, "node_modules", name);
    const meta = JSON.parse(fs.readFileSync(path.join(source, "package.json"), "utf8"));
    if (meta.name !== name || meta.version !== pins[name] || !fs.existsSync(path.join(source, "index.d.ts")))
      throw Error("工作间语言声明与锁定版本不一致: " + name);
    const target = path.join(stage, "workroom-typescript-libs", path.basename(name));
    copy(source, target, (file, stat) =>
      stat.isDirectory() || file.endsWith(".d.ts") || ["LICENSE", "package.json"].includes(path.basename(file)));
    if (!fs.existsSync(path.join(target, "LICENSE"))) throw Error("缺少语言声明许可证: " + name);
  }
}

// The native Atlas uses the renderer's locked compiler, also in a fresh offline install.
function stageAtlasCompiler(stage, sourceDesktop = desktop) {
  const renderer = path.join(sourceDesktop, "renderer-v2");
  const source = path.join(renderer, "node_modules", "typescript");
  const meta = JSON.parse(fs.readFileSync(path.join(source, "package.json"), "utf8"));
  const pinned = require("../renderer-v2/package.json").devDependencies.typescript;
  if (meta.name !== "typescript" || meta.version !== pinned)
    throw Error("Atlas TypeScript 编译器与锁定版本不一致");
  const target = path.join(stage, "backend", "atlas-core", "compiler");
  for (const name of ["package.json", "LICENSE.txt", "ThirdPartyNoticeText.txt", "lib/typescript.js"])
    copy(path.join(source, name), path.join(target, name));
  for (const name of fs.readdirSync(path.join(source, "lib"))) {
    if (/^lib(?:\.[a-z0-9.-]+)?\.d\.ts$/.test(name))
      copy(path.join(source, "lib", name), path.join(target, "lib", name));
  }
}
// 为发行完整性清单递归返回暂存区内的相对文件路径。
function files(root, prefix = "") {
  return fs
    .readdirSync(path.join(root, prefix), { withFileTypes: true })
    .flatMap((e) => {
      const p = path.join(prefix, e.name);
      return e.isDirectory() ? files(root, p) : [p];
    });
}
// 从 `find-python.cjs` 选中的解释器和发行清单构建独立运行时，校验锁定依赖与 Git 可执行后再为暂存文件写哈希清单。
function prepare({ pilot = false, productConfig = null, releaseOutput } = {}) {
  const info = findPython();
  if (!info) throw Error("需要可运行的 CPython 3.13 x64 来准备发行运行时");
  const probe = spawnSync(
    info.exe,
    [
      "-I",
      "-c",
      "import sys,platform,json;print(json.dumps(dict(prefix=sys.prefix,version=list(sys.version_info[:3]),implementation=platform.python_implementation(),machine=platform.machine(),stdlib=sorted(sys.stdlib_module_names))))",
    ],
    { encoding: "utf8", windowsHide: true },
  );
  if (probe.status !== 0) throw Error("Python来源检查失败");
  const py = JSON.parse(probe.stdout);
  if (
    py.implementation !== "CPython" ||
    py.version[0] !== 3 ||
    py.version[1] !== 13 ||
    py.machine !== "AMD64"
  )
    throw Error("当前锁定 CPython3.13 x64，其他ABI不能复用二进制依赖");
  const parent = process.env.HARNESS_BUILD_ROOT
    ? path.join(path.resolve(process.env.HARNESS_BUILD_ROOT), "stages")
    : path.join(desktop, ".release-stage");
  fs.mkdirSync(parent, { recursive: true });
  const stage = fs.mkdtempSync(path.join(parent, "build-"));
  const runtime = path.join(stage, "python");
  const source = fs.realpathSync(py.prefix);
  fs.mkdirSync(runtime);
  for (const name of [
    "python.exe",
    "python3.dll",
    "python313.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "LICENSE.txt",
  ])
    copy(path.join(source, name), path.join(runtime, name));
  const stdlib = new Set(py.stdlib);
  const supportDLLs = new Set([
    "libcrypto-3.dll",
    "libffi-8.dll",
    "libssl-3.dll",
    "sqlite3.dll",
    "zlib1.dll",
  ]);
  copy(
    path.join(source, "DLLs"),
    path.join(runtime, "DLLs"),
    (p, s) =>
      s.isDirectory() ||
      (p.endsWith(".pyd")
        ? stdlib.has(path.basename(p).split(".")[0]) &&
          !/^(_test|_tkinter)/i.test(path.basename(p))
        : supportDLLs.has(path.basename(p))),
  );
  const libRoot = path.join(source, "Lib");
  copy(
    libRoot,
    path.join(runtime, "Lib"),
    (p, s) =>
      (p === libRoot ||
        stdlib.has(
          path.relative(libRoot, p).split(path.sep)[0].replace(/\.py$/, ""),
        )) &&
      (s.isDirectory()
        ? ![
            "site-packages",
            "test",
            "tests",
            "__pycache__",
            "idlelib",
            "tkinter",
            "turtledemo",
            "ensurepip",
            "venv",
          ].includes(path.basename(p))
        : p.endsWith(".py")),
  );
  const roots = (process.env.HARNESS_WORKBENCH_DEPENDENCIES || "")
    .split(path.delimiter)
    .filter(Boolean)
    .map((p) => fs.realpathSync(p));
  roots.push(path.join(source, "Lib", "site-packages"));
  const pins = [
    ["winpty", "pywinpty-3.1.2.dist-info"],
    ["debugpy", "debugpy-1.8.22.dist-info"],
    ["PIL", "pillow-12.3.0.dist-info"],
    ["pypdf", "pypdf-6.21.4.dist-info"],
    ["openpyxl", "openpyxl-3.1.5.dist-info"],
    ["et_xmlfile", "et_xmlfile-2.0.0.dist-info"],
    ["defusedxml", "defusedxml-0.7.1.dist-info"],
    ["av", ["av-19.0.2+modot.lgpl21.1.dist-info", "av-19.0.2.dist-info"], "av.libs"],
    ["yaml", "pyyaml-6.0.3.dist-info"],
    ["tzdata", "tzdata-2026.6.dist-info"],
    ["dulwich", "dulwich-1.2.21.dist-info"],
    ["urllib3", "urllib3-2.8.0.dist-info"],
  ];
  const resolvedPinMeta = [];
  for (const [name, metadataSpec, ...companions] of pins) {
    const metaCandidates = Array.isArray(metadataSpec) ? metadataSpec : [metadataSpec];
    let matchedRoot = null;
    let matchedEntries = null;
    let matchedMeta = metaCandidates[0];
    for (const meta of metaCandidates) {
      const entries = [name, meta, ...companions];
      const root = roots.find(
        (r) => entries.every((entry) => fs.existsSync(path.join(r, entry))),
      );
      if (root) {
        matchedRoot = root;
        matchedEntries = entries;
        matchedMeta = meta;
        break;
      }
    }
    if (!matchedRoot || !matchedEntries) throw Error("缺少锁定ABI依赖: " + metaCandidates.join(" | "));
    resolvedPinMeta.push(matchedMeta);
    for (const entry of matchedEntries)
      copy(
        path.join(matchedRoot, entry),
        path.join(runtime, "Lib", "site-packages", entry),
        packageFilter,
      );
  }
  const sourceManifest = JSON.parse(
    fs.readFileSync(path.join(desktop, "release-files.json"), "utf8"),
  );
  const backendFiles = Array.from(new Set([
    ...sourceManifest.backend,
    ...(Array.isArray(productConfig?.extraBackend) ? productConfig.extraBackend : []),
  ]));
  const desktopFiles = Array.from(new Set([
    ...sourceManifest.desktop,
    ...(Array.isArray(productConfig?.extraDesktop) ? productConfig.extraDesktop : []),
  ]));
  for (const relative of backendFiles) {
    if (
      !/^(bin|loop|harness|atlas-core\/atlas_core)\/[A-Za-z0-9_./-]+$/.test(relative) ||
      relative.split("/").includes("..")
    )
      throw Error("非法发行清单路径");
    copy(path.join(repo, relative), path.join(stage, "backend", relative));
  }
  stageAtlasCompiler(stage);
  verifyReleaseBackend(stage, undefined, {
    extraLoopModules: productConfig?.extraVerifyModules || [],
  });
  for (const relative of desktopFiles)
    copy(path.join(desktop, relative), path.join(stage, relative));
  stageWorkroomTypes(stage);
  copy(
    path.join(desktop, "renderer-v2", "dist"),
    path.join(stage, "renderer-v2", "dist"),
  );
  const componentAssets = process.env.MODOT_WINDOWS_COMPONENTS;
  if (!componentAssets) throw Error("Set MODOT_WINDOWS_COMPONENTS to the verified Windows component inputs.");
  const componentArgs = ["-I", "-B", path.join(__dirname, "stage-windows-components.py"),
    path.resolve(componentAssets), stage];
  const desktopPackage = require("../package.json");
  const verLabel = productConfig?.packageOverrides?.version
    || (pilot ? desktopPackage.pilotVersion : desktopPackage.version);
  const bundlePrefix = productConfig?.sourceBundlePrefix || "Modot-";
  const sourceBundle = bundlePrefix + verLabel + "-Windows-Component-Sources.zip";
  if (releaseOutput) componentArgs.push("--source-bundle", path.join(releaseOutput, sourceBundle));
  const componentsResult = spawnSync(path.join(runtime, "python.exe"), componentArgs, { encoding: "utf8", windowsHide: true });
  if (componentsResult.error) throw componentsResult.error;
  if (componentsResult.status !== 0) throw Error("Windows component staging failed: " + componentsResult.stderr);
  const cleanEnv = { ...process.env, PYTHONNOUSERSITE: "1" };
  for (const key of ["PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"])
    delete cleanEnv[key];
  const check = spawnSync(
    path.join(runtime, "python.exe"),
    [
      "-I",
      "-B",
      "-c",
      "import sys,sqlite3,ssl,winpty,debugpy,PIL,pypdf,openpyxl,defusedxml,av,yaml,dulwich.client,urllib3;from zoneinfo import ZoneInfo;ZoneInfo('Asia/Hong_Kong');print(sys.prefix)",
    ],
    { encoding: "utf8", windowsHide: true, env: cleanEnv },
  );
  if (
    check.status !== 0 ||
    path.resolve(check.stdout.trim()) !== path.resolve(runtime)
  )
    throw Error("内嵌依赖自检失败: " + check.stderr);
  const pkg = JSON.parse(
    fs.readFileSync(path.join(desktop, "package.json"), "utf8"),
  );
  delete pkg.devDependencies;
  delete pkg.scripts;
  if (pilot) Object.assign(pkg, {
    name: "modot-pilot", productName: "Modot Pilot", version: pkg.pilotVersion,
    description: "Modot private Windows pilot", author: "Modot contributors", license: "MIT",
  });
  if (productConfig?.packageOverrides) {
    Object.assign(pkg, productConfig.packageOverrides);
  }
  const updateChannel = pkg.updateChannel || "harness";
  pkg.updateChannel = updateChannel;
  pkg.updateConfig = { ...defaultUpdateConfig(updateChannel), ...(pkg.updateConfig || {}) };
  delete pkg.pilotVersion;
  delete pkg.cliHubVersion;
  fs.writeFileSync(
    path.join(stage, "package.json"),
    JSON.stringify(pkg, null, 2),
  );
  fs.copyFileSync(
    path.join(desktop, "THIRD_PARTY.md"),
    path.join(stage, "THIRD_PARTY.md"),
  );
  fs.copyFileSync(path.join(repo, "LICENSE"), path.join(stage, "LICENSE"));
  const components = [];
  const lock = JSON.parse(
    fs.readFileSync(
      path.join(desktop, "renderer-v2", "package-lock.json"),
      "utf8",
    ),
  );
  for (const [relative, value] of Object.entries(lock.packages || {})) {
    if (
      !relative.startsWith("node_modules/") ||
      value.dev ||
      relative.split("/").includes("..")
    )
      continue;
    const dir = path.join(desktop, "renderer-v2", relative);
    const metadata = JSON.parse(
      fs.readFileSync(path.join(dir, "package.json"), "utf8"),
    );
    components.push({
      name: metadata.name,
      version: metadata.version,
      license: metadata.license,
    });
    for (const file of fs.readdirSync(dir))
      if (
        /^(licen[cs]e|copying|notice)(\.|$)/i.test(file) &&
        fs.lstatSync(path.join(dir, file)).isFile()
      )
        copy(
          path.join(dir, file),
          path.join(stage, "licenses", "renderer", ...relative.split("/").filter(part => part !== "node_modules"), file),
        );
  }
  fs.mkdirSync(path.join(stage, "licenses"), { recursive: true });
  fs.writeFileSync(
    path.join(stage, "licenses", "renderer-components.json"),
    JSON.stringify(components, null, 2),
  );
  const gitVersion = spawnSync(
    path.join(stage, "git", "cmd", "git.exe"),
    ["--version"],
    { encoding: "utf8", windowsHide: true },
  );
  if (gitVersion.status !== 0) throw Error("内嵌Git不能运行");
  const manifest = {
    format: 1,
    created: new Date().toISOString(),
    python: py.version,
    gitVersion: gitVersion.stdout.trim(),
    bundledComponents: ["mingit", "dokan"].map(id => ({ id, ...require("../installer/windows-components.json")[id], sources: sourceBundle })),
    dependencies: resolvedPinMeta,
    files: {},
  };
  for (const relative of files(stage))
    manifest.files[relative.replaceAll(path.sep, "/")] = crypto
      .createHash("sha256")
      .update(fs.readFileSync(path.join(stage, relative)))
      .digest("hex");
  fs.writeFileSync(
    path.join(stage, "release-manifest.json"),
    JSON.stringify(manifest, null, 2),
  );
  fs.writeFileSync(
    path.join(parent, "latest.json"),
    JSON.stringify({ stage }, null, 2),
  );
  return stage;
}
module.exports = { prepare, loadProductConfig, stageWorkroomTypes, stageAtlasCompiler };
if (require.main === module) console.log(prepare());
