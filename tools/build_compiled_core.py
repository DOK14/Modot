"""Build the standalone no-source Harness backend (Windows harness-core.exe / macOS harness-core)."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness_core import ENTRIES


ASSETS = (
    "LICENSE",
    "LICENSE.zh-CN.md",
    "docs/licenses/previous-modot-mit.txt",
    "harness/charter.json",
    "harness/sandbox_rules.json",
    "harness/protocol.schema.json",
    "harness/workbench-v2.schema.json",
)

OPTIONAL_WINDOWS_ASSETS = (
    "loop/desktop_ocr_worker.ps1",
    "loop/node_appcontainer.cjs",
)

ASSET_DIRS = (
    "loop/plugin_catalog",
)

BASE_INCLUDE_MODULES = (
    "loop.approval_presenter",
    "loop.commands",
    "loop.host_mcp",
    "loop.legacy_migration",
    "loop.cost",
    "loop.media_stream",
    "loop.turn_rewind",
    "loop.wire_protocols",
)

BASE_INCLUDE_PACKAGES = (
    "loop.desktop_cu",
    "loop.tool_impl",
    "loop.workbench_parts",
)

CLIHUB_INCLUDE_MODULES = (
    "loop.cli_engines",
    "loop.cli_warm_pool",
    "loop.agy_warm_pool",
    "loop.codex_app_server_pool",
    "loop.modot_mcp_server",
)

CLIHUB_INCLUDE_PACKAGES = (
    "loop.engines",
)

RUNTIME_PACKAGES = (
    "atlas_core",
    "tzdata",
    "PIL",
    "pypdf",
    "yaml",
    "dulwich",
    "urllib3",
    "openpyxl",
    "et_xmlfile",
    "defusedxml",
)

NOFOLLOW_COMMON = (
    "debugpy",
    "tkinter",
    "unittest",
    "pytest",
)

NOFOLLOW_CLIHUB = (
    "loop.cli_engines",
    "loop.cli_warm_pool",
    "loop.agy_warm_pool",
    "loop.codex_app_server_pool",
    "loop.engines",
    "loop.modot_mcp_server",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def write_core_manifest(
    dist_dir: Path,
    binary_name: str,
    *,
    include_clihub: bool = False,
    entrypoints=None,
    base_modules=None,
    clihub_modules=None,
    packages=None,
    platform_name: str | None = None,
    arch_name: str | None = None,
    built_at: str | None = None,
) -> Path:
    """Write a strictly generic core-manifest.json beside the compiled core binary."""
    dist = Path(dist_dir)
    binary = Path(binary_name).name
    binary_path = dist / binary
    if not binary_path.is_file():
        raise FileNotFoundError(f"Compiled core binary not found: {binary}")
    manifest = {
        "format": 1,
        "builtAt": built_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": platform_name or sys.platform,
        "arch": (arch_name or platform.machine() or "unknown").lower(),
        "includeClihub": bool(include_clihub),
        "binary": binary,
        "binarySha256": _sha256_file(binary_path),
        "entrypoints": sorted(entrypoints if entrypoints is not None else ENTRIES),
        "baseModules": list(base_modules if base_modules is not None else BASE_INCLUDE_MODULES),
        "clihubModules": (
            list(clihub_modules if clihub_modules is not None else CLIHUB_INCLUDE_MODULES)
            if include_clihub
            else []
        ),
        "packages": list(packages if packages is not None else ()),
    }
    target = dist / "core-manifest.json"
    tmp = dist / ".core-manifest.json.tmp"
    tmp.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--mingw64", action="store_true")
    parser.add_argument("--zig", action="store_true")
    parser.add_argument("--jobs", type=int, default=0)
    parser.add_argument("--include-clihub", dest="include_clihub", action="store_true", default=None)
    parser.add_argument("--no-clihub", dest="include_clihub", action="store_false")
    args = parser.parse_args()

    include_clihub = args.include_clihub
    if include_clihub is None:
        include_clihub = (ROOT / "loop" / "cli_engines.py").is_file()

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    is_win = sys.platform == "win32"
    exe_name = "harness-core.exe" if is_win else "harness-core"

    flags = []
    if args.zig:
        flags.extend(["--zig", "--lto=no", "--assume-yes-for-downloads"])
    elif args.mingw64:
        flags.append("--mingw64")
    if args.jobs and args.jobs > 0:
        flags.append(f"--jobs={args.jobs}")

    bin_entries = sorted(e for e in ENTRIES if e != "mcp-server")
    modules = [f"--include-module=bin.{entry}" for entry in bin_entries]
    included_base_modules = []
    for mod in BASE_INCLUDE_MODULES:
        if (ROOT / Path(*mod.split(".")).with_suffix(".py")).is_file():
            included_base_modules.append(mod)
            modules.append(f"--include-module={mod}")

    packages = list(RUNTIME_PACKAGES)
    if is_win:
        packages.insert(1, "winpty")
    for pkg in BASE_INCLUDE_PACKAGES:
        if (ROOT / Path(*pkg.split("."))).is_dir():
            packages.append(pkg)

    nofollow = list(NOFOLLOW_COMMON)
    included_clihub_modules = []
    if include_clihub:
        for mod in CLIHUB_INCLUDE_MODULES:
            if (ROOT / Path(*mod.split(".")).with_suffix(".py")).is_file():
                included_clihub_modules.append(mod)
                modules.append(f"--include-module={mod}")
        for pkg in CLIHUB_INCLUDE_PACKAGES:
            if (ROOT / Path(*pkg.split("."))).is_dir():
                packages.append(pkg)
    else:
        nofollow.extend(NOFOLLOW_CLIHUB)

    pkg_flags = [f"--include-package={p}" for p in packages]
    nf_flags = [f"--nofollow-import-to={m}" for m in nofollow]

    command = [
        sys.executable, "-m", "nuitka",
        "--update-check=never",
        "--standalone", "--remove-output", "--python-flag=unbuffered", "--python-flag=safe_path",
        f"--output-filename={exe_name}", f"--output-dir={output}",
        f"--report={output / 'compilation.xml'}",
        *flags, *modules, *pkg_flags, *nf_flags, str(ROOT / "harness_core.py"),
    ]
    atlas_root = str(ROOT / "atlas-core")
    existing_pp = os.environ.get("PYTHONPATH", "")
    pp = atlas_root if not existing_pp else (atlas_root + os.pathsep + existing_pp)
    env = dict(os.environ, NUITKA_UPDATE_CHECK="never", PYTHONPATH=pp)
    subprocess.run(command, cwd=ROOT, env=env, check=True)

    dist = output / "harness_core.dist"
    all_assets = list(ASSETS) + (list(OPTIONAL_WINDOWS_ASSETS) if is_win else [])
    for asset in all_assets:
        src = ROOT / asset
        if not src.is_file():
            continue
        target = dist / asset
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)

    for rel_dir in ASSET_DIRS:
        src_dir = ROOT / rel_dir
        if not src_dir.is_dir():
            continue
        for src_file in src_dir.rglob("*"):
            if not src_file.is_file():
                continue
            if src_file.suffix.lower() in {".py", ".pyc", ".pyo", ".map"}:
                continue
            rel = src_file.relative_to(ROOT)
            dst_file = dist / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_file, dst_file)

    # The development CPython may load a distrust list beside ssl.py.
    distrust_list = Path(sysconfig.get_path("stdlib")) / "codex-rejected-cas.pem"
    if distrust_list.is_file():
        shutil.copyfile(distrust_list, dist / distrust_list.name)

    leaked = [file for file in dist.rglob("*") if file.suffix.lower() in {".py", ".pyc", ".pyo", ".map"} or file.name == "__pycache__"]
    if leaked:
        raise RuntimeError(f"Standalone core contains Python/map files: {leaked[:5]}")
    write_core_manifest(
        dist,
        exe_name,
        include_clihub=bool(include_clihub),
        entrypoints=sorted(ENTRIES),
        base_modules=included_base_modules,
        clihub_modules=included_clihub_modules,
        packages=packages,
    )
    print(dist / exe_name)


if __name__ == "__main__":
    sys.exit(main())
