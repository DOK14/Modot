const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");

// Run the shipped interpreter against the shipped backend, including lazy context imports.
function verifyReleaseBackend(resourceRoot, interpreter, { extraLoopModules = [] } = {}) {
  const root = fs.realpathSync(resourceRoot);
  const backend = path.join(root, "backend");
  const compiler = path.join(backend, "atlas-core", "compiler");
  for (const name of ["lib/typescript.js", "lib/lib.d.ts", "LICENSE.txt", "ThirdPartyNoticeText.txt"]) {
    if (!fs.statSync(path.join(compiler, name), { throwIfNoEntry: false })?.isFile())
      throw Error("Missing Atlas compiler asset: " + name);
  }
  const python = interpreter || path.join(root, "python", "python.exe");
  const temp = fs.realpathSync(os.tmpdir());
  const profile = fs.mkdtempSync(path.join(temp, "modot-release-smoke-"));
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !/^(HARNESS_|MODOT_|PYTHON)/i.test(key)));
  Object.assign(env, { HARNESS_APP: backend, HARNESS_DATA: profile });
  const loopModules = [
    "approval_presenter",
    "archived_conversations", "commands", "context_manager", "context_view", "conversation_recovery", "history_groups", "host_mcp", "input_budget", "session_folders",
    "desktop_backend", "desktop_coop", "desktop_cursor", "desktop_ocr", "desktop_tools",
    "platform",
    "atlas_annotations", "atlas_observations", "atlas_shared", "atlas_sidecar", "native_atlas", "native_atlas_preview",
    "media_stream", "turn_rewind",
    "wire_protocols",
    ...extraLoopModules.filter((m) => typeof m === "string" && /^[A-Za-z0-9_]+$/.test(m)),
  ];
  const uniqueLoop = Array.from(new Set(loopModules));
  const program = [
    "import sys; from pathlib import Path",
    "root = Path(sys.argv[1]).resolve(); sys.path.insert(0, str(root))",
    "from bin import server",
    `from loop import ${uniqueLoop.join(", ")}`,
    "from atlas_core import annotations, boundaries, clustering, engine, git_compare, graph, python_extractor, shared_projects, ts_extractor, turns",
    `modules = (server, ${uniqueLoop.join(", ")},`,
    "           annotations, boundaries, clustering, engine, git_compare, graph, python_extractor, shared_projects, ts_extractor, turns)",
    "if (root / 'loop' / 'desktop_cu').is_dir():",
    "    from loop.desktop_cu import isolated_agent, isolated_backend",
    "    modules = (*modules, isolated_agent, isolated_backend)",
    "for module in modules:",
    "    if not Path(module.__file__).resolve().is_relative_to(root):",
    "        raise RuntimeError('Imported outside packaged backend: ' + module.__name__)",
    "if not Path(ts_extractor.__file__).with_name('ts_extract.cjs').is_file():",
    "    raise RuntimeError('Missing Atlas TypeScript extractor: ' + ts_extractor.__name__)",
  ].join("\n");
  try {
    const check = spawnSync(python, ["-I", "-B", "-c", program, backend], {
      cwd: profile, env, encoding: "utf8", windowsHide: true, timeout: 30000,
    });
    if (check.error || check.status !== 0)
      throw Error("Packaged backend cannot load: " + (check.error || check.stderr.trim()));
  } finally {
    if (path.dirname(fs.realpathSync(profile)) === temp && !fs.lstatSync(profile).isSymbolicLink())
      fs.rmSync(profile, { recursive: true, force: true });
  }
}

module.exports = { verifyReleaseBackend };
if (require.main === module) {
  if (process.argv.length !== 3) throw Error("Usage: node verify-release-backend.cjs <app.asar.unpacked>");
  verifyReleaseBackend(process.argv[2]);
  console.log("Packaged backend imports verified.");
}
