"""The local Atlas project library, shared by all installed hosts."""

from __future__ import annotations

import codecs
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from threading import Lock
from weakref import WeakValueDictionary

from .boundaries import BoundaryError, io_path, is_link, project_root, resolved_path
from .engine import ATLAS_GRAPH_VERSION, cache_directory, cache_io_path


_PACKAGE = "shared-graph-v1.jsonl"
_OVERVIEW_PACKAGE = "shared-overview-v1.json"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UNSPECIFIED = object()
_MAX_GIT_CONFIG_BYTES = 256 * 1024
_REMOTE_SECTION_RE = re.compile(r'^\s*\[\s*remote\s+"([^"]+)"\s*\]\s*$')
_SECTION_RE = re.compile(r"^\s*\[")
_URL_LINE_RE = re.compile(r"^\s*url\s*=\s*(.+?)\s*$")


def git_common_dir(root: Path) -> Path | None:
    """只读定位当前目录所属 Git 仓库的公共 .git 目录（同一仓库的主目录与所有 worktree 返回同一路径）。"""
    cur = root
    while True:
        dot_git = io_path(cur / ".git")
        try:
            info = dot_git.lstat()
        except OSError:
            info = None
        if info is not None and not is_link(info):
            if dot_git.is_dir():
                try:
                    return resolved_path(dot_git)
                except OSError:
                    return None
            if dot_git.is_file():
                try:
                    first = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
                except (OSError, IndexError):
                    return None
                if first.lower().startswith("gitdir:"):
                    raw = first.split(":", 1)[1].strip()
                    gd = Path(raw)
                    try:
                        gd = resolved_path(cur / gd)
                        common_file = io_path(gd / "commondir")
                        if common_file.is_file() and not is_link(common_file.lstat()):
                            rel = common_file.read_text(encoding="utf-8", errors="ignore").strip()
                            if rel:
                                return resolved_path(gd / rel)
                        return gd
                    except OSError:
                        return None
                return None
        if cur.parent == cur:
            return None
        cur = cur.parent


