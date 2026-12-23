#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""工具层兼容门面 —— 把本地能力包成模型能调的工具（具体实现已按职责拆入 `loop/tool_impl/`）。"""
from __future__ import annotations

from .tool_impl.core import (
    Registry, STOP, Tool, ZONES, _BUSY, _CALL_CONTEXT, _DANGEROUS, _LKS,
    _READ_STATE, _STOP_TLS, _bytes_in, _ledger, _read_normalized, _sha_of,
    _udiff, _write_normalized, clear_stop, current_call, current_stop,
    reset_call, reset_read_state, set_call, set_stop, SET, tool_python,
)
from .tool_impl.describe import (
    _SAFE_SHELL_FLAGS, _SAFE_SUBTOKEN_RE, _SENSITIVE_SUBTOKEN_RE,
    _SHELL_SUBCOMMAND_PROGRAMS, _describe_shell_argv, describe,
)
from .tool_impl.shell_exec import (
    IDLE_TIMEOUT, _EXEC_PRE, _OUT_SOFT, _UNIX_TOOL_CACHE, _WIN_SHADOW,
    _exec_prefix, _is_unix_tool, _kill_tree, _mk_run_script, _run_check,
    _run_check_inner, _skills_list, _skills_load, _tail_keep, _unbuffered,
    _win_shadow_hint, exec_readonly, recheck_argv,
)
from .tool_impl.fs_ops import (
    _abs, _closest_block, _code_outline, _code_reindex, _code_search,
    _cross_block, _cross_check, _cross_cmd_check, _edit_file, _list_dir,
    _note_claim, _protected, _read_file, _read_image, _resign_if_allowed,
    _share_keys, _strip_stage, _write_file,
)
from .tool_impl.memory_subagents import (
    ASK_OPT_LEN, ASK_OPT_MAX, ASK_OPT_MIN, _ask_human, _edit_memory,
    _mem_deny, _mem_tools, _propose_habit, _propose_rule, _recent_runs,
    _remember, _run_sub, normalize_options,
)
from .tool_impl.registrars import (
    _register_common_tools, _register_conversation_tools,
    _register_standalone_commands_and_skills,
    _register_standalone_mcp_tools,
    _register_standalone_memory_and_runs,
    _register_standalone_read_tools,
    _register_standalone_subagent_tool,
    _register_standalone_write_tools,
    default_registry, readonly_registry,
)
