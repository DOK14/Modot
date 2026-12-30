"""Modularized implementation package extracted from loop/turn_rewind.py."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

_FACADE_MODULE = "loop.turn_rewind"


def _tr() -> ModuleType:
    """Return the live loop.turn_rewind facade module so test monkeypatches apply."""
    mod = sys.modules.get(_FACADE_MODULE)
    if mod is None:
        mod = importlib.import_module(_FACADE_MODULE)
    return mod
