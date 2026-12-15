"""Read the Atlas for an explicitly selected Modot conversation checkout."""

# Modot 宿主负责从当前会话确认检出目录、读取源码并核对版本。图谱分层和绘制由预览核心与画布负责。
from contextlib import contextmanager
from hashlib import sha1, sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from . import baseline, change_history, change_ranges, index, project_workroom
from . import workbench as W
from .filelock import read_text
from .windows_paths import io_path, resolve_path


# This is fixed relative to the trusted backend, never to the selected project.
_BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_BACKEND / "atlas-core"))
from atlas_core.boundaries import (  # noqa: E402
    BoundaryError, CONFIG_NAME, checked_source, is_excluded, open_source, parse_boundaries,
)
from atlas_core.engine import AtlasEngine, ScanLimits  # noqa: E402
from atlas_core.ts_extractor import TypeScriptExtractionError, TypeScriptExtractor, accepts_source  # noqa: E402


_LIMITS = ScanLimits(index.MAX_FILE, change_history.MAX_FILES)
_GIT_ROUTE = frozenset((
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX", "GIT_NAMESPACE",
))
_JS_SUFFIXES = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
_COMPACT_GIT_INDEX_BYTES = 64 * 1024


def _overlap_git_reads(root):
    # On compact checkouts the subprocess startups outweigh the reads. Large
    # scans keep their serial Git reads to avoid competing for filesystem IO.
    try:
        info = io_path(root / ".git" / "index").stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size <= _COMPACT_GIT_INDEX_BYTES


class _NativeEngine(AtlasEngine):
    def _cache(self, snapshot):
        # Change history already owns these retained inputs.
        pass


# conversation_id 来自工作间路由，resource_id 指向该会话已选的代码资料。
# scope_revision 取自工作间 context，用于确认权限和检出目录仍对应用户选择的范围。
def authority(conversation_id, resource_id, scope_revision):
    if not all(isinstance(value, str) and value for value in (conversation_id, resource_id, scope_revision)):
        raise W.Problem("atlas_scope", "请在当前会话选择代码目录后打开图谱", 400)
    selected = project_workroom.context(conversation_id)
    if selected["status"] != "ready":
        raise W.Problem("resource_denied", "当前会话无法访问此代码图谱", 403)
    if selected["scopeRevision"] != scope_revision:
        raise W.Problem("workroom_changed", "会话的代码目录范围已变化，请刷新图谱", 409)
    item = next((row for row in selected["roots"] if row["resourceId"] == resource_id), None)
    if not item:
        raise W.Problem("resource_denied", "代码目录不在当前会话范围", 403)
    path = Path(item["path"])
    try:
        canonical = path.is_absolute() and resolve_path(path, strict=True) == path and io_path(path).is_dir()
    except (OSError, RuntimeError, ValueError):
        canonical = False
    if not canonical:
        raise W.Problem("resource_moved", "代码目录已移动或链接目标变化", 409)
    return dict(conversationId=conversation_id, resourceId=resource_id, scopeRevision=scope_revision,
                path=str(path), projectId=(selected["project"] or {}).get("id"))


# auth 是 authority 返回的绑定；跨扫描、模型请求或落盘之前要重新核对整个绑定。
def _recheck(auth):
    current = authority(auth["conversationId"], auth["resourceId"], auth["scopeRevision"])
    if current != auth:
        raise W.Problem("workroom_changed", "会话的代码目录范围已变化，请刷新图谱", 409)


def _selected_path(root, relative, protected):
    if relative != CONFIG_NAME and Path(relative).suffix.casefold() != ".py" and not accepts_source(relative):
        return False
    return index.atlas_allowed_path(root, relative, protected) and not is_excluded(relative)


def _kind_stamp(stat_result):
    return stat_result.st_dev, stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns, stat_result.st_ctime_ns


def _paths(root, protected):
    for candidate in index._project_files(root, overlap_git=_overlap_git_reads(root)):
        name = candidate.as_posix()
        if _selected_path(root, name, protected):
            yield name
    # An explicit boundary config is authoritative even when ignored by Git.
    try:
        io_path(root / CONFIG_NAME).lstat()
    except FileNotFoundError:
        return
    if not _selected_path(root, CONFIG_NAME, protected):
        raise BoundaryError("atlas.boundaries.json 不属于可读取范围")
    yield CONFIG_NAME


