"""Build deterministic snapshots from approved source files and Git trees."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property, lru_cache
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import tokenize
from zipfile import BadZipFile, ZipFile

from .boundaries import (
    BoundaryError, CONFIG_NAME, _stamp, checked_path, is_excluded, is_link, load_boundaries,
    io_path, module_for, open_source, parse_boundaries, project_path_parts, project_root, resolved_path,
)
from .python_extractor import PythonExtractor
from .ts_extractor import TypeScriptExtractor, accepts_source


ATLAS_GRAPH_VERSION = "modot.atlas/2"
_TS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"})
_CALL_EDGES = frozenset({"call", "jsx", "route", "tool"})
_WORKTREE_CACHE_VERSION = 3
_SNAPSHOT_CACHE_VERSION = 3
_KNOWN_BINARY_SUFFIXES = frozenset({
    # Images and audio/video containers. The textual .svg and code .ts/.mts stay in scope.
    ".avif", ".bmp", ".gif", ".heic", ".heif", ".ico", ".jpeg", ".jpg", ".png", ".psd",
    ".tif", ".tiff", ".webp",
    ".aac", ".aiff", ".avi", ".flac", ".m2ts", ".m4a", ".m4v", ".mkv", ".mov",
    ".mp3", ".mp4", ".ogg", ".opus", ".wav", ".webm", ".wma", ".wmv",
    # Archives, databases, packaged documents, compiled files, and fonts.
    ".7z", ".bz2", ".gz", ".jar", ".rar", ".tar", ".xz", ".zip",
    ".accdb", ".db", ".mdb", ".sqlite", ".sqlite3",
    ".doc", ".docx", ".odp", ".ods", ".odt", ".pdf", ".ppt", ".pptx", ".xls", ".xlsx",
    ".a", ".bin", ".class", ".dll", ".dylib", ".exe", ".lib", ".o", ".pyc", ".pyd", ".so",
    ".otf", ".ttf", ".woff", ".woff2",
})


def _known_binary(path):
    return Path(path).suffix.casefold() in _KNOWN_BINARY_SUFFIXES


def _code_graph_input(path):
    return path == CONFIG_NAME or Path(path).suffix.lower() == ".py" or accepts_source(path)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@lru_cache(maxsize=1)
def _windows_file_change_reader():
    try:
        import ctypes
        from ctypes import wintypes
        import msvcrt

        get_file_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    except (ImportError, AttributeError, OSError):
        return None

    class FileBasicInfo(ctypes.Structure):
        _fields_ = [("created", ctypes.c_int64), ("accessed", ctypes.c_int64), ("written", ctypes.c_int64),
                    ("changed", ctypes.c_int64), ("attributes", wintypes.DWORD)]

    get_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    get_file_info.restype = wintypes.BOOL

    def read(handle):
        info = FileBasicInfo()
        if not get_file_info(msvcrt.get_osfhandle(handle.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        return info.changed or None

    return read


@contextmanager
def _worktree_archive(path):
    archive = None
    try:
        if not is_link(path.lstat()):
            archive = ZipFile(path)
        index = json.loads(archive.read("index.json")) if archive is not None else {}
        if not isinstance(index, dict) or not isinstance(index.get("stamps"), dict):
            index = {}
    except (BadZipFile, KeyError, OSError, ValueError, RuntimeError):
        index = {}
    try:
        yield archive, index
    finally:
        if archive is not None:
            archive.close()


def _ordered_facts(facts, name):
    rows = [row for result in facts for row in result[name]]
    fields = {
        "edges": ("kind", "line", "path", "source", "target"),
        "unresolved": ("kind", "line", "name", "path", "reason", "source"),
    }.get(name)
    if fields is not None:
        members = set(fields)
        if all(isinstance(row, dict) and row.keys() == members and type(row["line"]) is int for row in rows):
            quote = json.encoder.encode_basestring
            try:
                # Identical JSON object layouts compare by their encoded
                # scalar values in key order. Keep JSON's escaping and decimal
                # ordering so this is the same as sorting by the full object.
                if name == "edges":
                    return tuple(sorted(rows, key=lambda r: (
                        quote(r["kind"]), str(r["line"]), quote(r["path"]),
                        quote(r["source"]), quote(r["target"]),
                    )))
                return tuple(sorted(rows, key=lambda r: (
                    quote(r["kind"]), str(r["line"]), quote(r["name"]),
                    quote(r["path"]), quote(r["reason"]), quote(r["source"]),
                )))
            except TypeError:
                pass
    return tuple(sorted(rows, key=_json))


@dataclass(frozen=True)
class ScanLimits:
    max_file_bytes: int
    max_files: int

    def __post_init__(self):
        if any(type(value) is not int or value < 1 for value in (self.max_file_bytes, self.max_files)):
            raise ValueError("Scan limits must be positive integers.")


@dataclass(frozen=True)
class Snapshot:
    project_root: str
    revision: str
    files: dict
    nodes: tuple
    edges: tuple
    unresolved: tuple
    rules: dict


class AtlasEngine:
    """Scan full snapshots or update a known snapshot from exact changed paths."""

    def __init__(self, root, cache_root, limits, *, typescript=None, code_only=False):
        self.root = project_root(root)
        self.cache_root = resolved_path(cache_root)
        if self.cache_root.is_relative_to(self.root):
            raise BoundaryError("The Atlas cache must be outside the project.")
        self.limits = limits
        self.typescript = typescript
        self._code_only = code_only
        self.python = PythonExtractor()
        self._working_sources = None
        self.files_read = ()

    def seed_python_cache(self, source, paths):
        """Reuse parse facts for same-project paths with identical source bytes."""
        if source.root != self.root:
            raise BoundaryError("Seed snapshots of the same logical project.")
        self.python.seed_cache(source.python, paths)

    def _check_count(self, count):
        if count > self.limits.max_files:
            raise BoundaryError("Project scan exceeds max_files.")

    def _walk(self, directory, walk_filter=None, *, with_stats=False):
        native_root = io_path(self.root, tree=True)
        for child in sorted(io_path(directory, tree=True).iterdir()):
            relative = child.relative_to(native_root).as_posix()
            if is_excluded(relative) or (walk_filter is not None and not walk_filter(relative)):
                continue
            info = child.lstat()
            if is_link(info):
                # Do not descend into either an internal or escaping link.
                continue
            if stat.S_ISDIR(info.st_mode):
                # Never descend into nested git worktrees / sub-repositories inside the checkout.
                if os.path.lexists(child / ".git"):
                    continue
                yield from self._walk(checked_path(self.root, relative), walk_filter, with_stats=with_stats)
            elif stat.S_ISREG(info.st_mode) and not _known_binary(relative):
                yield (relative, info) if with_stats else relative

    def _read_source(self, path):
        with open_source(self.root, path) as stream:
            raw = stream.read(self.limits.max_file_bytes + 1)
        if len(raw) > self.limits.max_file_bytes:
            raise BoundaryError(f"Source exceeds max_file_bytes: {path}")
        return raw

    def _nested_checkout(self, relative):
        path = checked_path(self.root, relative, missing_ok=True)
        nested = None
        for parent in path.parents:
            if parent == self.root or not parent.is_relative_to(self.root):
                break
            if os.path.lexists(io_path(parent / ".git")):
                nested = parent.relative_to(self.root).as_posix()
        return nested

    def scan(self, changed_paths=None, *, walk_filter=None):
        """Scan a project, optionally filtering paths during a full directory walk."""
        if changed_paths is not None:
            if self._working_sources is None:
                raise ValueError("Start with a full project scan before applying file updates.")
            changed_paths = sorted(set(changed_paths))
            # An added or removed checkout marker changes membership for the entire subtree.
            parts = [project_path_parts(path) for path in changed_paths]
            if any(len(path) > 1 and path[-1] == ".git" for path in parts):
                changed_paths = None
        rules = load_boundaries(self.root, byte_limit=self.limits.max_file_bytes)
        if changed_paths is None:
            paths = self._walk(self.root, walk_filter)
            sources = {}
        else:
            paths = changed_paths
            sources = self._working_sources.copy()
        if self._code_only:
            paths = (path for path in paths if _code_graph_input(path))
        reads = []
        for index, path in enumerate(paths, 1):
            if changed_paths is None:
                self._check_count(index)
            if is_excluded(path):
                continue
            if changed_paths is not None and (nested := self._nested_checkout(path)):
                prefix = nested + "/"
                sources = {name: raw for name, raw in sources.items() if not name.startswith(prefix)}
                continue
            if _known_binary(path):
                checked_path(self.root, path, missing_ok=True)
                sources.pop(path, None)
                continue
            try:
                raw = self._read_source(path)
            except FileNotFoundError:
                if changed_paths is None:
                    raise
                sources.pop(path, None)
            else:
                sources[path] = raw
                reads.append(path)
                self._check_count(len(sources))
        snapshot = self._build(sources, rules)
        self._working_sources = sources
        self.files_read = tuple(sorted(reads))
        return snapshot

    @cached_property
    def _snapshot_context(self):
        core = Path(__file__).resolve().parent
        paths = [core / name for name in ("engine.py", "python_extractor.py", "boundaries.py")]
        if isinstance(self.typescript, TypeScriptExtractor):
            paths.extend((self.typescript.node, self.typescript.compiler, core / "ts_extractor.py", core / "ts_extract.cjs"))
        runtime = []
        for path in paths:
            info = path.stat()
            runtime.append((str(path), info.st_size, info.st_mtime_ns))
        version = (_SNAPSHOT_CACHE_VERSION, self._code_only, bool(self.typescript), sys.version_info[:3], runtime)
        return sha256(_json(version).encode("utf-8")).hexdigest()

    def _worktree_target(self, source_scope):
        identity = (_WORKTREE_CACHE_VERSION, self._snapshot_context, source_scope)
        key = sha256(_json(identity).encode("utf-8")).hexdigest()
        return cache_directory(self.root, self.cache_root) / f"worktree-{key}.zip"

    def load_worktree_snapshot(self, source_scope="default"):
        """Read the last saved facts for a checkout scope without reading its files."""
        with _worktree_archive(self._worktree_target(source_scope)) as (_, index):
            return self.load_snapshot(index.get("revision"))

    def load_snapshot(self, revision):
        """Restore facts produced by this cache format, or treat a missing or invalid entry as a miss."""
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            return None
        target = cache_directory(self.root, self.cache_root) / (revision + ".json")
        try:
            if is_link(target.lstat()):
                return None
            row = json.loads(target.read_bytes())
            if not isinstance(row, dict):
                return None
            digest = row.pop("cacheDigest", None)
            if (row.get("cacheVersion") != _SNAPSHOT_CACHE_VERSION or row.get("version") != ATLAS_GRAPH_VERSION
                    or row.get("cacheContext") != self._snapshot_context
                    or row.get("revision") != revision or not isinstance(row.get("files"), dict)
                    or not isinstance(row.get("rules"), dict) or any(not isinstance(row.get(key), list)
                                                                  for key in ("nodes", "edges", "unresolved"))):
                return None
            if sha256(_json(row).encode("utf-8")).hexdigest() != digest:
                return None
            return Snapshot(str(self.root), revision, row["files"], tuple(row["nodes"]), tuple(row["edges"]),
                            tuple(row["unresolved"]), row["rules"])
        except (OSError, ValueError, RecursionError):
            return None

    def _worktree_stamp_and_read(self, path, info, *, read_bytes=False):
        identity = _stamp(info)
        if os.name != "nt":
            if not read_bytes:
                return list(identity), None
            return list(identity), self._read_source(path)
        change_time = _windows_file_change_reader()
        if change_time is None:
            return None, (self._read_source(path) if read_bytes else None)
        with open_source(self.root, path) as handle:
            # Windows lstat's ctime is a creation time on some runtimes. The
            # native ChangeTime also detects edits that restore the old mtime.
            if _stamp(os.fstat(handle.fileno())) != identity:
                return None, None
            changed = change_time(handle)
            stamp = [*identity, changed] if changed is not None else None
            if not read_bytes:
                return stamp, None
            raw = handle.read(self.limits.max_file_bytes + 1)
            if len(raw) > self.limits.max_file_bytes:
                raise BoundaryError(f"Source exceeds max_file_bytes: {path}")
            return stamp, raw

    def scan_worktree(self, previous=None, *, walk_filter=None, source_scope="default", on_progress=None):
        """Reconcile current files with the last verified worktree source snapshot."""
        target = self._worktree_target(source_scope)
        if on_progress:
            on_progress("scan", 22, "正在枚举工作区源码文件…")
        walked = []
        for path, info in self._walk(self.root, walk_filter, with_stats=True):
            if not self._code_only or _code_graph_input(path):
                self._check_count(len(walked) + 1)
                if info.st_size > self.limits.max_file_bytes:
                    raise BoundaryError(f"Source exceeds max_file_bytes: {path}")
                walked.append((path, info))

        if on_progress:
            on_progress("scan", 30, f"共发现 {len(walked)} 个源码文件，正在校验文件变更…")

        reads, sources, stamps = [], {}, {}
        with _worktree_archive(target) as (archive, index):
            saved = index.get("stamps", {})
            revision = index.get("revision")
            prior = previous
            if prior is None or prior.revision != revision or prior.project_root != str(self.root):
                prior = self.load_snapshot(revision)

            cold_archive = archive is None or prior is None
            prefetched = {}
            for path, info in walked:
                # On cold cache (or new file), read NTFS ChangeTime + file bytes in ONE handle open!
                need_read = cold_archive or (path not in saved)
                stamp, raw = self._worktree_stamp_and_read(path, info, read_bytes=need_read)
                stamps[path] = stamp
                if raw is not None:
                    prefetched[path] = raw

            def read(path):
                if path in prefetched:
                    reads.append(path)
                    return prefetched[path]
                stamp = stamps[path]
                if archive is not None and prior is not None and stamp is not None and saved.get(path) == stamp:
                    try:
                        entry = archive.getinfo("sources/" + path)
                        if entry.file_size == stamp[2]:
                            raw = archive.read(entry)
                            if source_digest(raw) == prior.files.get(path):
                                return raw
                    except (BadZipFile, KeyError, OSError, RuntimeError):
                        pass
                raw = self._read_source(path)
                reads.append(path)
                return raw

            if CONFIG_NAME in stamps:
                sources[CONFIG_NAME] = read(CONFIG_NAME)
                rules = parse_boundaries(sources[CONFIG_NAME], root=self.root)
            else:
                rules = load_boundaries(self.root, byte_limit=self.limits.max_file_bytes)
            if (prior is not None and stamps == saved and all(stamp is not None for stamp in stamps.values())
                    and rules == prior.rules):
                self.files_read = tuple(reads)
                if on_progress:
                    on_progress("scan", 68, f"命中工作树缓存（{len(stamps)} 文件无变动）")
                return prior
            for path in stamps:
                if path != CONFIG_NAME:
                    sources[path] = read(path)

        snapshot = self._build(sources, rules, on_progress=on_progress, allow_disk_cache=True)
        with suppress(OSError):
            self._write_worktree_cache(target, snapshot.revision, stamps, sources)
        self.files_read = tuple(sorted(reads))
        return snapshot

    @staticmethod
    def _write_worktree_cache(target, revision, stamps, sources):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
                with ZipFile(stream, "w") as archive:
                    archive.writestr("index.json", _json({"revision": revision, "stamps": stamps}))
                    for path, raw in sources.items():
                        archive.writestr("sources/" + path, raw)
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def snapshot_sources(self, sources):
        """Accept explicit in-memory snapshot bytes under the same path policy."""
        rules = self._rules_for_sources(sources)
        return self._build(sources, rules)

    def git_snapshot(self, revision, git_executable, *, local_only=False, on_progress=None):
        """Read a Git tree without a checkout, subprocess execution of project code, or symlink reads."""
        if not isinstance(revision, str) or not revision or revision.startswith("-"):
            raise ValueError("Specify a Git commit, branch, or tree.")
        env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""} if local_only else None

        def git(*args, input=None):
            return subprocess.run(
                [os.fspath(git_executable), "-C", str(self.root), "--no-replace-objects", *args],
                input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=env,
            ).stdout

        tree = git("rev-parse", "--verify", "--end-of-options", revision + "^{tree}").decode("ascii").strip()
        selected, links = {}, []
        for record in git("ls-tree", "-rlz", tree).split(b"\0"):
            if not record:
                continue
            head, name = record.split(b"\t", 1)
            mode, kind, object_id, size = head.split()
            relative = name.decode("utf-8")
            if is_excluded(relative):
                continue
            if mode == b"120000":
                if relative == CONFIG_NAME:
                    raise BoundaryError(f"{CONFIG_NAME} is a Git symlink.")
                links.append(relative)
                continue
            if kind != b"blob" or mode not in {b"100644", b"100755"} or _known_binary(relative):
                continue
            if self._code_only and not _code_graph_input(relative):
                continue
            if int(size) > self.limits.max_file_bytes:
                raise BoundaryError(f"Source exceeds max_file_bytes: {relative}")
            self._check_count(len(selected) + 1)
            selected[relative] = (object_id, int(size))
        # Read only the admitted objects, through a single Git invocation.
        requests = b"".join(object_id + b"\n" for object_id, _ in selected.values())
        blobs = BytesIO(git("cat-file", "--batch", input=requests))
        sources = {}
        for path, (object_id, size) in selected.items():
            expected = object_id + b" blob " + str(size).encode("ascii") + b"\n"
            if blobs.readline() != expected:
                raise BoundaryError(f"Git object did not match its tree entry: {path}")
            data = blobs.read(size)
            if len(data) != size or blobs.read(1) != b"\n":
                raise BoundaryError(f"Git object was incomplete: {path}")
            sources[path] = data
        return self._build(sources, self._rules_for_sources(sources, links=links), on_progress=on_progress, allow_disk_cache=True)

    def _rules_for_sources(self, sources, *, links=()):
        if CONFIG_NAME not in sources:
            return parse_boundaries(None)
        raw = sources[CONFIG_NAME]
        _check_bytes(raw, CONFIG_NAME, self.limits)
        return parse_boundaries(raw, links=links)

    def _build(self, sources, rules, *, on_progress=None, allow_disk_cache=False):
        files, py_sources, ts_sources = {}, {}, {}
        count = 0
        for path, raw in sorted(sources.items()):
            if is_excluded(path) or _known_binary(path):
                continue
            _check_bytes(raw, path, self.limits)
            count += 1
            self._check_count(count)
            suffix = Path(path).suffix.lower()
            text = _source_text(raw, suffix)
            if text is None:
                continue
            files[path] = source_digest(raw)
            if suffix == ".py":
                py_sources[path] = text
            elif accepts_source(path):
                ts_sources[path] = text
        revision = sha256(_json(files).encode("utf-8")).hexdigest()
        # Pre-extraction snapshot cache hit: avoids full Python/TS reparse when reopening unchanged HEAD/worktree!
        if allow_disk_cache:
            cached = self.load_snapshot(revision)
            if cached is not None and cached.rules == rules:
                self.python.parsed_paths = ()
                self.python.resolved_paths = ()
                if self.typescript is not None:
                    self.typescript.parsed_paths = ()
                    self.typescript.resolved_paths = ()
                if on_progress:
                    on_progress("parse", 72, f"命中快照缓存（{len(files)} 个文件）")
                return cached
        if on_progress:
            parts = []
            if py_sources:
                parts.append(f"{len(py_sources)} 个 Python")
            if ts_sources:
                parts.append(f"{len(ts_sources)} 个 TS/JS")
            detail = " · ".join(parts) if parts else f"{len(files)} 个文件"
            on_progress("parse", 48, f"正在解析符号与调用图（{detail}）…")
        if py_sources and ts_sources and self.typescript is not None:
            facts = self._extract_mixed(py_sources, ts_sources)
        else:
            facts = [self.python.extract(py_sources)]
            if self.typescript is not None:
                facts.append(self.typescript.extract(ts_sources))
            elif any(Path(path).suffix.lower() in _TS for path in ts_sources):
                raise ValueError("Supply a trusted TypeScript extractor to scan TypeScript or JavaScript.")
        kinds = {key: _ordered_facts(facts, key) for key in ("nodes", "edges", "unresolved")}
        snapshot = Snapshot(str(self.root), revision, files, rules=rules, **kinds)
        self._cache(snapshot)
        return snapshot

    def _extract_mixed(self, py_sources, ts_sources):
        # Keep the compiler pipes owned by this thread as Python parses alongside Node.
        with ThreadPoolExecutor(max_workers=1) as worker:
            python = worker.submit(self.python.extract, py_sources)
            try:
                try:
                    typescript = self.typescript.extract(ts_sources)
                except BaseException:
                    # Keep Python failures first, as in the serial path.
                    python.result()
                    raise
                return [python.result(), typescript]
            except BaseException:
                with suppress(OSError):
                    self.typescript.close()
                raise

    def _cache(self, snapshot):
        directory = cache_directory(self.root, self.cache_root)
        target = directory / (snapshot.revision + ".json")
        row = {
            "version": ATLAS_GRAPH_VERSION, "revision": snapshot.revision, "cacheVersion": _SNAPSHOT_CACHE_VERSION,
            "cacheContext": self._snapshot_context,
            "files": snapshot.files, "nodes": snapshot.nodes, "edges": snapshot.edges,
            "unresolved": snapshot.unresolved, "rules": snapshot.rules,
        }
        encoded = _json(row).encode("utf-8")
        checksum = b'{"cacheDigest":"' + sha256(encoded).hexdigest().encode("ascii") + b'",'
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(checksum + encoded[1:] + b"\n")
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def cache_io_path(path):
    return io_path(path, tree=True)


def cache_directory(root, cache_root, *, path_for_io=None):
    # 项目标识使用原检出路径。宿主的长路径转换要早于建目录，且边界比较两端须用同一种路径。
    project_id = sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()
    adapt = path_for_io or cache_io_path
    root = adapt(root)
    cache_root = adapt(Path(cache_root)).resolve()
    directory = cache_root / project_id
    if cache_root.is_relative_to(root) or directory.resolve() != directory:
        raise BoundaryError("Unexpected Atlas cache location.")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _check_bytes(raw, path, limits):
    if not isinstance(raw, bytes):
        raise TypeError("Explicit snapshot sources must contain bytes.")
    if len(raw) > limits.max_file_bytes:
        raise BoundaryError(f"Source exceeds max_file_bytes: {path}")


def normalize_source_bytes(raw: bytes) -> bytes:
    """Normalize CRLF/CR line endings on text bytes so Git blobs and Windows checkouts match."""
    if b"\r" not in raw or b"\0" in raw or raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw
    return raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def source_digest(raw: bytes) -> str:
    """Return the canonical LF-normalized SHA-256 digest of source bytes."""
    return sha256(normalize_source_bytes(raw)).hexdigest()


def _source_text(raw, suffix):
    if suffix != ".py" and raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif b"\0" in raw:
        return None
    elif suffix == ".py":
        encoding, _ = tokenize.detect_encoding(BytesIO(raw).readline)
        text = raw.decode(encoding)
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            if suffix in _TS:
                raise
            return None
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def _change(old, new):
    if old is None:
        return "added"
    if new is None:
        return "removed"
    return "unchanged" if old == new else "modified"


def _delta_rows(before, after, key):
    old = {key(row): row for row in before}
    new = {key(row): row for row in after}
    return [
        dict(new.get(identity, old.get(identity)), change=_change(old.get(identity), new.get(identity)))
        for identity in sorted(old.keys() | new.keys())
    ]


def _edge_delta(before, after):
    def groups(edges):
        result = {}
        for edge in sorted(edges, key=lambda row: row["line"]):
            key = (edge["path"], edge["kind"], edge["source"], edge["target"])
            result.setdefault(key, []).append(edge)
        return result

    old, new = groups(before), groups(after)
    result = []
    for key in sorted(old.keys() | new.keys()):
        old_rows = old.get(key, [])
        new_rows = new.get(key, [])
        for index in range(max(len(old_rows), len(new_rows))):
            first = old_rows[index] if index < len(old_rows) else None
            second = new_rows[index] if index < len(new_rows) else None
            result.append(dict(second or first, change=_change(first, second)))
    return result


def _blast_radius(nodes, edges):
    changed = {row["id"] for row in nodes if row["change"] != "unchanged"}
    upstream = {}
    for edge in edges:
        if edge["kind"] in _CALL_EDGES:
            upstream.setdefault(edge["target"], set()).add(edge["source"])
        if edge["change"] != "unchanged":
            changed.add(edge["source"])
    seen = changed.copy()
    frontier = changed
    result = []
    for distance in (1, 2):
        frontier = {caller for symbol in frontier for caller in upstream.get(symbol, ())} - seen
        result.extend({"symbolId": symbol, "distance": distance} for symbol in sorted(frontier))
        seen.update(frontier)
    return result


def graph_delta(before, after, *, run_id=None):
    """Compare two scoped snapshots using stable symbol identity and file digests."""
    if before.project_root != after.project_root:
        raise BoundaryError("Compare snapshots of the same logical project.")
    nodes = _delta_rows(before.nodes, after.nodes, lambda node: node["id"])
    edges = _edge_delta(before.edges, after.edges)
    files, groups = [], {}
    for path in sorted(before.files.keys() | after.files.keys()):
        old, new = before.files.get(path), after.files.get(path)
        change = _change(old, new)
        files.append({"path": path, "fingerprint": new or old, "change": change})
        rules = after.rules if new is not None else before.rules
        group = module_for(rules, path) or "directory:" + (path.split("/")[0] if "/" in path else ".")
        groups.setdefault(group, []).append(files[-1])
    modules = []
    for key, group in sorted(groups.items()):
        changes = {row["change"] for row in group}
        modules.append({"id": key, "paths": [row["path"] for row in group],
                        "change": next(iter(changes)) if len(changes) == 1 else "modified"})
    connected = {edge["target"] for edge in after.edges if edge["kind"] in _CALL_EDGES}
    known_entrypoints = {node["id"] for node in after.nodes if "entrypoint" in node}
    wired = connected | known_entrypoints
    callable_kinds = {"function", "method", "class", "component"}
    orphans = sorted(
        node["id"] for node in nodes
        if node["change"] == "added" and node["exported"] and node["kind"] in callable_kinds
        and node["id"] not in wired
    )
    return {
        "version": ATLAS_GRAPH_VERSION,
        "scope": {"projectRoot": after.project_root, "baseRevision": before.revision,
                  "headRevision": after.revision, "runId": run_id},
        "modules": modules,
        "codeGraph": {"nodes": nodes, "edges": edges, "files": files,
                      "blastRadius": _blast_radius(nodes, edges), "orphanSymbols": orphans,
                      "unresolved": list(after.unresolved)},
    }
