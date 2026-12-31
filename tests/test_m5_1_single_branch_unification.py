#!/usr/bin/env python3
"""M5-1 single-branch (Windows + macOS) unification invariants and build-switch regression tests."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PLATFORM_MODULES: tuple[str, ...] = (
    "loop/platform/__init__.py",
    "loop/platform/cli_posix.py",
    "loop/platform/fs.py",
    "loop/platform/mac_desktop_backend.py",
    "loop/platform/paths.py",
    "loop/platform/process.py",
    "loop/platform/runtime_hints.py",
)

EXPECTED_BACKEND_MAC: tuple[str, ...] = (
    "bin/modot-mac-desktop.swift",
    "loop/darwin_fsevents.py",
    "loop/posix_mount.py",
    "loop/posix_publish.py",
    "loop/posix_sandbox.py",
    "loop/posix_terminal.py",
)

EXPECTED_DESKTOP_MAC: tuple[str, ...] = (
    "mac-desktop-host.cjs",
    "mac-updater.cjs",
)

POSIX_ONLY_TOP_LEVEL_IMPORTS: frozenset[str] = frozenset({
    "fcntl",
    "grp",
    "mfusepy",
    "posix",
    "pty",
    "pwd",
    "resource",
    "termios",
    "darwin_fsevents",
    "posix_mount",
    "posix_publish",
    "posix_sandbox",
    "posix_terminal",
    "loop.darwin_fsevents",
    "loop.posix_mount",
    "loop.posix_publish",
    "loop.posix_sandbox",
    "loop.posix_terminal",
})

MAC_SHELL_SCRIPTS: tuple[tuple[str, bytes], ...] = (
    ("Build-Modot.command", b"#!/bin/bash\n"),
    ("Build-Modot-CLI-Hub.command", b"#!/bin/bash\n"),
    ("desktop/scripts/setup-macos-local-cert.sh", b"#!/usr/bin/env bash\n"),
)


def _clean_isolated_env() -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not re.match(r"^(HARNESS_|MODOT_|PYTHON)", k, re.IGNORECASE)
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _extract_ts_string_entries(source: str) -> list[tuple[str, str]]:
    """Extract top-level string-literal key/value pairs from a uiMessages TS object literal."""
    entries: list[tuple[str, str]] = []
    # Match lines of the form:  "key": "value",  (allowing escaped quotes inside literals).
    pair_rx = re.compile(
        r'^\s*"((?:[^"\\]|\\.)*)"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,?\s*(?://.*)?$'
    )
    for line in source.splitlines():
        m = pair_rx.match(line)
        if not m:
            continue
        key = json.loads(f'"{m.group(1)}"')
        val = json.loads(f'"{m.group(2)}"')
        entries.append((key, val))
    return entries


class TestM51SingleBranchUnification(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. loop/platform/ structure, line limits, AST hygiene, -I -B import
    # ------------------------------------------------------------------
    def test_loop_platform_modules_exist_under_cap_and_import_cleanly_isolated(self) -> None:
        for rel in PLATFORM_MODULES:
            path = REPO_ROOT / rel
            with self.subTest(module=rel):
                self.assertTrue(path.is_file(), f"Missing platform module: {rel}")
                self.assertFalse(path.is_symlink(), f"Platform module must not be a symlink: {rel}")
                raw = path.read_bytes()
                lines = raw.splitlines()
                self.assertLessEqual(
                    len(lines),
                    1450,
                    f"{rel} exceeds 1,450-line cap ({len(lines)} lines)",
                )
                tree = ast.parse(raw.decode("utf-8"), filename=rel)
                for node in tree.body:
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            root_mod = alias.name.split(".", 1)[0]
                            self.assertNotIn(
                                alias.name,
                                POSIX_ONLY_TOP_LEVEL_IMPORTS,
                                f"{rel} has forbidden top-level POSIX import: {alias.name}",
                            )
                            self.assertNotIn(
                                root_mod,
                                POSIX_ONLY_TOP_LEVEL_IMPORTS,
                                f"{rel} has forbidden top-level POSIX import: {root_mod}",
                            )
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        root_mod = mod.split(".", 1)[0] if mod else ""
                        self.assertNotIn(
                            mod,
                            POSIX_ONLY_TOP_LEVEL_IMPORTS,
                            f"{rel} has forbidden top-level POSIX from-import: {mod}",
                        )
                        self.assertNotIn(
                            root_mod,
                            POSIX_ONLY_TOP_LEVEL_IMPORTS,
                            f"{rel} has forbidden top-level POSIX from-import: {root_mod}",
                        )
                        for alias in node.names:
                            self.assertNotIn(
                                alias.name,
                                POSIX_ONLY_TOP_LEVEL_IMPORTS,
                                f"{rel} imports POSIX-only symbol at top level: {alias.name}",
                            )

        # Verify clean import under `python -I -B` and confirm stdlib `platform` is NOT shadowed.
        probe = "\n".join([
            "import json, platform as stdlib_platform, sys",
            "from pathlib import Path",
            "root = Path(sys.argv[1]).resolve()",
            "sys.path.insert(0, str(root))",
            "import loop.platform as lp",
            "from loop.platform import cli_posix, fs, mac_desktop_backend, paths, process, runtime_hints",
            "assert not Path(stdlib_platform.__file__).resolve().is_relative_to(root / 'loop')",
            "assert isinstance(stdlib_platform.system(), str) and stdlib_platform.system()",
            "mods = (lp, cli_posix, fs, mac_desktop_backend, paths, process, runtime_hints)",
            "for m in mods:",
            "    assert Path(m.__file__).resolve().is_relative_to(root / 'loop' / 'platform'), m.__file__",
            "print(json.dumps({'ok': True, 'count': len(mods), 'platform': lp.platform_name()}))",
        ])
        with tempfile.TemporaryDirectory(prefix="m5-1-plat-probe-") as td:
            env = _clean_isolated_env()
            env["HARNESS_APP"] = str(REPO_ROOT)
            env["HARNESS_DATA"] = td
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", probe, str(REPO_ROOT)],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        self.assertEqual(proc.returncode, 0, f"Isolated -I -B import failed:\n{proc.stderr}\n{proc.stdout}")
        data = json.loads(proc.stdout.strip())
        self.assertTrue(data["ok"])
        self.assertEqual(data["count"], 7)

    # ------------------------------------------------------------------
    # 2. desktop/release-files.json unified Win/Mac separation & disk parity
    # ------------------------------------------------------------------
    def test_release_files_manifest_build_switch_counts_and_disjointness(self) -> None:
        manifest_path = REPO_ROOT / "desktop" / "release-files.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        backend = manifest.get("backend")
        desktop = manifest.get("desktop")
        backend_mac = manifest.get("backendMac")
        desktop_mac = manifest.get("desktopMac")

        self.assertIsInstance(backend, list)
        self.assertIsInstance(desktop, list)
        self.assertIsInstance(backend_mac, list)
        self.assertIsInstance(desktop_mac, list)

        self.assertGreaterEqual(len(backend), 412, f"Expected >= 412 backend entries, got {len(backend)}")
        self.assertEqual(len(set(backend)), len(backend), "Duplicate entries in backend")
        self.assertEqual(backend, sorted(backend), "backend entries must be sorted")

        self.assertEqual(len(desktop), 21, f"Expected 21 desktop entries, got {len(desktop)}")
        self.assertEqual(len(set(desktop)), len(desktop), "Duplicate entries in desktop")

        self.assertEqual(len(backend_mac), 6, f"Expected 6 backendMac entries, got {len(backend_mac)}")
        self.assertEqual(tuple(sorted(backend_mac)), EXPECTED_BACKEND_MAC)

        self.assertEqual(len(desktop_mac), 2, f"Expected 2 desktopMac entries, got {len(desktop_mac)}")
        self.assertEqual(tuple(sorted(desktop_mac)), EXPECTED_DESKTOP_MAC)

        # Strict disjointness: Windows backend/desktop MUST NOT include any Mac-only files.
        self.assertEqual(set(backend) & set(backend_mac), set())
        self.assertEqual(set(desktop) & set(desktop_mac), set())

        # Every new loop/platform module must be shipped in cross-platform backend.
        for rel in PLATFORM_MODULES:
            self.assertIn(rel, backend)

        # Every listed file across all 4 arrays must exist on disk and not be a symlink.
        for rel in (*backend, *backend_mac):
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing backend file: {rel}")
            self.assertFalse(p.is_symlink(), f"Symlink forbidden in release manifest: {rel}")
        for rel in (*desktop, *desktop_mac):
            p = REPO_ROOT / "desktop" / rel
            self.assertTrue(p.is_file(), f"Missing desktop file: desktop/{rel}")
            self.assertFalse(p.is_symlink(), f"Symlink forbidden in release manifest: desktop/{rel}")

        # Zero loop/ .py files on disk may be missing from backend | backendMac.
        declared_backend = set(backend) | set(backend_mac)
        unlisted = [
            py.relative_to(REPO_ROOT).as_posix()
            for py in sorted((REPO_ROOT / "loop").rglob("*.py"))
            if "__pycache__" not in py.parts and py.relative_to(REPO_ROOT).as_posix() not in declared_backend
        ]
        self.assertEqual(unlisted, [], f"Unlisted loop modules missing from release-files.json: {unlisted}")

    # ------------------------------------------------------------------
    # 3. bridge-v2.cjs darwin guard + real Node smoke-load without Mac files
    # ------------------------------------------------------------------
    def test_bridge_v2_guards_mac_requires_and_loads_cleanly_without_mac_files(self) -> None:
        bridge_src = (REPO_ROOT / "desktop" / "bridge-v2.cjs").read_text(encoding="utf-8")
        self.assertIn("mac-desktop-host.cjs", bridge_src)
        self.assertIn("mac-updater.cjs", bridge_src)
        self.assertRegex(
            bridge_src,
            r"process\.platform\s*===\s*['\"]darwin['\"][\s\S]{0,160}require\(['\"]\.\/mac-desktop-host\.cjs['\"]\)",
            "mac-desktop-host.cjs must be guarded behind process.platform === 'darwin'",
        )
        self.assertRegex(
            bridge_src,
            r"process\.platform\s*!==\s*['\"]darwin['\"][\s\S]{0,160}require\(['\"]\.\/mac-updater\.cjs['\"]\)",
            "mac-updater.cjs must be guarded behind process.platform === 'darwin'",
        )

        node_exe = shutil.which("node")
        self.assertIsNotNone(node_exe, "node executable is required for bridge-v2 smoke test")

        manifest = json.loads((REPO_ROOT / "desktop" / "release-files.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="m5-1-win-bridge-smoke-") as td:
            stage = Path(td)
            stage_desktop = stage / "desktop"
            stage_desktop.mkdir(parents=True)
            for rel in manifest["desktop"]:
                src = REPO_ROOT / "desktop" / rel
                dst = stage_desktop / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

            # Explicitly confirm Mac-only desktop files are ABSENT in this simulated Windows package.
            for mac_rel in manifest["desktopMac"]:
                self.assertFalse((stage_desktop / mac_rel).exists(), f"{mac_rel} must be absent in Win stage")

            smoke_js = r"""
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const Module = require("node:module");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const stageDesktop = process.argv[1];
const profileDir = process.argv[2];

