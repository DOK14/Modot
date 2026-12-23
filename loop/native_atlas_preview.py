"""Atlas graph and shared publication for the current conversation checkout."""

# 工作间图谱从当前授权的检出取源码，和所选基线组成一份可分页的视图。共享目录只发布工作区图谱。
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from secrets import token_hex
from threading import Lock, Thread
from typing import Callable

from . import atlas_observations, baseline, change_history, change_ranges, index, leaks, native_atlas, workbench as W

from atlas_core.annotations import AnnotationStore
from atlas_core.boundaries import BoundaryError, CONFIG_NAME, parse_boundaries
from atlas_core.engine import AtlasEngine, ScanLimits, Snapshot, _source_text, source_digest
from atlas_core.git_compare import local_master_revision, symbol_unified_diff, unified_source_diff
from atlas_core.graph import build_graph
from atlas_core.shared_projects import SharedProjects, resolve_git_repository, shared_cache_root, symbol_chunks
from atlas_core.ts_extractor import TypeScriptExtractionError, TypeScriptExtractor
from atlas_core.turns import (
    baseline_is_current, merge_turn_bundle, repository_turns, resolve_repository_turn, same_repository,
)


class _InMemoryEngine(AtlasEngine):
    def _cache(self, snapshot):
        # The pilot owns no durable index or additional copy of project source.
        pass


# kind 指定源码重新读取的位置；reference 对应 Git 对象、改动记录项或封存内容摘要。
# digest 是当时原始文件字节的摘要，供跳源码或打开差异时复核。
@dataclass(frozen=True)
class _SourceVersion:
    digest: str
    kind: str
    reference: object = None


@dataclass(frozen=True)
class _Source:
    path: str
    first: int
    last: int
    version: _SourceVersion


@dataclass(frozen=True)
class _LiveCheckout:
    sources: dict
    protected: Callable
    has_git: bool
    head: str
    skipped: bool
    runtime: tuple

    def version(self):
        # 读取顺序由 _live_sources 固定。按原始字节比较，保留换行和非符号文件的变化。
        files = W.digest(_encode([(path, W.digest(raw)) for path, raw in self.sources.items()]).encode())
        return self.has_git, self.head, self.skipped, self.runtime, files


@dataclass(frozen=True)
class _ViewInputs:
    checkout: tuple
    annotation_signature: tuple | None
    branch: str
    can_compare_master: bool
    timeline_digest: str
    shared_revision: str | None


@dataclass(frozen=True)
class _View:
    revision: str
    pages: dict
    locations: dict
    file_fingerprints: dict
    versions: dict
    before_spans: dict
    after_symbols: frozenset
    overview: dict
    symbols: dict
    live: bool
    working_changed_count: int | None
    source_auth: dict | None = None
    timeline_sources: tuple = ()
    # 复用前核对检出和图谱输入，不保留整份源码或解析树。
    inputs: _ViewInputs | None = None
    live_revision: str | None = None
    _symbol_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    @property
    def symbol_pages(self):
        # 首次读取完整符号区才编码。只让同一视图的符号请求等待，搜索和单文件下钻直接读结构化数据。
        with self._symbol_lock:
            if "symbols" not in self.pages:
                self.pages["symbols"] = _SymbolPages(self.symbols, _encode)
            return self.pages["symbols"]


# snapshot 保存提取结果，sources 是这次进入提取器的原始字节，键为检出目录内的相对路径。
@dataclass(frozen=True)
class _Projection:
    snapshot: Snapshot
    sources: dict
    kind: str = "live"
    references: dict = field(default_factory=dict)

    def version(self, path):
        if path not in self.snapshot.files:
            return None
        return _SourceVersion(W.digest(self.sources[path]), self.kind, self.references.get(path))


@dataclass(frozen=True)
class _Workspace:
    before: _Projection
    after: _Projection
    has_git: bool
    baseline_revision: str
    notice: str
    turn_bundle: dict | None = None


@dataclass(frozen=True)
class _FileVersions:
    before: _SourceVersion | None
    after: _SourceVersion | None


@dataclass
class _PendingView:
    lock: Lock = field(default_factory=Lock)
    users: int = 0
    view: _View | None = None


_CACHE_LOCK = Lock()
_PENDING_VIEWS = {}
_VIEWS = OrderedDict()
_MAX_VIEWS = 4
_PUBLICATION_LOCK = Lock()
_PUBLICATIONS = {}
_LOG = logging.getLogger(__name__)
_SCOPES = {"working", "master", "task", "baseline", "unrecorded"}
_RETAINED_SCOPE = re.compile(r"(?:run|turn|topic|repo:[0-9a-f]{64}):[A-Za-z0-9_.-]{1,128}\Z")


# 与 loop/leaks.py 全部模式严格保持“零漏报超集”关系的字面锚点快筛：
# 只要包含任一凭据字面锚点（不依赖单行/ASCII 正则，完整覆盖换行/制表符/Unicode 空白），
# 就交给 leaks.redact_source 做逐字段精确脱敏；确保与 leaks.redact_source 100% 等价，同时跳过无锚点节点。
_EXACT_SECRET_PREFIXES = ("-----BEGIN", "sk-", "AKIA", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "xox", "AIza")
_CFG_SECRET_ANCHORS = (
    "apikey", "api_key", "api-key", "secret", "passwd", "password",
    "accesstoken", "access_token", "access-token",
    "authtoken", "auth_token", "auth-token",
    "privatekey", "private_key", "private-key",
)


def _might_have_secret(text):
    if len(text) < 15:
        return False
    for prefix in _EXACT_SECRET_PREFIXES:
        if prefix in text:
            return True
    # 覆盖 Python re(?i) 的全部 Unicode 大小写折叠（含 ſ->s、K->k、İ/ı->i），保证零漏报。
    low = text.casefold().replace("i\u0307", "i").replace("\u0131", "i")
    for anchor in _CFG_SECRET_ANCHORS:
        if anchor in low:
            return True
    return False


