#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部 CLI 引擎公共底座：常量、IR 原语、MCP 令牌注册表、配置持久化、PATH 探测与薄适配器基类。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
from enum import Enum
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote
import uuid
from typing import Any, Callable

from .. import modot_mcp_server as MODOT_MCP
from .. import workbench as W
from ..core_runtime import tool_python
from ..filelock import atomic_json

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
_CREATE_NEW_CONSOLE = 0x00000010 if IS_WINDOWS else 0

ENGINE_IDS = (
    "codex", "agy", "workbuddy", "grok",
    "claude", "cursor", "gemini", "copilot",
    "kimi", "qwen", "opencode", "qoder",
)

_DEFAULT_MODELS: dict[str, list[dict[str, Any]]] = {
    "codex": [
        {"id": "", "label": "跟随 Codex 默认配置"},
        {"id": "gpt-6.3-astra", "label": "GPT-6.3-Astra", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"], "defaultEffort": "low"},
        {"id": "gpt-6.2-sol", "label": "GPT-6.2-Sol", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "defaultEffort": "low"},
        {"id": "gpt-6-luna", "label": "GPT-6-Luna", "efforts": ["low", "medium", "high", "xhigh", "max"], "defaultEffort": "medium"},
        {"id": "gpt-5.6-luna", "label": "GPT-5.6-Luna", "efforts": ["low", "medium", "high", "xhigh", "max"], "defaultEffort": "medium"},
    ],
    "agy": [
        {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)", "effortEmbedded": True, "embeddedEffort": "high", "efforts": ["low", "medium", "high", "xhigh"], "effortTierMap": {"low": "gemini-4-neon-low", "medium": "gemini-4-neon-medium", "high": "gemini-4-neon-high", "xhigh": "gemini-4-neon-xhigh"}},
        {"id": "gemini-4-neon-xhigh", "label": "Gemini Neon (XHigh)", "effortEmbedded": True, "embeddedEffort": "xhigh", "efforts": ["low", "medium", "high", "xhigh"], "effortTierMap": {"low": "gemini-4-neon-low", "medium": "gemini-4-neon-medium", "high": "gemini-4-neon-high", "xhigh": "gemini-4-neon-xhigh"}},
        {"id": "gemini-4-carbon-high", "label": "Gemini Carbon (High)", "effortEmbedded": True, "embeddedEffort": "high", "efforts": ["low", "medium", "high"], "effortTierMap": {"low": "gemini-4-carbon-low", "medium": "gemini-4-carbon-medium", "high": "gemini-4-carbon-high"}},
        {"id": "gemini-4-helium-high", "label": "Gemini Helium (High)", "effortEmbedded": True, "embeddedEffort": "high", "efforts": ["low", "medium", "high", "xhigh"], "effortTierMap": {"low": "gemini-4-helium-low", "medium": "gemini-4-helium-medium", "high": "gemini-4-helium-high", "xhigh": "gemini-4-helium-xhigh"}},
        {"id": "gemini-4-hydrogen-high", "label": "Gemini Hydrogen (High)", "effortEmbedded": True, "embeddedEffort": "high", "efforts": ["low", "medium", "high", "xhigh"], "effortTierMap": {"low": "gemini-4-hydrogen-low", "medium": "gemini-4-hydrogen-medium", "high": "gemini-4-hydrogen-high", "xhigh": "gemini-4-hydrogen-xhigh"}},
    ],
    "workbuddy": [
        {"id": "default-model", "label": "WorkBuddy 默认模型"},
        {"id": "hy4.1-flash", "label": "HY 4.1 Flash（混元）"},
        {"id": "hy4std", "label": "HY 4 Std（混元）"},
        {"id": "deepseek-v4.1-flash", "label": "DeepSeek V4.1 Flash"},
        {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro"},
        {"id": "glm-5.4", "label": "GLM-5.4"},
        {"id": "glm-5.3", "label": "GLM-5.3"},
        {"id": "kimi-k3.2-flash", "label": "Kimi K3.2 Flash"},
        {"id": "kimi-k3.1-pro", "label": "Kimi K3.1 Pro"},
        {"id": "qwen4-max", "label": "Qwen4 Max"},
        {"id": "minimax-m4", "label": "MiniMax M4"},
        {"id": "minimax-m4-highspeed", "label": "MiniMax M4 Highspeed"},
        {"id": "step-5", "label": "Step-5"},
        {"id": "mimo-v2.6-pro", "label": "MiMo V2.6 Pro"},
        {"id": "balanced-model", "label": "均衡档（balanced-model）"},
        {"id": "deep-model", "label": "深度推理档（deep-model）"},
        {"id": "fast-model", "label": "极速档（fast-model）"},
    ],
    "grok": [
        {"id": "", "label": "跟随 Grok Build 默认模型"},
        {"id": "grok-4.7", "label": "grok-4.7 (默认)"},
        {"id": "grok-4.6", "label": "grok-4.6"},
        {"id": "composer-2.5", "label": "composer-2.5"},
        {"id": "grok-4.5", "label": "grok-4.5"},
    ],
    "claude": [
        {"id": "", "label": "跟随 Claude Code 默认模型"},
        {"id": "claude-opus-5-6", "label": "Claude Opus 5.6"},
        {"id": "claude-sonnet-5-6", "label": "Claude Sonnet 5.6"},
        {"id": "claude-opus-5-5", "label": "Claude Opus 5.5"},
        {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
        {"id": "claude-haiku-5-5", "label": "Claude Haiku 5.5", "efforts": ["low", "medium", "high"]},
        {"id": "opus", "label": "opus（最新 Opus 别名）"},
        {"id": "sonnet", "label": "sonnet（最新 Sonnet 别名）"},
        {"id": "haiku", "label": "haiku（最新 Haiku 别名）", "efforts": ["low", "medium", "high"]},
    ],
    "cursor": [
        {"id": "", "label": "跟随 Cursor 默认模型"},
        {"id": "auto", "label": "Auto（自动路由）"},
        {"id": "composer-2.5", "label": "Composer 2.5"},
        {"id": "claude-opus-5-5-thinking", "label": "Claude Opus 5.5 (Thinking)"},
        {"id": "claude-sonnet-5-5-thinking", "label": "Claude Sonnet 5.5 (Thinking)"},
        {"id": "gpt-6-sol-high", "label": "GPT-6 Sol (High)"},
    ],
    "gemini": [
        {"id": "", "label": "跟随 Gemini CLI 默认模型"},
        {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "efforts": ["minimal", "low", "medium", "high"]},
        {"id": "gemini-3.5-flash", "label": "Gemini 3.5 Flash", "efforts": ["minimal", "low", "medium", "high"]},
        {"id": "gemini-3.1-pro", "label": "Gemini 3.1 Pro", "efforts": ["low", "medium", "high"]},
        {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro", "efforts": ["low", "medium", "high"]},
        {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash", "efforts": ["minimal", "low", "medium", "high"]},
    ],
    "copilot": [
        {"id": "", "label": "跟随 Copilot 默认模型"},
        {"id": "auto", "label": "Auto（自动路由）"},
        {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
        {"id": "claude-opus-5-5", "label": "Claude Opus 5.5"},
        {"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol"},
        {"id": "gpt-5.6-sol", "label": "GPT-5.6 Sol"},
        {"id": "gemini-3.1-pro", "label": "Gemini 3.1 Pro"},
    ],
    "kimi": [
        {"id": "", "label": "跟随 Kimi Code 默认模型"},
        {"id": "kimi-code/k3.1-pro", "label": "Kimi K3.1 Pro"},
        {"id": "kimi-code/k3.2-flash", "label": "Kimi K3.2 Flash"},
        {"id": "kimi-code/k3", "label": "Kimi K3"},
        {"id": "kimi-for-coding", "label": "Kimi for Coding"},
    ],
    "qwen": [
        {"id": "", "label": "跟随 Qwen Code 默认模型"},
        {"id": "qwen4-max", "label": "Qwen4 Max"},
        {"id": "qwen3-coder-plus", "label": "Qwen3 Coder Plus"},
        {"id": "qwen3-coder-flash", "label": "Qwen3 Coder Flash"},
        {"id": "coder-model", "label": "coder-model（官方默认别名）"},
    ],
    "opencode": [
        {"id": "", "label": "跟随 OpenCode 默认模型"},
    ],
    "qoder": [
        {"id": "", "label": "跟随 Qoder 默认档位"},
        {"id": "auto", "label": "Auto（自动选择）"},
        {"id": "efficient", "label": "Efficient（高效省额度）"},
        {"id": "performance", "label": "Performance（均衡主力）"},
        {"id": "ultimate", "label": "Ultimate（极限深度推理）"},
    ],
}

_EFFORT_OPTIONS: dict[str, list[str]] = {
    "codex": ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
    "agy": ["none", "low", "medium", "high", "xhigh", "max"],
    "workbuddy": ["minimal", "low", "medium", "high", "xhigh", "max"],
    "grok": ["low", "medium", "high", "xhigh"],
    "claude": ["low", "medium", "high", "xhigh", "max"],
    "cursor": [],
    "gemini": ["minimal", "low", "medium", "high"],
    "copilot": ["low", "medium", "high", "xhigh", "max"],
    "kimi": ["off", "low", "medium", "high", "max"],
    "qwen": ["low", "medium", "high", "xhigh", "max"],
    "opencode": ["minimal", "low", "medium", "high", "xhigh", "max"],
    "qoder": [],
}

_ENGINE_META: dict[str, dict[str, Any]] = {
    "agy": {
        "id": "agy",
        "name": "AGY CLI",
        "vendor": "Google Antigravity",
        "shortBadge": "AGY",
        "icon": "✦",
        "builtin": True,
        "tier": 1,
        "installHint": "按官方指南安装 Antigravity CLI（agy）并运行 `agy login` 完成 Google 官方登录。",
        "docsUrl": "https://antigravity.google/docs/cli/reference",
        "supportsQuotaJson": True,
        "supportsLocalSessions": True,
        "supportsEffort": True,
        "effortHint": "当前所选 AGY 模型档位已固定思考深度（如 Orchestrator 无需单独设置）。",
    },
    "codex": {
        "id": "codex",
        "name": "Codex CLI",
        "vendor": "OpenAI",
        "shortBadge": "Codex",
        "icon": "⌘",
        "builtin": True,
        "tier": 1,
        "installHint": "通过 `npm install -g @openai/codex` 安装或使用已安装的 Codex CLI，运行 `codex login` 完成官方登录。",
        "docsUrl": "https://developers.openai.com/codex/cli",
        "supportsQuotaJson": False,
        "supportsLocalSessions": True,
        "supportsEffort": True,
    },
    "workbuddy": {
        "id": "workbuddy",
        "name": "WorkBuddy / CodeBuddy CLI",
        "vendor": "Tencent CodeBuddy",
        "shortBadge": "WorkBuddy",
        "icon": "◈",
        "builtin": True,
        "tier": 1,
        "installHint": "通过 `npm install -g @tencent-ai/codebuddy-code` 安装官方 `codebuddy` CLI 并完成一次交互登录。",
        "docsUrl": "https://www.npmjs.com/package/@tencent-ai/codebuddy-code",
        "supportsQuotaJson": False,
        "supportsLocalSessions": True,
        "supportsEffort": True,
    },
    "grok": {
        "id": "grok",
        "name": "Grok Build CLI",
        "vendor": "xAI",
        "shortBadge": "Grok",
        "icon": "◉",
        "builtin": True,
        "tier": 1,
        "installHint": (
            "在 PowerShell 运行官方安装命令 `irm https://x.ai/cli/unified/install.ps1 | iex`，然后执行 `grok login` 登录（独立 CLI 为 `grok`，区别于桌面 IDE 启动器 `grok-build.cmd`）。"
            if IS_WINDOWS
            else "在终端运行官方安装命令 `curl -fsSL https://x.ai/cli/unified/install.sh | sh`，然后执行 `grok login` 登录。"
        ),
        "docsUrl": "https://grok.com/product/build",
        "supportsQuotaJson": True,
        "supportsLocalSessions": True,
        "supportsEffort": True,
    },
    "claude": {
        "id": "claude",
        "name": "Claude Code",
        "vendor": "Anthropic",
        "shortBadge": "Claude",
        "icon": "✻",
        "builtin": True,
        "tier": 1,
        "installHint": "运行 `npm install -g @anthropic-ai/claude-code` 或官方安装脚本安装 `claude`，随后执行 `claude auth login`（或 `claude`）完成官方登录。",
        "docsUrl": "https://docs.anthropic.com/en/docs/claude-code",
        "supportsQuotaJson": False,
        "supportsLocalSessions": True,
        "supportsEffort": True,
    },
    "cursor": {
        "id": "cursor",
        "name": "Cursor CLI",
        "vendor": "Cursor",
        "shortBadge": "Cursor",
        "icon": "◩",
        "builtin": True,
        "tier": 1,
        "installHint": "按 Cursor 官方文档安装 Cursor Agent CLI（`agent` / `cursor-agent`），然后执行 `agent login` 登录 Cursor 订阅。",
        "docsUrl": "https://docs.cursor.com/cli",
        "supportsQuotaJson": False,
        "supportsLocalSessions": True,
        "supportsEffort": False,
        "effortHint": "Cursor CLI 的思考/推理深度直接内置在模型档位（如 *-thinking / *-high）中，切换上方模型即可。",
    },
    "gemini": {
        "id": "gemini",
        "name": "Gemini CLI",
        "vendor": "Google Open Source",
        "shortBadge": "Gemini",
        "icon": "✧",
        "builtin": True,
        "tier": 1,
        "installHint": "运行 `npm install -g @google/gemini-cli` 安装官方开源 `gemini` CLI，启动一次 `gemini` 完成 Google 登录或配置 API Key。",
        "docsUrl": "https://geminicli.com",
        "supportsQuotaJson": False,
        "supportsLocalSessions": False,
        "supportsEffort": True,
    },
    "copilot": {
        "id": "copilot",
        "name": "GitHub Copilot CLI",
        "vendor": "GitHub",
        "shortBadge": "Copilot",
        "icon": "◎",
        "builtin": True,
        "tier": 1,
        "installHint": "运行 `npm install -g @github/copilot` 或 `winget install GitHub.Copilot` 安装独立 `copilot` CLI，执行 `copilot login` 登录 GitHub Copilot 订阅。",
        "docsUrl": "https://docs.github.com/en/copilot/how-tos/use-copilot-agents/use-copilot-cli",
        "supportsQuotaJson": False,
        "supportsLocalSessions": False,
        "supportsEffort": True,
    },
    "kimi": {
        "id": "kimi",
        "name": "Kimi Code CLI",
        "vendor": "Moonshot AI",
        "shortBadge": "Kimi",
        "icon": "◐",
        "builtin": True,
        "tier": 2,
        "installHint": "按月之暗面官方文档安装 `kimi`（Kimi Code CLI），执行 `kimi login` 登录 Kimi Code 订阅或配置 API Key。",
        "docsUrl": "https://www.kimi.com/coding/docs/kimi-cli.html",
        "supportsQuotaJson": False,
        "supportsLocalSessions": False,
        "supportsEffort": True,
    },
    "qwen": {
        "id": "qwen",
        "name": "Qwen Code CLI",
        "vendor": "Alibaba Qwen",
        "shortBadge": "Qwen",
        "icon": "◇",
        "builtin": True,
        "tier": 2,
        "installHint": "运行 `npm install -g @qwen-code/qwen-code` 安装官方 `qwen` CLI，启动一次完成 Qwen OAuth 或百炼 Coding Plan 配置。",
        "docsUrl": "https://github.com/QwenLM/qwen-code",
        "supportsQuotaJson": False,
        "supportsLocalSessions": False,
        "supportsEffort": True,
    },
    "opencode": {
        "id": "opencode",
        "name": "OpenCode CLI",
        "vendor": "OpenCode (Open Source)",
        "shortBadge": "OpenCode",
        "icon": "⬡",
        "builtin": True,
        "tier": 2,
        "installHint": "运行 `npm install -g opencode-ai` 或官方安装脚本安装 `opencode`，执行 `opencode auth login` 接入任意厂商或本地 Ollama 模型。",
        "docsUrl": "https://opencode.ai/docs/cli/",
        "supportsQuotaJson": False,
        "supportsLocalSessions": False,
        "supportsEffort": True,
    },
    "qoder": {
        "id": "qoder",
        "name": "Qoder CLI",
        "vendor": "Alibaba (原 iFlow 继任)",
        "shortBadge": "Qoder",
        "icon": "❖",
        "builtin": True,
        "tier": 2,
        "installHint": "运行 `npm install -g @qoder-ai/qodercli` 或官方安装脚本安装 `qodercli`（原 iFlow CLI 2026-04 停服后的官方继任终端工具），执行 `qodercli` 完成登录。",
        "docsUrl": "https://docs.qoder.com/cli/using-cli",
        "supportsQuotaJson": False,
        "supportsLocalSessions": False,
        "supportsEffort": False,
        "effortHint": "Qoder CLI 通过上方模型档位（efficient / performance / ultimate）控制推理深度，无需单独设置。",
    },
}

_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_QUOTA_CACHE_LOCK = threading.Lock()
_QUOTA_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_VERSION_PROBE_CACHE_LOCK = threading.Lock()
_VERSION_PROBE_CACHE: dict[tuple[str, str, int], tuple[float, dict[str, Any]]] = {}
_PROBE_TTL_SEC = 180.0
_QUOTA_TTL_SEC = 120.0
_VERSION_PROBE_TTL_SEC = 300.0
_VERSION_PROBE_MAX_TIMEOUT_SEC = 3.0
_PROBE_STALE_MAX_SEC = 3600.0
_QUOTA_STALE_MAX_SEC = 3600.0


def _modot_pythonpath() -> str:
    app_root = str(Path(__file__).resolve().parents[2])
    existing = os.environ.get("PYTHONPATH", "").strip()
    if not existing:
        return app_root
    parts = [p for p in existing.split(os.pathsep) if p.strip()]
    if any(_norm_dir(p) == _norm_dir(app_root) for p in parts):
        return existing
    return app_root + os.pathsep + existing


def _format_reset_countdown(reset_val: Any) -> tuple[str, str]:
    """把 ISO8601 或 Unix 时间戳转换为 (标准 ISO 字符串, 简洁中文倒计时如 '4小时 43分')。"""
    if reset_val is None or reset_val == "":
        return "", ""
    target_ts: float | None = None
    iso_str = ""
    if isinstance(reset_val, (int, float)) and reset_val > 1_000_000_000:
        target_ts = float(reset_val)
        iso_str = datetime.fromtimestamp(target_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    elif isinstance(reset_val, str):
        raw = reset_val.strip()
        if not raw:
            return "", ""
        iso_str = raw
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            target_ts = dt.timestamp()
        except ValueError:
            try:
                num = float(raw)
                if num > 1_000_000_000:
                    target_ts = num
                    iso_str = datetime.fromtimestamp(num, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            except ValueError:
                return iso_str, ""
    if target_ts is None:
        return iso_str, ""
    diff = int(target_ts - time.time())
    if diff <= 0:
        return iso_str, "即将重置"
    days, rem = divmod(diff, 86400)
    hours, rem = divmod(rem, 3600)
    mins = max(1, rem // 60)
    if days > 0:
        return iso_str, f"{days}天 {hours}小时" if hours else f"{days}天"
    if hours > 0:
        return iso_str, f"{hours}小时 {mins}分" if mins else f"{hours}小时"
    return iso_str, f"{mins}分钟"

def _canonical_cwd(cwd: str | Path) -> str:
    """规范化工作目录路径（Windows 统一盘符大写并去除 \\\\?\\ 前缀），避免外部 CLI --resume / --conversation 按路径大小写失配。"""
    raw = str(cwd or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(Path(raw).resolve())
    except OSError:
        resolved = raw
    if IS_WINDOWS:
        if resolved.startswith("\\\\?\\"):
            resolved = resolved[4:]
        if len(resolved) >= 2 and resolved[1] == ":" and resolved[0].isalpha():
            resolved = resolved[0].upper() + resolved[1:]
    return resolved


# ─────────────────────────── MCP 会话令牌注册表（支持单轮一次性与常驻暖会话） ───────────────────────────

_MCP_TOKENS_LOCK = threading.Lock()
_MCP_SESSION_TOKENS: dict[str, dict[str, Any]] = {}


def register_mcp_session_token(
    conversation_id: str,
    run_id: str = "",
    groups: list[str] | None = None,
    *,
    permission_mode: str = "workspace",
    persistent: bool = False,
) -> str:
    """为外部 CLI 签发本机 MCP 令牌（单轮模式随轮次结束吊销；常驻暖会话模式随暖进程关闭时显式吊销）。"""
    secret = secrets.token_urlsafe(32)
    tok = f"mmcp_{conversation_id}:{secret}"
    now = time.time()
    with _MCP_TOKENS_LOCK:
        _MCP_SESSION_TOKENS[tok] = {
            "conversationId": str(conversation_id),
            "runId": str(run_id or ""),
            "groups": list(groups) if groups is not None else list(enabled_mcp_groups()),
            "permissionMode": str(permission_mode or "workspace"),
            "createdAt": now,
            "lastUsedAt": now,
            "persistent": bool(persistent),
            "external": False,
        }
    return tok


def issue_run_mcp_token(
    conversation_id: str,
    *,
    run_id: str = "",
    groups: list[str] | None = None,
    permission_mode: str = "workspace",
    persistent: bool = False,
) -> str:
    return register_mcp_session_token(
        conversation_id,
        run_id,
        groups=groups,
        permission_mode=permission_mode,
        persistent=persistent,
    )


def update_mcp_token_run_id(
    token: str | None,
    *,
    run_id: str = "",
    permission_mode: str | None = None,
    groups: list[str] | None = None,
) -> bool:
    """暖会话跨轮复用时刷新常驻 MCP 令牌关联的当前 runId / 权限档位 / 工具分组。"""
    if not token:
        return False
    with _MCP_TOKENS_LOCK:
        meta = _MCP_SESSION_TOKENS.get(token)
        if meta is None:
            return False
        meta["runId"] = str(run_id or "")
        if permission_mode is not None:
            meta["permissionMode"] = str(permission_mode or "workspace")
        if groups is not None:
            meta["groups"] = list(groups)
        meta["lastUsedAt"] = time.time()
        return True


def revoke_mcp_session_token(token: str | None) -> None:
    if not token:
        return
    with _MCP_TOKENS_LOCK:
        _MCP_SESSION_TOKENS.pop(token, None)


def revoke_run_mcp_token(
    *,
    token: str | None = None,
    conversation_id: str | None = None,
    include_persistent: bool = False,
) -> None:
    with _MCP_TOKENS_LOCK:
        if token:
            _MCP_SESSION_TOKENS.pop(token, None)
        if conversation_id:
            cid = str(conversation_id)
            drop = [
                k for k, v in _MCP_SESSION_TOKENS.items()
                if v.get("conversationId") == cid and (include_persistent or not v.get("persistent"))
            ]
            for k in drop:
                _MCP_SESSION_TOKENS.pop(k, None)


def authorize_mcp_token(token: str | None) -> dict[str, Any] | None:
    """校验本机 Modot MCP 请求令牌（优先查运行中一次性会话令牌，其次查用户手动开启的外部终端令牌）。"""
    if not isinstance(token, str) or not token.strip() or len(token) > 300:
        return None
    raw = token.strip()
    with _MCP_TOKENS_LOCK:
        for stored, meta in _MCP_SESSION_TOKENS.items():
            if hmac.compare_digest(stored, raw):
                return dict(meta)
    cfg = load_config()
    ext = cfg.get("externalMcp") if isinstance(cfg.get("externalMcp"), dict) else {}
    if ext.get("enabled") and isinstance(ext.get("token"), str) and ext["token"]:
        if hmac.compare_digest(ext["token"], raw):
            return {
                "conversationId": str(ext.get("defaultConversationId") or ""),
                "runId": "",
                "groups": enabled_mcp_groups(cfg),
                "external": True,
            }
    return None


# ─────────────────────────── 配置持久化 ───────────────────────────

def _ce_attr(name: str, fallback: Any) -> Any:
    """Resolve monkeypatchable helpers through `loop.cli_engines` when loaded."""
    mod = sys.modules.get("loop.cli_engines")
    return getattr(mod, name, fallback) if mod is not None else fallback


def config_path() -> Path:
    env = os.environ.get("HARNESS_CLI_ENGINES")
    if env:
        return Path(env)
    from .. import paths
    return paths.data_root() / "cli_engines.json"


def _default_config() -> dict[str, Any]:
    engines_def: dict[str, dict[str, Any]] = {}
    for eid in ENGINE_IDS:
        engines_def[eid] = {
            "enabled": True,
            "executablePath": "",
            "defaultModel": "default-model" if eid == "workbuddy" else "",
            "defaultEffort": "",
            "roleNote": "",
            "costTier": "",
        }
    return {
        "version": 1,
        "engines": engines_def,
        "apiRoles": {},
        "customEngines": [],
        "mcpGroups": {k: bool(v.get("defaultEnabled", True)) for k, v in MODOT_MCP.CAPABILITY_GROUPS.items()},
        "externalMcp": {
            "enabled": False,
            "token": "",
            "defaultConversationId": "",
        },
        "teamRosterPresets": [],
        "activeRosterPresetId": "",
    }


def _builtin_roster_presets() -> list[dict[str, Any]]:
    return [
        {
            "id": "preset-allstar",
            "name": "全明星架构团队",
            "description": "AGY 负责总控与前端/架构，Codex 负责核心算法与严密审查，WorkBuddy 负责文档与验证脚本。",
            "builtin": True,
            "engines": {
                "agy": {"roleNote": "总架构师 / 前端与全栈主程 / 多引擎项目总控", "costTier": "high"},
                "codex": {"roleNote": "核心算法 / 底层逻辑 / 疑难 Bug 排查与代码审查", "costTier": "high"},
                "workbuddy": {"roleNote": "自动化测试脚本 / README 与文档 / 轻量脚手架", "costTier": "low"},
                "grok": {"roleNote": "独立交叉审查 / 端到端验收测试", "costTier": "medium"},
            },
        },
        {
            "id": "preset-budget",
            "name": "高性价比省钱编组",
            "description": "简单编码、脚本和测试尽量派给 WorkBuddy / 低成本 API，复杂决策再交 AGY 或 Codex。",
            "builtin": True,
            "engines": {
                "agy": {"roleNote": "仅负责总体拆分、关键评审与最终收口", "costTier": "high"},
                "codex": {"roleNote": "仅处理高风险重构与并发/协议疑难杂症", "costTier": "high"},
                "workbuddy": {"roleNote": "主力编码员：常规功能、单测、文档、批量清理优先委派", "costTier": "low"},
                "grok": {"roleNote": "快速验证与独立复核", "costTier": "medium"},
            },
        },
        {
            "id": "preset-dual-sprint",
            "name": "AGY + Codex 双核攻坚",
            "description": "两个高推理引擎在独立 Worktree 并行实现与交叉审查，适合复杂系统开发。",
            "builtin": True,
            "engines": {
                "agy": {"roleNote": "产品架构、UI 交互实现与集成验收", "costTier": "high"},
                "codex": {"roleNote": "后端核心模块、协议层实现与回归测试", "costTier": "high"},
                "workbuddy": {"roleNote": "辅助文档与辅助脚本", "costTier": "low"},
                "grok": {"roleNote": "第三视角红队测试与边界验收", "costTier": "medium"},
            },
        },
    ]


def _all_roster_presets(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    presets = list(_builtin_roster_presets())
    seen = {p["id"] for p in presets}
    for item in cfg.get("teamRosterPresets") or []:
        if isinstance(item, dict) and str(item.get("id") or "").strip():
            pid = str(item["id"]).strip()
            if pid in seen:
                continue
            seen.add(pid)
            presets.append({
                "id": pid,
                "name": str(item.get("name") or pid)[:60],
                "description": str(item.get("description") or "")[:200],
                "builtin": False,
                "engines": item.get("engines") if isinstance(item.get("engines"), dict) else {},
            })
    return presets


def load_config() -> dict[str, Any]:
    p = config_path()
    base = _default_config()
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
    except (OSError, ValueError):
        return base
    engines_in = raw.get("engines") if isinstance(raw.get("engines"), dict) else {}
    for eid in ENGINE_IDS:
        row = engines_in.get(eid)
        if isinstance(row, dict):
            base["engines"][eid].update({
                k: row[k]
                for k in ("enabled", "executablePath", "defaultModel", "defaultEffort", "roleNote", "costTier")
                if k in row
            })
    api_roles_in = raw.get("apiRoles") if isinstance(raw.get("apiRoles"), dict) else {}
    for pid, rmeta in api_roles_in.items():
        if isinstance(pid, str) and pid.strip() and isinstance(rmeta, dict):
            ct = str(rmeta.get("costTier") or "").strip().lower()
            base["apiRoles"][pid.strip()] = {
                "roleNote": str(rmeta.get("roleNote") or "").strip()[:240],
                "costTier": ct if ct in {"low", "medium", "high"} else "",
            }
    groups_in = raw.get("mcpGroups") if isinstance(raw.get("mcpGroups"), dict) else {}
    for gkey in MODOT_MCP.CAPABILITY_GROUPS:
        if isinstance(groups_in.get(gkey), bool):
            base["mcpGroups"][gkey] = groups_in[gkey]
    ext_in = raw.get("externalMcp") if isinstance(raw.get("externalMcp"), dict) else {}
    if isinstance(ext_in.get("enabled"), bool):
        base["externalMcp"]["enabled"] = ext_in["enabled"]
    if isinstance(ext_in.get("token"), str):
        base["externalMcp"]["token"] = ext_in["token"]
    if isinstance(ext_in.get("defaultConversationId"), str):
        base["externalMcp"]["defaultConversationId"] = ext_in["defaultConversationId"]
    if isinstance(raw.get("customEngines"), list):
        base["customEngines"] = [c for c in raw["customEngines"] if isinstance(c, dict) and c.get("id") and c.get("executablePath")][:16]
    if isinstance(raw.get("teamRosterPresets"), list):
        base["teamRosterPresets"] = [
            p for p in raw["teamRosterPresets"] if isinstance(p, dict) and str(p.get("id") or "").strip()
        ][:24]
    if isinstance(raw.get("activeRosterPresetId"), str):
        base["activeRosterPresetId"] = raw["activeRosterPresetId"].strip()[:64]
    return base


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(p, cfg)
    try:
        os.chmod(str(p), 0o600)
    except OSError:
        pass
    return cfg


def enabled_mcp_groups(cfg: dict[str, Any] | None = None) -> list[str]:
    c = cfg if isinstance(cfg, dict) else load_config()
    gmap = c.get("mcpGroups") if isinstance(c.get("mcpGroups"), dict) else {}
    out = [k for k in MODOT_MCP.CAPABILITY_GROUPS if gmap.get(k, MODOT_MCP.CAPABILITY_GROUPS[k].get("defaultEnabled"))]
    return out or list(MODOT_MCP.DEFAULT_ENABLED_GROUPS)


# ─────────────────────────── 可执行文件探测与用户级 PATH 管理 ───────────────────────────

_POSIX_LOGIN_PATH_LOCK = threading.Lock()
_POSIX_LOGIN_PATH_CACHE: tuple[float, str] = (0.0, "")
_POSIX_LOGIN_PATH_TTL_SEC = 60.0
_MODOT_RC_BEGIN = "# >>> Modot CLI Hub PATH >>>"
_MODOT_RC_END = "# <<< Modot CLI Hub PATH <<<"


def _posix_shell_rc_path() -> Path:
    explicit = os.environ.get("MODOT_POSIX_SHELL_RC", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    shell_name = Path(os.environ.get("SHELL") or ("/bin/zsh" if IS_MACOS else "/bin/bash")).name.lower()
    home = Path.home()
    if IS_MACOS or "zsh" in shell_name:
        return home / ".zshrc"
    if "bash" in shell_name:
        return home / ".bashrc"
    return home / ".profile"


def _read_managed_posix_rc_dirs(rc_path: Path | None = None) -> list[str]:
    p = rc_path or _posix_shell_rc_path()
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    inside = False
    dirs: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s == _MODOT_RC_BEGIN:
            inside = True
            continue
        if s == _MODOT_RC_END:
            inside = False
            continue
        if not inside or not s or s.startswith("#"):
            continue
        m = re.match(r'^export\s+PATH=(.+):\$PATH$', s)
        if not m:
            continue
        val_raw = m.group(1).strip()
        try:
            tokens = shlex.split(val_raw)
            val = tokens[0] if tokens else val_raw.strip("'\"")
        except ValueError:
            val = val_raw.strip("'\"")
        if val:
            dirs.append(val)
    return dirs


def _posix_extra_bin_dirs() -> list[str]:
    """macOS / POSIX 常见工具链与 CLI 安装目录（解决 Finder 启动 .app 时 PATH 极简找不到 node / codex / codebuddy）。"""
    home = Path.home()
    candidates: list[Path] = [
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        home / ".local" / "bin",
        home / ".npm-global" / "bin",
        home / ".volta" / "bin",
        home / ".bun" / "bin",
        home / ".cargo" / "bin",
        home / ".asdf" / "shims",
        home / ".mise" / "shims",
        home / ".codebuddy" / "bin",
        home / ".antigravity" / "bin",
        home / ".grok" / "bin",
        home / ".xai" / "bin",
    ]
    for root_glob_base, sub in (
        (home / ".nvm" / "versions" / "node", "bin"),
        (home / ".fnm" / "node-versions", "installation/bin"),
    ):
        if root_glob_base.is_dir():
            try:
                for child in sorted(root_glob_base.iterdir(), reverse=True)[:8]:
                    candidates.append(child / sub)
            except OSError:
                pass
    wb_node = home / ".workbuddy" / "binaries" / "node" / "versions"
    if wb_node.is_dir():
        try:
            for child in sorted(wb_node.iterdir(), reverse=True)[:6]:
                candidates.append(child / "bin")
                candidates.append(child)
        except OSError:
            pass
    out: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        try:
            if p.is_dir():
                s = str(p)
                k = _norm_dir(s)
                if k not in seen:
                    seen.add(k)
                    out.append(s)
        except OSError:
            continue
    return out


def _posix_login_shell_path(*, force: bool = False) -> str:
    """按需读取用户登录 shell 的 PATH（缓存 60s），补齐 GUI 启动 .app 缺失的 Homebrew / nvm / npm 全局路径。"""
    if IS_WINDOWS or os.environ.get("MODOT_SKIP_SHELL_PATH_PROBE") == "1":
        return ""
    now = time.monotonic()
    with _POSIX_LOGIN_PATH_LOCK:
        ts, cached = _POSIX_LOGIN_PATH_CACHE
        if not force and ts > 0 and (now - ts) < _POSIX_LOGIN_PATH_TTL_SEC:
            return cached
    shell_bin = os.environ.get("SHELL") or ("/bin/zsh" if IS_MACOS else "/bin/sh")
    if not Path(shell_bin).is_file():
        shell_bin = "/bin/zsh" if Path("/bin/zsh").is_file() else "/bin/sh"
    probed = ""
    try:
        res = subprocess.run(
            [shell_bin, "-lc", 'printf "%s" "$PATH"'],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            env={k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"},
        )
        if res.returncode == 0 and res.stdout:
            # 过滤登录脚本可能混入的多行 banner，只取最后一段有效 PATH 行
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            if lines:
                cand = lines[-1]
                if os.pathsep in cand or cand.startswith("/"):
                    probed = cand
    except Exception:
        probed = ""
    with _POSIX_LOGIN_PATH_LOCK:
        globals()["_POSIX_LOGIN_PATH_CACHE"] = (now, probed)
    return probed


def _merge_path_strings(*values: str) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    for val in values:
        if not val:
            continue
        for part in val.split(os.pathsep):
            s = part.strip()
            if not s:
                continue
            k = _norm_dir(s)
            if k not in seen:
                seen.add(k)
                merged.append(s)
    return os.pathsep.join(merged)


def _posix_effective_path() -> str:
    if IS_WINDOWS:
        return os.environ.get("PATH", "")
    rc_dirs = os.pathsep.join(_read_managed_posix_rc_dirs())
    extra_dirs = os.pathsep.join(_posix_extra_bin_dirs())
    return _merge_path_strings(
        os.environ.get("PATH", ""),
        rc_dirs,
        _posix_login_shell_path(),
        extra_dirs,
    )


def _which_posix(name: str, search_path: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if search_path:
        try:
            return shutil.which(name, path=search_path)
        except TypeError:
            return None
    return None


_WIN_CANDIDATE_SPECS: dict[str, tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "codex": (("codex", "codex.exe", "codex.cmd"), (("home", (".codex", "plugins", ".plugin-appserver", "codex.exe")), ("appdata", ("npm", "codex.cmd")), ("appdata", ("npm", "codex.exe")), ("home", (".local", "bin", "codex.exe")), ("local", ("Programs", "codex", "codex.exe")))),
    "agy": (("agy", "agy.exe", "agy.cmd"), (("local", ("agy", "bin", "agy.exe")), ("home", (".local", "bin", "agy.exe")), ("home", (".antigravity", "bin", "agy.exe")), ("local", ("Programs", "antigravity", "resources", "bin", "agy.exe")), ("local", ("antigravity", "agy.exe")), ("appdata", ("npm", "agy.cmd")))),
    "workbuddy": (("codebuddy", "codebuddy.cmd", "codebuddy.exe", "cbc", "cbc.cmd", "codebuddy-code"), (("appdata", ("npm", "codebuddy.cmd")), ("appdata", ("npm", "cbc.cmd")), ("appdata", ("npm", "codebuddy-code.cmd")), ("home", (".local", "bin", "codebuddy.exe")))),
    "grok": (("grok", "grok.exe", "grok.cmd"), (("home", (".local", "bin", "grok.exe")), ("home", (".grok", "bin", "grok.exe")), ("home", (".xai", "bin", "grok.exe")), ("local", ("grok", "bin", "grok.exe")), ("local", ("xai", "bin", "grok.exe")), ("appdata", ("npm", "grok.cmd")))),
    "claude": (("claude", "claude.exe", "claude.cmd"), (("home", (".local", "bin", "claude.exe")), ("home", (".claude", "local", "claude.exe")), ("appdata", ("npm", "claude.cmd")), ("appdata", ("npm", "claude.exe")), ("local", ("Programs", "claude-code", "claude.exe")))),
    "cursor": (("cursor-agent", "cursor-agent.exe", "cursor-agent.cmd"), (("local", ("cursor-agent", "agent.cmd")), ("local", ("cursor-agent", "agent.exe")), ("local", ("cursor-agent", "cursor-agent.cmd")), ("local", ("cursor-agent", "cursor-agent.exe")), ("home", (".local", "bin", "cursor-agent.exe")), ("home", (".local", "bin", "agent.exe")), ("home", (".cursor", "bin", "agent.exe")), ("appdata", ("npm", "cursor-agent.cmd")))),
    "gemini": (("gemini", "gemini.cmd", "gemini.exe"), (("appdata", ("npm", "gemini.cmd")), ("appdata", ("npm", "gemini.exe")), ("home", (".local", "bin", "gemini.exe")))),
    "copilot": (("copilot", "copilot.exe", "copilot.cmd"), (("appdata", ("npm", "copilot.cmd")), ("appdata", ("npm", "copilot.exe")), ("local", ("Microsoft", "WinGet", "Links", "copilot.exe")), ("home", (".local", "bin", "copilot.exe")))),
    "kimi": (("kimi", "kimi.exe", "kimi.cmd", "kimi-code", "kimi-code.cmd"), (("home", (".local", "bin", "kimi.exe")), ("home", (".kimi-code", "bin", "kimi.exe")), ("appdata", ("npm", "kimi.cmd")), ("appdata", ("npm", "kimi-code.cmd")))),
    "qwen": (("qwen", "qwen.cmd", "qwen.exe"), (("appdata", ("npm", "qwen.cmd")), ("appdata", ("npm", "qwen.exe")), ("home", (".local", "bin", "qwen.exe")))),
    "opencode": (("opencode", "opencode.exe", "opencode.cmd"), (("home", (".opencode", "bin", "opencode.exe")), ("home", (".local", "bin", "opencode.exe")), ("local", ("opencode", "opencode.exe")), ("appdata", ("npm", "opencode.cmd")))),
    "qoder": (("qodercli", "qodercli.exe", "qodercli.cmd", "qoder", "qoder.cmd"), (("home", (".qoder", "bin", "qodercli.exe")), ("home", (".local", "bin", "qodercli.exe")), ("appdata", ("npm", "qodercli.cmd")), ("appdata", ("npm", "qoder.cmd")))),
}

_POSIX_CANDIDATE_SPECS: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "codex": (("codex",), ("codex",), (("home", (".codex", "plugins", ".plugin-appserver", "codex")), ("abs", ("/Applications/Codex.app/Contents/Resources/codex",)), ("abs", ("/Applications/Codex.app/Contents/Resources/bin/codex",)), ("home", ("Applications", "Codex.app", "Contents", "Resources", "codex")), ("home", ("Applications", "Codex.app", "Contents", "Resources", "bin", "codex")))),
    "workbuddy": (("codebuddy", "cbc", "codebuddy-code", "workbuddy"), ("codebuddy", "cbc", "codebuddy-code"), (("home", (".codebuddy", "bin", "codebuddy")), ("abs", ("/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/bin/codebuddy",)), ("abs", ("/Applications/WorkBuddy.app/Contents/Resources/bin/codebuddy",)), ("home", ("Applications", "WorkBuddy.app", "Contents", "Resources", "bin", "codebuddy")), ("abs", ("/Applications/CodeBuddy.app/Contents/Resources/bin/codebuddy",)), ("abs", ("/Applications/CodeBuddy IDE.app/Contents/Resources/bin/codebuddy",)))),
    "agy": (("agy",), ("agy",), (("home", (".gemini", "antigravity", "bin", "agy")), ("abs", ("/Applications/Antigravity.app/Contents/Resources/app/bin/agy",)), ("home", ("Applications", "Antigravity.app", "Contents", "Resources", "app", "bin", "agy")))),
    "grok": (("grok",), ("grok",), (("home", (".grok", "bin", "grok")), ("home", (".local", "bin", "grok")))),
    "claude": (("claude",), ("claude",), (("home", (".claude", "local", "claude")), ("home", (".local", "bin", "claude")))),
    "cursor": (("cursor-agent",), ("cursor-agent",), (("home", (".cursor", "bin", "agent")), ("home", (".local", "bin", "cursor-agent")), ("home", (".local", "bin", "agent")), ("abs", ("/Applications/Cursor.app/Contents/Resources/app/bin/agent",)))),
    "gemini": (("gemini",), ("gemini",), ()),
    "copilot": (("copilot",), ("copilot",), ()),
    "kimi": (("kimi", "kimi-code"), ("kimi",), (("home", (".kimi-code", "bin", "kimi")), ("home", (".local", "bin", "kimi")))),
    "qwen": (("qwen",), ("qwen",), ()),
    "opencode": (("opencode",), ("opencode",), (("home", (".opencode", "bin", "opencode")), ("home", (".local", "bin", "opencode")))),
    "qoder": (("qodercli", "qoder"), ("qodercli",), (("home", (".qoder", "bin", "qodercli")), ("home", (".local", "bin", "qodercli")))),
}


def _candidate_executables(engine_id: str, configured_path: str = "") -> list[Path]:
    home = Path.home()
    cands: list[Path] = []
    if configured_path and configured_path.strip():
        cands.append(Path(configured_path.strip()).expanduser())

    if IS_WINDOWS:
        roots = {
            "home": home,
            "appdata": Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming")),
            "local": Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local")),
        }
        spec = _WIN_CANDIDATE_SPECS.get(engine_id)
        if spec is not None:
            which_names, rel_specs = spec
            for name in which_names:
                found = shutil.which(name)
                if found:
                    cands.append(Path(found))
            for root_key, parts in rel_specs:
                cands.append(Path(parts[0]) if root_key == "abs" else roots[root_key].joinpath(*parts))
            if engine_id == "workbuddy":
                wb_node = home / ".workbuddy" / "binaries" / "node" / "versions"
                if wb_node.is_dir():
                    for child in sorted(wb_node.iterdir(), reverse=True):
                        cands.extend([child / "codebuddy.cmd", child / "codebuddy.exe"])
    else:
        search_path = _posix_effective_path()
        extra_dirs = [Path(d) for d in _posix_extra_bin_dirs()]
        pspec = _POSIX_CANDIDATE_SPECS.get(engine_id)
        if pspec is not None:
            which_names, extra_names, rel_specs = pspec
            for name in which_names:
                found = _which_posix(name, search_path)
                if found:
                    cands.append(Path(found))
            for d in extra_dirs:
                for ename in extra_names:
                    cands.append(d / ename)
            if engine_id == "workbuddy":
                wb_node = home / ".workbuddy" / "binaries" / "node" / "versions"
                if wb_node.is_dir():
                    try:
                        for child in sorted(wb_node.iterdir(), reverse=True):
                            cands.extend([child / "bin" / "codebuddy", child / "codebuddy", child / "bin" / "cbc", child / "cbc"])
                    except OSError:
                        pass
            for root_key, parts in rel_specs:
                cands.append(Path(parts[0]) if root_key == "abs" else home.joinpath(*parts))

    deduped: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        try:
            key = str(p).lower() if IS_WINDOWS else str(p)
        except Exception:
            continue
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    return deduped


def detect_executable(engine_id: str, configured_path: str = "") -> tuple[str, bool]:
    """返回 (解析到的可执行文件绝对路径或空串, 是否已在当前系统 PATH 中可直接调用)。"""
    eff_path = os.environ.get("PATH", "") if IS_WINDOWS else _posix_effective_path()
    for cand in _candidate_executables(engine_id, configured_path=configured_path):
        if not cand.is_file():
            continue
        if not IS_WINDOWS and not os.access(cand, os.X_OK):
            continue
        if IS_WINDOWS:
            resolved = str(cand.resolve())
            in_path = _dir_in_path(str(cand.resolve().parent), eff_path)
            return resolved, in_path
        # POSIX 保留词法绝对路径（如 /opt/homebrew/bin/codebuddy），避免软链解引用落入 node_modules 深层目录
        lexical = os.path.abspath(str(cand))
        lexical_dir = os.path.dirname(lexical)
        resolved_dir = str(cand.resolve().parent)
        in_path = _dir_in_path(lexical_dir, eff_path) or _dir_in_path(resolved_dir, eff_path)
        return lexical, in_path
    return "", False


def _norm_dir(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(path_str.strip().strip('"')))


def _dir_in_path(directory: str, path_value: str) -> bool:
    if not directory or not path_value:
        return False
    want = _norm_dir(directory)
    for part in path_value.split(os.pathsep):
        if part.strip() and _norm_dir(part) == want:
            return True
    return False


def read_user_path() -> str:
    if not IS_WINDOWS:
        # 仅返回进程 + 登录 Shell + ~/.zshrc 受管区块里的真实用户 PATH（不含兜底扫描目录），确保 inUserPath 真实反映终端可用性
        return _merge_path_strings(
            os.environ.get("PATH", ""),
            _posix_login_shell_path(),
            os.pathsep.join(_read_managed_posix_rc_dirs()),
        )
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "Path")
            return str(val or "")
    except FileNotFoundError:
        return ""
    except OSError:
        return os.environ.get("PATH", "")


def configure_user_path(directory: str, *, action: str = "add") -> dict[str, Any]:
    """安全管理当前用户级 PATH（Windows 写 HKCU\\Environment\\Path；macOS/POSIX 维护 ~/.zshrc 受管区块，可撤销）。"""
    d = str(directory or "").strip()
    if not d or not Path(d).is_dir():
        return {"ok": False, "code": "invalid_directory", "error": "目标目录不存在，无法写入用户 PATH"}
    d_resolved = str(Path(d).resolve()) if IS_WINDOWS else os.path.abspath(d)
    if action not in {"add", "remove"}:
        return {"ok": False, "code": "invalid_action", "error": "action 仅支持 add 或 remove"}
    if not IS_WINDOWS:
        rc_path = _posix_shell_rc_path()
        existing_text = ""
        if rc_path.is_file():
            try:
                existing_text = rc_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return {"ok": False, "code": "rc_read_failed", "error": f"读取 {rc_path} 失败：{exc}"}
        managed_dirs = _read_managed_posix_rc_dirs(rc_path)
        want_norm = _norm_dir(d_resolved)
        already = any(_norm_dir(p) == want_norm for p in managed_dirs)
        if action == "add":
            if not already:
                managed_dirs.append(d_resolved)
        else:
            managed_dirs = [p for p in managed_dirs if _norm_dir(p) != want_norm]

        # 移除旧的受管区块，再按需回写新区块（绝不改动用户其他 shell 配置行）
        pattern = re.compile(
            r"\n?" + re.escape(_MODOT_RC_BEGIN) + r"[\s\S]*?" + re.escape(_MODOT_RC_END) + r"\n?",
            re.M,
        )
        stripped = pattern.sub("\n", existing_text).rstrip("\n")
        if managed_dirs:
            block_lines = [_MODOT_RC_BEGIN]
            for entry_dir in managed_dirs:
                block_lines.append(f"export PATH={shlex.quote(entry_dir)}:$PATH")
            block_lines.append(_MODOT_RC_END)
            new_text = (stripped + "\n\n" if stripped else "") + "\n".join(block_lines) + "\n"
        else:
            new_text = (stripped + "\n") if stripped else ""
        try:
            rc_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_rc = rc_path.with_name(f".{rc_path.name}.modot.{os.getpid()}.tmp")
            tmp_rc.write_text(new_text, encoding="utf-8")
            os.replace(tmp_rc, rc_path)
        except OSError as exc:
            return {"ok": False, "code": "rc_write_failed", "error": f"写入 {rc_path} 失败：{exc}"}

        cur_proc_path = os.environ.get("PATH", "")
        if action == "add" and not _dir_in_path(d_resolved, cur_proc_path):
            os.environ["PATH"] = d_resolved + (os.pathsep + cur_proc_path if cur_proc_path else "")
        return {
            "ok": True,
            "action": action,
            "directory": d_resolved,
            "rcFile": str(rc_path),
            "inUserPath": action == "add",
            "alreadyPresent": already,
            "notice": (
                f"已将「{d_resolved}」写入 {rc_path.name} 受管 PATH 区块；Modot 立即可用，新开的终端窗口也可直接调用。"
                if action == "add"
                else f"已从 {rc_path.name} 受管 PATH 区块移除「{d_resolved}」。"
            ),
        }
    import winreg
    import ctypes

    cur_val = ""
    reg_type = winreg.REG_EXPAND_SZ
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ) as key:
            cur_val, reg_type = winreg.QueryValueEx(key, "Path")
            cur_val = str(cur_val or "")
    except FileNotFoundError:
        cur_val = ""

    parts = [p for p in cur_val.split(";") if p.strip()]
    want_norm = _norm_dir(d_resolved)
    already = any(_norm_dir(p) == want_norm for p in parts)

    if action == "add":
        if not already:
            parts.append(d_resolved)
    elif action == "remove":
        parts = [p for p in parts if _norm_dir(p) != want_norm]

    new_val = ";".join(parts)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "Path", 0, reg_type if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_EXPAND_SZ, new_val)

    # 同步更新当前进程环境并通知系统新开的终端生效
    cur_proc_path = os.environ.get("PATH", "")
    if action == "add" and not _dir_in_path(d_resolved, cur_proc_path):
        os.environ["PATH"] = d_resolved + (os.pathsep + cur_proc_path if cur_proc_path else "")
    try:
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 2000, None
        )
    except Exception:
        pass

    return {
        "ok": True,
        "action": action,
        "directory": d_resolved,
        "inUserPath": action == "add",
        "alreadyPresent": already,
        "notice": (
            f"已将「{d_resolved}」写入当前用户 PATH；Modot 立即可用，新打开的外部终端也可直接调用。"
            if action == "add"
            else f"已从当前用户 PATH 移除「{d_resolved}」。"
        ),
    }


def ensure_subprocess_env(exe_path: str, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """为外部 CLI 子进程构造干净环境：自动把 CLI 所在目录与 macOS 登录 shell PATH 补齐，不污染系统全局环境。"""
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("CODEBUDDY_SKIP_GIT_BASH_CHECK", "1")
    dirs_to_prepend: list[str] = []
    if exe_path:
        exe_p = Path(exe_path)
        lexical_parent = os.path.dirname(os.path.abspath(exe_path))
        if lexical_parent and not _dir_in_path(lexical_parent, env.get("PATH", "")):
            dirs_to_prepend.append(lexical_parent)
        try:
            resolved_parent = str(exe_p.resolve().parent)
            if resolved_parent and resolved_parent != lexical_parent and not _dir_in_path(resolved_parent, env.get("PATH", "")):
                dirs_to_prepend.append(resolved_parent)
        except OSError:
            pass
        # WorkBuddy 私有 Node 目录（~/.workbuddy/binaries/node/versions/<ver>/{bin,}）顺带把同级 node 加入 PATH
        try:
            sib_bin = Path(lexical_parent) / "bin"
            if sib_bin.is_dir() and str(sib_bin) not in dirs_to_prepend:
                dirs_to_prepend.append(str(sib_bin))
        except OSError:
            pass
    py_exe = tool_python() or sys.executable
    if py_exe:
        py_dir = str(Path(py_exe).resolve().parent)
        if py_dir and not _dir_in_path(py_dir, env.get("PATH", "")) and py_dir not in dirs_to_prepend:
            dirs_to_prepend.append(py_dir)
    git_exe = os.environ.get("HARNESS_GIT") or shutil.which("git")
    if git_exe:
        git_path = Path(git_exe)
        if git_path.is_file():
            git_dir = str(git_path.resolve().parent)
            if git_dir and not _dir_in_path(git_dir, env.get("PATH", "")) and git_dir not in dirs_to_prepend:
                dirs_to_prepend.append(git_dir)
    if IS_WINDOWS:
        if dirs_to_prepend:
            env["PATH"] = os.pathsep.join(dirs_to_prepend) + (os.pathsep + env["PATH"] if env.get("PATH") else "")
    else:
        env["PATH"] = _merge_path_strings(
            os.pathsep.join(dirs_to_prepend),
            env.get("PATH", ""),
            _posix_effective_path(),
        )
    if extra_env:
        env.update(extra_env)
    return env


def _run_quick_cmd(argv: list[str], *, exe_path: str = "", timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=ensure_subprocess_env(exe_path),
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", "command timed out"
    except OSError as exc:
        return -1, "", str(exc)


def _wrap_windows_argv(argv: list[str]) -> list[str]:
    """Windows 上 `.cmd` / `.bat` shim 通过 `cmd.exe /d /c` 可稳定拉起且避免 WinError 193。"""
    if IS_WINDOWS and argv and argv[0].lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", *argv]
    return argv


# ─────────────────────────── 6 种通用事件原语（IR）与薄适配器 ───────────────────────────

def ir_thought(text: str, *, delta: bool = False) -> dict[str, Any]:
    raw = str(text or "")
    if delta:
        return {"type": "thought", "text": raw, "delta": True}
    return {"type": "thought", "text": raw.strip()}


def ir_step(
    title: str,
    *,
    kind: str = "tool",
    state: str = "completed",
    detail: str = "",
    raw: Any = None,
    step_id: str = "",
    ok: bool = True,
    tool: str = "",
    args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "type": "step",
        "kind": kind if kind in {"read", "edit", "run", "search", "subagent", "tool", "raw"} else "tool",
        "title": str(title or "执行步骤")[:160],
        "state": state,
        "detail": str(detail or "")[:4000],
        "ok": bool(ok),
        "stepId": step_id or "",
        **({"tool": str(tool)[:120]} if tool else {}),
        **({"args": args} if isinstance(args, dict) and args else {}),
        **({"raw": raw} if raw is not None else {}),
    }


def _short_shell_label(cmd: str) -> str:
    s = str(cmd or "").strip()
    # 剥离 Windows PowerShell / cmd 或 POSIX sh / bash / zsh 包装前缀，让步骤标题直达真实命令内容
    s = re.sub(
        r'^"?(?:[A-Za-z]:\\[^"]*\\)?(?:powershell(?:\.exe)?|pwsh(?:\.exe)?|cmd(?:\.exe)?)"?\s+(?:-[A-Za-z]+\s+)*(?:-Command|-c|/c|/d\s+/c)\s+',
        "",
        s,
        flags=re.I,
    ).strip()
    s = re.sub(
        r'^"?(?:/(?:usr/)?(?:local/)?bin/)?(?:zsh|bash|sh)"?\s+(?:-[a-zA-Z]*c)\s+',
        "",
        s,
    ).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    first = next((ln.strip() for ln in s.splitlines() if ln.strip()), s)
    return first[:96]


def _human_tool_title(tool_name: str, params: dict[str, Any] | None = None, *, prefix: str = "") -> str:
    t = str(tool_name or "tool").strip()
    p = params if isinstance(params, dict) else {}
    tl = t.lower()
    if tl in {"run_command", "bash", "powershell", "shell", "command_execution", "exec"}:
        cmd = str(p.get("CommandLine") or p.get("command") or p.get("cmd") or "").strip()
        short = _short_shell_label(cmd)
        return f"运行命令：{short}" if short else "运行终端命令"
    if tl in {"read_file", "view_file", "read", "cat"}:
        fp = str(p.get("Path") or p.get("AbsolutePath") or p.get("file_path") or p.get("path") or "").strip()
        return f"读取文件：{Path(fp).name}" if fp else "读取文件"
    if tl in {"write_to_file", "write", "edit", "replace_file_content", "multi_replace_file_content", "edit_file"}:
        fp = str(p.get("TargetFile") or p.get("Path") or p.get("file_path") or p.get("path") or "").strip()
        return f"修改文件：{Path(fp).name}" if fp else "修改文件"
    if tl in {"list_dir", "find_by_name", "glob"}:
        dp = str(p.get("DirectoryPath") or p.get("SearchDirectory") or p.get("path") or p.get("pattern") or "").strip()
        return f"浏览目录：{Path(dp).name or dp[:48]}" if dp else "浏览目录"
    if tl in {"grep_search", "grep", "search_web", "web_search"}:
        q = str(p.get("Query") or p.get("query") or p.get("pattern") or "").strip()
        return f"搜索：{q[:70]}" if q else f"搜索（{t}）"
    if tl.startswith("modot_"):
        modot_titles = {
            "modot_list_engines": "查询可用引擎与分工",
            "modot_create_project": f"新建项目：{str(p.get('name') or '').strip() or '未命名'}",
            "modot_fork_conversation": f"派发子会话：{str(p.get('title') or '').strip() or '新协同任务'}",
            "modot_send_to_conversation": (
                f"打回返工：{str(p.get('conversation_id') or '').strip()}"
                if p.get("rework")
                else f"向子会话发指令：{str(p.get('conversation_id') or '').strip()}"
            ),
            "modot_wait_for_conversations": f"等待子会话完成（{len(p.get('conversation_ids') or [])} 个）" if isinstance(p.get("conversation_ids"), list) else "等待子会话完成",
            "modot_list_conversations": "查看关联子会话列表",
            "modot_read_conversation": f"读取子会话回执：{str(p.get('conversation_id') or '').strip()}",
            "modot_inspect_conversation_diff": f"只读验货 Diff：{str(p.get('conversation_id') or '').strip()}",
            "modot_start_application": "拉起应用预览",
            "modot_test_workroom": f"测试工坊：{str(p.get('operation') or 'list').strip()}",
            "modot_publish_artifact": f"发布产物：{str(p.get('title') or '').strip() or '产物'}",
            "modot_open_workroom_file": f"在右侧打开文件：{Path(str(p.get('path') or '')).name or '文件'}",
        }
        return modot_titles.get(tl, f"调用 Modot MCP · {t}")
    return f"{prefix}{t}" if prefix else t


def ir_message(
    text: str,
    *,
    delta: bool = False,
    message_id: str = "",
    mode: str = "",
    completed: bool | None = None,
    stage: str = "",
    seq: int | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "message", "text": str(text or ""), "delta": bool(delta)}
    mid = str(message_id or "").strip()
    if mid:
        out["messageId"] = mid
    m_norm = str(mode or "").strip().lower()
    if m_norm:
        out["mode"] = m_norm
    if completed is not None:
        out["completed"] = bool(completed)
    st = str(stage or "").strip()
    if st:
        out["stage"] = st
    if seq is not None:
        try:
            out["seq"] = int(seq)
        except (TypeError, ValueError):
            pass
    return out


def ir_attention(text: str, *, level: str = "error") -> dict[str, Any]:
    return {"type": "attention", "level": level, "text": str(text or "").strip()}


def ir_usage(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    reasoning_tokens: int = 0,
    context_window: int = 0,
    max_output_tokens: int = 0,
    model_id: str = "",
    prompt_includes_cached: bool = False,
    is_step_snapshot: bool = False,
    is_cumulative: bool = False,
) -> dict[str, Any]:
    in_tok = max(0, int(input_tokens or 0))
    cached_tok = max(0, int(cached_tokens or 0))
    prompt_tok = in_tok if prompt_includes_cached else (in_tok + cached_tok)
    if cached_tok > prompt_tok and prompt_tok > 0:
        prompt_tok = cached_tok
    out: dict[str, Any] = {
        "type": "usage",
        "inputTokens": in_tok,
        "promptTokens": prompt_tok,
        "outputTokens": max(0, int(output_tokens or 0)),
        "cachedTokens": cached_tok,
        "reasoningTokens": max(0, int(reasoning_tokens or 0)),
        "promptIncludesCached": bool(prompt_includes_cached),
    }
    if is_step_snapshot:
        out["isStepSnapshot"] = True
    if is_cumulative:
        out["isCumulative"] = True
    if int(context_window or 0) > 0:
        out["contextWindow"] = int(context_window)
    if int(max_output_tokens or 0) > 0:
        out["maxOutputTokens"] = int(max_output_tokens)
    if model_id:
        out["model"] = str(model_id).strip()
    return out


def ir_session(session_id: str) -> dict[str, Any]:
    return {"type": "session", "sessionId": str(session_id or "").strip()}


def _classify_tool_kind(name: str) -> str:
    n = str(name or "").lower()
    if any(k in n for k in ("read", "view", "cat", "list", "ls", "stat", "inspect", "observe")):
        return "read"
    if any(k in n for k in ("edit", "write", "patch", "replace", "apply", "save", "create_file", "delete")):
        return "edit"
    if any(k in n for k in ("exec", "cmd", "shell", "bash", "powershell", "run", "terminal")):
        return "run"
    if any(k in n for k in ("search", "grep", "find", "web", "glob", "query")):
        return "search"
    if any(k in n for k in ("subagent", "subtask", "fork", "delegate", "agent", "worker")):
        return "subagent"
    return "tool"


_WAIT_CAPABLE_TOOLS = frozenset({
    # Modot Local MCP 长等待/协作工具
    "modot_wait_for_conversations",
    "modot_fork_conversation",
    "modot_send_to_conversation",
    "modot_create_project",
    "modot_create_subtask",
    "modot_create_scheduled_task",
    "modot_delete_scheduled_task",
    "modot_delegate_plugin_worker",
    # 外部官方 CLI 原生长耗时命令 / 子代理 / 工作流 / 调度工具
    "run_command",
    "run_in_terminal",
    "bash",
    "shell",
    "exec",
    "exec_command",
    "execute_command",
    "terminal",
    "powershell",
    "cmd",
    "command_status",
    "run_workflow",
    "invoke_subagent",
    "swarm",
    "schedule",
    "task",
    "agent",
    "call_subagent",
    "dispatch_agent",
})

# 调用本身可能瞬间返回 completed，但随后主 CLI 会在后台静默等待子代理/后台任务/定时器回执的工具集合
_ASYNC_BACKGROUND_TOOLS = frozenset({
    "invoke_subagent",
    "run_workflow",
    "swarm",
    "schedule",
    "task",
    "agent",
    "call_subagent",
    "dispatch_agent",
    "modot_fork_conversation",
    "modot_send_to_conversation",
    "modot_create_subtask",
    "modot_delegate_plugin_worker",
})


def _normalize_tool_name(tool_name: str) -> str:
    raw = str(tool_name or "").strip().lower()
    if not raw:
        return ""
    for prefix in ("mcp__modot__", "modot.", "modot:", "modot/", "default_api:", "functions."):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    return raw


def _is_wait_capable_tool(tool_name: str) -> bool:
    return _normalize_tool_name(tool_name) in _WAIT_CAPABLE_TOOLS


def _is_async_background_tool(tool_name: str, args: dict[str, Any] | None = None, detail: str = "") -> bool:
    norm = _normalize_tool_name(tool_name)
    if norm in _ASYNC_BACKGROUND_TOOLS:
        return True
    if norm in {"run_command", "run_in_terminal", "bash", "shell", "exec", "exec_command"}:
        if isinstance(args, dict) and (args.get("run_in_background") or args.get("IsDaemon")):
            return True
        low_d = (detail or "").lower()
        if "running as a background task" in low_d or "background task" in low_d:
            return True
    return False


_NESTED_TOOL_CALL_MAP: dict[str, str] = {
    "readToolCall": "read_file",
    "shellToolCall": "run_command",
    "editToolCall": "edit_file",
    "writeToolCall": "write_file",
    "deleteToolCall": "delete_file",
    "grepToolCall": "grep_search",
    "globToolCall": "glob",
    "listToolCall": "list_dir",
    "lsToolCall": "list_dir",
    "mcpToolCall": "mcp_tool",
}


def _extract_nested_tool_result(res: Any) -> tuple[bool, Any]:
    """从 Grok / Cursor 嵌套 `tool_call.*.result` 中解析 `(ok, detail_payload)`。"""
    if not isinstance(res, dict):
        return True, res
    if "spawnError" in res and res["spawnError"] is not None:
        se = res["spawnError"]
        if isinstance(se, dict):
            msg = se.get("error") or se.get("message") or se.get("errorMessage")
            return False, (str(msg) if msg else se)
        return False, se
    if "failure" in res and res["failure"] is not None:
        fl = res["failure"]
        if isinstance(fl, dict):
            for key in ("stdout", "error", "errorMessage", "message"):
                val = fl.get(key)
                if isinstance(val, str) and val.strip():
                    return False, val
            return False, fl
        return False, fl
    if "error" in res and res["error"] is not None:
        er = res["error"]
        if isinstance(er, dict):
            for key in ("errorMessage", "message", "error", "stdout"):
                val = er.get(key)
                if isinstance(val, str) and val.strip():
                    return False, val
            return False, er
        return False, er
    if "success" in res and res["success"] is not None:
        sc = res["success"]
        if isinstance(sc, dict):
            for key in ("stdout", "content", "text", "output"):
                val = sc.get(key)
                if isinstance(val, str) and val != "":
                    return True, val
            return True, sc
        return True, sc
    return True, res


def _unwrap_nested_tool_call(
    obj: dict[str, Any],
    *,
    etype: str = "",
    subtype: str = "",
    max_detail_chars: int = 3000,
) -> dict[str, Any]:
    """统一解包 Grok / Cursor CLI 的嵌套与扁平 `tool_call` 事件，返回标准化字段。"""
    et = (etype or str(obj.get("type") or obj.get("event") or "")).strip().lower()
    sub = (subtype or str(obj.get("subtype") or "")).strip().lower()
    tc = obj.get("tool_call") if isinstance(obj.get("tool_call"), dict) else None
    status_low = str(obj.get("status") or (tc.get("status") if tc else "") or "").strip().lower()

    tname = ""
    raw_args: Any = None
    res_obj: Any = None
    has_res = False

    if tc is not None:
        matched_key = ""
        for k, mapped in _NESTED_TOOL_CALL_MAP.items():
            if isinstance(tc.get(k), dict):
                matched_key = k
                body = tc[k]
                tname = mapped
                raw_args = body.get("args") if "args" in body else (body.get("arguments") or body.get("input"))
                if k == "mcpToolCall":
                    cand_name = (
                        body.get("toolName")
                        or body.get("name")
                        or (raw_args.get("toolName") if isinstance(raw_args, dict) else None)
                        or (raw_args.get("name") if isinstance(raw_args, dict) else None)
                    )
                    if cand_name:
                        tname = str(cand_name)
                if "result" in body:
                    res_obj = body.get("result")
                    has_res = True
                break
        if not matched_key and isinstance(tc.get("function"), dict):
            fn = tc["function"]
            tname = str(fn.get("name") or obj.get("name") or et or "tool")
            raw_args = fn.get("arguments") if "arguments" in fn else fn.get("args")
            if "result" in fn:
                res_obj = fn.get("result")
                has_res = True
            elif "result" in tc:
                res_obj = tc.get("result")
                has_res = True
        elif not matched_key:
            tname = str(tc.get("name") or tc.get("tool") or obj.get("name") or obj.get("tool") or et or "tool")
            raw_args = tc.get("arguments") if "arguments" in tc else (
                tc.get("input") if "input" in tc else (obj.get("arguments") or obj.get("input"))
            )
            if "result" in tc:
                res_obj = tc.get("result")
                has_res = True
            elif "output" in tc:
                res_obj = tc.get("output")
                has_res = True
    else:
        tname = str(obj.get("name") or obj.get("tool") or et or "tool")
        raw_args = obj.get("arguments") if "arguments" in obj else obj.get("input")

    if not has_res:
        for rk in ("output", "result"):
            if rk in obj and obj.get(rk) is not None:
                res_obj = obj.get(rk)
                has_res = True
                break

    parsed_args = raw_args
    if isinstance(raw_args, str):
        s_arg = raw_args.strip()
        if s_arg:
            try:
                parsed_args = json.loads(s_arg)
            except ValueError:
                parsed_args = raw_args
        else:
            parsed_args = {}
    args_dict = parsed_args if isinstance(parsed_args, dict) else None

    done = (
        et == "tool_result"
        or sub in {"completed", "failed", "done", "error"}
        or status_low in {"completed", "failed", "done", "error"}
    )
    res_ok = True
    res_detail: Any = ""
    is_bg = False
    if has_res:
        if isinstance(res_obj, dict) and res_obj.get("isBackground"):
            is_bg = True
        res_ok, res_detail = _extract_nested_tool_result(res_obj)

    top_err = bool(
        obj.get("error")
        or obj.get("is_error")
        or sub in {"failed", "error"}
        or status_low in {"failed", "error"}
    )
    ok = (not top_err) and res_ok

    if done:
        detail_src = res_detail if (has_res and res_detail not in ("", None)) else (obj.get("error") or parsed_args or "")
    else:
        detail_src = parsed_args if parsed_args not in ("", None) else (res_detail or "")
    if isinstance(detail_src, (dict, list)):
        detail_txt = json.dumps(detail_src, ensure_ascii=False)[:max_detail_chars]
    else:
        detail_txt = str(detail_src or "")[:max_detail_chars]
    if is_bg and "background task" not in detail_txt.lower():
        detail_txt = (detail_txt + "\n[running as a background task]").strip()[:max_detail_chars]

    step_id = str(obj.get("call_id") or obj.get("id") or obj.get("tool_call_id") or obj.get("tool_use_id") or "")
    return {
        "tool": tname or et or "tool",
        "args": args_dict,
        "done": done,
        "state": ("completed" if ok else "failed") if done else "running",
        "ok": ok,
        "detail": detail_txt,
        "step_id": step_id,
    }


def _toml_str(val: str) -> str:
    return json.dumps(str(val), ensure_ascii=False)


# ─────────────────────────── 声明式失败分类与 CLI 版本探测底座 ───────────────────────────


class FailureCategory(str, Enum):
    """外部 CLI 失败的标准规范分类（严格受控枚举；未知格式永不误判为可重试）。"""

    AUTH_EXPIRED = "auth_expired"
    QUOTA = "quota"
    RATE_LIMIT = "rate_limit"
    TRANSIENT = "transient"
    CRASH = "crash"
    VERSION_UNSUPPORTED = "version_unsupported"
    UNKNOWN = "unknown"


FAILURE_CATEGORIES: tuple[str, ...] = tuple(c.value for c in FailureCategory)

FAILURE_CATEGORY_RETRYABLE: dict[FailureCategory, bool] = {
    FailureCategory.AUTH_EXPIRED: False,
    FailureCategory.QUOTA: False,
    FailureCategory.RATE_LIMIT: True,
    FailureCategory.TRANSIENT: True,
    FailureCategory.CRASH: False,
    FailureCategory.VERSION_UNSUPPORTED: False,
    FailureCategory.UNKNOWN: False,
}

_CATEGORY_EVAL_ORDER: tuple[FailureCategory, ...] = (
    FailureCategory.VERSION_UNSUPPORTED,
    FailureCategory.AUTH_EXPIRED,
    FailureCategory.QUOTA,
    FailureCategory.CRASH,
    FailureCategory.UNKNOWN,
    FailureCategory.RATE_LIMIT,
    FailureCategory.TRANSIENT,
)

CRASH_EXIT_CODES: tuple[int, ...] = (
    134,          # SIGABRT
    135,          # SIGBUS
    136,          # SIGFPE
    137,          # SIGKILL / OOM killer
    139,          # SIGSEGV
    -6,           # POSIX -SIGABRT
    -7,           # POSIX -SIGBUS
    -8,           # POSIX -SIGFPE
    -9,           # POSIX -SIGKILL
    -11,          # POSIX -SIGSEGV
    3221225477,   # Windows 0xC0000005 STATUS_ACCESS_VIOLATION (unsigned)
    -1073741819,  # Windows 0xC0000005 STATUS_ACCESS_VIOLATION (signed)
    3221225725,   # Windows 0xC00000FD STATUS_STACK_OVERFLOW (unsigned)
    -1073741571,  # Windows 0xC00000FD STATUS_STACK_OVERFLOW (signed)
    3221226505,   # Windows 0xC0000409 STATUS_STACK_BUFFER_OVERRUN (unsigned)
    -1073740791,  # Windows 0xC0000409 STATUS_STACK_BUFFER_OVERRUN (signed)
)


@dataclass(frozen=True)
class FailureRule:
    """适配器声明的单条失败匹配规则（正则模式与/或进程退出码）。"""

    rule_id: str
    category: FailureCategory
    patterns: tuple[re.Pattern[str], ...] = ()
    exit_codes: tuple[int, ...] = ()
    reason: str = ""


def failure_rule(
    rule_id: str,
    category: FailureCategory,
    *patterns: str | re.Pattern[str],
    exit_codes: tuple[int, ...] = (),
    reason: str = "",
) -> FailureRule:
    """编译并构造一条声明式 `FailureRule`。"""
    compiled: list[re.Pattern[str]] = []
    for pat in patterns:
        if isinstance(pat, re.Pattern):
            compiled.append(pat)
        elif isinstance(pat, str) and pat:
            compiled.append(re.compile(pat, re.I))
    return FailureRule(
        rule_id=str(rule_id),
        category=category,
        patterns=tuple(compiled),
        exit_codes=tuple(int(c) for c in exit_codes),
        reason=str(reason or ""),
    )


@dataclass(frozen=True)
class FailureClassification:
    """结构化 CLI 失败分类结果。"""

    category: FailureCategory
    retryable: bool
    reason: str = ""
    rule_id: str = ""
    engine_id: str = ""
    matched_text: str = ""

    def __post_init__(self) -> None:
        cat = self.category if isinstance(self.category, FailureCategory) else FailureCategory(str(self.category))
        object.__setattr__(self, "category", cat)
        # 安全护栏：不可重试类别（尤其是 unknown / auth_expired / quota / crash / version_unsupported）绝不允许标记为 retryable=True
        if not FAILURE_CATEGORY_RETRYABLE.get(cat, False):
            object.__setattr__(self, "retryable", False)
        else:
            object.__setattr__(self, "retryable", bool(self.retryable))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "failureCategory": self.category.value,
            "retryable": bool(self.retryable),
            "reason": self.reason,
        }
        if self.rule_id:
            out["ruleId"] = self.rule_id
        if self.engine_id:
            out["engineId"] = self.engine_id
        return out


COMMON_FAILURE_RULES: tuple[FailureRule, ...] = (
    failure_rule(
        "common_version_unsupported",
        FailureCategory.VERSION_UNSUPPORTED,
        r"\bunsupported\s+(?:cli\s+)?version\b",
        r"\bversion\s+(?:is\s+)?(?:too\s+old|unsupported|deprecated|incompatible|below\s+minimum)\b",
        r"\b(?:minimum|required)\s+(?:cli\s+)?version\b",
        r"\b(?:requires?|upgrade\s+to)\s+(?:cli\s+)?(?:version\s+)?v?\d+\.\d+",
        r"\bcli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
        r"\bplease\s+(?:upgrade|update)\s+(?:your\s+)?(?:\w+\s+)?cli\b",
        r"\b(?:unknown|unrecognized)\s+(?:option|flag)\s+['\"`]?--(?:output-format|include-partial-messages|approval-mode|permission-mode|reasoning-effort|strict-mcp-config|additional-mcp-config|prompt-file|skip-git-repo-check|variant|format)['\"`]?",
        reason="外部 CLI 版本过低或不兼容当前协议参数",
    ),
    failure_rule(
        "common_auth_expired",
        FailureCategory.AUTH_EXPIRED,
        r"(?:^|\b)http[/\s]*401\b",
        r"(?:^|\b)401\b.{0,48}(?:unauthorized|authentication|auth|token|expired|login|credential)",
        r"\b(?:status|code)\s*[:=]\s*401\b",
        r"\bunauthorized\b",
        r"\binvalid[\s_-]?api[\s_-]?key\b",
        r"\bauthentication\s+(?:failed|required|error|expired)\b",
        r"\bauthentication_error\b",
        r"\b(?:session|token|oauth|credential|login)s?\s+(?:has\s+|have\s+)?(?:expired|revoked|invalid)\b",
        r"\brefresh\s+token\s+(?:revoked|expired|invalid|reused)\b",
        r"\bnot\s+logged\s+in\b",
        r"\bunauthenticated\b",
        r"\bplease\s+(?:log\s*in|sign\s*in|authenticate|use\s+/login|run\s+[`'\"/]?\w*(?:\s+\w+)*\s+login)\b",
        r"\bapi_key_invalid\b",
        r"\bbad\s+credentials\b",
        r"尚未登录|登录态已过期|凭证已失效|重新授权|重新登录",
        r"(?:^|\b)(?:http[/\s]*)?403\b.{0,48}(?:forbidden|invalid|token|auth|login|credential|api[\s_-]?key)",
        reason="外部 CLI 认证已过期或未登录，需要重新登录授权",
    ),
    failure_rule(
        "common_quota_exhausted",
        FailureCategory.QUOTA,
        r"\bmonthly\s+spending\s+cap\b",
        r"\bspending\s+(?:cap|limit)\b",
        r"\binsufficient[\s_-]?quota\b",
        r"\bexceeded\s+your\s+current\s+quota\b",
        r"\bexceeded_current_quota\b",
        r"\bquota[\s_-]?(?:exceeded|exhausted|depleted|limit\s+reached)\b",
        r"\bcredit\s+balance\s+is\s+too\s+low\b",
        r"\b(?:out\s+of|no\s+remaining)\s+(?:credits?|quota)\b",
        r"\baccount\s+balance\s+is\s+insufficient\b",
        r"\bbilling\b",
        r"\b(?:usage|plan|subscription|monthly|weekly|daily|free\s+tier)\s+(?:quota|credit|spending)?\s*(?:limit|cap)\s*(?:reached|exceeded|exhausted)?\b",
        r"\busage[\s_-]?limit[\s_-]?reached\b",
        r"\bno\s+active\s+\w+\s+subscription\b",
        r"额度已用尽|配额已用尽|超出月度消费上限|余额不足",
        reason="账户额度或账单上限已耗尽（非瞬态限流）",
    ),
    failure_rule(
        "common_crash_signal_exit",
        FailureCategory.CRASH,
        exit_codes=CRASH_EXIT_CODES,
        reason="外部 CLI 进程因致命信号或崩溃退出码异常终止",
    ),
    failure_rule(
        "common_crash_text",
        FailureCategory.CRASH,
        r"\bsegmentation\s+fault\b",
        r"\bsegfault\b",
        r"\bsigsegv\b",
        r"\bsigabrt\b",
        r"\bsigbus\b",
        r"\bsigkill\b",
        r"\bcore\s+dumped\b",
        r"\baccess\s+violation\b",
        r"\b0xc0000005\b",
        r"\b0xc00000fd\b",
        r"\bstack\s+overflow\b",
        r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
        r"\bfatal\s+error:\s*(?:ineffective\s+mark-compacts|runtime:|all\s+goroutines|out\s+of\s+memory)",
        r"\bfatal\s+python\s+error\b",
        r"\bthread\s+'[^']+'\s+panicked\s+at\b",
        r"\bpanic:\s*runtime\s+error\b",
        r"\bbus\s+error\b",
        r"\babort\s+trap\b",
        r"\bmemory\s+allocation\s+of\s+\d+\s+bytes\s+failed\b",
        reason="外部 CLI 发生进程崩溃或内存耗尽（不可重试）",
    ),
    failure_rule(
        "common_permission_denied",
        FailureCategory.UNKNOWN,
        r"\bpermission\s+denied\b",
        r"\bdenied_actions\b",
        r"被拒绝执行动作",
        r"headless\s+run\s+cannot\s+ask\s+for\s+approval",
        r"permission(?:\s+to\s+use\s+\S+)?\s+was\s+denied\s+in\s+non-interactive\s+mode",
        reason="外部 CLI 因权限策略拒绝执行动作（不可重试）",
    ),
    failure_rule(
        "common_rate_limit",
        FailureCategory.RATE_LIMIT,
        r"(?:^|\b)(?:http[/\s]*)?429\b",
        r"\btoo\s+many\s+requests\b",
        r"\brate[\s_-]?limit(?:ed|s|[\s_-]?error|[\s_-]?exceeded|[\s_-]?reached)?\b",
        r"\brequests?\s+per\s+min(?:ute)?\b",
        r"\btokens?\s+per\s+min(?:ute)?\b",
        r"\b(?:rpm|tpm)\s+limit\b",
        r"\bretry[\s_-]?after\b",
        r"\bthrottl(?:ed|ing)\b",
        r"\bresource[\s_-]?exhausted\b",
        r"请求过于频繁|触发限流",
        reason="上游触发速率限制（429 / rate limit）",
    ),
    failure_rule(
        "common_transient_network_or_5xx",
        FailureCategory.TRANSIENT,
        r"(?:^|\b)(?:http[/\s]*)?503\b",
        r"(?:^|\b)(?:http[/\s]*)?502\b",
        r"(?:^|\b)(?:http[/\s]*)?504\b",
        r"(?:^|\b)(?:http[/\s]*)?529\b",
        r"(?:^|\b)http[/\s]*500\b",
        r"\bstatus(?:\s*code)?\s*[:=]\s*500\b",
        r"\b500\s+(?:internal|server|error|upstream)\b",
        r"\binternal\s+server\s+error\b",
        r"\bservice\s+(?:temporarily\s+)?unavailable\b",
        r"\b(?:server|upstream|backend|api|endpoint|capacity)\s+(?:is\s+)?(?:temporarily\s+)?unavailable\b",
        r"\btemporarily\s+unavailable\b",
        r"\b(?:status|code)\s*[:=]\s*unavailable\b",
        r"\bno\s+capacity\b",
        r"\boverloaded(?:_error)?\b",
        r"\bbad\s+gateway\b",
        r"\bgateway\s+timeout\b",
        r"\bconnection\s+(?:reset|aborted|refused|closed)\b",
        r"\bconnectionreseterror\b",
        r"\bremote\s+end\s+closed\b",
        r"\bbroken\s+pipe\b",
        r"\bstream\s+(?:interrupted|disconnected|closed)\b",
        r"\beconnreset\b",
        r"\beconnrefused\b",
        r"\betimedout\b",
        r"\bepipe\b",
        r"\bsocket\s+hang\s+up\b",
        r"\bunexpected\s+eof\b",
        r"\beof\s+(?:occurred|error|while\s+reading|on\s+stream|from\s+upstream)\b",
        r"(?:^|\n)\s*(?:error\s*:\s*)?eof\s*(?:\n|$)",
        r"\b(?:read|stream|socket|connection|pipe)\b.{0,24}\beof\b",
        r"\btimed\s+out\b",
        r"\bfetch\s+failed\b",
        r"\btls\s+handshake\s+timeout\b",
        r"\bupstream\s+connect\s+error\b",
        reason="上游服务瞬态波动或网络连接中断",
    ),
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SEMVER_3_RE = re.compile(r"(?<![\w.])v?(\d+)\.(\d+)\.(\d+)(?:[-+][^\s,;)]+)?(?![\w.])", re.I)
_SEMVER_2_RE = re.compile(r"(?<![\w.])v?(\d+)\.(\d+)(?:[-+][^\s,;)]+)?(?![\w.])", re.I)
_RUNTIME_BANNER_PREFIX_RE = re.compile(r"^\s*(?:node|nodejs|npm|pnpm|python|v8|bun|deno)\b", re.I)


def parse_cli_version(output: str) -> tuple[int, ...] | None:
    """从外部 CLI `--version` 输出中提取语义化版本元组（如 `(1, 4, 2)`）；无法解析时返回 `None`。"""
    cleaned = _ANSI_ESCAPE_RE.sub("", str(output or "")).strip()
    if not cleaned:
        return None
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return None
    primary = [ln for ln in lines if not _RUNTIME_BANNER_PREFIX_RE.match(ln)]
    ordered = primary + [ln for ln in lines if ln not in primary]
    for ln in ordered:
        m3 = _SEMVER_3_RE.search(ln)
        if m3:
            return (int(m3.group(1)), int(m3.group(2)), int(m3.group(3)))
    for ln in ordered:
        m2 = _SEMVER_2_RE.search(ln)
        if m2:
            return (int(m2.group(1)), int(m2.group(2)), 0)
    return None


def compare_cli_versions(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """比较两个版本元组，返回 -1 / 0 / 1（短元组右侧补 0）。"""
    width = max(len(a), len(b))
    pa = tuple(int(x) for x in a) + (0,) * (width - len(a))
    pb = tuple(int(x) for x in b) + (0,) * (width - len(b))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def format_cli_version(ver: tuple[int, ...] | None) -> str:
    if not ver:
        return ""
    return ".".join(str(int(x)) for x in ver)


def _extract_json_error_strings(obj: dict[str, Any]) -> list[str]:
    """仅从结构化错误 JSON 帧中抽取报错文本，严禁把正常 assistant 正文混入失败分类语料。"""
    out: list[str] = []
    etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
    subtype = str(obj.get("subtype") or "").strip().lower()
    status = str(obj.get("status") or "").strip().lower()
    data = obj.get("data") if isinstance(obj.get("data"), dict) else None
    res = obj.get("result") if isinstance(obj.get("result"), dict) else None

    def _push(val: Any) -> None:
        if val is None or val is False:
            return
        if isinstance(val, str):
            s = val.strip()
            if s:
                out.append(s)
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            out.append(str(val))
        elif isinstance(val, dict):
            for k in ("status", "code", "error_code", "type", "category", "error_subcategory", "error", "message", "details", "reason"):
                if k in val and val[k] not in (None, "", False):
                    _push(val[k])
        elif isinstance(val, list):
            for item in val[:20]:
                _push(item)

    res_status = str(res.get("status") or "").strip().upper() if res else ""
    is_err_frame = (
        etype in {"error", "turn.failed"}
        or bool(obj.get("is_error"))
        or bool(obj.get("error"))
        or subtype.startswith("error")
        or status in {"error", "failed"}
        or (isinstance(obj.get("errors"), list) and bool(obj["errors"]))
        or (isinstance(obj.get("errors_info"), list) and bool(obj["errors_info"]))
        or (data is not None and bool(data.get("is_error") or data.get("error")))
        or (res is not None and bool(res.get("error") or res.get("denied_actions") or (res_status and res_status not in {"SUCCESS", "OK"})))
    )
    if not is_err_frame:
        return out

    for k in ("error", "errors", "errors_info", "message", "code", "error_code"):
        if k in obj and obj[k]:
            _push(obj[k])
    if obj.get("is_error") and isinstance(obj.get("result"), str) and obj["result"].strip():
        _push(obj["result"])
    if data is not None:
        for k in ("error", "message", "code", "error_code"):
            if k in data and data[k]:
                _push(data[k])
    if res is not None:
        if res.get("error"):
            _push(res["error"])
        if res_status and res_status not in {"SUCCESS", "OK"}:
            _push(res_status)
        if res.get("denied_actions"):
            out.append("denied_actions")
            _push(res["denied_actions"])
    return out


def _extract_failure_corpus(
    *,
    stdout: str = "",
    stderr: str = "",
    events: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    extra_fragments: list[str] | tuple[str, ...] = (),
) -> str:
    """从 stderr、错误 IR 事件与错误 JSON 帧中汇总纯净失败语料，隔离正常助手回复文本。"""
    parts: list[str] = []
    if stderr and str(stderr).strip():
        parts.append(str(stderr).strip())

    has_normal_message = False
    if events:
        for ev in events:
            if not isinstance(ev, dict):
                continue
            et = str(ev.get("type") or "").strip().lower()
            if et == "attention":
                lvl = str(ev.get("level") or "error").strip().lower()
                if lvl in {"error", "warning"}:
                    txt = str(ev.get("text") or "").strip()
                    if txt:
                        parts.append(txt)
            elif et == "message" and str(ev.get("text") or "").strip():
                has_normal_message = True

    if stdout and str(stdout).strip():
        non_json_lines: list[str] = []
        for raw in str(stdout).splitlines():
            s = raw.strip()
            if not s:
                continue
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                except ValueError:
                    non_json_lines.append(s)
                    continue
                if isinstance(obj, dict):
                    parts.extend(_extract_json_error_strings(obj))
            else:
                non_json_lines.append(s)
        if non_json_lines and not has_normal_message:
            parts.extend(non_json_lines)

    for frag in extra_fragments:
        fs = str(frag or "").strip()
        if fs:
            parts.append(fs)

    if not parts and events:
        for ev in events:
            if isinstance(ev, dict) and ev.get("type") == "step" and ev.get("ok") is False:
                det = str(ev.get("detail") or "").strip()
                if det:
                    parts.append(det)

    return "\n".join(parts)


@dataclass(frozen=True)
class EngineCapabilities:
    """Declarative cross-engine capability descriptor eliminating hardcoded engine-ID branches."""

    protocol: str = "cli_oneshot"  # "acp" | "stream_json" | "codex_exec" | "cli_oneshot"
    supports_acp: bool = False
    acp_fallback_to_legacy: bool = True
    supports_acp_approval_turn: bool = False
    acp_turn_permission_modes: tuple[str, ...] = ()
    warm_pool_kind: str = "none"  # "acp" | "stream_json" | "codex" | "none"
    warm_pool_env_prefix: str = ""
    warm_pool_loader: str = ""
    warm_pool_mcp_fingerprint: bool = False
    warm_pool_refresh_mcp_token: bool = False
    supports_quota_probe: bool = False
    supports_account_switch: bool = False
    prompt_delivery_style: str = "generic"  # "acp" | "stream_json" | "codex" | "copilot" | "grok" | "generic"
    terminal_event_style: str = "generic_result"
    default_reasoning_models: tuple[str, ...] = ()
    check_auth_error_on_stream_line: bool = False
    has_session_mcp_overlay: bool = False
    requires_cwd_probe_refresh: bool = False
    supports_permission_mode_sync: bool = False
    fast_session_count_mode: str = "list"  # "list" | "skip" | "custom"
    refresh_auth_on_cache_hit: bool = False


class CliEngineAdapter:
    """所有外部 CLI 引擎的统一薄适配器基类。"""

    engine_id: str = "custom"
    ALIASES: tuple[str, ...] = ()
    capabilities: EngineCapabilities = EngineCapabilities()
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 1, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = ()

    @classmethod
    def parse_cli_version(cls, output: str) -> tuple[int, ...] | None:
        return parse_cli_version(output)

    def _extra_failure_fragments(
        self,
        *,
        exit_code: int | None,
        stdout: str,
        stderr: str,
        events: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    ) -> list[str]:
        return []

    def classify_failure(
        self,
        exit_code: int | None,
        stdout: str = "",
        stderr: str = "",
        events: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    ) -> FailureClassification:
        """按适配器声明式规则 + 公共规范规则对一次 CLI 失败做确定性分类；未知格式一律归为 `unknown (retryable=False)`。"""
        extra = self._extra_failure_fragments(exit_code=exit_code, stdout=stdout, stderr=stderr, events=events)
        corpus = _extract_failure_corpus(stdout=stdout, stderr=stderr, events=events, extra_fragments=extra)
        all_rules = (*self.FAILURE_RULES, *COMMON_FAILURE_RULES)
        for cat in _CATEGORY_EVAL_ORDER:
            for rule in all_rules:
                if rule.category != cat:
                    continue
                if exit_code is not None and rule.exit_codes:
                    try:
                        if int(exit_code) in rule.exit_codes:
                            return FailureClassification(
                                category=cat,
                                retryable=FAILURE_CATEGORY_RETRYABLE[cat],
                                reason=rule.reason or f"{cat.value} (exit={exit_code})",
                                rule_id=rule.rule_id,
                                engine_id=self.engine_id,
                                matched_text=f"exit_code={exit_code}",
                            )
                    except (TypeError, ValueError):
                        pass
                if corpus and rule.patterns:
                    for pat in rule.patterns:
                        m = pat.search(corpus)
                        if m:
                            return FailureClassification(
                                category=cat,
                                retryable=FAILURE_CATEGORY_RETRYABLE[cat],
                                reason=rule.reason or f"{cat.value}: {m.group(0)[:80]}",
                                rule_id=rule.rule_id,
                                engine_id=self.engine_id,
                                matched_text=m.group(0)[:120],
                            )
        return FailureClassification(
            category=FailureCategory.UNKNOWN,
            retryable=False,
            reason="未识别的外部 CLI 错误格式",
            rule_id="unmatched_unknown",
            engine_id=self.engine_id,
            matched_text="",
        )

    def build_command(
        self,
        exe_path: str,
        *,
        prompt: str,
        cwd: str,
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        resume_session_id: str = "",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
        temp_files: list[Path] | None = None,
        cleanup_hooks: list[Callable[[], None]] | None = None,
        extra_read_dirs: list[str] | None = None,
    ) -> tuple[list[str], str | None]:
        """返回 (argv, 可选通过 stdin 写入的 prompt 文本)。"""
        raise NotImplementedError

    def turn_env(
        self,
        *,
        cwd: str = "",
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """返回本轮 CLI 子进程所需的额外环境变量（例如 Kimi 思考强度或 OpenCode 内联配置）。"""
        return {}

    def parse_line(self, raw_line: str) -> list[dict[str, Any]]:
        """把单行 stdout 翻译成 0..N 条 6 原语 IR 事件；未知结构无损落入 raw 步骤。"""
        line = str(raw_line or "").strip()
        if not line:
            return []
        try:
            obj = json.loads(line)
        except ValueError:
            return [ir_message(line + "\n", delta=True)]
        if not isinstance(obj, dict):
            return [ir_step("外部引擎输出", kind="raw", detail=str(obj)[:600])]
        return self._parse_json(obj)

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        return [ir_step("外部事件", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:600])]

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        return [exe_path]

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        return None

    def query_quota(self, exe_path: str) -> dict[str, Any]:
        return {"available": False, "source": "none", "note": "该 CLI 暂未提供公开 JSON 余量查询接口"}

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        return [dict(m) for m in _DEFAULT_MODELS.get(self.engine_id, [])]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        """返回 (模型上下文窗口 token 数, 来源标记)；未知时返回 (0, 'unknown')。"""
        return 0, "unknown"

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        return []

    def read_local_session_preview(self, session_id: str, *, limit: int = 24) -> dict[str, Any]:
        return {"ok": False, "error": "该引擎暂不支持读取本机会话预览"}

    def normalize_model(self, model: str, exe_path: str = "") -> str:
        eff = str(model or "").strip()
        if eff and eff in self.capabilities.default_reasoning_models:
            avail_ids = {m["id"] for m in self.list_models(exe_path) if m.get("id")}
            if avail_ids and eff not in avail_ids:
                return ""
        return eff

    def is_warm_pool_enabled(self) -> bool:
        caps = self.capabilities
        if caps.warm_pool_kind == "none" or os.environ.get("MODOT_CLI_WARM_DISABLED") == "1":
            return False
        prefix = caps.warm_pool_env_prefix
        if prefix and (os.environ.get(f"{prefix}_DISABLED") == "1" or os.environ.get(prefix, "1") == "0"):
            return False
        return True

    def should_use_acp_turn(self, *, permission_mode: str = "workspace", conversation_id: str = "", run_id: str = "") -> bool:
        return False

    def is_auth_error_text(self, text: str, errors_info: Any = None) -> bool:
        return False

    def format_auth_failure_message(self, err_msg: str, errors_info: Any = None) -> str | None:
        return None

    def record_auth_failure(self, err_msg: str) -> None:
        return None

    def clear_auth_failure(self) -> None:
        return None

    def on_turn_failure(self, err_msg: str) -> bool:
        if self.capabilities.check_auth_error_on_stream_line and self.is_auth_error_text(err_msg):
            self.record_auth_failure(err_msg)
            return True
        return False

    def on_turn_success(self) -> None:
        if self.capabilities.check_auth_error_on_stream_line:
            self.clear_auth_failure()

    def on_auth_launch(self, action: str) -> None:
        if self.capabilities.check_auth_error_on_stream_line:
            self.clear_auth_failure()

    def auth_launch_banner(self, action: str) -> list[str]:
        return []

    def auth_launch_notice(self, action: str) -> str:
        return f"已在独立终端窗口拉起 {self.engine_id} 官方 {action} 流程，请在浏览器/终端完成官方认证后回到 Modot。"

    def runtime_context_notes(self, *, is_supervised_child: bool = False, cwd: str = "") -> list[str]:
        return []

    def fast_local_sessions_count(self, exe_path: str = "", *, limit: int = 50) -> int:
        if self.capabilities.fast_session_count_mode == "skip":
            return 0
        return len(self.list_local_sessions(limit=limit, exe_path=exe_path))

    def prepare_workspace_mcp(
        self,
        cwd: str | Path,
        mcp_bridge_cmd: list[str] | None,
        mcp_bridge_env: dict[str, str] | None = None,
    ) -> Callable[[], None] | None:
        return None

    def parse_terminal_event(self, obj: dict[str, Any]) -> tuple[bool, bool]:
        ev = str(obj.get("event") or obj.get("type") or "").strip().lower()
        style = self.capabilities.terminal_event_style
        if style == "nested_status_result":
            if ev == "result":
                inner = obj.get("result") if isinstance(obj.get("result"), dict) else obj
                st = str(inner.get("status") or "").strip().upper()
                return True, bool(inner.get("error")) or (bool(st) and st != "SUCCESS")
            return False, False
        if style == "turn_lifecycle":
            return (True, False) if ev == "turn.completed" else ((True, True) if ev == "turn.failed" else (False, False))
        if style == "stream_json_result":
            if ev == "result":
                sub = str(obj.get("subtype") or "").strip().lower()
                st = str(obj.get("status") or "").strip().lower()
                return True, bool(obj.get("is_error") or obj.get("error")) or sub.startswith("error") or st == "error"
            return False, False
        if style == "data_envelope_result":
            if ev in {"result", "session.idle", "turn.completed"}:
                data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
                return True, bool(data.get("is_error") or data.get("error"))
            return False, False
        if style == "end_or_result":
            return (True, bool(obj.get("is_error") or obj.get("error"))) if ev in {"end", "result"} else (False, False)
        return (True, bool(obj.get("is_error") or obj.get("error"))) if ev == "result" else (False, False)
