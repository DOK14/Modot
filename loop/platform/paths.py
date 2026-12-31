"""Cross-platform per-user directories and path comparison helpers."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile


def user_data_base() -> Path:
    """Platform-native per-user data directory base."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) if local else Path.home() / "AppData" / "Local"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    xdg = os.environ.get("XDG_DATA_HOME")
    return Path(xdg) if xdg else Path.home() / ".local" / "share"


def user_cache_base() -> Path:
    """Platform-native per-user cache directory base."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) if local else Path(tempfile.gettempdir())
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches"
    xdg = os.environ.get("XDG_CACHE_HOME")
    return Path(xdg) if xdg else Path.home() / ".cache"


def norm_path_key(path: str | Path) -> str:
    """Normalize a path string for platform-appropriate case comparison."""
    text = str(path).replace("\\", "/").rstrip("/")
    if sys.platform in ("win32", "darwin"):
        return text.casefold()
    return text


def darwin_is_relative_to(child: str | Path, parent: str | Path) -> bool:
    """Case-insensitive `is_relative_to` on APFS/macOS, stdlib elsewhere."""
    if sys.platform != "darwin":
        return Path(child).is_relative_to(parent)
    c = norm_path_key(child)
    p = norm_path_key(parent)
    if not p:
        return True
    return c == p or c.startswith(p + "/")


__all__ = [
    "darwin_is_relative_to",
    "norm_path_key",
    "user_cache_base",
    "user_data_base",
]