def _read_source(root, name, *, checked=None):
    with checked.open() if checked is not None else open_source(root, name) as stream:
        raw = stream.read(_LIMITS.max_file_bytes + 1)
    if len(raw) > _LIMITS.max_file_bytes:
        raise W.Problem("atlas_capacity", "图谱源文件超过可读取大小，请缩小对应代码目录", 413)
    return raw


# 前次扫描的源码字节 previous 与文件状态 stamps 按相对路径对应。pending 是明确要求重读的路径，
# protected 来自项目基线的保护规则。返回本次源码、观测到的文件状态和是否因单文件容量跳过。
def _live_sources(root, previous, stamps, pending, protected):
    sources, observed, skipped = {}, {}, False
    size = 0
    for name in sorted(set(_paths(root, protected))):
        try:
            source = checked_source(root, name)
            info = source.info
        except FileNotFoundError:
            if name == CONFIG_NAME:
                raise BoundaryError("图谱规则在读取期间发生变化")
            continue
        except BoundaryError:
            if name == CONFIG_NAME:
                raise
            continue
        if info.st_size > _LIMITS.max_file_bytes:
            if name == CONFIG_NAME:
                raise BoundaryError("atlas.boundaries.json 超过最大可读取大小")
            skipped = True
            continue
        if len(sources) == _LIMITS.max_files or size + info.st_size > change_history.MAX_SOURCE_BYTES:
            raise W.Problem("atlas_capacity", "已选目录的图谱源码超过读取容量，请选择更小的代码目录", 413)
        observed[name] = _kind_stamp(info)
        raw = (previous[name] if observed[name] == stamps.get(name) and name not in pending
               else _read_source(root, name, checked=source))
        if _kind_stamp(io_path(source.path).lstat()) != observed[name]:
            raise W.Problem("atlas_changed", "图谱扫描期间文件版本变化，请刷新", 409)
        size += len(raw)
        sources[name] = raw
    # Rules are checked against real link metadata even when unchanged on disk.
    parse_boundaries(sources.get(CONFIG_NAME), root=root)
    return sources, observed, skipped


def _host_runtime():
    node = os.environ.get("MODOT_ATLAS_NODE") or os.environ.get("HARNESS_ATLAS_NODE")
    compiler = os.environ.get("MODOT_ATLAS_COMPILER") or os.environ.get("HARNESS_ATLAS_TYPESCRIPT")
    mode = os.environ.get("HARNESS_ATLAS_NODE_MODE")
    desktop = _BACKEND / "desktop"
    if not compiler:
        candidates = [
            _BACKEND / "atlas-core" / "compiler" / "lib" / "typescript.js",
            desktop / "renderer-v2" / "node_modules" / "typescript" / "lib" / "typescript.js",
            desktop / "node_modules" / "typescript" / "lib" / "typescript.js",
        ]
        compiler = next((path for path in candidates if path.is_file()), None)
    if not compiler:
        from . import plugins, workroom_language
        record = workroom_language.record(plugins.state(), "typescript")
        if record["installed"] and record["enabled"]:
            directory = Path(workroom_language.runtime("typescript", record)["library"])
            expected = directory / "typescript.js"
            if expected.is_file() and expected.resolve() == expected:
                compiler = expected
    if not node:
        node = shutil.which("node")
        if not node:
            expected = desktop / "node_modules" / "electron" / "dist" / (
                "electron.exe" if os.name == "nt" else "electron")
            if expected.is_file():
                node = expected
    if not node or not compiler:
        return ()
    node, compiler = Path(node), Path(compiler)
    if compiler.is_dir():
        compiler = compiler / "typescript.js"
    if not node.is_absolute() or not compiler.is_absolute() or not node.is_file() or not compiler.is_file():
        return ()
    return node, compiler, mode, _kind_stamp(node.stat()), _kind_stamp(compiler.stat())


def _engine(root, runtime):
    extractor = TypeScriptExtractor(*runtime[:2], electron=runtime[2] == "electron") if runtime else None
    return _NativeEngine(root, index.atlas_graph_path(root).parent, _LIMITS, typescript=extractor)


def _close(engine):
    if engine.typescript is not None:
        engine.typescript.close()


def _extract(engine, sources):
    has_typescript = any(Path(path).suffix.casefold() in _JS_SUFFIXES for path in sources)
    worker = engine.typescript
    if worker is None:
        selected = {path: raw for path, raw in sources.items() if Path(path).suffix.casefold() not in _JS_SUFFIXES}
        return engine.snapshot_sources(selected), has_typescript
    if has_typescript:
        return engine.snapshot_sources(sources), False
    worker.close()
    engine.typescript = None
    try:
        return engine.snapshot_sources(sources), False
    finally:
        engine.typescript = worker


