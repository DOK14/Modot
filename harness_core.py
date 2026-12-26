"""Fixed commands for the Windows standalone Harness backend."""

import importlib
import os
from pathlib import Path
import sys


ENTRIES = {
    "owned-process", "server", "run-task", "job", "plan", "review",
    "probe_judge", "render", "board", "contract", "crosscheck", "mcp-server",
}


def _prebind_data_dir(argv):
    """Apply --data-dir to HARNESS_DATA before importing modules that cache data_root()."""
    value = ""
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            break
        if arg == "--data-dir" and idx + 1 < len(argv):
            value = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--data-dir="):
            value = arg.split("=", 1)[1]
        idx += 1
    if value and value.strip():
        os.environ["HARNESS_DATA"] = str(Path(value).expanduser().resolve())


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ENTRIES:
        print("Usage: harness-core <" + "|".join(sorted(ENTRIES)) + "> [args]", file=sys.stderr)
        return 2
    command = sys.argv.pop(1)
    if "__compiled__" in globals():
        executable = Path(sys.argv[0]).resolve()
        os.environ["HARNESS_COMPILED_CORE"] = str(executable)
        os.environ.setdefault("HARNESS_APP", str(executable.parent))
    if command == "mcp-server":
        sys.argv[0] = "loop/modot_mcp_server.py"
        return importlib.import_module("loop.modot_mcp_server").serve_stdio()
    if command == "server":
        _prebind_data_dir(sys.argv[1:])
    sys.argv[0] = "bin/" + command + ".py"
    return importlib.import_module("bin." + command).main()


if __name__ == "__main__":
    sys.exit(main())