def _redact_graph(value):
    if isinstance(value, str):
        if not _might_have_secret(value):
            return value
        return leaks.redact_source(value)
    if isinstance(value, dict):
        return {key: _redact_graph(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_graph(item) for item in value]
    return value


def _redact_and_dump_json(value):
    """一次性序列化并在整串上做字面锚点快筛；只有疑似命中凭据时才退回逐字段脱敏重序列化。"""
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if not _might_have_secret(encoded):
        return encoded
    return json.dumps(_redact_graph(value), ensure_ascii=False, separators=(",", ":"))


def _snapshot(engine, sources):
    if engine.typescript is None:
        sources = {path: raw for path, raw in sources.items()
                   if Path(path).suffix.casefold() not in native_atlas._JS_SUFFIXES}
    return engine.snapshot_sources(sources)


@contextmanager
def _engine(root, runtime):
    extractor = TypeScriptExtractor(*runtime[:2], electron=runtime[2] == "electron") if runtime else None
    try:
        limits = ScanLimits(native_atlas._LIMITS.max_file_bytes, native_atlas._LIMITS.max_files)
        yield _InMemoryEngine(root, index.atlas_graph_path(root).parent, limits, typescript=extractor)
    finally:
        if extractor is not None:
            extractor.close()


def snapshot_from_sources(auth, sources):
    """Analyze already authorized source bytes without reading checkout files."""
    native_atlas._recheck(auth)
    with _engine(Path(auth["path"]), native_atlas._host_runtime()) as engine:
        snapshot = _snapshot(engine, sources)
    native_atlas._recheck(auth)
    return replace(snapshot, project_root="")


def _locations(before, after, versions):
    # Use the raw original digest for source retrieval and workroom file versions.
    # New Atlas snapshot fingerprints normalize CRLF for graph comparisons.
    result = {}
    for node in after.nodes:
        path = node["path"]
        result[node["id"]] = _Source(path, node["startLine"], node["endLine"], versions[path].after)
    for node in before.nodes:
        path = node["path"]
        proof = versions[path]
        if node["id"] not in result:
            result[node["id"]] = _Source(path, node["startLine"], node["endLine"], proof.before)
    return result


def _file_versions(workspace):
    before, after = workspace.before, workspace.after
    return {path: _FileVersions(before.version(path), after.version(path))
            for path in before.snapshot.files.keys() | after.snapshot.files.keys()}


def _master_revision(root):
    return local_master_revision(
        lambda *args: native_atlas._git(root, list(args), accepted=(0, 1), local_only=True),
    )


def _working_head(root):
    return native_atlas._git(root, ["rev-parse", "--verify", "HEAD"],
                             accepted=(0, 128), local_only=True).decode("ascii").strip()


# scope 来自界面选项：working 用当前 HEAD 对照磁盘，master 则用当前检出可读的本地 master 对照磁盘。
def _live_inputs(auth, scope):
    native_atlas._recheck(auth)
    root = Path(auth["path"])
    protected = baseline.read_snapshot_guard()
    live, _, skipped = native_atlas._live_sources(root, {}, {}, (), protected)
    has_git = W.checkout_marker(root) is not None
    head = ""
    if scope == "master":
        head = _master_revision(root) if has_git else None
        if not head:
            raise W.Problem("atlas_master_missing", "当前代码目录没有本地 master 分支。", 409)
    elif has_git:
        head = _working_head(root)
    return _LiveCheckout(live, protected, has_git, head, skipped, native_atlas._host_runtime())


def _workspace(auth, scope, checkout=None):
    root = Path(auth["path"])
    checkout = checkout or _live_inputs(auth, scope)
    live, head, skipped = checkout.sources, checkout.head, checkout.skipped
    saved, objects = {}, {}
    if head:
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            raise BoundaryError("Git 基线标识不可核对")
        objects, links, base_skipped = native_atlas._git_tree(root, head, checkout.protected, local_only=True)
        saved = native_atlas._git_contents(root, objects, live, local_only=True)
        parse_boundaries(saved.get(CONFIG_NAME), links=links)
        skipped = skipped or base_skipped
    native_atlas._recheck(auth)

    with _engine(root, checkout.runtime) as engine:
        after = _snapshot(engine, live)
        before = _snapshot(engine, saved) if head else after

    notice = "工作区相对 Git HEAD 的结构变化。" if head else "当前无 Git 提交，显示工作区结构。"
    if scope == "master":
        notice = f"工作区相对本地 master（{head[:12]}）的结构变化。"
    if skipped:
        notice += " 部分源文件超过现有读取上限。"
    if not checkout.runtime and any(Path(path).suffix.casefold() in native_atlas._JS_SUFFIXES
                           for sources in (live, saved) for path in sources):
        notice += " TypeScript 编译器不可用，未提取 TypeScript 和 JavaScript 结构。"
    native_atlas._recheck(auth)
    # Atlas can otherwise read project manifests and READMEs outside the native scan.
    current = _Projection(replace(after, project_root=""), live)
    prior = _Projection(replace(before, project_root=""), saved, "git", objects) if head else current
    return _Workspace(prior, current, checkout.has_git, head, notice)


def workspace_snapshots(auth):
    """Return verified working versus HEAD snapshots and the admitted live source bytes."""
    workspace = _workspace(auth, "working")
    return workspace.before.snapshot, workspace.after.snapshot, {
        path: workspace.after.sources[path] for path in workspace.after.snapshot.files
    }


def workspace_sources(auth):
    """Return both working snapshots with their admitted before and after source bytes."""
    workspace = _workspace(auth, "working")
    return (workspace.before.snapshot, workspace.after.snapshot,
            {path: workspace.before.sources[path] for path in workspace.before.snapshot.files},
            {path: workspace.after.sources[path] for path in workspace.after.snapshot.files})


def _allowed_paths(root, paths):
    protected = baseline.read_snapshot_guard()
    allowed = {path for path in paths if native_atlas._selected_path(root, path, protected)}
    return allowed - native_atlas._ignored(root, allowed - {CONFIG_NAME})


def _retained_workspace(auth, scope):
    root = Path(auth["path"])
    kind, _, run_id = scope.partition(":")
    record = change_ranges.materialize(auth["conversationId"], auth["resourceId"], kind, run_id or None)
    if record["resourcePath"] != auth["path"]:
        raise W.Problem("workroom_changed", "保留的审查版本属于另一检出目录", 409)
    with change_history.database() as db:
        stored = change_history.load_snapshot(db, record["baseline"])["files"]
    before, after = dict(stored), dict(stored)
    for row in record["files"]:
        before[row["path"]], after[row["path"]] = row["before"], row["after"]
    allowed = _allowed_paths(root, before.keys() | after.keys())

    def read_projection(refs):
        metadata = {path: value for path, value in refs.items() if path in allowed}
        raw = native_atlas._retained_sources(metadata)
        return _Projection(snapshot_from_sources(auth, raw), raw, "retained", metadata)

    return _Workspace(read_projection(before), read_projection(after), W.checkout_marker(root) is not None,
                      "", record["notice"])


def _ledger_projection(auth, ledger, files, revision):
    if files.keys() != _allowed_paths(Path(auth["path"]), files):
        raise W.Problem("resource_denied", "当前资料范围已不允许读取封存图谱源码", 403)
    sources = {path: ledger.read_blob(digest) for path, digest in files.items()}
    if any(raw is None for raw in sources.values()):
        raise W.Problem("atlas_source_unavailable", "所选图谱缺少封存源码", 409)
    snapshot = snapshot_from_sources(auth, sources)
    if snapshot.revision != revision:
        raise W.Problem("atlas_changed", "封存源码与所选图谱版本不一致", 409)
    return _Projection(snapshot, sources, "ledger", files)


# 历史范围按工作间改动记录或当前会话的图谱台账回读当时版本。baseline/unrecorded 用封存版本对照活体工作区。
def _scope_workspace(auth, scope, ledger):
    if scope == "task" or scope.startswith("run:"):
        return _retained_workspace(auth, scope)

    data = ledger.load()
    turns = data["turns"]
    pinned = data.get("baseline")
    latest = turns[-1] if turns else None
    if scope in {"baseline", "unrecorded"}:
        working = _workspace(auth, "working")
        if scope == "baseline":
            if pinned is None:
                raise W.Problem("atlas_baseline_missing", "当前会话没有封存图谱基线", 409)
            previous = _ledger_projection(auth, ledger, pinned["files"], pinned["revision"])
            return replace(working, before=previous, notice="工作区相对本会话封存基线的结构变化。")
        if baseline_is_current(pinned, latest):
            previous = _ledger_projection(auth, ledger, pinned["files"], pinned["revision"])
        elif latest is not None:
            previous = _ledger_projection(auth, ledger, latest["headFiles"], latest["headRevision"])
        else:
            previous = working.before
        return replace(working, before=previous, notice="工作区自上次记录以来的结构变化。")

    prefix, _, ident = scope.partition(":")
    selected = [turn for turn in turns if turn["id" if prefix == "turn" else "topicId"] == ident]
    if not selected:
        raise W.Problem("atlas_turn_missing", "所选图谱轮次或批次不属于当前会话", 404)
    first, last = selected[0], selected[-1]
    topic = data["topics"].get(last["topicId"], {})
    prior = _ledger_projection(auth, ledger, first["baseFiles"], first["baseRevision"])
    current = _ledger_projection(auth, ledger, last["headFiles"], last["headRevision"])
    bundle = merge_turn_bundle(scope, selected, topic_title=topic.get("title", ""))
    return _Workspace(prior, current, W.checkout_marker(Path(auth["path"])) is not None,
                      "", "显示本会话已经封存的原始源码版本。", turn_bundle=bundle)


@dataclass
class _RetainedChanges:
    """只读操作回执里的文件版本。保留基线本身不代表改过文件。"""
    versions: dict = field(default_factory=dict)
    first: float | None = None
    latest: float | None = None
    kind: str | None = None

    def include(self, started, finished, kind="change"):
        if kind == "run" and self.kind == "change":
            return
        for at in (started, finished):
            if isinstance(at, (int, float)):
                self.kind = kind
                self.first = at if self.first is None else min(self.first, at)
                self.latest = at if self.latest is None else max(self.latest, at)

    def summary(self):
        result = {"hasChanges": any(not change_ranges.equivalent(a, b) for a, b in self.versions.values())}
        if self.latest is not None:
            def stamp(at):
                return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            result.update(timeKind=self.kind, firstAt=stamp(self.first), latestAt=stamp(self.latest))
        return result


_HEX_RUN_ID_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE)
_RUN_LABEL_TAIL_MARKERS = (
    "\n用日常语言直接回答所问。",
    "\n这是独立的只读证据追问。",
    "\n\n本轮可读取的资料",
    "\n本轮可读取的资料",
    "\n当前用户消息实际附带的文件：",
    "\n\n[跨引擎",
)


