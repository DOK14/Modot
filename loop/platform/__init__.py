"""Cross-platform runtime helpers shared across Windows, macOS, and Linux."""
from __future__ import annotations

import os
import sys

IS_WINDOWS: bool = sys.platform == "win32"
IS_MACOS: bool = sys.platform == "darwin"
IS_POSIX: bool = os.name == "posix"


def platform_name() -> str:
    """Return a normalized platform identifier for runtime diagnostics."""
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


__all__ = [
    "IS_MACOS",
    "IS_POSIX",
    "IS_WINDOWS",
    "platform_name",
]
