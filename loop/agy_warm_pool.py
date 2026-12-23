#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AGY 常驻暖进程池向后兼容入口（底层已统一沉淀至 `loop/cli_warm_pool.py`）。"""
from __future__ import annotations

from .cli_warm_pool import (
    AGY_POOL as POOL,
    AGY_WARM_SPEC,
    StreamJsonWarmPool,
    StreamJsonWarmSession as AgyWarmSession,
    _HEARTBEAT_INTERVAL_SEC,
    _extract_agy_session_id,
    build_agy_warm_command,
)


class AgyWarmPool(StreamJsonWarmPool):
    """向后兼容别名：默认绑定 `AGY_WARM_SPEC` 的常驻暖进程池。"""

    def __init__(
        self,
        *,
        ttl_sec: float | None = None,
        max_sessions: int | None = None,
        reap_interval_sec: float | None = None,
    ) -> None:
        super().__init__(
            AGY_WARM_SPEC,
            ttl_sec=ttl_sec,
            max_sessions=max_sessions,
            reap_interval_sec=reap_interval_sec,
        )


__all__ = [
    "AgyWarmPool",
    "AgyWarmSession",
    "POOL",
    "_extract_agy_session_id",
    "build_agy_warm_command",
]
