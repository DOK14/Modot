"""Modular server API handler packages extracted from bin/server.py.

All handlers accept a live ``sv`` server module reference (from ``_self_mod()``)
so runtime state, configuration bindings, and test monkeypatches on ``bin.server``
take effect dynamically across all loading modes.
"""

from __future__ import annotations

from . import (
    cli_mcp_plugins,
    conversations,
    http_io,
    projects_files,
    scheduling_events,
    settings_lifecycle,
)

__all__ = [
    "cli_mcp_plugins",
    "conversations",
    "http_io",
    "projects_files",
    "scheduling_events",
    "settings_lifecycle",
]
