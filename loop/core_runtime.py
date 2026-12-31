"""Choose the runtime for Harness commands and user Python scripts separately."""

# 主要引用方包括 `workbench.py` 和 `tools.py`。

import os
from pathlib import Path
import sys

from . import paths


def command(script, *args, isolated=False, unbuffered=False, python=None):
    core = os.environ.get("HARNESS_COMPILED_CORE")
    if core:
        return [core, Path(script).stem, *args]
    flags = (["-I"] if isolated else []) + (["-u"] if unbuffered else [])
    # -I ignores PYTHONDONTWRITEBYTECODE. Propagate the desktop controller's
    # -B so imports cannot write __pycache__ into signed macOS app bundles.
    if os.name == "posix" and sys.dont_write_bytecode:
        flags.append("-B")
    return [python or sys.executable, *flags, str(paths.app_root() / "bin" / script), *args]


def tool_python():
    if os.environ.get("HARNESS_COMPILED_CORE"):
        return os.environ.get("HARNESS_PYTHON") or str(paths.app_root().parent / "python" / "python.exe")
    return sys.executable


def mcp_server_command():
    """Return argv to launch Modot Local MCP stdio server (works in both source/packaged Python and no-source Nuitka core)."""
    core = os.environ.get("HARNESS_COMPILED_CORE")
    if core:
        return [core, "mcp-server"]
    return [tool_python() or sys.executable, "-m", "loop.modot_mcp_server"]


def git_for_windows_binaries(source):
    """Find native executables behind the Git for Windows launcher."""
    if not source:
        return
    try:
        installed = Path(source).resolve(strict=True)
    except OSError:
        return
    for root in (installed.parent.parent, installed.parent.parent.parent):
        for architecture in ("ucrt64", "mingw64"):
            binary = root / architecture / "bin/git.exe"
            if installed in {binary, root / "cmd/git.exe", root / "bin/git.exe"} and binary.is_file():
                yield binary


def git_runtime_files(binary):
    """Return the executable and DLLs needed for Git's built-in commands."""
    return [binary, *sorted(binary.parent.glob("lib*.dll")), *sorted(binary.parent.glob("zlib*.dll"))]