// Force non-darwin platform so this smoke test validates the Windows package path on any host OS.
Object.defineProperty(process, "platform", { value: "win32", configurable: true });

const handlers = new Map();
const app = Object.assign(new EventEmitter(), {
  isPackaged: true,
  getPath: () => profileDir,
  getName: () => "Modot",
  quit() {},
});
const fakeElectron = {
  app,
  ipcMain: { handle(name, fn) { handlers.set(name, fn); } },
  dialog: { showOpenDialog: async () => ({ canceled: true, filePaths: [] }) },
  shell: { openPath: async () => "", showItemInFolder() {} },
  systemPreferences: { getMediaAccessStatus: () => "granted" },
  BrowserWindow: class FakeBrowserWindow extends EventEmitter {},
  BaseWindow: class FakeBaseWindow extends EventEmitter {},
  WebContentsView: class FakeWebContentsView extends EventEmitter {},
  screen: { getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }) },
  session: { fromPartition: () => ({ webRequest: {}, setPermissionRequestHandler() {}, setPermissionCheckHandler() {} }) },
};

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "electron") return fakeElectron;
  return origLoad.apply(this, arguments);
};

const createBridge = require(path.join(stageDesktop, "bridge-v2.cjs"));
const pageUrl = pathToFileURL(path.join(stageDesktop, "renderer-v2/dist/index.html")).href;
const frame = { url: pageUrl + "?port=18788" };
const sender = { mainFrame: frame, isDestroyed: () => false, send() {} };