def _clean_run_summary_text(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    cut = len(text)
    for marker in _RUN_LABEL_TAIL_MARKERS:
        pos = text.find(marker)
        if 0 <= pos < cut:
            cut = pos
    text = text[:cut].strip()
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not first_line:
        return ""
    return first_line if len(first_line) <= 34 else first_line[:33].rstrip() + "…"


def _human_run_label(run_id: str, meta: dict | None, changed_paths: list[str]) -> str:
    info = meta or {}
    for candidate in (info.get("task"), info.get("title")):
        cleaned = _clean_run_summary_text(candidate)
        if cleaned and cleaned != run_id and not _HEX_RUN_ID_RE.fullmatch(cleaned):
            return cleaned
    if changed_paths:
        first_name = Path(changed_paths[0]).name or changed_paths[0]
        if len(changed_paths) == 1:
            return f"改动 {first_name}"
        return f"改动 {first_name} 等 {len(changed_paths)} 个文件"
    short_id = run_id[:6] if _HEX_RUN_ID_RE.fullmatch(run_id) else run_id
    return f"运行 {short_id}"


def _retained_scopes(auth):
    owner = auth["conversationId"], auth["resourceId"]
    history = defaultdict(_RetainedChanges)  # None 汇总这棵检出的整个任务，包括没有 runId 的手动操作。
    run_meta: dict[str, dict] = {}
    with change_history.database() as db:
        task = db.execute("SELECT 1 FROM baselines WHERE thread=? AND resource=?", owner).fetchone()
        runs = {run for (run,) in db.execute(
            "SELECT run FROM run_baselines WHERE thread=? AND resource=?", owner) if run}
        # 和 change_ranges.materialize 一样按观测顺序看前后版本，不逐轮构造差异或读取源码。
        rows = db.execute(
            """SELECT json_extract(data,'$.source.runId'), json_extract(data,'$.started'),
                      json_extract(data,'$.finished'), json_extract(data,'$.after'),
                      json_extract(data,'$.state')='observed' AND json_array_length(data,'$.capturePaths')>0,
                      json_extract(data,'$.files')
               FROM changes
               WHERE thread=? AND json_extract(data,'$.resourceId')=?
                 AND json_extract(data,'$.resourcePath')=?
                 AND json_array_length(data,'$.files')>0
               ORDER BY json_extract(data,'$.observationOrder'), json_extract(data,'$.finished'), seq""",
            (*owner, auth["path"]))
        for run, started, finished, snapshot, targeted, files in rows:
            for item in json.loads(files):
                if run and targeted and item.get("attribution") == "verified_file_write":
                    runs.add(run)
                if not snapshot or item.get("status") == "unknown":
                    continue
                before, after = item["before"], item["after"]
                if change_ranges.equivalent(before, after):
                    continue
                for key in (None, run) if run else (None,):
                    scope = history[key]
                    path = item["path"]
                    original = scope.versions[path][0] if path in scope.versions else before
                    scope.versions[path] = original, after
                    scope.include(started, finished)
        if not (task or runs):
            return []
        for run, title, task_txt, started, finished in db.execute(
            """SELECT run, title, task, started, finished FROM activity_runs
               WHERE thread=? AND run IN (SELECT value FROM json_each(?))""",
            (auth["conversationId"], json.dumps(list(runs)))):
            run_meta[run] = {"title": title, "task": task_txt}
            history[run].include(started, finished, "run")
            history[None].include(started, finished, "run")

    task_changed = [p for p, (a, b) in history[None].versions.items() if not change_ranges.equivalent(a, b)]
    result = [{
        "id": "task",
        "label": "本任务累计",
        "changedFileCount": len(task_changed),
        "changedFiles": [Path(p).name for p in task_changed[:3]],
        **history[None].summary(),
    }]
    for run in sorted(runs, key=lambda key: (history[key].latest or 0, key), reverse=True):
        changed_paths = [p for p, (a, b) in history[run].versions.items() if not change_ranges.equivalent(a, b)]
        result.append({
            "id": f"run:{run}",
            "label": _human_run_label(run, run_meta.get(run), changed_paths),
            "runId": run,
            "changedFileCount": len(changed_paths),
            "changedFiles": [Path(p).name for p in changed_paths[:3]],
            **history[run].summary(),
        })
    return result


def _listed(thread):
    return thread.get("projectless") and not thread.get("archived") and not thread.get("deletionPending")


def _indexed_sessions(auth):
    """Use registered paths only to skip absent indexes, never to grant access."""
    from .atlas_annotations import turn_owner
    from .windows_paths import io_path

    root = Path(auth["path"])
    if not W.checkout_marker(root):
        return
    directory = io_path(index.atlas_graph_path(root).parent / "atlas-turns", tree=True)
    data = W.registry()
    for thread in data["threads"].values():
        if not _listed(thread):
            continue
        cid = thread["id"]
        project = data.get("projects", {}).get(thread.get("projectId"), {})
        candidates = list(thread.get("codeWorktrees", {}).values())
        candidates.append(thread.get("workResource"))
        candidates.extend(project.get("resources", {}).get(rid) for rid in thread.get("resourceIds", ()))
        for item in candidates:
            if not item or not item.get("path") or (cid, item["id"]) == (auth["conversationId"], auth["resourceId"]):
                continue
            owner = turn_owner(cid, item["id"], Path(item["path"]))
            if (directory / owner).is_dir():
                yield thread
                break


def _repository_sources(auth):
    """Resolve the same code roots as the Workroom, including active linked worktrees."""
    from . import project_workroom
    from .atlas_annotations import turn_ledger

    sources, bindings = [], {}
    for thread in _indexed_sessions(auth):
        cid = thread["id"]
        try:
            context = project_workroom.context(cid)
        except W.Problem:
            continue  # An unavailable conversation cannot supply a history entry.
        if context["status"] != "ready":
            continue
        for item in context["roots"]:
            rid = item["resourceId"]
            if (cid, rid) == (auth["conversationId"], auth["resourceId"]):
                continue
            try:
                source = native_atlas.authority(cid, rid, context["scopeRevision"])
                if not same_repository(auth["path"], source["path"]):
                    continue
                ledger = turn_ledger(source, existing_only=True)
            except (W.Problem, BoundaryError):
                continue
            if ledger is not None:
                key = json.dumps([cid, rid], ensure_ascii=False)
                bindings[key] = source
                sources.append((key, ledger, thread.get("title") or item["name"]))
    return sources, bindings


def _recheck_source(auth, source):
    thread = W.registry()["threads"].get(source["conversationId"], {})
    if not _listed(thread) or not same_repository(auth["path"], source["path"]):
        raise W.Problem("resource_denied", "原会话或工作树已不可访问，请刷新图谱", 403)
    native_atlas._recheck(source)


def _timeline(auth, scope, can_compare_master, changed_count, ledger, sources, *, live_revision, has_git):
    if scope == "working":
        working_count = changed_count
    else:
        with _CACHE_LOCK:
            working_view = _VIEWS.get(_view_key(auth))
        working_count = working_view.working_changed_count if working_view is not None else None
    timeline = ledger.timeline_summary(
        current_revision=live_revision,
        working_changed_count=working_count or 0, has_git=has_git,
        can_compare_master=can_compare_master, active_scope=scope,
    )
    timeline.update(retainedScopes=_retained_scopes(auth))
    timeline["repositoryTurns"] = repository_turns(ledger, sources, timeline=timeline)
    if working_count is None:
        timeline.pop("workingChangedCount", None)
    return timeline


def _legacy_relation_before_snapshot(auth, workspace, ann_mtime_ns):
    """从同一次扫描的 HEAD 向前查找保存旧白话时的版本，避免把提交后的源码当成旧依据。"""
    root = Path(auth["path"])
    head = workspace.baseline_revision
    if ann_mtime_ns is None or not head:
        return None
    common_raw = native_atlas._git(
        root, ["rev-parse", "--git-common-dir"], accepted=(0, 1, 128), local_only=True,
    ).decode("utf-8", "replace").strip()
    common_dir = (root / common_raw).resolve() if common_raw else None
    def _obj_mtime_ns(sha):
        if common_dir is None:
            return None
        obj = common_dir / "objects" / sha[:2] / sha[2:]
        try:
            return int(obj.stat().st_mtime_ns)
        except OSError:
            return None

    # Git 时间只到秒。同一秒里可能有多次提交，按首父链继续翻页，
    # 用本机对象的写入时间区分先后。页长只控制单次输出，不限制回看深度。
    ann_sec = int(ann_mtime_ns // 1_000_000_000)
    cursor = head
    prior_head = None
    page_size = 16
    while prior_head is None:
        raw = native_atlas._git(
            root, ["log", "--first-parent", f"--until=@{ann_sec}", "-n", str(page_size), "--format=%H %ct", cursor],
            accepted=(0, 1, 128), local_only=True,
        )
        rows = raw.decode("ascii", "replace").splitlines()
        for line in rows:
            match = re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64}) (\d+)", line)
            if not match:
                return None
            sha, seconds = match.groups()
            written = _obj_mtime_ns(sha)
            if written is None or written <= ann_mtime_ns:
                prior_head = sha
                break
        if prior_head is None:
            if len(rows) < page_size:
                return None
            cursor = sha + "^1"

    if prior_head == head:
        prior_head = None
        # Windows 15.6ms 文件时钟同滴答保护：若位于功能分支且 HEAD 与 annotations.json 几乎同时落盘，回退核对与 master 的分叉基线。
        head_om = _obj_mtime_ns(head)
        master = _master_revision(root)
        if master and master != head and (head_om is None or head_om >= ann_mtime_ns - 100_000_000):
            mb = native_atlas._git(
                root, ["merge-base", head, master], accepted=(0, 1, 128), local_only=True,
            ).decode("ascii", "replace").strip()
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", mb) and mb != head:
                prior_head = mb
        # 标注晚于最近一次提交时，已有的 HEAD 快照就是依据，无需再解析一遍源码。
        if not prior_head and ((head_om is not None and head_om <= ann_mtime_ns) or int(seconds) < ann_sec):
            return workspace.before.snapshot
    if not prior_head or prior_head == head:
        return None
    protected = baseline.read_snapshot_guard()
    objects, links, _ = native_atlas._git_tree(root, prior_head, protected, local_only=True)
    saved = native_atlas._git_contents(root, objects, workspace.after.sources, local_only=True)
    parse_boundaries(saved.get(CONFIG_NAME), links=links)
    native_atlas._recheck(auth)
    with _engine(root, native_atlas._host_runtime()) as engine:
        prior_snap = _snapshot(engine, saved)
    return replace(prior_snap, project_root="")


