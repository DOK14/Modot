"""Modular external CLI engines package (ACP thin base + 12 per-engine thin adapters + MCP bridge)."""
from .acp_base import AcpStdioClient, acp_list_sessions, normalize_acp_cwd, translate_acp_notification
from .agy import AgyAdapter, prepare_workspace_json_overlay
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .common import (
    COMMON_FAILURE_RULES, CliEngineAdapter, ENGINE_IDS, FAILURE_CATEGORIES,
    FAILURE_CATEGORY_RETRYABLE, FailureCategory, FailureClassification,
    FailureRule, parse_cli_version,
)
from .copilot import CopilotAdapter
from .cursor import CursorAdapter
from .gemini import GeminiAdapter
from .grok import GrokAdapter
from .kimi import KimiAdapter
from .opencode import OpenCodeAdapter
from .qoder import QoderAdapter
from .qwen import QwenAdapter
from .workbuddy import WorkBuddyAdapter

__all__ = [
    "AcpStdioClient", "acp_list_sessions", "normalize_acp_cwd", "translate_acp_notification",
    "AgyAdapter", "ClaudeAdapter", "CodexAdapter", "CopilotAdapter", "CursorAdapter",
    "GeminiAdapter", "GrokAdapter", "KimiAdapter", "OpenCodeAdapter", "QoderAdapter",
    "QwenAdapter", "WorkBuddyAdapter", "CliEngineAdapter", "ENGINE_IDS",
    "FailureCategory", "FAILURE_CATEGORIES", "FAILURE_CATEGORY_RETRYABLE",
    "FailureRule", "FailureClassification", "COMMON_FAILURE_RULES",
    "parse_cli_version", "prepare_workspace_json_overlay",
]
