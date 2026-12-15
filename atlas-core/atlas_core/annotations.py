"""Fingerprint-verified AI architectural abstractions stored outside the project."""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .boundaries import BoundaryError, io_path, is_link, project_path_parts, project_root, resolved_path
from .engine import cache_directory, cache_io_path
from .shared_projects import _PACKAGE as _SHARED_PACKAGE, read_lock, write_lock


_VERSION = 2
_MAX_NAME = 80
_MAX_SUMMARY = 180
_MAX_DETAIL = 400
_MAX_CAPABILITY = 48
_MAX_CAPABILITIES = 5
# 多文件模块/子模块在正常版本迭代时的结构漂移容忍阈值：
# 文件数 >= 5 且新增/删除/边界改动占比低于 20% 时，继续沿用已有白话而不强制标成过期。
_DRIFT_MIN_FILES = 5
_DRIFT_RATIO_LIMIT = 0.20
_MAX_LEGACY_BASELINE_BYTES = 1024 * 1024


def _git_common_dir(root: Path) -> Path | None:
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


def _repo_annotation_path(root: Path, cache_root: Path) -> tuple[Path | None, Path | None]:
    """返回 (仓库公共 .git 目录, 仓库级共享白话文件路径)；非 Git 目录或路径越界时返回 (None, None)。"""
    common = _git_common_dir(root)
    if common is None:
        return None, None
    resolved_cache = cache_io_path(cache_root).resolve()
    if resolved_cache.is_relative_to(cache_io_path(root)):
        return None, None
    repo_id = sha256(os.path.normcase(str(common)).encode("utf-8")).hexdigest()
    repos_dir = resolved_cache / "repos" / repo_id
    try:
        if repos_dir.exists() and (is_link(repos_dir.lstat()) or repos_dir.resolve() != repos_dir):
            return None, None
    except OSError:
        return None, None
    return common, repos_dir / "annotations.json"


def module_fingerprint(paths, file_digests) -> str:
    """Legacy content hash of sorted live file digests belonging to one module or submodule."""
    rows = [[path, file_digests[path]] for path in sorted(paths) if path in file_digests]
    encoded = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