def _annotated_graph(auth, workspace, store, notes, *, scope="working", run_id=None):
    """总览、补全计划和副核心共用同一份检出及旧白话依据。历史视图不登记工作区基线。"""
    before, after = workspace.before.snapshot, workspace.after.snapshot
    versions = store.legacy_relation_versions(notes, after.files)
    pinned, verified = store.load_legacy_relation_baselines(versions)
    history = anchor = None
    if scope == "working" and workspace.baseline_revision and versions.keys() - verified:
        anchor = store.legacy_relation_anchor_mtime_ns()
        history = _legacy_relation_before_snapshot(auth, workspace, anchor)
    observed = {}
    graph = build_graph(before, after, annotations=notes, turn_bundle=workspace.turn_bundle,
                        run_id=run_id, legacy_before=history,
                        comparison_available=before is not after,
                        legacy_relation_baselines=pinned, verified_legacy_keys=verified,
                        observed_legacy_baselines=observed)
    if observed and anchor is not None:
        store.remember_legacy_relation_baselines(observed, versions=versions, verified_at=anchor)
    return graph


def annotation_graph(auth, *, snapshots=None, guard=None):
    """供两个标注入口使用，不触发布局、发布或第二次源码扫描。"""
    root = Path(auth["path"])
    native_atlas._recheck(auth)
    workspace = None if snapshots else _workspace(auth, "working")
    if guard is not None:
        guard()
    store = AnnotationStore(root, shared_cache_root())
    notes = store.load()
    if snapshots:
        before, after = snapshots[:2]
        sources = snapshots[2] if len(snapshots) > 2 else {}
        head = _working_head(root) if store.has_legacy_relations(notes) and W.checkout_marker(root) else ""
        workspace = _Workspace(_Projection(before, {}), _Projection(after, sources), bool(head), head, "")
    native_atlas._recheck(auth)
    graph = _annotated_graph(auth, workspace, store, notes)
    return workspace.before.snapshot, workspace.after.snapshot, notes, graph


