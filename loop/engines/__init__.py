"""Modular external CLI engines package (ACP thin base + per-engine thin adapters + MCP bridge)."""
from .acp_base import AcpStdioClient, acp_list_sessions, normalize_acp_cwd, translate_acp_notification
from .agy import AgyAdapter
from .codex import CodexAdapter
from .common import CliEngineAdapter, ENGINE_IDS
from .grok import GrokAdapter
from .workbuddy import WorkBuddyAdapter

__all__ = [
    "AcpStdioClient", "acp_list_sessions", "normalize_acp_cwd", "translate_acp_notification",
    "AgyAdapter", "CodexAdapter", "CliEngineAdapter", "ENGINE_IDS", "GrokAdapter", "WorkBuddyAdapter",
]