const bridge = createBridge({
  getWindow: () => ({ webContents: sender, isDestroyed: () => false }),
  port: 18788,
  readToken: () => "smoke-token",
  root: profileDir,
  isQuitting: () => false,
});

(async () => {
  try {
    assert.equal(typeof bridge.request, "function");
    assert.ok(handlers.has("workbench:mac-app-update"), "workbench:mac-app-update handler missing");
    const res = await handlers.get("workbench:mac-app-update")(
      { sender, senderFrame: frame },
      { operation: "status" },
    );
    assert.equal(res.ok, false);
    assert.equal(res.errorCode, "unsupported_platform");
    console.log(JSON.stringify({ ok: true, handlerCount: handlers.size, macUpdateReply: res }));
  } finally {
    app.emit("will-quit");
  }
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
            proc = subprocess.run(
                [node_exe, "-e", smoke_js, str(stage_desktop), str(stage / "profile")],
                cwd=td,
                env=_clean_isolated_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"bridge-v2.cjs failed to load without Mac desktop files:\n{proc.stderr}\n{proc.stdout}",
            )
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["macUpdateReply"]["errorCode"], "unsupported_platform")

    # ------------------------------------------------------------------
    # 4. uiMessages.ts + uiMessagesMac.ts key-parity gate
    # ------------------------------------------------------------------
    def test_ui_messages_mac_split_key_parity_zero_dupes_and_export(self) -> None:
        base_path = REPO_ROOT / "desktop" / "renderer-v2" / "src" / "uiMessages.ts"
        mac_path = REPO_ROOT / "desktop" / "renderer-v2" / "src" / "uiMessagesMac.ts"
        self.assertTrue(base_path.is_file(), "Missing uiMessages.ts")
        self.assertTrue(mac_path.is_file(), "Missing uiMessagesMac.ts")

        base_src = base_path.read_text(encoding="utf-8")
        mac_src = mac_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(base_src.splitlines()), 2238, "uiMessages.ts exceeded Win baseline cap 2238")
        self.assertLessEqual(len(mac_src.splitlines()), 1450, "uiMessagesMac.ts exceeded 1450 cap")
        self.assertIn("englishMac", base_src)
        self.assertIn("...englishMac", base_src)

        base_entries = _extract_ts_string_entries(base_src)
        mac_entries = _extract_ts_string_entries(mac_src)
        self.assertGreater(len(base_entries), 1000)
        self.assertGreaterEqual(len(mac_entries), 35)

        # Two pre-existing Chinese grammatical particles ("发起", "发来") intentionally map to "" in English.
        intentional_empty_base = {"发起", "发来"}
        seen_base: dict[str, str] = {}
        dup_base: list[str] = []
        for k, v in base_entries:
            self.assertTrue(k.strip(), "Empty key in uiMessages.ts")
            if k not in intentional_empty_base:
                self.assertTrue(v.strip(), f"Empty value in uiMessages.ts for key {k!r}")
            if k in seen_base:
                dup_base.append(k)
            seen_base[k] = v

        seen_mac: dict[str, str] = {}
        dup_mac: list[str] = []
        for k, v in mac_entries:
            self.assertTrue(k.strip(), "Empty key in uiMessagesMac.ts")
            self.assertTrue(v.strip(), f"Empty value in uiMessagesMac.ts for key {k!r}")
            if k in seen_mac:
                dup_mac.append(k)
            seen_mac[k] = v
            self.assertEqual(
                set(re.findall(r"\{[A-Za-z0-9_]+\}", k)),
                set(re.findall(r"\{[A-Za-z0-9_]+\}", v)),
                f"Placeholder mismatch in uiMessagesMac.ts for key {k!r}",
            )

        self.assertEqual(dup_base, [], f"Duplicate keys inside uiMessages.ts: {dup_base}")
        self.assertEqual(dup_mac, [], f"Duplicate keys inside uiMessagesMac.ts: {dup_mac}")
        cross_dupes = sorted(set(seen_base) & set(seen_mac))
        self.assertEqual(cross_dupes, [], f"Duplicate keys across uiMessages.ts and uiMessagesMac.ts: {cross_dupes}")

        # Runtime TS compile check: verify every englishMac key is exported through `english`.
        node_exe = shutil.which("node")
        ts_pkg = REPO_ROOT / "desktop" / "renderer-v2" / "node_modules" / "typescript" / "lib" / "typescript.js"
        if node_exe and ts_pkg.is_file():
            check_js = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require(process.argv[1]);