def _view_inputs(version, signature, branch, can_compare_master, timeline, shared_entry):
    if version is None:
        return None
    return _ViewInputs(version, signature, branch, can_compare_master, W.digest(_encode(timeline).encode()),
                       shared_entry["revision"] if shared_entry else None)


# revision 是这次生成的视图标识，区别于源码快照摘要和 scopeRevision。共享缓存只接收核对过授权的工作区视图。
def _make_view(auth, scope="working", *, previous=None):
    from .atlas_annotations import turn_ledger

    ledger = turn_ledger(auth)
    sources, bindings = _repository_sources(auth)
    version = None
    branch = ""
    cache = shared_cache_root()
    shared = None
    source = auth
    if scope in {"working", "master"}:
        root = Path(auth["path"])
        checkout = _live_inputs(auth, scope)
        shared = SharedProjects(cache) if (scope == "working" and checkout.has_git) else None
        version = checkout.version()
        can_compare_master = scope == "master" or bool(checkout.has_git and _master_revision(root))
        if shared and checkout.head:
            branch = native_atlas._git(root, ["symbolic-ref", "--quiet", "--short", "HEAD"], accepted=(0, 1),
                                       local_only=True).decode("utf-8").strip()
        if (previous is not None and previous.inputs.checkout == version
                and previous.timeline_sources == tuple(bindings.values())):
            timeline = _timeline(auth, scope, can_compare_master, previous.working_changed_count, ledger, sources,
                                 live_revision=previous.live_revision, has_git=checkout.has_git)
            signature = AnnotationStore(root, cache).disk_signature()
            current = shared.metadata(shared.project_id(root)) if shared else None
            if (not shared or current) and previous.inputs == _view_inputs(
                    version, signature, branch, can_compare_master, timeline, current):
                native_atlas._recheck(auth)
                for binding in bindings.values():
                    _recheck_source(auth, binding)
                return previous
        # 若检出有变化，用刚核对过的源码构建，不再扫一次磁盘。
        workspace = _workspace(auth, scope, checkout)
    elif scope.startswith("repo:"):
        # 标签和菜单归入口会话；历史轮次、白话和源码来自原会话的检出目录。
        selected = resolve_repository_turn(ledger, sources, scope)
        if selected is None:
            raise W.Problem("atlas_turn_missing", "当前仓库没有这条可读取的历史轮次，请刷新图谱", 404)
        key, origin, turn_id = selected
        source = bindings[key]
        workspace = _scope_workspace(source, f"turn:{turn_id}", origin)
        workspace = replace(workspace, turn_bundle=dict(workspace.turn_bundle, scopeId=scope),
                            notice="显示所选会话当时封存的源码。")
    else:
        workspace = _scope_workspace(auth, scope, ledger)
    root = Path(source["path"])
    annotations = AnnotationStore(root, cache)
    published = None
    revision = token_hex(32)
    if version is None:
        can_compare_master = bool(workspace.has_git and _master_revision(Path(auth["path"])))
    live_revision = workspace.after.snapshot.revision if workspace.after.kind == "live" else None
    for _ in range(2):
        notes, signature = annotations.snapshot()
        graph = _annotated_graph(source, workspace, annotations, notes,
                                 scope=scope, run_id=auth["conversationId"])
        graph["scope"]["projectRoot"] = str(root)
        changed = graph["overview"]["impact"]["changedFileCount"]
        timeline = _timeline(auth, scope, can_compare_master, changed, ledger, sources,
                             live_revision=live_revision, has_git=workspace.has_git)
        repo_info = resolve_git_repository(root) if workspace.has_git else None
        display_repo_name = repo_info["repoName"] if repo_info else root.name
        graph.update(
            runId=auth["conversationId"], revision=revision, activeScope=scope,
            projectName=display_repo_name, hasGit=workspace.has_git,
            canCompareMaster=can_compare_master, notice=workspace.notice,
            timeline=timeline,
        )
        sanitized = _redact_graph(graph)
        del graph
        native_atlas._recheck(auth)
        for binding in bindings.values():
            _recheck_source(auth, binding)
        if shared is None:
            break
        published = shared.publish(root, sanitized, host="Modot", branch=branch, annotation_signature=signature)
        if published is not None:
            break
    symbols = sanitized.pop("symbols")
    pages = {"overview": _encode(sanitized)}
    versions = _file_versions(workspace)
    return _View(revision, pages, _locations(workspace.before.snapshot, workspace.after.snapshot, versions),
                 workspace.after.snapshot.files, versions,
                 {node["id"]: (node["startLine"], node["endLine"]) for node in workspace.before.snapshot.nodes},
                 frozenset(node["id"] for node in workspace.after.snapshot.nodes),
                 sanitized["overview"], symbols, workspace.after.kind == "live",
                 working_changed_count=changed if scope == "working" else None,
                 source_auth=source if source is not auth else None,
                 timeline_sources=tuple(bindings.values()), live_revision=live_revision,
                 inputs=_view_inputs(version, signature, branch, can_compare_master, timeline, published))


