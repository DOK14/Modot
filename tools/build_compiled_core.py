"""Build the standalone backend for development acceptance on Windows."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness_core import ENTRIES


ASSETS = (
    "harness/charter.json",
    "harness/sandbox_rules.json",
    "harness/protocol.schema.json",
    "harness/workbench-v2.schema.json",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--mingw64", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    flags = ["--mingw64"] if args.mingw64 else []
    modules = [f"--include-module=bin.{entry}" for entry in sorted(ENTRIES)]
    command = [
        sys.executable, "-m", "nuitka",
        "--standalone", "--remove-output", "--python-flag=unbuffered", "--python-flag=safe_path",
        "--output-filename=harness-core.exe", f"--output-dir={output}",
        f"--report={output / 'compilation.xml'}",
        *flags, *modules, str(ROOT / "harness_core.py"),
    ]
    env = dict(os.environ, NUITKA_UPDATE_CHECK="never")
    subprocess.run(command, cwd=ROOT, env=env, check=True)
    dist = output / "harness_core.dist"
    for asset in ASSETS:
        target = dist / asset
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / asset, target)
    # The development CPython may load a distrust list beside ssl.py.
    distrust_list = Path(sysconfig.get_path("stdlib")) / "codex-rejected-cas.pem"
    if distrust_list.is_file():
        shutil.copyfile(distrust_list, dist / distrust_list.name)
    leaked = [file for file in dist.rglob("*") if file.suffix.lower() in {".py", ".pyc", ".pyo"}]
    if leaked:
        raise RuntimeError(f"Standalone core contains Python files: {leaked}")
    print(dist / "harness-core.exe")


if __name__ == "__main__":
    sys.exit(main())
