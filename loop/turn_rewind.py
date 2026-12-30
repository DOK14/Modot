#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回合前轻量检查点、最后一条用户消息原地撤回、磁盘文件自动回滚、一键撤销撤回与外部 CLI 干净续接。"""

from __future__ import annotations

import os
import re
import sys
import threading

from . import event_index as EI
from . import operations as OPS
from . import workbench as W
from .filelock import FileLock, atomic_json, read_text
from .windows_paths import io_path, resolve_path


MAX_CHECKPOINTS = 5
MAX_BACKUPS = 3

GIT_MAX_FILE_BYTES = 20 * 1024 * 1024
GIT_MAX_TOTAL_BYTES = 200 * 1024 * 1024
STREAM_CHUNK_BYTES = 1024 * 1024

FS_MAX_FILE_BYTES = 5 * 1024 * 1024
FS_MAX_TOTAL_BYTES = 100 * 1024 * 1024
FS_MAX_FILES = 15000

STOP_WAIT_TIMEOUT_SEC = 6.0
STOP_POLL_INTERVAL_SEC = 0.08

_GIT_IGNORE_DIRS = frozenset({
    ".git",
    ".agents",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
    ".next",
    ".nuxt",
})

_FS_IGNORE_DIRS = _GIT_IGNORE_DIRS | frozenset({
    "dist",
    "build",
    "target",
    ".tox",
    ".eggs",
    ".gradle",
    ".idea",
    ".vs",
    "out",
    "coverage",
})

_EPHEMERAL_MCP_PATHS = frozenset({
    ".agents/mcp_config.json",
    ".mcp.json",
    ".cursor/mcp.json",
    ".gemini/settings.json",
    ".qwen/settings.json",
    ".qoder/mcp.json",
})

_RECORD_FILE_RE = re.compile(r"^会话记录(?: \((?:[2-9]|[1-9][0-9]+)\))?\.md$")
_TEMP_RECORD_RE = re.compile(r"^\.modot-record-[A-Za-z0-9_]+\.tmp$")
_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")

_PRELUDE_ACTS = frozenset({
    "run_config",
    "execution_config",
    "model",
    "model_switch",
    "prep",
    "context_preferences",
})

_IS_WINDOWS = os.name == "nt"
_CASE_INSENSITIVE_PATHS = _IS_WINDOWS or sys.platform == "darwin"
_CREATE_NO_WINDOW = 0x08000000 if _IS_WINDOWS else 0
_UMASK_LOCK = threading.Lock()

# Re-export modular implementation from loop.rewind.*
from .rewind.storage import (  # noqa: E402,F401
    _path_dedup_key,
    _rel_key,
    _default_posix_mode,
    _posix_mode_matches,
    _blobs_dir,
    _checkpoints_dir,
    _backups_dir,
    _rewind_history_path,
    _append_rewind_journal,
    _mark_rewind_journal_undone,
    _sha256_bytes,
    _atomic_write_bytes,
    _write_events_bytes_safe,
    _store_blob,
    _sha256_file_stream,
    _store_blob_from_file,
    _verify_blob_readable,
    _atomic_write_from_blob,
    _capture_path_state,
    _path_state_matches,
    _load_blob,
    _normalize_rel,
    _is_ephemeral_mcp_file,
    _should_ignore_rel,
    _is_link_or_junction,
    _safe_target_path,
    _prune_empty_parents,
    _git_run,
    _is_git_repo_root,
    _git_current_branch,
    _git_ls_tree_entry,
    _git_read_blob_worktree_bytes,
    _parse_git_status_z,
)
from .rewind.snapshots import (  # noqa: E402,F401
    resolve_turn_workspaces,
    _capture_git_workspace,
    _excluded_subdirs_for_fs,
    _walk_fs_files,
    _capture_fs_workspace,
    _collect_referenced_blobs,
    _gc_orphan_blobs,
    _prune_checkpoints,
    _prune_backups,
    capture_turn_checkpoint,
    load_turn_checkpoint,
    _display_rel,
    _is_ancestor_rel,
    _paths_conflict_hierarchy,
    _backup_disk_before_mutate,
    _backup_approved_version,
    _validate_backup_entry,
    _validate_and_prune_plan_backups,
    _attach_planned_post_rewind_states,
    _has_exact_disk_spelling,
    _same_volume_case_alias,
    _drop_duplicate_new_case_aliases,
    _case_aliases,
    _case_destination,
    _case_rename_only,
)
from .rewind.attribution import (  # noqa: E402,F401
    _ATTRIBUTION_WRITE_TOOLS,
    _ATTRIBUTION_DELETE_TOOLS,
    _ATTRIBUTION_RENAME_TOOLS,
    _ATTRIBUTION_SHELL_TOOLS,
    _TOOL_SINGLE_PATH_KEYS,
    _TOOL_OLD_PATH_KEYS,
    _TOOL_NEW_PATH_KEYS,
    _TOOL_LIST_KEYS,
    _TOOL_PATCH_PATH_RE,
    _normalize_tool_id,
    _resolve_rel_under_root,
    _extract_tool_event_paths,
    _collect_turn_tool_evidence,
    _thread_is_cli_bound,
    _build_workspace_attribution_context,
    _evaluate_path_attribution,
    _verified_before_differs,
    _use_verified_before_images,
)
from .rewind.rollback_plan import (  # noqa: E402,F401
    _ensure_blocking_parent_deletions,
    _plan_git_workspace_rollback,
    _plan_fs_workspace_rollback,
)
from .rewind.disk_rollback import (  # noqa: E402,F401
    _dir_has_unexpected_files,
    _execute_workspace_plan,
    _plan_workspaces_rollback,
    _execute_workspaces_rollback,
    _rollback_workspaces,
)
from .rewind.cli_cleanup import (  # noqa: E402,F401
    _scan_event_lines,
    _is_top_level_user,
    _locate_last_user_turn,
    _normalize_excluded_run_ids,
    extract_clean_turns_from_events,
    build_clean_cli_continuation_context,
    clear_cli_rewind_context_flag,
    _rebuild_session_from_events,
    _session_launch_lock,
    _assert_forks_allow_cut,
    _sync_downstream_fork_generations,
    _sync_conversation_record_safe,
    _assert_rewind_allowed,
    _is_run_active,
    _current_generation,
    _resolve_attachment_meta,
    _cancel_all_waiting_queued,
    _cancel_single_queued,
    _stop_running_for_rewind,
    _strip_cli_ext_sid_from_session,
    _refresh_thread_diff_summary,
)
from .rewind.rewind_flow import (  # noqa: E402,F401
    rewind_route,
    _rewind_last_turn,
)
from .rewind.undo_redo import (  # noqa: E402,F401
    _reconstruct_legacy_post_rewind_state,
    _entry_matches_pre_rollback_state,
    _read_undo_backups,
    _restore_undo_conversation,
    undo_route,
)