def _repo_name_from_remote_url(url: str) -> str:
    raw = str(url or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    cleaned = raw.replace("\\", "/").rstrip("/")
    if cleaned.lower().endswith("/.git"):
        cleaned = cleaned[:-5]
    if ":" in cleaned and "://" not in cleaned:
        # SCP 风格地址：git@host:org/repo.git
        cleaned = cleaned.split(":", 1)[1].rstrip("/")
    leaf = cleaned.rsplit("/", 1)[-1].strip()
    if leaf.lower().endswith(".git"):
        leaf = leaf[:-4].strip()
    if not leaf or leaf in {".", ".."}:
        return ""
    return leaf


def _read_git_remote_repo_name(common_git: Path) -> str:
    cfg = io_path(common_git / "config")
    try:
        info = cfg.lstat()
        if is_link(info) or not cfg.is_file() or info.st_size > _MAX_GIT_CONFIG_BYTES:
            return ""
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    origin_url = ""
    first_url = ""
    cur_remote = None
    for line in text.splitlines():
        m_sec = _REMOTE_SECTION_RE.match(line)
        if m_sec:
            cur_remote = m_sec.group(1)
            continue
        if _SECTION_RE.match(line):
            cur_remote = None
            continue
        if cur_remote is not None:
            m_url = _URL_LINE_RE.match(line)
            if m_url:
                url_val = m_url.group(1).strip()
                if cur_remote == "origin" and not origin_url:
                    origin_url = url_val
                    break
                if not first_url:
                    first_url = url_val
    return _repo_name_from_remote_url(origin_url or first_url)


def resolve_git_repository(root: Path) -> dict | None:
    """仅当目录绑定真实 Git 仓库时返回规范仓库身份（以远端仓库名或主仓目录名为准，非 worktree/临时目录名）。"""
    common = git_common_dir(root)
    if common is None:
        return None
    repo_name = _read_git_remote_repo_name(common)
    if not repo_name:
        if common.name.lower() == ".git" and common.parent.name:
            repo_name = common.parent.name
        elif common.name.lower().endswith(".git") and len(common.name) > 4:
            repo_name = common.name[:-4]
        else:
            repo_name = root.name
    repo_id = sha256(os.path.normcase(str(common)).encode("utf-8")).hexdigest()
    try:
        is_wt = io_path(root / ".git").is_file()
    except OSError:
        is_wt = False
    return {
        "repoId": repo_id,
        "repoName": repo_name,
        "commonGitDir": str(common),
        "isWorktree": is_wt,
    }


def shared_cache_root(explicit=None) -> Path:
    configured = explicit or os.environ.get("MODOT_ATLAS_SHARED_CACHE")
    if configured:
        return Path(configured).expanduser().resolve()
    if local := os.environ.get("LOCALAPPDATA"):
        base = Path(local)
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return (base / "Modot-Atlas" / "shared-cache").resolve()


@contextmanager
def write_lock(path: Path):
    """Serialize read-modify-write transactions across host processes."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if is_link(info):
            raise BoundaryError("The Atlas lock cannot be a linked file.")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            # Lock one byte from offset zero, even when the lock file is empty.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def read_lock(path: Path):
    # Windows refuses atomic replacement while a reader has the old file open.
    # On POSIX the old descriptor continues to see the entire old generation.
    return write_lock(path) if os.name == "nt" else nullcontext()


_readers = WeakValueDictionary()
_readers_lock = Lock()


@contextmanager
def _graph_read_lock(directory: Path):
    # Windows 的 LK_LOCK 遇到占用会整秒重试。先在本进程按检出目录排队，
    # 上一个读者释放后马上接手，不同目录仍可并行。跨进程仍用原文件锁。
    reader = nullcontext()
    if os.name == "nt":
        with _readers_lock:
            reader = _readers.setdefault(directory, Lock())
    with reader, read_lock(directory / "shared-graph.lock"):
        yield


def _project_id(path: Path) -> str:
    return sha256(os.path.normcase(str(path)).encode("utf-8")).hexdigest()


def _encode(data) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _revision(chunks, branch: str) -> str:
    # v1 的摘要仍是正文、一个 LF、分支名。直接复用文件的 UTF-8 字节。
    digest = sha256()
    for part in chunks:
        digest.update(part)
    digest.update(b"\n")
    digest.update(branch.encode("utf-8"))
    return digest.hexdigest()


def symbol_chunks(symbols, encode, *, sort_keys=False):
    """按记录分批编码符号和边，保持原 JSON 数组及字段顺序。"""
    yield "{"
    for i, key in enumerate(sorted(symbols) if sort_keys else symbols):
        yield ("," if i else "") + _encode(key) + ":"
        rows = symbols[key]
        if not isinstance(rows, list):
            yield encode(rows)
            continue
        yield "["
        for start in range(0, len(rows), 512):
            if start:
                yield ","
            yield encode(rows[start:start + 512])[1:-1]
        yield "]"
    yield "}"


def _graph_bytes(payload):
    # 少量非 BMP 字符就会使整条 Python 字符串的每个字符占 4 字节。
    # 仅保留各段的紧凑字节，共享缓存仍是相同的两行 JSON。
    yield b"{"
    for i, key in enumerate(sorted(payload)):
        yield (("," if i else "") + _encode(key) + ":").encode("utf-8")
        if key == "symbols":
            for part in symbol_chunks(payload[key], _encode, sort_keys=True):
                yield part.encode("utf-8")
        else:
            yield _encode(payload[key]).encode("utf-8")
    yield b"}"


def _indexed_rows(body):
    """遍历 _graph_bytes 写出的紧凑对象。只保留当前一批文本和一条解码记录。

    JSONDecoder 处理嵌套、转义和字段内容；这里仅展开图谱顶层与符号数组，
    并把字符长度换成原包的 UTF-8 字节长度，便于后续直接 seek。
    """
    block = 256 * 1024
    chunks = iter(codecs.iterdecode((body[i:i+block] for i in range(0, len(body), block)), "utf-8"))
    decoder = json.JSONDecoder()
    text, pos, offset = "", 0, 0

    def extend():
        nonlocal text, pos
        part = next(chunks, None)
        if part is None:
            raise ValueError("Incomplete shared Atlas graph")
        text, pos = text[pos:] + part, 0

    def take(token):
        nonlocal pos, offset
        if pos == len(text):
            extend()
        if text[pos] != token:
            return False
        pos += 1
        offset += 1
        return True

    def value():
        nonlocal pos, offset
        while True:
            try:
                item, end = decoder.raw_decode(text, pos)
            except json.JSONDecodeError:
                extend()
                continue
            if end == len(text):  # 数字可能跨块，等待分隔符
                extend()
                continue
            offset += len(text[pos:end].encode("utf-8"))
            pos = end
            return item

    def fields():
        if not take("{"):
            raise ValueError("Expected a shared Atlas object")
        if take("}"):
            return
        while True:
            key = value()
            if not take(":"):
                raise ValueError("Missing shared Atlas field")
            yield key
            if take("}"):
                return
            if not take(","):
                raise ValueError("Invalid shared Atlas object")

    for name in fields():
        if name != "symbols":
            item = value()
            if name == "overview":
                yield name, item, None
            elif name == "version" and item != ATLAS_GRAPH_VERSION:
                raise ValueError("Unsupported shared Atlas graph version")
            continue
        for key in fields():
            if not take("["):
                value()
                continue
            if take("]"):
                continue
            while True:
                start = offset
                row = value()
                if key in ("nodes", "internalEdges", "externalEdges"):
                    yield key, row, (start, offset - start)
                if take("]"):
                    break
                if not take(","):
                    raise ValueError("Invalid shared Atlas array")


def _project_entry(line: str, project_id: str, *, require_git: bool = False) -> dict | None:
    try:
        entry = json.loads(line)
        if (
            not isinstance(entry, dict)
            or entry.get("id") != project_id
            or not all(isinstance(entry.get(key), str)
                       for key in ("path", "name", "branch", "host", "updatedAt", "revision"))
            or not _DIGEST.fullmatch(entry["revision"])
        ):
            return None
        path = Path(entry["path"])
        if not path.is_absolute() or _project_id(path) != project_id:
            return None
        try:
            resolved_root = project_root(path)
            available = _project_id(resolved_root) == project_id
        except BoundaryError:
            resolved_root = path
            available = False
        name = entry["name"]
        if available:
            repo = resolve_git_repository(resolved_root)
            if repo is None:
                if require_git:
                    return None
            else:
                name = repo["repoName"]
        elif require_git and not entry.get("branch"):
            # 历史非 Git 目录或已失效的无分支临时 worktree 缓存，不纳入共享仓库库
            return None
        return {**entry, "name": name, "available": available}
    except (OSError, TypeError, ValueError):
        return None


class SharedProjects:
    """Publish and preview a saved code graph for an actual checkout."""

    def __init__(self, cache_root=None):
        self.cache_root = shared_cache_root(cache_root)
        self._io_root = cache_io_path(self.cache_root)

    @staticmethod
    def project_id(root) -> str:
        return _project_id(project_root(root))

    def _path(self, project_id: str) -> Path | None:
        if not isinstance(project_id, str) or not _DIGEST.fullmatch(project_id):
            return None
        directory = self._io_root / project_id
        try:
            if directory.resolve() != directory or is_link(directory.lstat()):
                return None
            path = directory / _PACKAGE
            if is_link(path.lstat()):
                return None
        except (OSError, RuntimeError):
            return None
        return path

    def _load(self, project_id: str, *, with_graph=False, require_git: bool = False) -> dict | None:
        path = self._path(project_id)
        if path is None:
            return None
        with _graph_read_lock(path.parent):
            return self._read_path(path, project_id, with_graph=with_graph, require_git=require_git)

    @staticmethod
    def _read_path(path: Path, project_id: str, *, with_graph=False, require_git: bool = False) -> dict | None:
        try:
            with path.open("rb") as handle:
                header = handle.readline().decode("utf-8")
                content = handle.readline().rstrip(b"\r\n") if with_graph else b""
            entry = _project_entry(header, project_id, require_git=require_git)
            if entry is None or not with_graph:
                return entry
            graph = json.loads(content)
            if (
                not isinstance(graph, dict) or graph.get("version") != ATLAS_GRAPH_VERSION
                or not isinstance(graph.get("overview"), dict) or not isinstance(graph.get("symbols"), dict)
                or _revision((content,), entry["branch"]) != entry["revision"]
            ):
                return None
            return {"project": entry, "graph": graph}
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_overview_locked(directory: Path, entry: dict, payload: dict) -> None:
        """原子写出仅含 overview 的快读侧文件（不含大体积 symbols），与主包共享同一 revision。"""
        overview_path = directory / _OVERVIEW_PACKAGE
        try:
            info = overview_path.lstat()
        except FileNotFoundError:
            pass
        else:
            if is_link(info):
                return
        light_graph = {
            "version": payload["version"],
            "scope": payload.get("scope") or {},
            "overview": payload["overview"],
        }
        for field in ("hasGit", "gitChangeCount"):
            if field in payload:
                light_graph[field] = payload[field]
        light_doc = _encode({"project": {k: entry[k] for k in ("id", "path", "name", "branch", "host", "updatedAt", "revision")}, "graph": light_graph})
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", dir=directory, encoding="utf-8", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(light_doc)
            temporary.replace(overview_path)
        except OSError:
            pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _read_overview_path(self, path: Path, project_id: str) -> dict | None:
        """优先读取轻量 shared-overview-v1.json（跳过 20MB 级符号解析）；缺失或版本落后时回退主包并顺手补建。"""
        try:
            with path.open(encoding="utf-8") as handle:
                header = handle.readline()
            entry = _project_entry(header, project_id)
            if entry is None:
                return None
            overview_path = path.parent / _OVERVIEW_PACKAGE
            try:
                info = overview_path.lstat()
            except FileNotFoundError:
                info = None
            if info is not None and not is_link(info):
                try:
                    cached = json.loads(overview_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(cached, dict)
                        and isinstance(cached.get("project"), dict)
                        and cached["project"].get("revision") == entry["revision"]
                        and isinstance(cached.get("graph"), dict)
                        and cached["graph"].get("version") == ATLAS_GRAPH_VERSION
                        and isinstance(cached["graph"].get("overview"), dict)
                    ):
                        return {"project": entry, "graph": cached["graph"]}
                except (OSError, ValueError):
                    pass
            # 旧版主包还没有侧文件时回退读一次全包，并在返回前顺手生成侧文件让后续秒开。
            full = self._read_path(path, project_id, with_graph=True)
            if not full:
                return None
            graph = full["graph"]
            self._write_overview_locked(path.parent, full["project"], graph)
            light = {k: v for k, v in graph.items() if k != "symbols"}
            return {"project": full["project"], "graph": light}
        except (OSError, ValueError):
            return None

    def list_projects(self, *, git_only: bool = True) -> list[dict]:
        entries = (
            self._load(path.parent.name, require_git=git_only)
            for path in self._io_root.glob(f"*/{_PACKAGE}")
        )
        return sorted((entry for entry in entries if entry), key=lambda entry: entry["updatedAt"], reverse=True)

    def prune_unavailable(self, *, prune_non_git: bool = True) -> dict[str, int]:
        """Remove cached graph packages whose original checkout is unavailable or not bound to Git."""
        removed = 0
        for package_path in list(self._io_root.glob(f"*/{_PACKAGE}")):
            project_id = package_path.parent.name
            path = self._path(project_id)
            if path is None:
                continue
            # Another host may already be waiting to open this same lock.
            with write_lock(path.parent / "shared-graph.lock"):
                entry = self._read_path(path, project_id, require_git=False)
                if entry is None:
                    continue
                is_valid_git = entry["available"] and resolve_git_repository(Path(entry["path"])) is not None
                if entry["available"] and (not prune_non_git or is_valid_git):
                    continue
                try:
                    path.unlink()
                except OSError:
                    continue
                try:
                    (path.parent / _OVERVIEW_PACKAGE).unlink(missing_ok=True)
                except OSError:
                    pass
                removed += 1
        return {"removed": removed, "remaining": len(self.list_projects())}

    def metadata(self, project_id: str) -> dict | None:
        return self._load(project_id)

    def read(self, project_id: str) -> dict | None:
        return self._load(project_id, with_graph=True)

    @contextmanager
    def open_revision(self, project_id: str, revision: str):
        """定位到同一版主包正文。偏移相对于正文，头部时间或 Windows 换行不影响定位。"""
        path = self._path(project_id)
        if path is None:
            yield None
            return
        with _graph_read_lock(path.parent):
            try:
                handle = path.open("rb")
            except FileNotFoundError:
                # 列表清理可能在定位主包后、获得读锁前移除该快照。
                yield None
                return
            with handle:
                entry = _project_entry(handle.readline().decode("utf-8"), project_id)
                yield handle if entry and entry["revision"] == revision else None

    def indexed_rows(self, project):
        """只在首次检索时读一次原包，校验后释放文件锁，再建立位置索引。"""
        with self.open_revision(project["id"], project["revision"]) as handle:
            if handle is None:
                return None
            raw = handle.read()
        end = len(raw)
        while end and raw[end - 1] in b"\r\n":
            end -= 1
        body = memoryview(raw)[:end]
        if _revision((body,), project["branch"]) != project["revision"]:
            return None
        return _indexed_rows(body)

    def read_overview(self, project_id: str) -> dict | None:
        """只读图谱总览部分（不加载 symbols），用于共享项目列表点击与热启动秒开。"""
        path = self._path(project_id)
        if path is None:
            return None
        with _graph_read_lock(path.parent):
            return self._read_overview_path(path, project_id)

    def publish(
        self, root, graph: dict, *, host: str, branch: str = "", annotation_signature=_UNSPECIFIED,
        require_git: bool = True,
    ) -> dict | None:
        """Save a graph for a Git-bound repository, or return None if not Git-bound or annotations changed."""
        root = project_root(root)
        repo_info = resolve_git_repository(root)
        if require_git and repo_info is None:
            return None
        repo_name = repo_info["repoName"] if repo_info is not None else root.name
        if (
            graph.get("version") != ATLAS_GRAPH_VERSION
            or not isinstance(graph.get("overview"), dict) or not isinstance(graph.get("symbols"), dict)
        ):
            raise ValueError("Atlas requires a complete graph of the current format.")
        scope = graph.get("scope") or {}
        payload = {
            "version": graph["version"],
            "scope": {
                "projectRoot": str(root),
                "baseRevision": scope.get("baseRevision"),
                "headRevision": scope.get("headRevision"),
            },
            "overview": graph["overview"],
            "symbols": graph["symbols"],
        }
        for field in ("hasGit", "gitChangeCount"):
            if field in graph:
                payload[field] = graph[field]
        chunks = tuple(_graph_bytes(payload))
        revision = _revision(chunks, branch)
        project_id = _project_id(root)
        directory = cache_directory(root, self.cache_root)
        path = directory / _PACKAGE
        with write_lock(directory / "shared-graph.lock"):
            if annotation_signature is not _UNSPECIFIED:
                from .annotations import AnnotationStore

                if AnnotationStore(root, self.cache_root).disk_signature() != annotation_signature:
                    return None
            if self._path(project_id) is not None:
                if (current := self._read_path(path, project_id)) and current["revision"] == revision and current["name"] == repo_name:
                    if not (directory / _OVERVIEW_PACKAGE).exists():
                        self._write_overview_locked(directory, current, payload)
                    return current
            elif path.exists() or path.is_symlink():
                raise BoundaryError("The shared Atlas graph cannot be a linked file.")
            entry = {
                "id": project_id,
                "path": str(root),
                "name": repo_name,
                "branch": branch,
                "host": host,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "revision": revision,
            }
            temporary = None
            try:
                with NamedTemporaryFile(mode="wb", dir=directory, delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(_encode(entry).encode("utf-8") + b"\n")
                    handle.writelines(chunks)
                    handle.write(b"\n")
                temporary.replace(path)
                self._write_overview_locked(directory, entry, payload)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return {**entry, "available": True}