const srcDir = process.argv[2];

function loadTs(rel, injected) {
  const full = path.join(srcDir, rel);
  const src = fs.readFileSync(full, "utf8");
  const out = ts.transpileModule(src, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const mod = { exports: {} };
  const req = (id) => {
    if (injected && Object.hasOwn(injected, id)) return injected[id];
    throw new Error("Unexpected require: " + id);
  };
  vm.runInNewContext("(function(require, module, exports){" + out + "\n})", {})(req, mod, mod.exports);
  return mod.exports;
}

const macMod = loadTs("uiMessagesMac.ts", {});
const mainMod = loadTs("uiMessages.ts", { "./uiMessagesMac": macMod });
const macKeys = Object.keys(macMod.englishMac);
assert.ok(macKeys.length >= 35, "Expected >= 35 englishMac entries");
for (const key of macKeys) {
  assert.equal(Object.hasOwn(mainMod.english, key), true, "Missing Mac key in english export: " + key);
  assert.equal(mainMod.english[key], macMod.englishMac[key], "Mismatched value for Mac key: " + key);
  assert.ok(typeof mainMod.english[key] === "string" && mainMod.english[key].trim().length > 0);
}
console.log(JSON.stringify({ ok: true, macKeys: macKeys.length, totalKeys: Object.keys(mainMod.english).length }));
"""
            proc = subprocess.run(
                [node_exe, "-e", check_js, str(ts_pkg), str(REPO_ROOT / "desktop" / "renderer-v2" / "src")],
                cwd=str(REPO_ROOT),
                env=_clean_isolated_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            res = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(res["ok"])
            self.assertEqual(res["macKeys"], len(seen_mac))

    # ------------------------------------------------------------------
    # 5. Unified protocol requiredComponent enum
    # ------------------------------------------------------------------
    def test_protocol_required_component_enum_is_unified(self) -> None:
        from loop import workbench_protocol as WP

        expected = ["dokan2", "macfuse", "fuse3"]
        schema = WP.SCHEMA
        self.assertEqual(
            schema["$defs"]["EvidenceOutput"]["properties"]["requiredComponent"],
            {"enum": expected},
        )

        schema_json = json.loads((REPO_ROOT / "harness" / "workbench-v2.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(
            schema_json["$defs"]["EvidenceOutput"]["properties"]["requiredComponent"],
            {"enum": expected},
        )

        openapi = json.loads((REPO_ROOT / "docs" / "api" / "openapi.v2.json").read_text(encoding="utf-8"))
        self.assertEqual(
            openapi["components"]["schemas"]["EvidenceOutput"]["properties"]["requiredComponent"],
            {"enum": expected},
        )

        generated_ts = (REPO_ROOT / "desktop" / "renderer-v2" / "src" / "generated.ts").read_text(encoding="utf-8")
        self.assertIn('requiredComponent?: "dokan2" | "macfuse" | "fuse3"', generated_ts)

    # ------------------------------------------------------------------
    # 6. Mac .command / .sh strict Unix LF & baseline cap integrity
    # ------------------------------------------------------------------
    def test_mac_shell_scripts_strict_lf_and_baseline_caps_preserved(self) -> None:
        for rel, expected_shebang in MAC_SHELL_SCRIPTS:
            path = REPO_ROOT / rel
            with self.subTest(script=rel):
                self.assertTrue(path.is_file(), f"Missing Mac script: {rel}")
                raw = path.read_bytes()
                self.assertNotIn(b"\r", raw, f"{rel} MUST use strict Unix LF (found CR byte)")
                self.assertTrue(
                    raw.startswith(expected_shebang),
                    f"{rel} must start with {expected_shebang!r}",
                )

        baseline = json.loads((REPO_ROOT / "tools" / "line_limit_baseline.json").read_text(encoding="utf-8"))
        gf = baseline["grandfathered"]
        self.assertEqual(gf.get("bin/modot-mac-desktop.swift"), 6600)
        self.assertNotIn("loop/desktop_backend.py", gf)
        expected_win_caps = {
            "desktop/renderer-v2/src/Settings.tsx": 1590,
            "desktop/renderer-v2/src/uiMessages.ts": 2238,
            "loop/cli_engines.py": 3890,
            "loop/code_service.py": 2878,
            "loop/engines/common.py": 2094,
            "loop/engines/workspace_diff.py": 1825,
            "loop/executor_core.py": 1556,
            "loop/projects.py": 1675,
            "loop/workbench.py": 2421,
            "tests/test_cli_engines_and_mcp.py": 2737,
        }
        for rel, cap in expected_win_caps.items():
            self.assertEqual(gf.get(rel), cap, f"Baseline cap drifted for {rel}: {gf.get(rel)} != {cap}")


if __name__ == "__main__":
    unittest.main()