def _encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _cached_view(key):
    with _CACHE_LOCK:
        view = _VIEWS.get(key)
        if view is None:
            raise W.Problem("atlas_changed", "图谱版本已变化或过期，请刷新图谱", 409)
        _VIEWS.move_to_end(key)
        return view


def _remember(key, view):
    with _CACHE_LOCK:
        _VIEWS[key] = view
        _VIEWS.move_to_end(key)
        while len(_VIEWS) > _MAX_VIEWS:
            _VIEWS.popitem(last=False)


def _read_version(auth, path, version):
    if version is None:
        return None
    root = Path(auth["path"])
    if version.kind == "live":
        try:
            raw = native_atlas.read_project_bytes(root, path)
        except FileNotFoundError:
            raw = None
    elif version.kind == "git":
        raw = native_atlas._git_contents(root, {path: version.reference}, {}, local_only=True)[path]
    elif version.kind == "retained":
        raw = change_history.raw_content(version.reference)
    else:
        from .atlas_annotations import turn_ledger

        raw = turn_ledger(auth).read_blob(version.reference)
    if raw is None or W.digest(raw) != version.digest:
        raise W.Problem("atlas_changed", "源码已不属于所选图谱版本，请刷新图谱", 409)
    return raw


def _source(auth, view, symbol):
    entry = view.locations.get(symbol)
    if entry is None:
        raise W.Problem("atlas_symbol", "此符号不属于所选图谱版本", 404)
    if not native_atlas.allowed_path(Path(auth["path"]), entry.path):
        raise W.Problem("resource_denied", "所选图谱源码不可读取", 403)
    raw = _read_version(auth, entry.path, entry.version)
    suffix = Path(entry.path).suffix.casefold()
    text = leaks.redact_source(_source_text(raw, suffix))
    line_breaks = r"\r\n?|\n" if suffix == ".py" else r"\r\n?|[\n\u2028\u2029]"
    lines = re.split(line_breaks, text)
    native_atlas._recheck(auth)
    return dict(path=entry.path, startLine=entry.first, endLine=entry.last,
                text="\n".join(lines[entry.first - 1:entry.last]),
                sha256=entry.version.digest, historical=entry.version.kind != "live")


def _diff_text(auth, view, path, versions):
    root = Path(auth["path"])
    if not native_atlas.allowed_path(root, path):
        raise W.Problem("resource_denied", "所选图谱源码不可读取", 403)
    if view.live and versions.after is None:
        try:
            native_atlas.read_project_bytes(root, path)
        except FileNotFoundError:
            pass
        else:
            raise W.Problem("atlas_changed", "文件已变化，请刷新后重新比较。", 409)
    after = _read_version(auth, path, versions.after)
    before = after if versions.before == versions.after else _read_version(auth, path, versions.before)
    suffix = Path(path).suffix.casefold()
    return tuple(leaks.redact_source(_source_text(raw, suffix)) if raw is not None else None
                 for raw in (before, after))


def _diff(auth, view, path, *, symbol=None):
    entry = view.locations.get(symbol) if symbol is not None else None
    if symbol is not None and entry is None:
        raise W.Problem("atlas_symbol", "此符号不属于所选图谱版本", 404)
    if entry is not None:
        path = entry.path
    versions = view.versions.get(path)
    if versions is None:
        raise W.Problem("atlas_diff", "此文件不属于所选图谱版本", 404)
    before, after = _diff_text(auth, view, path, versions)
    if entry is None:
        text = unified_source_diff(path, before, after)
    else:
        after_span = (entry.first, entry.last) if symbol in view.after_symbols else None
        text = symbol_unified_diff(path, before, after, view.before_spans.get(symbol), after_span)
    return {"path": path, "text": text}


def _file_symbols(auth, view, path):
    if path not in view.versions:
        raise W.Problem("atlas_symbol", "此文件不属于所选图谱版本", 404)
    if not native_atlas.allowed_path(Path(auth["path"]), path):
        raise W.Problem("resource_denied", "所选图谱源码不可读取", 403)
    symbols = view.symbols
    nodes = [node for node in symbols["nodes"] if node["path"] == path]
    internal = [edge for edge in symbols["internalEdges"] if edge["path"] == path]
    external = [edge for edge in symbols["externalEdges"] if path in
                (edge.get("sourcePath"), edge.get("targetPath"))]
    peer_ids = {edge[key] for edge in external for key in ("source", "target")}
    peers = [_peer(node) for node in symbols["nodes"] if node["id"] in peer_ids and node["path"] != path]
    return dict(path=path, nodes=nodes, internalEdges=internal, externalEdges=external, peerNodes=peers)


def _peer(node):
    return dict(id=node["id"], path=node["path"], name=node["name"],
                qualifiedName=node.get("qualifiedName", node["name"]), kind=node.get("kind", "function"),
                startLine=node.get("startLine", 1), endLine=node.get("endLine", 1))


def _search_fields(item):
    name = item.get("qualifiedName") or item.get("name") or Path(item["path"]).name
    description = item.get("summary") or item.get("doc") or item.get("scope") or ""
    return name, description


