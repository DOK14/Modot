"""Cross-platform filesystem key and folder-revision helpers."""
from __future__ import annotations

import os
from typing import Any, Callable


def entry_key(name: str) -> str:
    """Normalize a relative entry key (case-insensitive on Windows, exact on POSIX)."""
    return name.casefold() if os.name == "nt" else name


def folder_revision(
    root: Any,
    projection: Any = None,
    *,
    folder_fingerprint_fn: Callable[[Any, Any, Any], str] | None = None,
) -> str | None:
    """Compute a folder revision identifier suitable for the host filesystem."""
    if os.name == "posix":
        # A point-in-time scan cannot certify a later cache hit.
        from ..verification_workspace import fingerprint

        return "folder:" + fingerprint(root, source=True, projection=projection)
    from ..directory_generation import generation

    observed = generation(root)
    if observed is None:
        return None
    if folder_fingerprint_fn is not None:
        return folder_fingerprint_fn(root, observed, projection)
    from ..verification_workspace import fingerprint

    return "folder:" + fingerprint(root, source=True, projection=projection)


__all__ = [
    "entry_key",
    "folder_revision",
]