def allowed_path(root, relative):
    return (_selected_path(root, relative, baseline.read_snapshot_guard())
            and (relative == CONFIG_NAME or relative not in _ignored(root, {relative})))


def _bounded_project_bytes(root, relative, project_view):
    if project_view is None:
        return _read_source(root, relative)
    if project_view.project != root:
        raise W.Problem("resource_denied", "暂存源码不属于所选检出目录", 403)
    raw = project_view.read(relative, 0, _LIMITS.max_file_bytes + 1)
    if len(raw) > _LIMITS.max_file_bytes:
        raise W.Problem("atlas_capacity", "暂存源码超过图谱单文件容量", 413)
    return raw


def read_project_bytes(root, relative, *, project_view=None):
    if not allowed_path(root, relative):
        raise W.Problem("resource_denied", "所选图谱源码不可读取", 403)
    return _bounded_project_bytes(root, relative, project_view)


def _git(root, args, input=None, accepted=(0,), *, local_only=False):
    exe = W.git_exe()
    if not exe:
        raise W.Problem("atlas_git", "当前目录有 Git 记录，但宿主 Git 不可用", 503)
    env = {name: value for name, value in os.environ.items() if name.upper() not in _GIT_ROUTE}
    if local_only:
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    result = subprocess.run([exe, "--no-replace-objects", "--no-optional-locks", "-c", "core.longpaths=true",
                             "-c", "core.fsmonitor=false", "-C", str(root), *args],
                            input=input, capture_output=True, check=False, timeout=40,
                            env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode not in accepted:
        raise W.Problem("atlas_git", "宿主 Git 无法读取当前代码目录的已留存版本", 409)
    return result.stdout


def _ignored(root, paths):
    if not paths:
        return set()
    request = b"".join(name.encode("utf-8") + b"\0" for name in sorted(paths))
    args = ["check-ignore", "--no-index", "-z", "--stdin"]
    if W.checkout_marker(root) is not None:
        output = _git(root, args, request, accepted=(0, 1))
    else:
        # Use the same Git ignore interpretation as the text index for folders
        # without a checkout marker. Only ancestors of the proposed paths matter.
        parents = {parent for name in paths for parent in Path(name).parents}
        if not any(io_path(root / parent / ".gitignore").is_file() for parent in parents):
            return set()
        with tempfile.TemporaryDirectory(prefix="modot-atlas-rules-") as metadata:
            _git(root, ["-c", "init.templateDir=", "init", "--quiet", "--bare", metadata])
            output = _git(root, ["--git-dir=" + metadata, "--work-tree=" + str(root), *args],
                          request, accepted=(0, 1))
    return {value.decode("utf-8") for value in output.split(b"\0") if value}


def _git_tree(root, revision, protected, *, local_only=False):
    objects, links, skipped, total = {}, set(), False, 0
    for entry in _git(root, ["ls-tree", "-rlz", revision, "--", "."], local_only=local_only).split(b"\0"):
        if not entry:
            continue
        head, encoded = entry.split(b"\t", 1)
        mode, kind, object_id, size = head.split()
        path = encoded.decode("utf-8")
        if not _selected_path(root, path, protected):
            continue
        if mode == b"120000":
            if path == CONFIG_NAME:
                raise BoundaryError("Git 基线的 atlas.boundaries.json 是链接")
            links.add(path)
            continue
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            continue
        size = int(size)
        if size > _LIMITS.max_file_bytes:
            if path == CONFIG_NAME:
                raise BoundaryError("Git 基线的 atlas.boundaries.json 超过最大可读取大小")
            skipped = True
            continue
        if len(objects) == _LIMITS.max_files or total + size > change_history.MAX_SOURCE_BYTES:
            raise W.Problem("atlas_capacity", "Git 基线超过图谱源码容量，请选择更小的代码目录", 413)
        objects[path] = (object_id, size)
        total += size
    ignored = _ignored(root, objects.keys() - {CONFIG_NAME})
    return {path: meta for path, meta in objects.items() if path not in ignored}, links, skipped


def _git_contents(root, objects, current, *, local_only=False):
    sources, requested = {}, {}
    for path, (oid, size) in objects.items():
        if path in current:
            raw = current[path]
            if len(raw) == size:
                payload = b"blob " + str(size).encode("ascii") + b"\0" + raw
                digest = (sha1(payload) if len(oid) == 40 else sha256(payload)).hexdigest().encode("ascii")
                if digest == oid:
                    sources[path] = raw
                    continue
        requested[path] = (oid, size)
    if requested:
        output = _git(root, ["cat-file", "--batch"], b"".join(oid + b"\n" for oid, _ in requested.values()),
                      local_only=local_only)
        stream = BytesIO(output)
        for path, (oid, size) in requested.items():
            if stream.readline() != oid + b" blob " + str(size).encode("ascii") + b"\n":
                raise BoundaryError("Git 源文件与基线对象不一致")
            raw = stream.read(size)
            if len(raw) != size or stream.read(1) != b"\n":
                raise BoundaryError("Git 基线文件未返回完整")
            sources[path] = raw
    return sources


# directory 是本次运行的记录目录。用 run_id 核对暂存写回回执，只将已确认写回的路径交给图谱副核心。
def sidecar_after_writeback(directory, run_id):
    """Use the finished run's published writeback receipt in the host process."""
    from . import atlas_sidecar, native_atlas_preview, projects

    state = json.loads(read_text(directory / "session.json"))
    if state.get("projectWritebackRunId") != run_id:
        return
    published = [row for row in state.get("projectWriteback", [])
                 if row.get("state") == "published" and row.get("paths") and row.get("resourceId")]
    if not published:
        return
    selected = projects.scope(directory.name)
    captured = {item["id"]: item.get("path") for item in (selected.get("lastRun") or {}).get("resources", [])
                if item.get("kind") == "code"}
    protected = baseline.read_snapshot_guard()
    for row in published:
        resource_id = row["resourceId"]
        if resource_id not in captured:
            continue
        try:
            auth = authority(directory.name, resource_id, selected["revision"])
        except W.Problem:
            continue
        if auth["path"] != captured[resource_id]:
            continue
        paths = tuple(path for path in row["paths"]
                      if isinstance(path, str) and _selected_path(Path(auth["path"]), path, protected))
        if paths:
            atlas_sidecar.maybe_schedule(auth, mode="incremental", changed_files=paths)
            native_atlas_preview.refresh_if_shared(auth)


def _retained_sources(file_versions):
    result, size = {}, 0
    for path, meta in sorted(file_versions.items()):
        if meta["kind"] == "absent":
            continue
        if meta["kind"] != "text" or meta.get("bytes", 0) > _LIMITS.max_file_bytes:
            if path == CONFIG_NAME:
                raise BoundaryError("保留的 atlas.boundaries.json 不可读取")
            continue
        try:
            raw = change_history.raw_content(meta)
        except W.Problem:
            if path == CONFIG_NAME:
                raise
            continue
        size += len(raw)
        if len(result) == _LIMITS.max_files or size > change_history.MAX_SOURCE_BYTES:
            raise W.Problem("atlas_capacity", "保留历史的图谱源码超过读取容量，请缩小范围", 413)
        result[path] = raw
    return result


def retained_snapshot(auth, run_id):
    root = Path(auth["path"])
    protected = baseline.read_snapshot_guard()
    record = change_ranges.materialize(auth["conversationId"], auth["resourceId"], "run", run_id)
    if record["resourcePath"] != auth["path"]:
        raise W.Problem("workroom_changed", "保留的审查版本属于另一检出目录", 409)
    with change_history.database() as db:
        stored = change_history.load_snapshot(db, record["baseline"])
    after = {**stored["files"], **{row["path"]: row["after"] for row in record["files"]}}
    approved = {path for path in after if _selected_path(root, path, protected)}
    approved -= _ignored(root, approved - {CONFIG_NAME})
    sources = _retained_sources({path: after[path] for path in approved})
    one_off = _engine(root, _host_runtime())
    try:
        snapshot, _ = _extract(one_off, sources)
    finally:
        _close(one_off)
    coverage = "explicit-targets" if record.get("projectBaseline") == "unavailable" else "retained"
    return snapshot, sources, coverage


@contextmanager
def _safe_errors():
    try:
        yield
    except (BoundaryError, SyntaxError, UnicodeError, TypeScriptExtractionError) as error:
        raise W.Problem("atlas_source_invalid", "图谱源码、边界配置或编译器无法校验：" + str(error), 409) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise W.Problem("atlas_source_unavailable", "图谱源文件或宿主索引当前不可读取", 409) from error