def _search_entry(item, reference, *, shared_kind=None):
    # 共享项目原先在画布内按层搜索，会话图按展示名称和说明搜索。
    # 保留各自原有的命中顺序，新增字段只补空位，避免挤掉第 40 条。
    name = item.get("name")
    path = item.get("path")
    summary = item.get("summary")
    facts = item.get("facts") or ()
    capabilities = item.get("capabilities") or ()
    if shared_kind == "symbol":
        primary = (name, item.get("qualifiedName"), path, item.get("doc"))
    elif shared_kind == "module":
        primary = (item.get("id"), name, summary, *capabilities)
    elif shared_kind == "submodule":
        primary = (name, item.get("moduleId"), summary)
    elif shared_kind == "file":
        primary = (path, summary, *facts)
    else:
        primary = (*_search_fields(item), path, item.get("id"), item.get("moduleId"), *(facts or capabilities))
    fields = (name, item.get("qualifiedName"), path, item.get("id"), item.get("moduleId"),
              summary, item.get("doc"), item.get("scope"), *facts, *capabilities)
    text = " ".join(filter(None, primary))
    extra = " ".join(field for field in fields if field and field not in primary)
    return (text.casefold().encode("utf-8"), extra.casefold().encode("utf-8"),
            item.get("change", "unchanged") != "unchanged", bool(item.get("orphan")), reference)


def _search_graph(overview, symbol_entries, query, mode, resolve, *, shared=False):
    keyword = query.strip().casefold()
    term = keyword.encode("utf-8")
    matches, additional = [], []
    total = 0
    groups = (("module", "功能", overview.get("modules", ())),
              ("submodule", "结构", overview.get("submodules", ())),
              ("file", "代码", overview["files"]),
              ("symbol", "函数", None))
    for kind, tag, rows in groups:
        if mode == "orphan" and kind != "symbol":
            continue
        entries = symbol_entries if kind == "symbol" else (
            _search_entry(row, row, shared_kind=kind if shared else None) for row in rows)
        for text, extra, changed, orphan, ref in entries:
            if (mode == "changed" and not changed) or (mode == "orphan" and not orphan):
                continue
            if not term or term in text:
                bucket = matches
            elif term in extra:
                bucket = additional
            else:
                continue
            total += 1
            if len(bucket) < 40:
                bucket.append((kind, tag, ref))

    # 共享图只按字节位置读取最终展示的节点，后面的命中只参与计数。
    results = []
    for kind, tag, ref in (matches + additional)[:40]:
        item = resolve(ref) if kind == "symbol" else ref
        path = item.get("path")
        name, description = _search_fields(item)
        if kind == "symbol" and item.get("doc"):
            # 共享预览原来展示原注释，搜索白话时让用户能看见命中的那句话。
            if shared:
                description = item["doc"]
            if keyword and keyword not in description.casefold():
                for source in (item.get("summary"), item["doc"]):
                    if source and keyword in source.casefold():
                        description = source
                        break
        location = f"{path}:{item['startLine']}" if kind == "symbol" else path
        result = dict(kind=kind, tag=tag, id=item.get("id") or path, name=name,
                      sub=f"{location} · {description}" if location and description else location or description)
        if path:
            result["path"] = path
        if kind == "module":
            result["moduleId"] = item["id"]
        if kind == "submodule":
            result["submoduleId"] = item["id"]
        for field in ("moduleId", "submoduleId"):
            if item.get(field):
                result[field] = item[field]
        results.append(result)
    return dict(results=results, totalMatched=total)


def _search(view, query, mode):
    nodes = (_search_entry(node, node) for node in view.symbols["nodes"])
    return _search_graph(view.overview, nodes, query, mode, lambda node: node)


def _query_args(query):
    if any(len(values) != 1 or (key != "query" and not values[0]) for key, values in query.items()):
        raise W.Problem("atlas_arguments", "图谱预览参数缺失或重复")
    args = {key: values[0] for key, values in query.items()}
    # HTTP 的 parse_qs 会省略 query=，空搜索仍应按所选筛选项列出结果。
    if args.get("section") == "search":
        args.setdefault("query", "")
    return args


def _page_offset(args):
    offset = args.get("offset")
    page_revision = args.get("pageRevision")
    if (offset is None) != (page_revision is None) or (offset is not None and (
            not re.fullmatch(r"[1-9][0-9]{0,11}", offset) or not re.fullmatch(r"[0-9a-f]{64}", page_revision))):
        raise W.Problem("atlas_cursor", "图谱续读位置无效")
    return int(offset or 0)


def _page_arguments(query, required):
    args = _query_args(query)
    if not required <= args.keys() <= required | {"offset", "pageRevision"}:
        raise W.Problem("atlas_arguments", "图谱预览请求缺少参数或包含未知字段")
    return args, _page_offset(args)


class _SymbolPages:
    """按原字符偏移续读，各批独立保存，避免一条表情把几十 MB 的符号串整体扩成四倍。"""

    def __init__(self, symbols, encode):
        self.parts = tuple(symbol_chunks(symbols, encode))
        self.size = sum(map(len, self.parts))

    def __len__(self):
        return self.size

    def page(self, start, end):
        pieces = []
        for part in self.parts:
            if start < len(part):
                pieces.append(part[max(start, 0):end])
            start -= len(part)
            end -= len(part)
            if end <= 0:
                break
        return "".join(pieces)


# content 是已序列化的 JSON。offset 与 page_chars 都按 Python 字符切片，
# pageRevision 绑定视图、区段及文件/符号，供客户端在续页时核对没有串读。
def _page(content, revision, section, args, offset, page_chars):
    target = args.get("path") or args.get("symbolId")
    key = f"{revision}:{section}" + (f":{target}" if target else "")
    page_revision = W.digest(key.encode("utf-8"))
    if args.get("pageRevision", page_revision) != page_revision:
        raise W.Problem("atlas_changed", "续读期间图谱已更新，请刷新图谱", 409)
    if offset >= len(content):
        raise W.Problem("atlas_cursor", "图谱续读位置已超出当前图谱")
    end = offset + page_chars
    return dict(pageRevision=page_revision, offset=offset,
                nextOffset=end if end < len(content) else None,
                chunk=content.page(offset, end) if isinstance(content, _SymbolPages) else content[offset:end])


