"""Unified v0.3 graph sessions with 4D->1D scopes, Agent turn ledger, and symbol-level diffs."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
from subprocess import CalledProcessError
from tempfile import NamedTemporaryFile
from threading import Lock, RLock
from time import monotonic
from uuid import uuid4

from atlas_core.annotations import AnnotationStore, StructuralIndex, symbol_fingerprints_map
from atlas_core.boundaries import BoundaryError, is_excluded, is_link, open_source, project_root
from atlas_core.engine import Snapshot, _source_text, cache_directory, source_digest
from atlas_core.graph import build_annotation_plan, build_graph, module_paths_map, submodule_paths_map
from atlas_core.ts_extractor import TypeScriptExtractionError
from atlas_core.turns import (
    TurnLedger, baseline_is_current, merge_turn_bundle, repository_turns, resolve_repository_turn,
)

from . import ServiceError
from .antigravity_hook import persist_worktree_binding
from .catalog import GitWorktrees
from .git_cli import run_git
from .master_compare import comparison_diff, comparison_rows, master_snapshot


PAGE_SECTIONS = ("overview", "symbols", "fileSymbols", "timeline", "gitChanges", "source", "diff", "symbolDiff")
FIXED_RUN_ID = "atlas-project"
# ASCII JSON keeps each character <= 2 wire bytes, staying safely below Codex's 16 MiB line limit.
_PAGE_CHARS = 4 * 1024 * 1024
_VIEW_CACHE_VERSION = 4


def _section_json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


_NESTED_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "vendor",
    "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
})


def _norm_dir_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _discover_nested_repos(directory: Path, git, *, max_depth: int = 3, max_repos: int = 12) -> list[Path]:
    """Bounded, symlink-safe scan for nested Git repositories inside a parent workspace folder."""
    if not git:
        return []
    found: list[Path] = []
    seen: set[str] = set()
    queue: list[tuple[Path, int]] = [(directory, 0)]
    while queue and len(found) < max_repos:
        current, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name.casefold())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name.casefold() in _NESTED_SKIP_DIRS:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if not entry.is_dir(follow_symlinks=False) or is_link(info):
                    continue
            except OSError:
                continue
            child = Path(entry.path)
            if (child / ".git").exists():
                resolved = _try_checkout(git, child)
                if resolved is not None and resolved.is_relative_to(directory):
                    key = _norm_dir_key(resolved)
                    if key not in seen:
                        seen.add(key)
                        found.append(resolved)
                continue
            queue.append((child, depth + 1))
    return found


def _checkout(git, cwd):
    result = run_git(git, cwd, "rev-parse", "--show-toplevel", error_message="无法启动 Git 来读取当前工作树。")
    if result.returncode:
        raise ServiceError("请在使用 Git 工作树的聊天中打开 Atlas 图谱。")
    return project_root(result.stdout.decode("utf-8").rstrip("\r\n"))


def _try_checkout(git, cwd):
    if not git:
        return None
    try:
        return _checkout(git, cwd)
    except ServiceError:
        return None


def _git_changes(git, root):
    result = run_git(
        git, root, "status", "--porcelain=v1", "-z", "--untracked-files=all",
        error_message="无法启动 Git 来读取当前工作树。",
    )
    if result.returncode:
        raise ServiceError("Git 无法读取当前工作树的变更。")
    records = iter(result.stdout.decode("utf-8").split("\0"))
    changes = []
    for record in records:
        if not record:
            continue
        status, path = record[:2], record[3:]
        previous = next(records) if "R" in status or "C" in status else None
        if not is_excluded(path.removesuffix("/")):
            entry = {"path": path, "status": status}
            if previous and not is_excluded(previous.removesuffix("/")):
                entry["previousPath"] = previous
            changes.append(entry)
    return changes


def _git_blob_bytes(git, root, rev, path):
    if not git or not rev:
        return None
    result = run_git(git, root, "cat-file", "blob", f"{rev}:{path}", local_only=True)
    return result.stdout if result.returncode == 0 else None


def _disk_file_bytes(root, path, max_file_bytes, expected_sha=None):
    if is_excluded(path):
        return None
    try:
        with open_source(root, path) as handle:
            data = handle.read(max_file_bytes + 1)
    except (OSError, ValueError):
        return None
    if len(data) > max_file_bytes:
        return None
    if expected_sha and source_digest(data) != expected_sha:
        return None
    return data


def _graph_walk_filter(git, root, directory, *, respect_git_ignore, changes):
    prefix = directory.name if directory is not None and directory.parent == root else None
    if not respect_git_ignore and prefix is None:
        return None
    pathspec = ("--", f":(top,literal){prefix}") if not respect_git_ignore else ()
    result = run_git(git, root, "ls-files", "--cached", "-z", *pathspec, error_message="无法启动 Git。")
    if result.returncode:
        raise ServiceError("Git 无法读取图谱需要保留的已跟踪文件。")

    def normalized(path):
        return os.path.normcase(path).replace(os.sep, "/")

    prefix = normalized(prefix) if prefix is not None else None

    def skips_untracked(path):
        return prefix is not None and (path == prefix or path.startswith(prefix + "/"))

    paths = result.stdout.decode("utf-8").split("\0")
    if respect_git_ignore:
        paths.extend(
            row["path"].removesuffix("/") for row in changes
            if row["status"] == "??" and not skips_untracked(normalized(row["path"]))
        )
    kept = {normalized(path) for path in paths if path}
    parent_paths = {parent.as_posix() for path in kept for parent in PurePosixPath(path).parents}
    kept.update(parent_paths)

    def in_scope(path):
        path = normalized(path)
        return path in kept or (not respect_git_ignore and not skips_untracked(path))

    return in_scope


@dataclass
class GraphState:
    engine: object
    annotations: AnnotationStore
    turns: TurnLedger
    has_git: bool = False
    base: Snapshot | None = None
    head: Snapshot | None = None
    git_head: str | None = None
    active_scope: str = "working"
    active_base: Snapshot | None = None
    active_head: Snapshot | None = None
    active_turn_bundle: dict | None = None
    active_base_git_rev: str | None = None
    graph: dict | None = None
    git_changes: list = field(default_factory=list)
    revision: str = field(default_factory=lambda: uuid4().hex)
    sections: dict = field(default_factory=dict)
    comparison: dict | None = None
    listed_worktrees: Callable[[], list[dict]] | None = None
    repository_view_id: str | None = None
    annotations_sig: tuple[int, int] | None = None
    annotations_count: int = 0
    lock: RLock = field(default_factory=RLock)


class AtlasSessions:
    """Manage graph scanning, caching, annotations, Agent turn ledger, scopes, and diffs."""

    def __init__(
        self,
        make_engine,
        *,
        project=None,
        git=None,
        bindings=None,
        workspace_repositories=None,
        skip_untracked_under=None,
        respect_git_ignore_for=None,
        shared_projects=None,
        shared_host=None,
    ):
        self.make_engine = make_engine
        self.fixed_root = project_root(project) if project is not None else None
        self.worktree_mode = self.fixed_root is None
        self.git = git
        self.launch_directory = Path.cwd()
        self.bindings = bindings
        self._workspace_repositories: dict[str, tuple[Path, ...]] = {}
        for ws, repos in (workspace_repositories or {}).items():
            ws_path = Path(ws)
            if ws_path.is_absolute():
                self._workspace_repositories[_norm_dir_key(ws_path)] = tuple(Path(r) for r in repos)
        self.skip_untracked_under = skip_untracked_under
        self.respect_git_ignore_for = respect_git_ignore_for
        self.shared_projects = shared_projects
        self.shared_host = shared_host
        self.states: dict[str, GraphState] = {}
        self._scan_lock = Lock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="atlas-worktree")
        self._updates = {}
        self._jobs: dict[str, dict] = {}

    def close(self):
        self._worker.shutdown(cancel_futures=True)

    @staticmethod
    def _worktree_key(root):
        return "atlas-worktree-" + sha256(str(root).encode("utf-8")).hexdigest()

    def _source_scope(self, root):
        directory = self.skip_untracked_under
        skipped = directory.name if directory is not None and directory.parent == root else None
        return _section_json([root == self.respect_git_ignore_for, skipped])

    @staticmethod
    def _view_path(state):
        return cache_directory(state.engine.root, state.engine.cache_root) / "worktree-view-v3.json"

    def _create_state(self, root):
        engine = self.make_engine(root)
        has_git = bool(self.git and _try_checkout(self.git, root) == root)
        return GraphState(
            engine=engine,
            annotations=AnnotationStore(root, engine.cache_root),
            turns=TurnLedger(root, engine.cache_root),
            has_git=has_git,
        )

    def _publish_shared(self, state, annotations, signature):
        if self.shared_projects is None or not state.has_git:
            return {}
        root = state.engine.root
        branch = ""
        if state.has_git:
            result = run_git(self.git, root, "symbolic-ref", "--quiet", "--short", "HEAD")
            if result.returncode == 0:
                branch = result.stdout.decode("utf-8", errors="replace").strip()
        graph = (state.graph if state.active_scope == "working"
                 else build_graph(state.base, state.head, annotations=annotations))

        def publish(snapshot, annotation_signature):
            return self.shared_projects.publish(
                root, dict(snapshot, hasGit=state.has_git, gitChangeCount=len(state.git_changes)),
                host=self.shared_host, branch=branch, annotation_signature=annotation_signature,
            )

        try:
            project = publish(graph, signature)
            if project is None:
                latest, latest_signature = state.annotations.snapshot()
                graph = build_graph(state.base, state.head, annotations=latest)
                project = publish(graph, latest_signature)
            if project is None:
                return {"sharedNotice": "共享白话正在更新，可以稍后刷新图谱。"}
        except (OSError, ValueError) as error:
            return {"sharedNotice": f"共享图谱保存失败：{error}"}
        return {"sharedProject": project}

    def _shared_preview(self, root, run_id):
        if self.shared_projects is None:
            return None
        project = self.shared_projects.metadata(self.shared_projects.project_id(root))
        if project and project["available"]:
            return {"runId": run_id, "sharedPreview": project}
        return None

    def _most_recent_bound_child(self, parent: Path, candidates: list[Path] | None = None) -> Path | None:
        if self.bindings is None:
            return None
        cand_keys = {_norm_dir_key(p): p for p in candidates} if candidates is not None else None
        best: tuple[int, Path] | None = None
        for binding in self.bindings.glob("atlas-worktree-*.json"):
            try:
                raw_dir = json.loads(binding.read_text(encoding="utf-8")).get("directory")
                if not isinstance(raw_dir, str) or not raw_dir:
                    continue
                target = Path(raw_dir).resolve(strict=True)
                if not target.is_dir() or target == parent or not target.is_relative_to(parent):
                    continue
                key = _norm_dir_key(target)
                if cand_keys is not None and key not in cand_keys:
                    continue
                mtime = binding.stat().st_mtime_ns
                if best is None or mtime > best[0]:
                    best = (mtime, target)
            except (OSError, ValueError, TypeError):
                continue
        return best[1] if best is not None else None

    def _resolve_directory(self, directory: Path, *, explicit_subpath: str | None = None) -> Path:
        """Resolve a chat directory (Git repo, parent folder with child repos, or plain code folder)."""
        try:
            base_dir = project_root(directory)
        except BoundaryError as error:
            raise ServiceError("当前工作区目录不可访问。") from error

        # 1. Explicit child projectPath strictly confined inside the chat's workspace subtree.
        if explicit_subpath:
            raw_sub = Path(explicit_subpath)
            candidate = raw_sub if raw_sub.is_absolute() else (base_dir / raw_sub)
            try:
                resolved = project_root(candidate)
            except BoundaryError as error:
                raise ServiceError(f"指定的子目录不可访问：{explicit_subpath}") from error
            if not resolved.is_relative_to(base_dir):
                raise ServiceError("目标 projectPath 必须位于当前聊天的父工作区目录内。")
            git_root = _try_checkout(self.git, resolved)
            if git_root is not None and git_root.is_relative_to(base_dir):
                return git_root
            return resolved

        # 2. Directory itself is inside a Git checkout.
        direct = _try_checkout(self.git, base_dir)
        if direct is not None:
            return direct

        # 3. Parent directory with configured --workspace-repository mappings.
        configured = [
            _try_checkout(self.git, repo) or repo
            for repo in self._workspace_repositories.get(_norm_dir_key(base_dir), ())
            if repo.exists()
        ]
        valid_configured = []
        for repo in configured:
            try:
                valid_configured.append(project_root(repo))
            except BoundaryError:
                continue
        if valid_configured:
            remembered = self._most_recent_bound_child(base_dir, valid_configured)
            return remembered or valid_configured[0]

        # 4. Parent directory with a previously opened child checkout in host bindings.
        bound_child = self._most_recent_bound_child(base_dir)
        if bound_child is not None:
            return _try_checkout(self.git, bound_child) or bound_child

        # 5. Auto-discover nested Git repositories within depth <= 3 under the parent directory.
        nested = _discover_nested_repos(base_dir, self.git, max_depth=3)
        if len(nested) == 1:
            return nested[0]
        if len(nested) > 1:
            # Prefer a child repo that already has a saved Atlas view, otherwise prompt with relative paths.
            cached_nested = []
            if self.bindings is not None:
                cache_root = self.bindings.parent
                for repo in nested:
                    view_file = cache_directory(repo, cache_root) / "worktree-view-v3.json"
                    if view_file.exists():
                        try:
                            cached_nested.append((view_file.stat().st_mtime_ns, repo))
                        except OSError:
                            pass
            if cached_nested:
                return max(cached_nested, key=lambda item: item[0])[1]
            choices = ", ".join(str(p.relative_to(base_dir)).replace("\\", "/") for p in nested[:6])
            raise ServiceError(f"当前父目录下发现多个子仓库（{choices}），请传入 projectPath 指定要操作的子目录。")

        # 6. Plain non-Git project directory: allow scanning, annotating, and turn ledger without Git!
        return base_dir

    def _lookup(self, run_id, *, root=None, explicit_subpath=None):
        existing = self.states.get(run_id)
        if run_id.startswith("atlas-repo-turn-"):
            if existing is None:
                raise ServiceError("已切换历史轮次，请重新选择。")
            return existing
        if existing is not None and explicit_subpath is None:
            return existing
        if not self.worktree_mode:
            if run_id != FIXED_RUN_ID:
                raise ServiceError("未找到对应的项目图谱。")
            state = self._create_state(self.fixed_root)
            self.states[run_id] = state
            return state
        if self.bindings is not None:
            if not re.fullmatch(r"atlas-worktree-[0-9a-f]{64}", run_id):
                raise ServiceError("请在项目聊天中打开 Atlas，让宿主提供当前工作树。")
            try:
                binding = json.loads((self.bindings / (run_id + ".json")).read_text(encoding="utf-8"))
            except FileNotFoundError as error:
                raise ServiceError("请在项目聊天中打开 Atlas，让宿主提供当前工作树。") from error
            directory = Path(binding["directory"])
        else:
            directory = self.launch_directory
        if root is None:
            root = self._resolve_directory(directory, explicit_subpath=explicit_subpath)
        if self.bindings is None and explicit_subpath is None and run_id != self._worktree_key(root):
            raise ServiceError("此图谱属于另一棵工作树，请从原聊天打开。")
        target_run_id = run_id if explicit_subpath is None else self._worktree_key(root)
        existing = self.states.get(target_run_id)
        if existing is not None and Path(existing.engine.root) == root:
            return existing
        state = self._create_state(root)
        if self.bindings is not None and not directory.is_relative_to(root):
            # A workspace above the repository may expose just one checkout.
            # Only its host picker can tell us which siblings it also allows.
            state.listed_worktrees = lambda: []
        self.states[target_run_id] = state
        if target_run_id != run_id and explicit_subpath is None:
            self.states[run_id] = state
        return state

    def _resolve_active_run_id(self, run_id):
        if run_id is not None:
            return run_id
        if not self.worktree_mode:
            return FIXED_RUN_ID
        active = [key for key, item in self.states.items() if item.comparison is None and item.head is not None]
        if len(active) != 1:
            raise ServiceError("请传入要操作的图谱 runId（可先调用 atlas_show_graph 获取）。")
        return active[0]

    def opened_worktrees(self):
        """List saved worktree views that belong to recorded Antigravity host bindings."""
        if self.bindings is None:
            return []
        roots = {}
        for binding in sorted(self.bindings.glob("atlas-worktree-*.json")):
            if not re.fullmatch(r"atlas-worktree-[0-9a-f]{64}", binding.stem):
                continue
            try:
                directory = Path(json.loads(binding.read_text(encoding="utf-8"))["directory"])
                if not directory.is_absolute():
                    continue
                root = self._resolve_directory(directory)
            except (OSError, KeyError, TypeError, ValueError, ServiceError):
                continue
            roots.setdefault(root, set()).add(binding.stem)

        opened = []
        for root, tickets in roots.items():
            try:
                path = cache_directory(root, self.bindings.parent) / "worktree-view-v3.json"
                timestamp = path.stat().st_mtime_ns
                saved = json.loads(path.read_text(encoding="utf-8"))
                run_id = saved["runId"]
                if (saved.get("version") != _VIEW_CACHE_VERSION or run_id not in tickets
                        or saved.get("projectRoot") != str(root)
                        or saved.get("sourceScope") != self._source_scope(root)):
                    continue
                result = run_git(self.git, root, "symbolic-ref", "--quiet", "--short", "HEAD")
                branch = result.stdout.decode("utf-8").strip() if result.returncode == 0 else ""
                opened.append((timestamp, {"runId": run_id, "path": str(root), "projectName": root.name, "branch": branch}))
            except (OSError, KeyError, TypeError, ValueError):
                continue
        return [row for _, row in sorted(opened, key=lambda entry: (-entry[0], entry[1]["path"]))]

    def bind_worktree_list(self, run_id, listed_worktrees):
        # Async open can already be scanning under state.lock. The callback
        # is first needed when the picker subsequently requests its timeline.
        self.states[run_id].listed_worktrees = listed_worktrees

    def _repository_sources(self, state):
        if not self.worktree_mode or not state.has_git:
            return
        root = state.engine.root
        rows = (state.listed_worktrees() if state.listed_worktrees is not None
                else GitWorktrees(self.git).list(root, include_dates=False))
        if not any(Path(row["path"]) == root for row in rows):
            return
        for row in rows:
            path = Path(row["path"])
            if path == root:
                continue
            # GitWorktrees.id is the same canonical path hash used by cache_directory.
            # Don't create a cache just because Git listed an unused checkout.
            cache = state.engine.cache_root
            if not (cache / row["id"] / "turns" / "ledger.json").is_file():
                continue
            yield row["id"], TurnLedger(path, cache), row.get("branch") or ""

    def _repository_turn(self, run_id, state, scope_id):
        target = resolve_repository_turn(state.turns, self._repository_sources(state), scope_id)
        if target is None:
            raise ServiceError("所选工作树或历史轮次已不可用，请重新选择。")
        _, ledger, turn_id = target
        # Use the host's existing read-only comparison route. Neither checkout's
        # live GraphState, active scope, nor worktree binding is replaced.
        # read_graph has no revision argument. A late request for the previous
        # selection must never resolve to the newly selected checkout.
        view_id = "atlas-repo-turn-" + sha256(f"{run_id}\0{scope_id}".encode("utf-8")).hexdigest()
        view = self._create_state(ledger.root)
        view.comparison = {"kind": "repositoryTurn", "originalRunId": run_id, "scopeId": scope_id}
        self._apply_scope_locked(view_id, view, scope_id, turn_id=turn_id)
        if state.repository_view_id and state.repository_view_id != view_id:
            self.states.pop(state.repository_view_id, None)
        state.repository_view_id = view_id
        self.states[view_id] = view
        return view_id, view

    def _apply_scope_locked(self, run_id, state, scope_id, *, turn_id=None):
        """Resolve (active_base, active_head, turn_bundle) for any scope and rebuild state.graph."""
        if scope_id == "working":
            base, head, bundle, git_rev = state.base, state.head, None, state.git_head
        elif scope_id == "baseline":
            baseline = state.turns.get_baseline()
            if baseline is None:
                raise ServiceError("当前项目还没有封存基线。")
            reconstructed = state.turns.reconstruct_snapshot(
                state.engine, baseline["revision"], baseline["files"],
            )
            if reconstructed is None:
                raise ServiceError("已封存的基线快照不可用，请重新封存基线。")
            base, head, bundle, git_rev = reconstructed, state.head, None, None
        elif scope_id == "unrecorded":
            baseline = state.turns.get_baseline()
            latest = state.turns.latest_turn()
            if baseline_is_current(baseline, latest):
                reconstructed = state.turns.reconstruct_snapshot(
                    state.engine, baseline["revision"], baseline["files"],
                )
                if reconstructed is None:
                    raise ServiceError("已封存的基线快照不可用，已切回全部未提交改动。")
                base, head, bundle, git_rev = reconstructed, state.head, None, None
            elif latest is None:
                base, head, bundle, git_rev = state.base, state.head, None, state.git_head
            else:
                reconstructed = state.turns.reconstruct_snapshot(
                    state.engine, latest["headRevision"], latest["headFiles"],
                )
                if reconstructed is None:
                    raise ServiceError("上一轮快照不可用，已切回全部未提交改动。")
                base, head, bundle, git_rev = reconstructed, state.head, None, None
        elif scope_id == "master":
            if not state.has_git or not self.git:
                raise ServiceError("当前项目未启用 Git，无法与本地 master 比较。")
            master_oid, before = master_snapshot(self.git, state.engine)
            base, head, bundle, git_rev = before, state.head, None, master_oid
        elif turn_id is not None or scope_id.startswith("turn:"):
            turn = state.turns.get_turn(turn_id or scope_id[5:])
            if turn is None:
                raise ServiceError("找不到对应的历史轮次记录。")
            base = state.turns.reconstruct_snapshot(state.engine, turn["baseRevision"], turn["baseFiles"])
            head = state.turns.reconstruct_snapshot(state.engine, turn["headRevision"], turn["headFiles"])
            if base is None or head is None:
                raise ServiceError("该轮次的历史快照已失效。")
            topic, _ = state.turns.get_topic_turns(turn["topicId"])
            bundle = merge_turn_bundle(scope_id, [turn], topic_title=(topic or {}).get("title", ""))
            git_rev = None
        elif scope_id.startswith("topic:"):
            topic_id = scope_id[6:]
            topic, turns = state.turns.get_topic_turns(topic_id)
            if not turns:
                raise ServiceError("找不到对应的任务主题批次。")
            base = state.turns.reconstruct_snapshot(state.engine, turns[0]["baseRevision"], turns[0]["baseFiles"])
            head = state.turns.reconstruct_snapshot(state.engine, turns[-1]["headRevision"], turns[-1]["headFiles"])
            if base is None or head is None:
                raise ServiceError("该批次的历史快照已失效。")
            bundle = merge_turn_bundle(scope_id, turns, topic_title=(topic or {}).get("title", ""))
            git_rev = None
        elif scope_id.startswith("range:") and ".." in scope_id[6:]:
            left_id, right_id = scope_id[6:].split("..", 1)
            turns = state.turns.get_range_turns(left_id, right_id)
            if not turns:
                raise ServiceError("找不到对应的轮次区间。")
            base = state.turns.reconstruct_snapshot(state.engine, turns[0]["baseRevision"], turns[0]["baseFiles"])
            head = state.turns.reconstruct_snapshot(state.engine, turns[-1]["headRevision"], turns[-1]["headFiles"])
            if base is None or head is None:
                raise ServiceError("该区间的历史快照已失效。")
            bundle = merge_turn_bundle(scope_id, turns, topic_title=f"第 {turns[0]['seq']}~{turns[-1]['seq']} 轮")
            git_rev = None
        else:
            raise ServiceError(f"不支持的时间片范围：{scope_id}")

        ann = state.annotations.load()
        next_graph = build_graph(
            base, head, annotations=ann, turn_bundle=bundle, run_id=run_id,
        )
        state.active_scope = scope_id
        state.active_base = base
        state.active_head = head
        state.active_turn_bundle = bundle
        state.active_base_git_rev = git_rev
        state.graph = next_graph
        state.annotations_sig = state.annotations.disk_signature()
        state.annotations_count = state.annotations.count_entries(ann)
        state.revision = uuid4().hex
        state.sections.clear()

    def _restore_view(self, run_id, state):
        engine = state.engine
        source_scope = self._source_scope(engine.root)
        try:
            saved = json.loads(self._view_path(state).read_text(encoding="utf-8"))
            if (saved.get("version") != _VIEW_CACHE_VERSION or saved.get("sourceScope") != source_scope
                    or saved.get("runId") != run_id or saved.get("projectRoot") != str(engine.root)
                    or not isinstance(saved.get("gitChanges"), list)):
                return False
            head = engine.load_snapshot(saved.get("headRevision"))
            base = engine.load_snapshot(saved.get("baseRevision"))
            if head is None or base is None:
                return False
            git_head = saved.get("gitHead")
        except (OSError, KeyError, TypeError, ValueError):
            return False
        state.base = base
        state.head = head
        state.git_head = git_head
        state.git_changes = saved["gitChanges"]
        latest = state.turns.latest_turn()
        baseline = state.turns.get_baseline()
        if baseline_is_current(baseline, latest):
            default_scope = "baseline"
        elif latest is not None and latest["headRevision"] == head.revision:
            default_scope = f"turn:{latest['id']}"
        else:
            default_scope = "working"
        try:
            self._apply_scope_locked(run_id, state, default_scope)
        except ServiceError:
            self._apply_scope_locked(run_id, state, "working")
        return True

    def _save_view(self, run_id, state, source_scope):
        target = self._view_path(state)
        data = {
            "version": _VIEW_CACHE_VERSION,
            "sourceScope": source_scope,
            "runId": run_id,
            "projectRoot": str(state.engine.root),
            "gitHead": state.git_head,
            "baseRevision": state.base.revision,
            "headRevision": state.head.revision,
            "gitChanges": state.git_changes,
        }
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", dir=target.parent, encoding="utf-8", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _open_summary(run_id, state, *, cached=False):
        overview = state.graph["overview"]
        coverage = overview.get("annotationCoverage") or {}
        out = {
            "runId": run_id,
            "projectName": state.engine.root.name,
            "revision": state.revision,
            "activeScope": state.active_scope,
            "cached": cached,
            "summary": overview["summary"],
            "impact": overview["impact"],
            "modules": [{"id": m["id"], "name": m["name"], "fileCount": m["fileCount"]} for m in overview["modules"]],
            "annotationCoverage": coverage,
        }
        if coverage.get("unannotatedModules") or coverage.get("unannotatedRelations"):
            out["annotationHint"] = (
                "Some 4D modules or primary relations lack AI architectural descriptions. "
                "Write concise, beginner-friendly 4D module, 3D submodule, and 'A->B' relation notes via atlas_annotate "
                "in the user's conversation language (annotate 2D files / 1D symbols incrementally as you touch or inspect them)."
            )
        return out

    def _refresh(self, run_id, state, *, incremental=True, on_progress=None):
        with self._scan_lock, state.lock:
            return self._refresh_locked(run_id, state, incremental=incremental, on_progress=on_progress)

    def _refresh_locked(self, run_id, state, *, incremental, on_progress=None):
        engine = state.engine
        root = engine.root
        def report(stage, percent, label, detail=""):
            if on_progress is not None:
                on_progress(stage, percent, label, detail)
        try:
            report("git", 10, "读取工作区与 Git 状态…", root.name)
            if state.has_git:
                changes = _git_changes(self.git, root)
                head_proc = run_git(self.git, root, "rev-parse", "--verify", "--quiet", "HEAD",
                                    error_message="无法启动 Git 来读取当前工作树。")
                if head_proc.returncode not in (0, 1):
                    raise ServiceError("Git 无法读取当前工作树的 HEAD。")
                git_head = head_proc.stdout.decode("ascii").strip() if head_proc.returncode == 0 else None
                walk_filter = _graph_walk_filter(
                    self.git, root, self.skip_untracked_under,
                    respect_git_ignore=root == self.respect_git_ignore_for, changes=changes,
                )
            else:
                changes = []
                git_head = None
                walk_filter = None

            scope = self._source_scope(root) if incremental else None
            def scan_progress(stage, pct, detail):
                label = "解析 Python / TS 符号与调用图…" if stage == "parse" else "扫描工作树源码…"
                report(stage, pct, label, detail)
            head = (engine.scan_worktree(state.head, walk_filter=walk_filter, source_scope=scope, on_progress=scan_progress)
                    if scope is not None else engine.scan(walk_filter=walk_filter))
            annotations, annotation_signature = state.annotations.snapshot()
            same_snapshot = (
                state.graph is not None and state.head is not None
                and state.head.revision == head.revision and state.git_head == git_head
            )
            if same_snapshot:
                base = state.base
            else:
                base = state.base if state.git_head == git_head and state.base is not None else None
                if base is None:
                    report("baseline", 76, "读取并比对基线版本…", "HEAD" if (state.has_git and git_head) else "初始空基线")
                    def base_progress(stage, pct, detail):
                        report("baseline", max(76, min(88, 74 + int(pct * 0.14))), "比对基线版本符号…", detail)
                    base = (
                        engine.git_snapshot(git_head, self.git, on_progress=base_progress)
                        if (state.has_git and git_head)
                        else engine.snapshot_sources({})
                    )

            prev_graph = state.graph
            prev_changes = state.git_changes
            state.base = base
            state.head = head
            state.git_head = git_head
            state.git_changes = changes

            report("graph", 90, "聚合功能层→函数层架构图谱与变动流程…", f"{len(head.files)} 个源码文件")
            # Preserve active historical/master/baseline scope if valid; on first open, prefer pinned baseline if active.
            target_scope = state.active_scope
            if prev_graph is None and target_scope == "working":
                baseline = state.turns.get_baseline()
                latest = state.turns.latest_turn()
                if baseline_is_current(baseline, latest):
                    target_scope = "baseline"
                elif latest is not None and latest["headRevision"] == head.revision:
                    target_scope = f"turn:{latest['id']}"
            if target_scope == "working":
                next_graph = build_graph(base, head, annotations=annotations, run_id=run_id)
                state.active_base = base
                state.active_head = head
                state.active_turn_bundle = None
                state.active_base_git_rev = git_head
                state.graph = next_graph
                state.annotations_sig = annotation_signature
                state.annotations_count = state.annotations.count_entries(annotations)
            else:
                try:
                    self._apply_scope_locked(run_id, state, target_scope)
                except ServiceError:
                    state.active_scope = "working"
                    state.active_base = base
                    state.active_head = head
                    state.active_turn_bundle = None
                    state.active_base_git_rev = git_head
                    state.graph = build_graph(base, head, annotations=annotations, run_id=run_id)
                    state.annotations_sig = annotation_signature
                    state.annotations_count = state.annotations.count_entries(annotations)
        except CalledProcessError as error:
            raise ServiceError("Git 无法读取当前工作树的基准版本。") from error
        except (OSError, SyntaxError, TypeScriptExtractionError) as error:
            detail = error.strerror if isinstance(error, OSError) else str(error)
            raise ServiceError(detail or type(error).__name__) from error

        changed = (prev_graph != state.graph) or (prev_changes != changes)
        if changed or not state.sections:
            state.revision = uuid4().hex
            state.sections.clear()
        if incremental and self.worktree_mode and changed:
            self._save_view(run_id, state, scope)
        shared = self._publish_shared(state, annotations, annotation_signature)
        report("done", 100, "图谱构建完成", "")
        return {
            **self._open_summary(run_id, state, cached=False),
            "changed": changed,
            "filesRead": len(engine.files_read),
            **shared,
        }

    def open(self, arguments, *, saved=True, preview_first=False):
        if not self.worktree_mode:
            return self._open(FIXED_RUN_ID, self._lookup(FIXED_RUN_ID), saved=False)
        explicit_subpath = arguments.get("projectPath")
        if self.bindings is not None:
            run_id = arguments.get("runId") or arguments.get("worktreeTicket", "")
            state = self._lookup(run_id, explicit_subpath=explicit_subpath)
            effective_run_id = self._worktree_key(state.engine.root) if explicit_subpath else run_id
            if explicit_subpath:
                self.states[effective_run_id] = state
            return self._open(effective_run_id, state, saved=saved, preview_first=preview_first)
        root = self._resolve_directory(self.launch_directory, explicit_subpath=explicit_subpath)
        return self.open_checkout(root, saved=saved, preview_first=preview_first)

    def _start_job(self, run_id, state, *, incremental=True):
        job_id = uuid4().hex
        started = monotonic()
        progress = {
            "step": 1, "totalSteps": 5, "percent": 6,
            "stage": "init", "label": "准备扫描项目工作树…",
            "detail": state.engine.root.name, "elapsedMs": 0,
        }
        stage_steps = {"init": 1, "git": 1, "scan": 2, "parse": 3, "baseline": 4, "graph": 5, "done": 5}

        def on_progress(stage, percent, label, detail=""):
            progress["step"] = stage_steps.get(stage, progress["step"])
            progress["percent"] = max(0, min(100, int(percent)))
            progress["stage"] = stage
            progress["label"] = label
            progress["detail"] = detail
            progress["elapsedMs"] = int((monotonic() - started) * 1000)

        future = self._worker.submit(self._refresh, run_id, state, incremental=incremental, on_progress=on_progress)
        self._jobs[job_id] = {"runId": run_id, "future": future, "progress": progress, "started": started}
        if len(self._jobs) > 24:
            for old_id in [k for k, v in list(self._jobs.items()) if v["future"].done()][:-8]:
                self._jobs.pop(old_id, None)
        return {"state": "pending", "jobId": job_id, "runId": run_id, "progress": dict(progress)}

    def poll_job(self, job_id):
        job = self._jobs.get(job_id)
        if job is None:
            raise ServiceError("此加载任务已过期，请重新打开或刷新图谱。")
        progress = dict(job["progress"])
        progress["elapsedMs"] = int((monotonic() - job["started"]) * 1000)
        future = job["future"]
        if not future.done():
            return {"state": "pending", "jobId": job_id, "runId": job["runId"], "progress": progress}
        self._jobs.pop(job_id, None)
        result = future.result()
        progress["step"] = 5
        progress["percent"] = 100
        progress["label"] = "扫描完成"
        return {"state": "done", "jobId": job_id, "runId": job["runId"], "progress": progress, "result": result}

    def open_bound_checkout(self, root, conversation, *, async_mode=False, preview_first=False):
        run_id = persist_worktree_binding(conversation, root, self.bindings)
        return self._open(run_id, self._lookup(run_id, root=root), saved=True, async_mode=async_mode,
                          preview_first=preview_first)

    def open_checkout(self, root, *, saved=True, async_mode=False, preview_first=False):
        run_id = self._worktree_key(root)
        return self._open(run_id, self._lookup(run_id, root=root), saved=saved, async_mode=async_mode,
                          preview_first=preview_first)

    def _open(self, run_id, state, *, saved, async_mode=False, preview_first=False):
        if saved:
            with state.lock:
                if state.graph is not None:
                    base = state.active_base or state.base
                    head = state.active_head or state.head
                    ann = state.annotations.load()
                    fresh = build_graph(
                        base, head, annotations=ann,
                        turn_bundle=state.active_turn_bundle, run_id=run_id,
                    )
                    state.annotations_sig = state.annotations.disk_signature()
                    state.annotations_count = state.annotations.count_entries(ann)
                    if fresh != state.graph:
                        state.graph = fresh
                        state.revision = uuid4().hex
                        state.sections.clear()
                    return self._open_summary(run_id, state, cached=True)
                if self._restore_view(run_id, state):
                    return self._open_summary(run_id, state, cached=True)
                if preview_first and (shared := self._shared_preview(state.engine.root, run_id)):
                    return shared
        if async_mode:
            return self._start_job(run_id, state, incremental=saved or self.worktree_mode)
        return self._refresh(run_id, state, incremental=saved or self.worktree_mode)

    def refresh(self, run_id, *, incremental=True, async_mode=False):
        state = self._lookup(run_id)
        if state.comparison is not None:
            raise ServiceError("请返回工作树后再刷新。")
        if async_mode:
            return self._start_job(run_id, state, incremental=incremental)
        return self._refresh(run_id, state, incremental=incremental)

    def select_scope(self, run_id, scope_id):
        state = self._lookup(run_id)
        if state.comparison is not None:
            raise ServiceError("请在主工作树图谱中切换时间片。")
        if state.head is None:
            self._refresh(run_id, state, incremental=self.worktree_mode)
        with self._scan_lock, state.lock:
            if scope_id.startswith("repo:"):
                run_id, state = self._repository_turn(run_id, state, scope_id)
            else:
                self._apply_scope_locked(run_id, state, scope_id)
            return {
                "runId": run_id,
                "revision": state.revision,
                "activeScope": state.active_scope,
                "projectName": state.engine.root.name,
                "impact": state.graph["overview"]["impact"],
            }

    def update_worktree(self, run_id, update_id=None):
        state = self.states.get(run_id)
        if state is None or state.comparison is not None:
            raise ServiceError("请先打开要更新的工作树图谱。")
        current = self._updates.get(run_id)
        if update_id is not None:
            if current is None or current[0] != update_id:
                raise ServiceError("此工作树更新已失效，请重新打开图谱。")
        elif current is None or current[1].done():
            started = monotonic()
            progress = {
                "step": 1, "totalSteps": 5, "percent": 10,
                "stage": "git", "label": "核对工作区文件变动…",
                "detail": state.engine.root.name, "elapsedMs": 0,
            }
            stage_steps = {"init": 1, "git": 1, "scan": 2, "parse": 3, "baseline": 4, "graph": 5, "done": 5}
            def on_progress(stage, percent, label, detail=""):
                progress["step"] = stage_steps.get(stage, progress["step"])
                progress["percent"] = max(0, min(100, int(percent)))
                progress["stage"] = stage
                progress["label"] = label
                progress["detail"] = detail
                progress["elapsedMs"] = int((monotonic() - started) * 1000)
            current = (
                uuid4().hex,
                self._worker.submit(self._refresh, run_id, state, incremental=True, on_progress=on_progress),
                progress,
                started,
            )
            self._updates[run_id] = current
        token, task, progress, started = current
        snap_progress = dict(progress)
        snap_progress["elapsedMs"] = int((monotonic() - started) * 1000)
        if not task.done():
            return {"runId": run_id, "updateId": token, "state": "pending", "progress": snap_progress}
        return {**task.result(), "updateId": token, "state": "done", "progress": {**snap_progress, "percent": 100}}

    def annotate(self, annotations, *, run_id=None, project_path=None, clear=False):
        run_id = self._resolve_active_run_id(run_id)
        state = self._lookup(run_id, explicit_subpath=project_path)
        effective_run_id = self._worktree_key(state.engine.root) if project_path else run_id
        if state.comparison is not None:
            raise ServiceError("请返回工作树后再写入标注。")
        if state.head is None or self.shared_projects is not None:
            self._refresh(effective_run_id, state, incremental=self.worktree_mode)
        with state.lock:
            if state.head is None:
                raise ServiceError("当前图谱尚未就绪，请先打开图谱。")
            live_modules = module_paths_map(state.head)
            live_subs = submodule_paths_map(state.head, annotations=state.annotations.load())
            live_symbols = symbol_fingerprints_map(state.head)
            struct_index = StructuralIndex(state.head)
            counts = state.annotations.apply(
                annotations,
                live_files=state.head.files,
                live_modules=live_modules,
                live_submodules=live_subs,
                live_symbols=live_symbols,
                structural_fp_fn=struct_index.fingerprint,
                clear=clear,
            )
            base = state.active_base or state.base
            head = state.active_head or state.head
            ann_fresh, annotation_signature = state.annotations.snapshot()
            state.graph = build_graph(
                base, head, annotations=ann_fresh,
                turn_bundle=state.active_turn_bundle, run_id=effective_run_id,
            )
            state.annotations_sig = annotation_signature
            state.annotations_count = state.annotations.count_entries(ann_fresh)
            state.revision = uuid4().hex
            state.sections.clear()
            return {"runId": effective_run_id, "revision": state.revision, **counts,
                    **self._publish_shared(state, ann_fresh, annotation_signature)}

    def annotation_plan(self, arguments):
        project_path = arguments.get("projectPath")
        run_id = self._resolve_active_run_id(arguments.get("runId") or arguments.get("worktreeTicket"))
        state = self._lookup(run_id, explicit_subpath=project_path)
        effective_run_id = self._worktree_key(state.engine.root) if project_path else run_id
        if state.graph is None:
            self._refresh(effective_run_id, state, incremental=self.worktree_mode)
        with state.lock:
            if state.graph is None:
                raise ServiceError("当前图谱尚未就绪，请先打开图谱。")
            try:
                plan = build_annotation_plan(
                    state.graph,
                    layer=arguments.get("layer", "all"),
                    module_id=arguments.get("moduleId"),
                    include_tests=bool(arguments.get("includeTests", True)),
                    symbol_scope=arguments.get("symbolScope", "core"),
                    only_missing=bool(arguments.get("onlyMissing", True)),
                    offset=int(arguments.get("offset", 0)),
                    limit=int(arguments.get("limit", 120)),
                )
            except ValueError as error:
                raise ServiceError(str(error)) from error
            return {
                "runId": effective_run_id,
                "projectName": state.engine.root.name,
                "worktreePath": str(state.engine.root),
                **plan,
            }

    def pin_baseline(self, arguments):
        project_path = arguments.get("projectPath")
        run_id = self._resolve_active_run_id(arguments.get("runId") or arguments.get("worktreeTicket"))
        state = self._lookup(run_id, explicit_subpath=project_path)
        effective_run_id = self._worktree_key(state.engine.root) if project_path else run_id
        if state.comparison is not None:
            raise ServiceError("请返回工作树后再封存基线。")
        self._refresh(effective_run_id, state, incremental=self.worktree_mode)
        with self._scan_lock, state.lock:
            head = state.head
            baseline = state.turns.pin_baseline(
                head_snapshot=head,
                title=arguments.get("title") or "已封存干净基线",
                max_file_bytes=state.engine.limits.max_file_bytes,
            )
            self._apply_scope_locked(effective_run_id, state, "baseline")
            return {
                "runId": effective_run_id,
                "revision": state.revision,
                "activeScope": state.active_scope,
                "baselineId": baseline["id"],
                "title": baseline["title"],
                "fileCount": len(head.files),
                "createdAt": baseline["createdAt"],
            }

    def record_turn(self, arguments):
        project_path = arguments.get("projectPath")
        run_id = self._resolve_active_run_id(arguments.get("runId") or arguments.get("worktreeTicket"))
        state = self._lookup(run_id, explicit_subpath=project_path)
        effective_run_id = self._worktree_key(state.engine.root) if project_path else run_id
        if state.comparison is not None:
            raise ServiceError("请返回工作树后再记录轮次改动。")
        # Refresh working snapshot before recording so turn always binds to real current files.
        self._refresh(effective_run_id, state, incremental=self.worktree_mode)
        with self._scan_lock, state.lock:
            head = state.head
            latest = state.turns.latest_turn()
            baseline = state.turns.get_baseline()
            base_blobs = {}
            if baseline_is_current(baseline, latest):
                base = state.turns.reconstruct_snapshot(state.engine, baseline["revision"], baseline["files"])
                if base is None:
                    base = state.base
            elif latest is not None:
                base = state.turns.reconstruct_snapshot(state.engine, latest["headRevision"], latest["headFiles"])
                if base is None:
                    base = state.base
            else:
                base = state.base
                # Persist base blobs from Git HEAD for changed paths so historical Turn 1 diffs survive later edits.
                if state.has_git and state.git_head:
                    for path in base.files:
                        if base.files.get(path) != head.files.get(path):
                            raw = _git_blob_bytes(self.git, state.engine.root, state.git_head, path)
                            if raw is not None:
                                base_blobs[path] = raw

            impact = build_graph(base, head, annotations=state.annotations.load(), run_id=effective_run_id)["overview"]["impact"]
            turn = state.turns.record_turn(
                base_snapshot=base,
                head_snapshot=head,
                title=arguments["title"],
                kind=arguments["kind"],
                topic_id=arguments.get("topicId"),
                topic_title=arguments.get("topicTitle"),
                summary=arguments.get("summary", ""),
                before_after=arguments.get("beforeAfter"),
                flows=arguments.get("flows"),
                risks=arguments.get("risks"),
                impact=impact,
                base_blobs=base_blobs or None,
                max_file_bytes=state.engine.limits.max_file_bytes,
            )
            self._apply_scope_locked(effective_run_id, state, f"turn:{turn['id']}")
            return {
                "runId": effective_run_id,
                "revision": state.revision,
                "turnId": turn["id"],
                "seq": turn["seq"],
                "topicId": turn["topicId"],
                "kind": turn["kind"],
                "impact": impact,
                "changedCount": len(turn["changedPaths"]),
            }

    def _sync_disk_annotations_locked(self, run_id, state):
        if state.graph is None or state.head is None or state.comparison is not None:
            return
        disk_sig = state.annotations.disk_signature()
        if disk_sig == state.annotations_sig:
            return
        ann = state.annotations.load()
        base = state.active_base or state.base
        head = state.active_head or state.head
        fresh = build_graph(
            base, head, annotations=ann,
            turn_bundle=state.active_turn_bundle, run_id=run_id,
        )
        state.annotations_sig = disk_sig
        state.annotations_count = state.annotations.count_entries(ann)
        if fresh != state.graph:
            state.graph = fresh
            state.revision = uuid4().hex
            state.sections.clear()

    def read_graph(self, run_id):
        state = self._lookup(run_id)
        if state.graph is None:
            self._open(run_id, state, saved=self.worktree_mode)
        with state.lock:
            self._sync_disk_annotations_locked(run_id, state)
            payload = {
                "runId": run_id,
                "revision": state.revision,
                "activeScope": state.active_scope,
                "projectName": state.engine.root.name,
                "worktreePath": str(state.engine.root),
                "gitChangeCount": len(state.git_changes),
                "hasGit": state.has_git,
                "canCompareMaster": state.has_git and state.comparison is None,
                "annotationCount": state.annotations_count,
            }
            if state.comparison is not None:
                payload["comparison"] = state.comparison
            return payload

    def compare_master(self, run_id, revision):
        state = self.states.get(run_id)
        if state is None or state.comparison is not None:
            raise ServiceError("请先打开要比较的工作树图谱。")
        if not state.has_git or not self.git:
            raise ServiceError("当前项目未启用 Git，无法与本地 master 比较。")
        with self._scan_lock, state.lock:
            if state.revision != revision or state.head is None:
                raise ServiceError("工作树图谱已更新，请重新比较。")
            after = state.head
            master, before = master_snapshot(self.git, state.engine)
            comparison_id = "atlas-master-" + sha256(run_id.encode("utf-8")).hexdigest()
            comp_graph = build_graph(before, after, annotations=state.annotations.load(), run_id=comparison_id)
            comp_state = GraphState(
                engine=state.engine,
                annotations=state.annotations,
                turns=state.turns,
                has_git=True,
                base=before,
                head=after,
                active_scope="master",
                active_base=before,
                active_head=after,
                active_base_git_rev=master,
                graph=comp_graph,
                git_changes=comparison_rows(before, after),
                comparison={"baseRef": "master", "baseRevision": master, "originalRunId": run_id},
                listed_worktrees=state.listed_worktrees,
            )
            self.states[comparison_id] = comp_state
            return {
                "runId": comparison_id,
                "revision": comp_state.revision,
                "projectName": state.engine.root.name,
                "comparison": True,
            }

    def _snapshot_file_text(self, state, snapshot, path, *, git_rev=None):
        sha = snapshot.files.get(path)
        if sha is None:
            return None
        text = state.turns.read_blob_text(sha, path)
        if text is not None:
            return text
        if git_rev:
            raw = _git_blob_bytes(self.git, state.engine.root, git_rev, path)
            if raw is not None and source_digest(raw) == sha:
                return _source_text(raw, Path(path).suffix.casefold())
        raw = _disk_file_bytes(state.engine.root, path, state.engine.limits.max_file_bytes, expected_sha=sha)
        if raw is not None:
            return _source_text(raw, Path(path).suffix.casefold())
        return None

    def _read_source(self, state, symbol_id):
        target_head = state.active_head or state.head
        node = next((item for item in target_head.nodes if item["id"] == symbol_id), None)
        removed = node is None
        if removed:
            # Use the same before-image as the symbol diff, including its line numbers.
            base = state.active_base or state.base
            node = next((item for item in base.nodes if item["id"] == symbol_id), None)
        if node is None:
            raise ServiceError("当前图谱中找不到这个符号。")
        path = node["path"]
        if is_excluded(path):
            raise ServiceError("当前版本无法读取该源码。")
        if removed:
            text = self._snapshot_file_text(state, base, path, git_rev=state.active_base_git_rev)
            if text is None:
                raise ServiceError("无法读取删除前的源码。")
        else:
            text = self._head_source_text(state, target_head, path)
        if text is None:
            raise ServiceError("当前文件不是可读取的文本源码。")
        suffix = Path(path).suffix.casefold()
        line_breaks = r"\r\n?|\n" if suffix == ".py" else r"\r\n?|[\n\u2028\u2029]"
        lines = re.split(line_breaks, text)
        start, end = node["startLine"], node["endLine"]
        result = {"path": path, "startLine": start, "endLine": end, "text": "\n".join(lines[start - 1:end])}
        if removed:
            result["historical"] = True
        return result

    def _head_source_text(self, state, head, path):
        fingerprint = head.files.get(path)
        if fingerprint is None:
            raise ServiceError("当前版本无法读取该源码。")
        if state.active_scope.startswith(("turn:", "topic:", "range:", "repo:")):
            text = state.turns.read_blob_text(fingerprint, path)
            if text is not None:
                return text
        try:
            with open_source(state.engine.root, path) as handle:
                data = handle.read(state.engine.limits.max_file_bytes + 1)
        except (OSError, ValueError) as error:
            raise ServiceError("当前文件已不可读，请刷新后重试。") from error
        if len(data) > state.engine.limits.max_file_bytes or source_digest(data) != fingerprint:
            raise ServiceError("工作区文件自本次扫描后已修改，请刷新图谱。")
        return _source_text(data, Path(path).suffix.casefold())

    def _read_diff(self, state, path):
        if is_excluded(path):
            raise ServiceError("无法读取被排除文件的差异。")
        if state.comparison is not None and state.active_scope == "master":
            return comparison_diff(
                self.git, state.engine.root, state.comparison["baseRevision"],
                state.base, state.head, path, state.engine.limits.max_file_bytes,
            )
        if state.active_scope == "master" and state.active_base_git_rev:
            return comparison_diff(
                self.git, state.engine.root, state.active_base_git_rev,
                state.active_base, state.active_head, path, state.engine.limits.max_file_bytes,
            )
        base = state.active_base or state.base
        head = state.active_head or state.head
        text = state.turns.diff_between_snapshots(
            path, base, head,
            fallback_before=lambda: self._snapshot_file_text(state, base, path, git_rev=state.active_base_git_rev),
            fallback_after=lambda: self._snapshot_file_text(state, head, path),
        )
        return {"path": path, "text": text}

    def _read_symbol_diff(self, state, symbol_id):
        base = state.active_base or state.base
        head = state.active_head or state.head
        before_node = next((n for n in base.nodes if n["id"] == symbol_id), None)
        after_node = next((n for n in head.nodes if n["id"] == symbol_id), None)
        if before_node is None and after_node is None:
            raise ServiceError("当前时间片中找不到该符号。")
        path = (after_node or before_node)["path"]
        if is_excluded(path):
            raise ServiceError("无法读取被排除文件的差异。")
        return state.turns.symbol_diff_between_snapshots(
            path, base, head, before_node, after_node,
            fallback_before=lambda: self._snapshot_file_text(state, base, path, git_rev=state.active_base_git_rev),
            fallback_after=lambda: self._snapshot_file_text(state, head, path),
        )

    @staticmethod
    def _file_symbols_slice(graph, sections, revision, path):
        if is_excluded(path):
            raise ServiceError("无法读取被排除文件的符号信息。")
        idx = sections.get(("_sym_index", revision))
        if idx is None:
            syms = graph.get("symbols") or {}
            nodes_by_path: dict[str, list[dict]] = {}
            nodes_by_id: dict[str, dict] = {}
            for node in syms.get("nodes", ()):
                nodes_by_id[node["id"]] = node
                nodes_by_path.setdefault(node["path"], []).append(node)
            int_by_path: dict[str, list[dict]] = {}
            for edge in syms.get("internalEdges", ()):
                int_by_path.setdefault(edge["path"], []).append(edge)
            ext_by_path: dict[str, list[dict]] = {}
            for edge in syms.get("externalEdges", ()):
                sp = edge.get("sourcePath")
                dp = edge.get("targetPath")
                if sp:
                    ext_by_path.setdefault(sp, []).append(edge)
                if dp and dp != sp:
                    ext_by_path.setdefault(dp, []).append(edge)
            idx = (nodes_by_path, nodes_by_id, int_by_path, ext_by_path)
            sections[("_sym_index", revision)] = idx
        nodes_by_path, nodes_by_id, int_by_path, ext_by_path = idx
        file_nodes = nodes_by_path.get(path, [])
        file_ext = ext_by_path.get(path, [])
        local_ids = {n["id"] for n in file_nodes}
        peer_ids = set()
        for edge in file_ext:
            if edge["source"] not in local_ids:
                peer_ids.add(edge["source"])
            if edge["target"] not in local_ids:
                peer_ids.add(edge["target"])
        peer_nodes = [
            {
                "id": pn["id"],
                "path": pn["path"],
                "name": pn["name"],
                "qualifiedName": pn.get("qualifiedName", pn["name"]),
                "kind": pn.get("kind", "function"),
                "startLine": pn.get("startLine", 1),
                "endLine": pn.get("endLine", 1),
            }
            for pid in sorted(peer_ids)
            if (pn := nodes_by_id.get(pid)) is not None
        ]
        return {
            "path": path,
            "nodes": file_nodes,
            "internalEdges": int_by_path.get(path, []),
            "externalEdges": file_ext,
            "peerNodes": peer_nodes,
        }

    def search(self, run_id, *, query="", filter_mode="all", limit=40):
        state = self.states.get(run_id)
        if state is None or state.graph is None:
            raise ServiceError("请先打开图谱再执行搜索。")
        with state.lock:
            return {"runId": run_id, "revision": state.revision,
                    **self._search_graph(state.graph, query, filter_mode, limit)}

    @staticmethod
    def _search_graph(graph, query, filter_mode, limit):
        q = str(query or "").strip().casefold()
        mode = filter_mode if filter_mode in ("all", "changed", "orphan") else "all"
        cap = max(1, min(60, int(limit or 40)))
        ov = graph.get("overview") or {}
        syms = (graph.get("symbols") or {}).get("nodes") or ()
        results = []
        total = 0

        if mode != "orphan":
            for m in ov.get("modules", ()):
                if mode == "changed" and m.get("change", "unchanged") == "unchanged":
                    continue
                hay = f"{m['id']} {m['name']} {m.get('summary', '')} {' '.join(m.get('capabilities') or ())}".casefold()
                if not q or q in hay:
                    total += 1
                    if len(results) < cap:
                        results.append({
                            "kind": "module",
                            "tag": "功能",
                            "id": m["id"],
                            "moduleId": m["id"],
                            "name": m["name"],
                            "sub": m.get("summary") or m.get("scope", ""),
                        })
            for s in ov.get("submodules", ()):
                if mode == "changed" and s.get("change", "unchanged") == "unchanged":
                    continue
                hay = f"{s['name']} {s['moduleId']} {s.get('summary', '')}".casefold()
                if not q or q in hay:
                    total += 1
                    if len(results) < cap:
                        results.append({
                            "kind": "submodule",
                            "tag": "结构",
                            "id": s["id"],
                            "moduleId": s["moduleId"],
                            "submoduleId": s["id"],
                            "name": f"{s['moduleId']} / {s['name']}",
                            "sub": s.get("summary") or f"{s.get('fileCount', 0)} 文件",
                        })
            for f in ov.get("files", ()):
                if mode == "changed" and f.get("change", "unchanged") == "unchanged":
                    continue
                hay = f"{f['path']} {f.get('summary', '')} {' '.join(f.get('facts') or ())}".casefold()
                if not q or q in hay:
                    total += 1
                    if len(results) < cap:
                        summary = f.get("summary") or ""
                        results.append({
                            "kind": "file",
                            "tag": "代码",
                            "id": f["path"],
                            "path": f["path"],
                            "moduleId": f.get("moduleId"),
                            "submoduleId": f.get("submoduleId"),
                            "name": Path(f["path"]).name,
                            "sub": f"{f['path']} · {summary}" if summary else f["path"],
                        })

        for sym in syms:
            if mode == "changed" and sym.get("change", "unchanged") == "unchanged":
                continue
            if mode == "orphan" and not sym.get("orphan"):
                continue
            doc_text = sym.get("summary") or sym.get("doc") or ""
            hay = f"{sym['name']} {sym.get('qualifiedName', '')} {sym['path']} {doc_text}".casefold()
            if not q or q in hay:
                total += 1
                if len(results) < cap:
                    results.append({
                        "kind": "symbol",
                        "tag": "函数",
                        "id": sym["id"],
                        "path": sym["path"],
                        "moduleId": sym.get("moduleId"),
                        "submoduleId": sym.get("submoduleId"),
                        "name": sym.get("qualifiedName") or sym["name"],
                        "sub": f"{sym['path']}:{sym.get('startLine', 1)}" + (f" · {doc_text}" if doc_text else ""),
                    })

        return {"results": results, "totalMatched": total}

    def _timeline(self, state):
        # A repository-turn view is a read-only detour from the original checkout.
        # Its timeline must still offer the original working copy and topic batches.
        owner = (self.states[state.comparison["originalRunId"]]
                 if state.active_scope.startswith("repo:") else state)
        with owner.lock:
            working_changed = sum(
                1 for p in (owner.base.files.keys() | owner.head.files.keys())
                if owner.base.files.get(p) != owner.head.files.get(p)
            ) if owner.base and owner.head else 0
            timeline = owner.turns.timeline_summary(
                current_revision=owner.head.revision if owner.head else None,
                working_changed_count=working_changed,
                has_git=owner.has_git,
                can_compare_master=owner.has_git and owner.comparison is None,
                active_scope=state.active_scope,
            )
            timeline["repositoryTurns"] = repository_turns(
                owner.turns, self._repository_sources(owner), timeline=timeline,
            )
            return timeline

    def read_page(self, run_id, revision, section, offset, *, symbol_id=None, path=None):
        state = self.states.get(run_id)
        if state is None or state.graph is None:
            raise ServiceError("请先打开图谱再读取内容。")
        with state.lock:
            if state.revision != revision:
                raise ServiceError("续读期间图谱已更新，请重新读取图谱。")
            if (section in ("source", "symbolDiff")) != (symbol_id is not None):
                raise ServiceError("只有源码或符号差异分页需要指定符号。")
            if (section in ("diff", "fileSymbols")) != (path is not None):
                raise ServiceError("文件差异或单文件符号分页需要指定文件路径。")

            key = (section, symbol_id or path)
            if section == "timeline" and offset == 0:
                # Another worktree can record a turn without changing this revision.
                state.sections.pop(key, None)
            if section in ("source", "diff", "symbolDiff"):
                if offset == 0:
                    state.sections.pop(key, None)
                    if section == "source":
                        data = self._read_source(state, symbol_id)
                    elif section == "diff":
                        data = self._read_diff(state, path)
                    else:
                        data = self._read_symbol_diff(state, symbol_id)
                    state.sections[key] = _section_json(data)
                elif key not in state.sections:
                    raise ServiceError("文件续读已失效，请从第一页重新读取。")
            elif key not in state.sections:
                if section == "overview":
                    data = state.graph["overview"]
                elif section == "symbols":
                    data = state.graph["symbols"]
                elif section == "fileSymbols":
                    data = self._file_symbols_slice(state.graph, state.sections, state.revision, path)
                elif section == "timeline":
                    data = self._timeline(state)
                else:
                    data = state.git_changes
                state.sections[key] = _section_json(data)

            serialized = state.sections[key]
            if offset >= len(serialized):
                raise ServiceError("续读位置已超出当前图谱分页。")
            end = offset + _PAGE_CHARS
            result = {
                "runId": run_id,
                "revision": revision,
                "section": section,
                "offset": offset,
                "nextOffset": end if end < len(serialized) else None,
                "chunk": serialized[offset:end],
            }
            if symbol_id is not None:
                result["symbolId"] = symbol_id
            if path is not None:
                result["path"] = path
            return result