class StructuralIndex:
    """Pre-indexed O(1)-per-path structural view for module/submodule boundary fingerprinting."""

    def __init__(self, snapshot_or_nodes, edges=None):
        if hasattr(snapshot_or_nodes, "nodes"):
            nodes = snapshot_or_nodes.nodes
            edge_list = snapshot_or_nodes.edges if edges is None else edges
        else:
            nodes = snapshot_or_nodes
            edge_list = edges or ()
        self.exports_by_path: dict[str, list[list[str]]] = defaultdict(list)
        self.out_paths_by_path: dict[str, set[str]] = defaultdict(set)
        self.symbol_sig: dict[str, tuple[str, str]] = {}
        self.cross_edges_by_src: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
        node_path: dict[str, str] = {}
        for node in nodes:
            if node.get("change") == "removed":
                continue
            path = node["path"]
            node_path[node["id"]] = path
            self.symbol_sig[node["id"]] = (
                str(node.get("kind") or ""),
                str(node.get("signature") or ""),
            )
            if node.get("exported") or node.get("entrypoint"):
                ep = node.get("entrypoint")
                ep_sig = f"{ep.get('kind')}:{ep.get('name')}" if isinstance(ep, dict) else ""
                self.exports_by_path[path].append([
                    node["id"],
                    str(node.get("kind") or ""),
                    str(node.get("signature") or ""),
                    ep_sig,
                ])
        for edge in edge_list:
            if edge.get("change") == "removed":
                continue
            sp = node_path.get(edge["source"])
            dp = node_path.get(edge["target"])
            if sp and dp and sp != dp:
                self.out_paths_by_path[sp].add(dp)
                self.cross_edges_by_src[sp].append((
                    dp,
                    str(edge["source"]),
                    str(edge["target"]),
                    str(edge.get("kind") or ""),
                ))

    def file_boundary_fingerprint(self, path: str) -> str:
        """单文件对外结构边界短指纹（导出 API 签名 + 外部依赖），用于多文件模块的漂移容忍比对。"""
        exports = sorted(self.exports_by_path.get(path, ()))
        deps = sorted(self.out_paths_by_path.get(path, ()))
        encoded = json.dumps({"e": exports, "d": deps}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return sha256(encoded).hexdigest()[:12]

    def path_boundary_map(self, paths) -> dict[str, str]:
        return {path: self.file_boundary_fingerprint(path) for path in sorted(set(paths))}

    def fingerprint(self, paths) -> str:
        live_paths = sorted(set(paths))
        path_set = set(live_paths)
        exports: list[list[str]] = []
        ext_deps: set[str] = set()
        for path in live_paths:
            if path in self.exports_by_path:
                exports.extend(self.exports_by_path[path])
            for dep in self.out_paths_by_path.get(path, ()):
                if dep not in path_set:
                    ext_deps.add(dep)
        exports.sort()
        payload = {"files": live_paths, "exports": exports, "deps": sorted(ext_deps)}
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return "struct:" + sha256(encoded).hexdigest()

    def relation_boundary_fingerprint(self, src_paths, dst_paths) -> str:
        """基于 A -> B 实际跨边界符号调用边与目标符号签名的关系指纹：
        - 改两端无关文件不标过期；
        - 真实跨模块调用更换目标符号（如 run -> safe_run）或目标符号签名变化立即标过期。"""
        src_set = set(src_paths)
        dst_set = set(dst_paths)
        exact_edges: list[list[str]] = []
        touched_dst: set[str] = set()
        for sp in sorted(src_set):
            for dp, src_sym, dst_sym, kind in self.cross_edges_by_src.get(sp, ()):
                if dp in dst_set:
                    dst_kind, dst_sig = self.symbol_sig.get(dst_sym, ("", ""))
                    exact_edges.append([sp, dp, src_sym, dst_sym, kind, dst_kind, dst_sig])
                    touched_dst.add(dp)
        if not exact_edges:
            # 协议类或运行时松耦合边没有静态调用边，只要两端仍存活就保持稳定。
            encoded = json.dumps({"protocol": True, "hasSrc": bool(src_set), "hasDst": bool(dst_set)},
                                 separators=(",", ":")).encode("utf-8")
            return "rel:" + sha256(encoded).hexdigest()
        exact_edges.sort()
        target_exports = sorted(
            item
            for dp in sorted(touched_dst)
            for item in self.exports_by_path.get(dp, ())
        )
        payload = {"edges": exact_edges, "targetExports": target_exports}
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return "rel:" + sha256(encoded).hexdigest()


def structural_fingerprint(paths, snapshot_or_nodes, edges=None) -> str:
    """Hash structural boundary of a module/submodule: files, exported APIs/entrypoints, and external deps."""
    return StructuralIndex(snapshot_or_nodes, edges).fingerprint(paths)


def symbol_fingerprint(node: dict, file_digests: dict[str, str] | None = None) -> str:
    """Per-symbol AST/body fingerprint so editing one function never stales untouched siblings."""
    raw = node.get("fingerprint")
    if isinstance(raw, str) and len(raw) == 64:
        return "sym:" + raw
    if file_digests and node.get("path") in file_digests:
        return file_digests[node["path"]]
    return sha256(str(node.get("id") or "").encode("utf-8")).hexdigest()


def symbol_fingerprints_map(snapshot) -> dict[str, str]:
    """Return {symbolId: per-symbol fingerprint} for all live symbols in a snapshot."""
    return {
        node["id"]: symbol_fingerprint(node, snapshot.files)
        for node in snapshot.nodes
        if node["path"] in snapshot.files
    }


def fingerprint_stale(
    saved_fp: str,
    current_fp: str,
    *,
    legacy_fp: str | None = None,
    saved_path_fps: dict[str, str] | None = None,
    current_path_fps: dict[str, str] | None = None,
) -> bool:
    """Compare layered fingerprint with gentle drift tolerance for multi-file modules/submodules."""
    if saved_fp == current_fp:
        return False
    if legacy_fp is not None and not saved_fp.startswith(("struct:", "sym:", "rel:")) and saved_fp == legacy_fp:
        return False
    if (
        isinstance(saved_path_fps, dict)
        and isinstance(current_path_fps, dict)
        and len(current_path_fps) >= _DRIFT_MIN_FILES
        and saved_path_fps
    ):
        all_paths = saved_path_fps.keys() | current_path_fps.keys()
        changed = sum(1 for p in all_paths if saved_path_fps.get(p) != current_path_fps.get(p))
        denom = max(len(saved_path_fps), len(current_path_fps), 1)
        if (changed / denom) < _DRIFT_RATIO_LIMIT:
            return False
    return True


def relation_fingerprint(from_fp: str, to_fp: str) -> str:
    return sha256(f"{from_fp}\0{to_fp}".encode("utf-8")).hexdigest()


def relation_stale(
    saved_fp: str,
    src_fp: str | None,
    dst_fp: str | None,
    *,
    legacy_src_fp: str | None = None,
    legacy_dst_fp: str | None = None,
    boundary_fp: str | None = None,
    boundary_changed: bool = False,
    endpoints_fresh: bool = False,
) -> bool:
    if boundary_fp and saved_fp == boundary_fp:
        return False
    # 若旧版关系指纹等于当前两端全部源码字节的精确内容哈希，则源码逐字节未变，必然为最新。
    if legacy_src_fp and legacy_dst_fp and saved_fp == relation_fingerprint(legacy_src_fp, legacy_dst_fp):
        return False
    # 只要精确跨边界调用/目标签名已在当前对比窗口中变化，旧版非 rel: 结构关系指纹不能再当作最新沿用。
    if boundary_changed:
        return True
    if not src_fp or not dst_fp:
        return False
    if saved_fp == relation_fingerprint(src_fp, dst_fp):
        return False
    # 旧版非 rel: 关系无法证明目标调用/签名未变，不再用宽泛的模块级 endpoints_fresh 放行。
    return True


def _clean_text(value, limit: int, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string.")
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _clean_capabilities(value, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array of short capability phrases.")
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value[:_MAX_CAPABILITIES]):
        text = _clean_text(item, _MAX_CAPABILITY, f"{label}[{idx}]")
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _merge_annotations(base: dict, overlay: dict) -> dict:
    """将仓库共享底座与当前检出目录本地覆盖合并：本地显式写入优先，缺失项自动继承底座。"""
    merged = AnnotationStore._empty()
    for bucket in ("files", "modules", "submodules", "relations", "symbols"):
        combined = dict(base.get(bucket) or {})
        combined.update(overlay.get(bucket) or {})
        merged[bucket] = combined
    return merged


class AnnotationStore:
    """Persist verified 4D/3D/2D/relation notes per checkout with repo-wide inheritance."""

    def __init__(self, root, cache_root):
        self.root = project_root(root)
        self.cache_root = Path(cache_root).resolve()
        self.path = cache_directory(self.root, self.cache_root) / "annotations.json"
        self._io_root = self.path.parent.parent
        self.repo_common_dir, self.repo_path = _repo_annotation_path(self.root, self.cache_root)

    @staticmethod
    def _empty() -> dict:
        return {"files": {}, "modules": {}, "submodules": {}, "relations": {}, "symbols": {}}

    @staticmethod
    def _stat_sig(path: Path | None, raw_bytes: bytes | None = None) -> tuple[int, int, int, str] | None:
        if path is None:
            return None
        try:
            info = path.lstat()
        except OSError:
            return None
        if is_link(info):
            return None
        if raw_bytes is None:
            try:
                raw_bytes = path.read_bytes()
            except OSError:
                return None
        digest = sha256(raw_bytes).hexdigest()
        return (int(info.st_mtime_ns), int(info.st_size), int(info.st_ino), digest)

    def _combined_sig_unlocked(self) -> tuple | None:
        local_sig = self._stat_sig(self.path)
        repo_sig = self._stat_sig(self.repo_path)
        if repo_sig is None:
            return local_sig
        return (local_sig, repo_sig)

    def disk_signature(self) -> tuple | None:
        """统一锁序（repo -> local）下的 stat + 内容摘要签名，同时覆盖共享底座与尚未建底座时的兄弟工作树。"""
        if self.repo_path is None:
            with read_lock(self.path.with_suffix(".lock")):
                return self._stat_sig(self.path)
        self.repo_path.parent.mkdir(parents=True, exist_ok=True)
        with read_lock(self.repo_path.with_suffix(".lock")):
            with read_lock(self.path.with_suffix(".lock")):
                local_sig = self._stat_sig(self.path)
            if self.repo_path.exists() or self.repo_path.is_symlink():
                repo_file_sig = self._stat_sig(self.repo_path)
                repo_sig = None if repo_file_sig is None else ("repo", repo_file_sig)
            else:
                _, repo_sig = self._read_repo_base_with_sig_locked(strict_siblings=False)
            return local_sig if repo_sig is None else (local_sig, repo_sig)

    @staticmethod
    def count_entries(data: dict | None) -> int:
        if not isinstance(data, dict):
            return 0
        sub_count = sum(len(v) for v in (data.get("submodules") or {}).values() if isinstance(v, list))
        return (
            len(data.get("modules") or {})
            + sub_count
            + len(data.get("files") or {})
            + len(data.get("relations") or {})
            + len(data.get("symbols") or {})
        )

    @classmethod
    def _read_file_with_sig_unlocked(cls, path: Path) -> tuple[dict, tuple[int, int, int, str] | None]:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return cls._empty(), None
        if is_link(info):
            raise BoundaryError("The Atlas annotation store cannot be a linked file.")
        try:
            raw_bytes = path.read_bytes()
        except OSError:
            return cls._empty(), None
        sig = (int(info.st_mtime_ns), int(info.st_size), int(info.st_ino), sha256(raw_bytes).hexdigest())
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return cls._empty(), sig
        if not isinstance(raw, dict) or raw.get("version") not in (1, _VERSION):
            return cls._empty(), sig
        files = raw.get("files") if isinstance(raw.get("files"), dict) else {}
        modules = raw.get("modules") if isinstance(raw.get("modules"), dict) else {}
        submodules = raw.get("submodules") if isinstance(raw.get("submodules"), dict) else {}
        relations = raw.get("relations") if isinstance(raw.get("relations"), dict) else {}
        symbols = raw.get("symbols") if isinstance(raw.get("symbols"), dict) else {}
        parsed = {
            "files": {k: v for k, v in files.items() if _valid_record(k, v)},
            "modules": {k: v for k, v in modules.items() if _valid_record(k, v)},
            "submodules": {
                k: [item for item in v if _valid_submodule_record(item)]
                for k, v in submodules.items()
                if isinstance(k, str) and k and isinstance(v, list)
            },
            "relations": {k: v for k, v in relations.items() if _valid_record(k, v)},
            "symbols": {k: v for k, v in symbols.items() if _valid_record(k, v)},
        }
        return parsed, sig

    @classmethod
    def _read_file_unlocked(cls, path: Path) -> dict:
        parsed, _ = cls._read_file_with_sig_unlocked(path)
        return parsed

    def _read_repo_base_with_sig_locked(self, *, strict_siblings: bool = False) -> tuple[dict, tuple | None]:
        """在已持有 repo.lock（且不持有任何 local.lock）的前提下读取共享底座或聚合兄弟工作树白话及内容签名。"""
        if self.repo_path is None or self.repo_common_dir is None:
            return self._empty(), None
        if self.repo_path.exists() or self.repo_path.is_symlink():
            base, file_sig = self._read_file_with_sig_unlocked(self.repo_path)
            return base, (None if file_sig is None else ("repo", file_sig))
        # 存量兼容：尚未建共享底座时按路径有序逐个短持锁读取同仓库兄弟检出目录，避免与 repo.lock 产生锁序反转。
        siblings: list[tuple[int, str, dict, tuple | None]] = []
        if self._io_root.exists():
            pkg_paths = sorted(self._io_root.glob(f"*/{_SHARED_PACKAGE}"), key=lambda p: str(p))
            for pkg_path in pkg_paths:
                ann_path = pkg_path.parent / "annotations.json"
                if ann_path == self.path or not ann_path.exists():
                    continue
                try:
                    if is_link(pkg_path.lstat()) or is_link(ann_path.lstat()):
                        continue
                    with pkg_path.open(encoding="utf-8") as handle:
                        header = json.loads(handle.readline())
                    raw_path = header.get("path") if isinstance(header, dict) else None
                    if not isinstance(raw_path, str) or not raw_path:
                        continue
                    sibling_root = Path(raw_path)
                    if not io_path(sibling_root).exists():
                        continue
                    if _git_common_dir(sibling_root) != self.repo_common_dir:
                        continue
                except (OSError, ValueError, BoundaryError):
                    continue
                try:
                    with read_lock(ann_path.with_suffix(".lock")):
                        loaded, ann_sig = self._read_file_with_sig_unlocked(ann_path)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, BoundaryError):
                    if strict_siblings:
                        raise
                    continue
                count = self.count_entries(loaded)
                if count > 0 or ann_sig is not None:
                    logical_path = self.cache_root / ann_path.relative_to(self._io_root)
                    siblings.append((count, str(logical_path), loaded, ann_sig))
        if not siblings:
            return self._empty(), None
        # 签名按稳定路径顺序汇总，便于任何兄弟工作树（含旧宿主 9bb5d976）更新白话时立刻失效旧快照。
        sig_entries = tuple((path_key, ann_sig) for _, path_key, _, ann_sig in sorted(siblings, key=lambda item: item[1]))
        # 条目越多说明标注越完整，按升序依次覆盖，使最全的兄弟目录优胜。
        siblings.sort(key=lambda item: (item[0], item[1]))
        merged = self._empty()
        for _, _, sibling_data, _ in siblings:
            if self.count_entries(sibling_data):
                merged = _merge_annotations(merged, sibling_data)
        return merged, ("siblings", sig_entries)

    def _load_repo_base_locked(self) -> dict:
        base, _ = self._read_repo_base_with_sig_locked(strict_siblings=False)
        return base

    def _load_repo_base(self) -> dict:
        if self.repo_path is None or self.repo_common_dir is None:
            return self._empty()
        self.repo_path.parent.mkdir(parents=True, exist_ok=True)
        with read_lock(self.repo_path.with_suffix(".lock")):
            return self._load_repo_base_locked()

    def load(self) -> dict:
        merged, _ = self.snapshot()
        return merged

    @staticmethod
    def has_legacy_relations(notes: dict | None) -> bool:
        rels = (notes or {}).get("relations")
        if not isinstance(rels, dict):
            return False
        return any(
            isinstance(rec, dict)
            and isinstance(rec.get("fingerprint"), str)
            and not rec["fingerprint"].startswith("rel:")
            for rec in rels.values()
        )

    def _legacy_baseline_path(self) -> Path:
        base_dir = self.repo_path.parent if self.repo_path is not None else self.path.parent
        return base_dir / "legacy-relation-baselines.json"

    def legacy_relation_anchor_mtime_ns(self) -> int | None:
        """Return the latest mtime_ns among annotation files currently holding legacy non-rel: relations."""
        candidates: list[Path] = [self.path]
        if self.repo_path is not None:
            candidates.append(self.repo_path)
            if not self.repo_path.exists() and self.repo_common_dir is not None and self._io_root.exists():
                for pkg_path in sorted(self._io_root.glob(f"*/{_SHARED_PACKAGE}"), key=lambda p: str(p)):
                    ann_path = pkg_path.parent / "annotations.json"
                    if ann_path == self.path or not ann_path.exists():
                        continue
                    try:
                        if is_link(pkg_path.lstat()) or is_link(ann_path.lstat()):
                            continue
                        with pkg_path.open(encoding="utf-8") as handle:
                            header = json.loads(handle.readline())
                        raw_path = header.get("path") if isinstance(header, dict) else None
                        if isinstance(raw_path, str) and raw_path and io_path(raw_path).exists():
                            if _git_common_dir(Path(raw_path)) == self.repo_common_dir:
                                candidates.append(ann_path)
                    except (OSError, ValueError, BoundaryError):
                        continue
        latest: int | None = None
        for path in candidates:
            try:
                info = path.lstat()
                if is_link(info) or not info.st_size:
                    continue
                data = self._read_file_unlocked(path)
                if self.has_legacy_relations(data):
                    mtime = int(info.st_mtime_ns)
                    if latest is None or mtime > latest:
                        latest = mtime
            except (OSError, ValueError, BoundaryError):
                continue
        return latest

    @staticmethod
    def legacy_relation_versions(notes: dict, files: dict) -> dict[str, str]:
        """文件和符号关系自带内容指纹，只有旧模块关系需要追溯保存时的跨模块调用。"""
        versions = {}
        for target, record in notes.get("relations", {}).items():
            fp = record["fingerprint"]
            if fp.startswith("rel:") or any(ep.partition("#")[0] in files for ep in target.split("->", 1)):
                continue
            encoded = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
            versions[f"{target}\0{fp}"] = sha256(encoded).hexdigest()
        return versions

    def load_legacy_relation_baselines(self, versions: dict[str, str]) -> tuple[dict[str, str], set[str]]:
        """返回可参考的基线和已按本条白话核对过的键。其他标注更新不影响已核对的关系。"""
        path = self._legacy_baseline_path()
        pinned, verified = {}, set()
        if not versions or not path.exists():
            return pinned, verified
        try:
            with read_lock(path.with_suffix(".lock")):
                info = path.lstat()
                if is_link(info) or info.st_size > _MAX_LEGACY_BASELINE_BYTES:
                    return pinned, verified
                raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, BoundaryError):
            return pinned, verified
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return pinned, verified
        old_anchor = None
        for key, version in versions.items():
            item = entries.get(key)
            if not isinstance(item, dict):
                continue
            bfp = item.get("boundaryFp")
            if not isinstance(bfp, str) or not bfp.startswith("rel:"):
                continue
            if "noteVersion" in item:
                if item["noteVersion"] != version:
                    continue
                verified.add(key)
            else:
                # 旧缓存只记过整份文件的时间，仍需与标注时的历史源码比对。
                if old_anchor is None:
                    old_anchor = self.legacy_relation_anchor_mtime_ns()
                saved = item.get("sourceMtimeNs")
                if old_anchor is not None and isinstance(saved, int) and old_anchor > saved:
                    continue
            pinned[key] = bfp
        return pinned, verified

    def remember_legacy_relation_baselines(
        self, updates: dict[str, str], *, versions: dict[str, str], verified_at: int,
    ) -> None:
        """只允许按同一份白话的历史源码纠正旧缓存，保留已核对的条目和其他关系。"""
        if not updates or verified_at != self.legacy_relation_anchor_mtime_ns():
            return
        path = self._legacy_baseline_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with write_lock(path.with_suffix(".lock")):
                existing: dict[str, dict] = {}
                if path.exists():
                    try:
                        info = path.lstat()
                        if not is_link(info) and info.st_size <= _MAX_LEGACY_BASELINE_BYTES:
                            raw = json.loads(path.read_text(encoding="utf-8"))
                            if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                                existing = dict(raw["entries"])
                    except (OSError, ValueError):
                        existing = {}
                changed = False
                for key, bfp in updates.items():
                    if key not in versions or not isinstance(bfp, str) or not bfp.startswith("rel:"):
                        continue
                    prev = existing.get(key)
                    if (
                        isinstance(prev, dict)
                        and isinstance(prev.get("boundaryFp"), str)
                        and prev["boundaryFp"].startswith("rel:")
                        and prev.get("noteVersion") == versions[key]
                    ):
                        continue
                    existing[key] = {
                        "boundaryFp": bfp,
                        "noteVersion": versions[key],
                        "sourceMtimeNs": verified_at,
                    }
                    changed = True
                if not changed:
                    return
                if len(existing) > 2048:
                    for stale_key in list(existing.keys())[: len(existing) - 2048]:
                        del existing[stale_key]
                payload = {"version": 1, "entries": existing}
                temporary = None
                try:
                    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as handle:
                        temporary = Path(handle.name)
                        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    temporary.replace(path)
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
        except (OSError, ValueError, BoundaryError):
            pass

    def snapshot(self) -> tuple[dict, tuple | None]:
        """在统一锁序（repo -> local，且先释放 local 再读兄弟目录）下原子读取白话与内容签名，杜绝死锁与旧快照发布。"""
        if self.repo_path is None:
            with read_lock(self.path.with_suffix(".lock")):
                return self._read_file_with_sig_unlocked(self.path)
        self.repo_path.parent.mkdir(parents=True, exist_ok=True)
        with read_lock(self.repo_path.with_suffix(".lock")):
            with read_lock(self.path.with_suffix(".lock")):
                local, local_sig = self._read_file_with_sig_unlocked(self.path)
            base, repo_sig = self._read_repo_base_with_sig_locked(strict_siblings=False)
            merged = _merge_annotations(base, local) if self.count_entries(base) else local
            sig = local_sig if repo_sig is None else (local_sig, repo_sig)
            return merged, sig

    def _load_locked(self) -> dict:
        return self._read_file_unlocked(self.path)

    def apply(
        self,
        updates,
        *,
        live_files: dict[str, str],
        live_modules: dict[str, list[str]],
        live_submodules: dict[str, list[str]] | None = None,
        live_symbols: dict[str, str] | None = None,
        structural_fp_fn=None,
        clear: bool = False,
        before_replace=None,
    ) -> dict:
        """Validate target existence against the live snapshot and persist atomically."""
        # 全局统一锁序：先取 repo.lock，再取本检出 local.lock 落盘本地文件，释放 local.lock 后再同步共享底座（含兄弟读取）。
        if self.repo_path is not None:
            self.repo_path.parent.mkdir(parents=True, exist_ok=True)
            with write_lock(self.repo_path.with_suffix(".lock")):
                with write_lock(self.path.with_suffix(".lock")):
                    result, sync_payload = self._apply(
                        updates, live_files=live_files, live_modules=live_modules,
                        live_submodules=live_submodules, live_symbols=live_symbols,
                        structural_fp_fn=structural_fp_fn, clear=clear, before_replace=before_replace,
                    )
                if sync_payload is not None:
                    self._sync_repo_base_locked(*sync_payload)
                return result
        with write_lock(self.path.with_suffix(".lock")):
            result, _ = self._apply(
                updates, live_files=live_files, live_modules=live_modules,
                live_submodules=live_submodules, live_symbols=live_symbols,
                structural_fp_fn=structural_fp_fn, clear=clear, before_replace=before_replace,
            )
            return result

    def _apply(
        self, updates, *, live_files, live_modules, live_submodules,
        live_symbols, structural_fp_fn, clear, before_replace,
    ) -> dict:
        if not isinstance(updates, list):
            raise ValueError("annotations must be an array.")
        data = self._empty() if clear else self._load_locked()
        updated = 0
        removed = 0
        sub_map = live_submodules or {}
        sym_map = live_symbols
        mod_fp_fn = structural_fp_fn or (lambda paths: module_fingerprint(paths, live_files))
        struct_idx = (
            structural_fp_fn.__self__
            if isinstance(getattr(structural_fp_fn, "__self__", None), StructuralIndex)
            else None
        )
        repo_upserts = self._empty()
        repo_removals: list[tuple[str, str]] = []

        def endpoint_paths(endpoint: str) -> list[str] | None:
            if endpoint in live_modules:
                return live_modules[endpoint]
            if endpoint in sub_map:
                return sub_map[endpoint]
            return None

        def endpoint_fp(endpoint: str) -> str | None:
            if endpoint in live_modules:
                return mod_fp_fn(live_modules[endpoint])
            if endpoint in sub_map:
                return mod_fp_fn(sub_map[endpoint])
            if endpoint in live_files:
                return live_files[endpoint]
            if sym_map is not None and endpoint in sym_map:
                return sym_map[endpoint]
            if sym_map is None and "#" in endpoint:
                file_part = endpoint.split("#", 1)[0]
                if file_part in live_files:
                    return live_files[file_part]
            return None

        for idx, item in enumerate(updates):
            if not isinstance(item, dict):
                raise ValueError(f"annotations[{idx}] must be an object.")
            kind = item.get("targetType")
            if kind not in {"file", "module", "relation", "submodule", "symbol"}:
                raise ValueError(
                    f"annotations[{idx}].targetType must be 'file', 'module', 'relation', 'submodule', or 'symbol'."
                )
            target = item.get("target")
            if not isinstance(target, str) or not target.strip():
                raise ValueError(f"annotations[{idx}].target must be a non-empty string.")
            target = target.strip()

            if kind == "submodule":
                if target not in live_modules:
                    raise ValueError(f"annotations[{idx}] targets unknown 4D module: {target!r}")
                groups = item.get("submodules")
                if groups is None or (isinstance(groups, list) and not groups):
                    if target in data["submodules"]:
                        del data["submodules"][target]
                        removed += 1
                    repo_removals.append(("submodules", target))
                    continue
                if not isinstance(groups, list):
                    raise ValueError(f"annotations[{idx}].submodules must be an array.")
                allowed = set(live_modules[target])
                assigned: set[str] = set()
                cleaned_groups = []
                for g_idx, group in enumerate(groups):
                    if not isinstance(group, dict):
                        raise ValueError(f"annotations[{idx}].submodules[{g_idx}] must be an object.")
                    g_name = _clean_text(group.get("name"), _MAX_NAME, f"annotations[{idx}].submodules[{g_idx}].name")
                    g_paths = group.get("paths")
                    if not isinstance(g_paths, list) or not g_paths:
                        raise ValueError(f"annotations[{idx}].submodules[{g_idx}].paths must be a non-empty array.")
                    valid_paths = []
                    for path in g_paths:
                        if not isinstance(path, str) or path not in allowed:
                            raise ValueError(
                                f"annotations[{idx}].submodules[{g_idx}] path {path!r} is not in module {target!r}."
                            )
                        if path in assigned:
                            raise ValueError(
                                f"annotations[{idx}].submodules[{g_idx}] duplicates path {path!r}."
                            )
                        assigned.add(path)
                        valid_paths.append(path)
                    valid_paths.sort()
                    rec = {
                        "id": _clean_text(
                            group.get("id") or f"{target}::ai-{g_idx + 1}", 96,
                            f"annotations[{idx}].submodules[{g_idx}].id",
                        ),
                        "name": g_name,
                        "paths": valid_paths,
                        "fingerprint": mod_fp_fn(valid_paths),
                        "isHub": bool(group.get("isHub", False)),
                        "isTest": bool(group.get("isTest", False)),
                    }
                    if struct_idx is not None:
                        rec["pathFps"] = struct_idx.path_boundary_map(valid_paths)
                    if group.get("summary") is not None and str(group["summary"]).strip():
                        rec["summary"] = _clean_text(
                            group["summary"], _MAX_SUMMARY, f"annotations[{idx}].submodules[{g_idx}].summary",
                        )
                    cleaned_groups.append(rec)
                    sub_map[rec["id"]] = valid_paths
                data["submodules"][target] = cleaned_groups
                repo_upserts["submodules"][target] = cleaned_groups
                updated += 1
                continue

            bucket_name = (
                "files" if kind == "file"
                else "modules" if kind == "module"
                else "symbols" if kind == "symbol"
                else "relations"
            )
            bucket = data[bucket_name]
            summary = item.get("summary")
            if summary is None or (isinstance(summary, str) and not summary.strip()):
                if target in bucket:
                    del bucket[target]
                    removed += 1
                repo_removals.append((bucket_name, target))
                continue

            if kind == "file":
                project_path_parts(target)
                if target not in live_files:
                    raise ValueError(f"annotations[{idx}] targets unknown file outside snapshot: {target!r}")
                fingerprint = live_files[target]
            elif kind == "module":
                if target not in live_modules:
                    raise ValueError(f"annotations[{idx}] targets unknown module: {target!r}")
                fingerprint = mod_fp_fn(live_modules[target])
            elif kind == "symbol":
                if "#" not in target:
                    raise ValueError(f"annotations[{idx}] symbol target must be '<path>#<symbol>': {target!r}")
                file_part = target.split("#", 1)[0]
                project_path_parts(file_part)
                if sym_map is not None:
                    if target not in sym_map:
                        raise ValueError(f"annotations[{idx}] targets unknown symbol outside snapshot: {target!r}")
                    fingerprint = sym_map[target]
                else:
                    if file_part not in live_files:
                        raise ValueError(f"annotations[{idx}] targets symbol in unknown file: {target!r}")
                    fingerprint = live_files[file_part]
            else:
                if "->" not in target:
                    raise ValueError(f"annotations[{idx}] relation target must be '<from>-><to>': {target!r}")
                src_ep, dst_ep = (part.strip() for part in target.split("->", 1))
                src_fp, dst_fp = endpoint_fp(src_ep), endpoint_fp(dst_ep)
                if not src_fp or not dst_fp:
                    raise ValueError(f"annotations[{idx}] relation targets unknown endpoints: {target!r}")
                target = f"{src_ep}->{dst_ep}"
                src_p, dst_p = endpoint_paths(src_ep), endpoint_paths(dst_ep)
                if struct_idx is not None and src_p is not None and dst_p is not None:
                    fingerprint = struct_idx.relation_boundary_fingerprint(src_p, dst_p)
                else:
                    fingerprint = relation_fingerprint(src_fp, dst_fp)

            record = {
                "summary": _clean_text(summary, _MAX_SUMMARY, f"annotations[{idx}].summary"),
                "fingerprint": fingerprint,
            }
            if kind == "module":
                if struct_idx is not None:
                    record["pathFps"] = struct_idx.path_boundary_map(live_modules[target])
                if item.get("name") is not None and str(item["name"]).strip():
                    record["name"] = _clean_text(item["name"], _MAX_NAME, f"annotations[{idx}].name")
                if item.get("capabilities") is not None:
                    caps = _clean_capabilities(item["capabilities"], f"annotations[{idx}].capabilities")
                    if caps:
                        record["capabilities"] = caps
            if item.get("detail") is not None:
                if isinstance(item["detail"], str) and item["detail"].strip():
                    record["detail"] = _clean_text(item["detail"], _MAX_DETAIL, f"annotations[{idx}].detail")
            bucket[target] = record
            repo_upserts[bucket_name][target] = record
            updated += 1

        self._save(data, before_replace=before_replace)
        summary_out = {
            "updated": updated,
            "removed": removed,
            "fileAnnotations": len(data["files"]),
            "moduleAnnotations": len(data["modules"]),
            "submoduleGroups": len(data["submodules"]),
            "relationAnnotations": len(data["relations"]),
            "symbolAnnotations": len(data["symbols"]),
        }
        sync_payload = (
            (repo_upserts, repo_removals, clear, data)
            if self.repo_path is not None and (clear or self.count_entries(repo_upserts) or repo_removals)
            else None
        )
        return summary_out, sync_payload

    @staticmethod
    def _write_json_atomic(path: Path, data: dict, *, before_replace=None):
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if is_link(info):
                raise BoundaryError("The Atlas annotation store cannot be a linked file.")
        payload = {
            "version": _VERSION,
            "files": data["files"],
            "modules": data["modules"],
            "submodules": data["submodules"],
            "relations": data["relations"],
            "symbols": data["symbols"],
        }
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if before_replace is not None:
                before_replace()
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _save(self, data: dict, *, before_replace=None):
        self._write_json_atomic(self.path, data, before_replace=before_replace)

    def _sync_repo_base_locked(
        self,
        upserts: dict,
        removals: list[tuple[str, str]],
        clear: bool,
        seed_local: dict | None = None,
    ):
        """在已持有 repo.lock（且不持有任何 local.lock）的前提下，将本次新增/修改同步到仓库级共享白话底座。"""
        if self.repo_path is None:
            return
        if not clear and not self.count_entries(upserts) and not removals:
            return
        try:
            if clear:
                repo_data = self._empty()
            elif self.repo_path.exists() or self.repo_path.is_symlink():
                repo_data = self._read_file_unlocked(self.repo_path)
            else:
                # 首次建立仓库底座时，严格聚合全部兄弟检出目录 + 本检出目录已有的完整历史白话；
                # 若读取某个兄弟目录发生非预期锁/IO错误，宁可跳过本次建底座也不写入残缺底座遮蔽兄弟历史。
                repo_data, _ = self._read_repo_base_with_sig_locked(strict_siblings=True)
                if seed_local is not None and self.count_entries(seed_local):
                    repo_data = _merge_annotations(repo_data, seed_local)
            for bucket_name, key in removals:
                repo_data[bucket_name].pop(key, None)
            repo_data = _merge_annotations(repo_data, upserts)
            self._write_json_atomic(self.repo_path, repo_data)
        except (OSError, BoundaryError):
            pass

    def _sync_repo_base(
        self,
        upserts: dict,
        removals: list[tuple[str, str]],
        *,
        clear: bool,
        seed_local: dict | None = None,
    ):
        if self.repo_path is None:
            return
        try:
            self.repo_path.parent.mkdir(parents=True, exist_ok=True)
            with write_lock(self.repo_path.with_suffix(".lock")):
                self._sync_repo_base_locked(upserts, removals, clear=clear, seed_local=seed_local)
        except (OSError, BoundaryError):
            pass


def _valid_fingerprint(fp) -> bool:
    if not isinstance(fp, str):
        return False
    if len(fp) == 64:
        return True
    if fp.startswith(("struct:", "sym:", "rel:")):
        return len(fp.split(":", 1)[1]) == 64
    return False


def _valid_record(key, value) -> bool:
    return (
        isinstance(key, str) and bool(key)
        and isinstance(value, dict)
        and isinstance(value.get("summary"), str) and bool(value["summary"].strip())
        and _valid_fingerprint(value.get("fingerprint"))
    )


def _valid_submodule_record(value) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("id"), str) and bool(value["id"])
        and isinstance(value.get("name"), str) and bool(value["name"].strip())
        and isinstance(value.get("paths"), list) and bool(value["paths"])
        and all(isinstance(p, str) and p for p in value["paths"])
        and _valid_fingerprint(value.get("fingerprint"))
    )