def _arguments(query):
    args = _query_args(query)
    section = args.get("section")
    common = {"resourceId", "scopeRevision", "section"}
    if section == "source":
        required = common | {"revision", "symbolId"}
        optional = {"scope"}
    elif section == "receipts":
        required = common | {"revision", "runId"}
        optional = {"scope"}
    elif section == "shared":
        required = common
        optional = set()
    elif section == "search":
        required = common | {"revision", "query"}
        optional = {"scope", "filter"}
    elif section in {"overview", "symbols", "fileSymbols", "diff", "symbolDiff"}:
        required = common | ({"revision"} if section != "overview" else set())
        if section in {"fileSymbols", "diff"}:
            required.add("path")
        if section == "symbolDiff":
            required.add("symbolId")
        optional = {"scope", "offset", "pageRevision"}
    else:
        raise W.Problem("atlas_arguments", "请选择图谱总览、符号、源码或检查回执")
    if not required <= args.keys() <= required | optional:
        raise W.Problem("atlas_arguments", "图谱预览请求缺少参数或包含未知字段")
    scope = args.get("scope", "working")
    if scope not in _SCOPES and not _RETAINED_SCOPE.fullmatch(scope):
        raise W.Problem("atlas_arguments", "图谱范围无效")
    if args.get("filter", "all") not in {"all", "changed", "orphan"}:
        raise W.Problem("atlas_arguments", "图谱搜索范围无效")
    return args, _page_offset(args)


def _view_key(auth, scope="working"):
    return (auth["conversationId"], auth["resourceId"], auth["scopeRevision"],
            auth["path"], auth["projectId"], scope)


def _overview(auth, scope, *, display=True):
    key = _view_key(auth, scope)
    if scope not in {"working", "master"}:
        view = _make_view(auth, scope)
        _remember(key, view)
        return view
    # 切走不会终止已经开始的首图请求。仅同一授权、同一检出、同一范围的
    # 重叠请求排在一起；别的会话和已有图谱的续页不必等待。
    with _CACHE_LOCK:
        pending = _PENDING_VIEWS.get(key)
        if pending is None:
            pending = _PENDING_VIEWS[key] = _PendingView(view=_VIEWS.get(key))
        pending.users += 1
    try:
        with pending.lock:
            pending.view = _make_view(auth, scope, previous=pending.view)
            if display:
                _remember(key, pending.view)
            return pending.view
    finally:
        with _CACHE_LOCK:
            pending.users -= 1
            if not pending.users:
                del _PENDING_VIEWS[key]


def _publish_pending(path):
    while True:
        with _PUBLICATION_LOCK:
            auth = _PUBLICATIONS[path]
            if auth is None:
                del _PUBLICATIONS[path]
                return
            _PUBLICATIONS[path] = None
        try:
            native_atlas._recheck(auth)
            with native_atlas._safe_errors():
                _overview(auth, "working", display=False)
        except (W.Problem, ValueError):
            _LOG.warning("Shared Atlas graph refresh failed", exc_info=True)


# 每个实际检出路径最多一个发布线程；运行期间的新请求会替换该路径下一次要发布的授权绑定。
def _queue_publication(auth):
    path = auth["path"]
    with _PUBLICATION_LOCK:
        running = path in _PUBLICATIONS
        _PUBLICATIONS[path] = auth
    if not running:
        Thread(target=_publish_pending, args=(path,), daemon=True, name="atlas-shared-refresh").start()


def refresh_if_shared(auth):
    if not Path(auth["path"]).is_dir():
        return False
    store = SharedProjects()
    if not store.metadata(store.project_id(auth["path"])):
        return False
    _queue_publication(auth)
    return True


# action 来自工作间路由。手动编辑白话时，body.revision 指界面打开的图谱，
# body.path 指工作区图谱中的相对文件路径；保存还会复核该文件当前指纹。
def update(conversation_id, action, body):
    auth = native_atlas.authority(conversation_id, body.get("resourceId"), body.get("scopeRevision"))
    root = Path(auth["path"])
    store = SharedProjects()
    if action == "publish":
        return {"scheduled": refresh_if_shared(auth)}
    view = _cached_view(_view_key(auth))
    if body.get("revision") != view.revision:
        raise W.Problem("atlas_changed", "图谱版本已变化，请刷新图谱", 409)
    path, text = body.get("path"), body.get("summary")
    if not isinstance(path, str) or not isinstance(text, str) or not text.strip():
        raise W.Problem("atlas_arguments", "请选择源码文件并填写白话说明。")
    fingerprint = view.file_fingerprints.get(path)
    if not fingerprint:
        raise W.Problem("atlas_arguments", "所选文件不在当前图谱。")
    with native_atlas._safe_errors():
        if source_digest(native_atlas.read_project_bytes(root, path)) != fingerprint:
            raise W.Problem("atlas_changed", "所选文件已修改，请刷新图谱", 409)
        native_atlas._recheck(auth)
        try:
            saved = AnnotationStore(root, store.cache_root).apply(
                [{"targetType": "file", "target": path, "summary": leaks.redact_source(text)}],
                live_files={path: fingerprint}, live_modules={},
            )
        except ValueError as error:
            raise W.Problem("atlas_arguments", str(error)) from error
    _queue_publication(auth)
    return {"saved": saved}


# 首次总览构建并缓存视图；续页、源码、符号和检查回执沿用此前的视图绑定，逐次核对会话资料范围。
def get(conversation_id, query, *, page_chars):
    args, offset = _arguments(query)
    section = args["section"]
    auth = native_atlas.authority(conversation_id, args["resourceId"], args["scopeRevision"])
    if section == "shared":
        store = SharedProjects()
        return store.metadata(store.project_id(auth["path"]))
    scope = args.get("scope", "working")
    with native_atlas._safe_errors():
        try:
            if section == "overview" and not offset:
                view = _overview(auth, scope)
            else:
                view = _cached_view(_view_key(auth, scope))
            if args.get("revision", view.revision) != view.revision:
                raise W.Problem("atlas_changed", "图谱版本已变化，请刷新图谱", 409)
            source = auth
            if section == "overview" and offset:
                for binding in view.timeline_sources:
                    _recheck_source(auth, binding)
            if scope.startswith("repo:"):
                source = view.source_auth
                if section != "overview":
                    _recheck_source(auth, source)
            if section == "source":
                return _source(source, view, args["symbolId"])
            if section == "receipts":
                run = args["runId"]
                receipts = atlas_observations.retained_receipts(source, run)
                native_atlas._recheck(auth)
                return {"runId": run, "receipts": _redact_graph(receipts)}
            if section == "search":
                results = _search(view, args["query"], args.get("filter", "all"))
                native_atlas._recheck(auth)
                return results
            if section == "fileSymbols":
                content = _encode(_file_symbols(source, view, args["path"]))
            elif section in {"diff", "symbolDiff"}:
                content = _encode(_diff(source, view, args.get("path"), symbol=args.get("symbolId")))
            else:
                content = view.symbol_pages if section == "symbols" else view.pages[section]
            native_atlas._recheck(auth)
            return _page(content, view.revision, section, args, offset, page_chars)
        except (BoundaryError, TypeScriptExtractionError) as error:
            raise W.Problem("atlas_source_invalid", "图谱预览无法核对源码、边界配置或编译器", 409) from error
