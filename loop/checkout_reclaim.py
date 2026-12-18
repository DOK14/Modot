"""Retire delivered automatic checkouts. Keep the branch and conversation history."""

from contextlib import ExitStack
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import threading

from . import operations, projects, workbench as W
from .conversation_worktrees import contains
from .filelock import FileLock


log = logging.getLogger(__name__)
_wake = threading.Event()


def _bindings(data):
    for thread in data["threads"].values():
        for origin, binding in projects.checkout_bindings(thread):
            parked = binding["id"] in thread.get("parkedWorktrees", {}).get(origin, {})
            yield thread, origin, binding, parked


def _delivered(workspace, binding):
    # An inherited tip can enter the base branch before this task has done any work.
    state = W.git_head(workspace)
    tip = state.get("head")
    return (tip and tip != binding.get("startCommit", binding["baseCommit"])
            and state["branch"] == binding["branch"]
            and contains(workspace, "refs/heads/" + binding["baseBranch"], tip))


def _clean(workspace):
    # Git can silently discard ignored files even without --force.
    status = W.safe_git(workspace, ["--no-optional-locks", "status", "--porcelain", "-z", "--ignored=matching",
                                   "--untracked-files=normal", "--ignore-submodules=none"])
    return not status.stdout


def _in_use(thread, workspace, directory, sv):
    from . import check_sessions, project_processes, project_task_view, subtasks

    owner = thread["id"]
    state = W.RT.status(directory)
    if (thread.get("activeDelegation") or thread.get("deletionPending")
            or state["active"] or state.get("pendingApproval") or W.pending_approval(directory)
            or any(not W.read(item, {}).get("cancelled") for item in operations.waiting_inputs(directory))):
        return True
    subtasks.ensure_send(owner)
    path = Path(workspace["path"])
    if any(job.checkout == path for job in project_processes.owned_jobs()):
        return True
    if any(job.context["sessionId"] == owner for job in check_sessions.owned_jobs(include_finalizing=True)):
        return True
    # Parked drafts live outside the checkout, so Git cannot see these modifications.
    if any(view.project == path and view.record["phase"] in ("open", "publishing")
           for view in project_task_view.recorded(owner)):
        return True
    W.guard_workspace_writer(path, sv)
    return False


def _referenced(data, binding):
    path, wid = Path(binding["path"]), binding["workspaceId"]
    if any(thread.get("workspaceId") == wid for thread in data["threads"].values()):
        return True
    if any(Path(item.get("path", "")).is_relative_to(path)
           for project in data.get("projects", {}).values() if not project.get("removed")
           for item in project.get("resources", {}).values() if item.get("path")):
        return True
    return sum(other.get("workspaceId") == wid for _, _, other, _ in _bindings(data)) > 1


def _forget(data, owner, origin, binding, parked):
    thread = data["threads"][owner]
    # 留下核对原始回执用的身份，不保留可被重新选中或执行命令的目录。
    thread.setdefault("reclaimedCheckouts", {})[binding["id"]] = dict(
        projectId=binding["projectId"], origin=origin, name=binding["name"],
        sourceVersion=W.digest(binding["sourcePath"].encode()), pathVersion=W.digest(binding["path"].encode()))
    if parked:
        entries = thread["parkedWorktrees"][origin]
        entries.pop(binding["id"])
        if not entries:
            thread["parkedWorktrees"].pop(origin)
    else:
        thread["codeWorktrees"].pop(origin)
        if binding.get("active") and (data.get("projects", {}).get(binding["projectId"]) or {}).get("folderResourceId") == origin:
            thread["worktreeMode"] = "auto"
    if (thread.get("workroomLocation") or {}).get("resourceId") == binding["id"]:
        thread.pop("workroomLocation")
    data["workspaces"].pop(binding["workspaceId"])


def _retire(sv, owner, origin, binding, parked):
    from . import session_folders
    from .managed_checkouts import checkout_root, source_lock

    path = Path(binding["path"])
    directory = sv._resolve_sid(owner)
    root_base = checkout_root()
    owner_thread = W.registry().get("threads", {}).get(owner)
    if (not directory
            or not session_folders.is_managed_worktree_path(path, checkout_base=root_base, thread=owner_thread)
            or path.resolve() != path or not (path / ".git").is_file()):
        return False
    workspace = W.workspace(binding["workspaceId"])
    if workspace["kind"] != "worktree" or workspace["path"] != str(path):
        return False
    source = W.workspace(workspace["parent"])
    if (source["path"] != binding["sourcePath"] or not _delivered(workspace, binding)
            or not _clean(workspace)):
        return False

    # Never wait for a launch, switch or write. They take precedence over reclamation.
    with ExitStack() as locks:
        for target in (source, workspace):
            locks.enter_context(source_lock(target["path"], timeout=0))
        locks.enter_context(FileLock(W.writer_lock_path(path), timeout=0))
        locks.enter_context(FileLock(directory / "launch.lock", timeout=0))
        data = W.registry()
        thread = data["threads"][owner]
        current = (thread.get("parkedWorktrees", {}).get(origin, {}).get(binding["id"])
                   if parked else thread.get("codeWorktrees", {}).get(origin))
        if (current != binding or _referenced(data, binding) or _in_use(thread, workspace, directory, sv)
                or not _delivered(workspace, binding) or not _clean(workspace)):
            return False
        W.safe_git(source, ["worktree", "remove", "--", str(path)])
        session_folders.prune_empty_worktree_ancestors(path, stop_at=root_base)
        W.change_registry(lambda latest: _forget(latest, owner, origin, binding, parked))
        session_folders.refresh_indexes(base=root_base, project_id=binding.get("projectId"))
        return True


def sweep(sv):
    """Return only the binding IDs whose checkout directories were removed."""
    removed = []
    for thread, origin, binding, parked in _bindings(W.registry()):
        if not binding.get("automatic"):
            continue
        try:
            if _retire(sv, thread["id"], origin, binding, parked):
                removed.append(binding["id"])
        except (W.Problem, OSError, KeyError, sqlite3.Error, subprocess.SubprocessError):
            log.debug("Checkout still busy or unavailable: %s", binding.get("id"), exc_info=True)
    return removed


def request_sweep():
    """Coalesce merge notifications without delaying the handoff response."""
    _wake.set()


def start(sv):
    """Check local handoffs when notified and external Git merges on a quiet timer."""
    def run():
        while True:
            _wake.wait(300)
            _wake.clear()
            try:
                sweep(sv)
            except (W.Problem, OSError):
                log.warning("Worktree registry unavailable, will retry.", exc_info=True)

    threading.Thread(target=run, name="checkout-reclaim", daemon=True).start()
