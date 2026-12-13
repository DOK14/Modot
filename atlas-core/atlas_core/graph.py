"""4D->3D->2D->1D architecture graph, orthogonal impact scope, and hybrid change flows."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re

from .annotations import (
    StructuralIndex,
    fingerprint_stale,
    module_fingerprint,
    relation_fingerprint,
    relation_stale,
    symbol_fingerprint,
)
from .boundaries import BoundaryError, is_excluded, module_description, module_for, open_source, path_matches
from .clustering import discover_3d_submodules, discover_4d_modules, is_peripheral_group, is_test_path
from .engine import ATLAS_GRAPH_VERSION, _CALL_EDGES, graph_delta


_CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"})
_CALLABLE_KINDS = frozenset({"function", "method", "class", "component"})
_UI_PATH_RE = re.compile(
    r"\.(?:tsx|jsx)$|(?:^|/)(?:ui|web|frontend|client|desktop|renderer|views?|pages?|components?)/",
    re.IGNORECASE,
)
_ENTRY_STEM_RE = re.compile(
    r"^(?:main|app|index|cli|server|bridge|router|routes|api|gateway|entry|entrypoint|controller|handler|__main__|viewer|session|runtime|engine)$",
    re.IGNORECASE,
)
_PACKAGE_DOC_NAMES = frozenset({"__init__.py", "index.ts", "index.tsx", "index.js", "index.jsx"})
_SENSITIVE_EFFECTS = frozenset({"file_write", "network", "process", "credential_read"})
_SCALE_LABELS = {"local": "版内变更", "cross_module": "多板块变更", "architectural": "架构变更"}
_PERIPHERAL_MOD_NAMES = frozenset({"runs", "bench", "benchmarks", "demo", "demos", "examples", "fixtures", "scratch"})
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_LEAD_RE = re.compile(r"^(?:[#>*•\-]+\s+)+")
_TOML_DESC_RE = re.compile(r'^\s*description\s*=\s*"([^"]{4,200})"', re.MULTILINE)


def _change_aggregate(changes) -> str:
    unique = {item for item in changes if item}
    if not unique:
        return "unchanged"
    if len(unique) == 1:
        return next(iter(unique))
    if unique <= {"added", "unchanged"} and "added" in unique:
        return "added"
    return "modified"


def _common_scope(paths: list[str]) -> str:
    if not paths:
        return "."
    dirs = [str(Path(p).parent).replace("\\", "/") for p in paths]
    if len(set(dirs)) == 1:
        return "./" if dirs[0] == "." else dirs[0] + "/"
    parts = dirs[0].split("/") if dirs[0] != "." else []
    for item in dirs[1:]:
        cur = item.split("/") if item != "." else []
        limit = min(len(parts), len(cur))
        shared = 0
        while shared < limit and parts[shared] == cur[shared]:
            shared += 1
        parts = parts[:shared]
    return "/".join(parts) + "/" if parts else "./"


def _live_code_paths(files_map: dict[str, str], nodes_by_path: dict[str, list[dict]], file_change: dict[str, str]) -> list[str]:
    return sorted(
        path for path in (set(nodes_by_path) | set(files_map))
        if file_change.get(path) != "removed"
        and (path in nodes_by_path or Path(path).suffix.casefold() in _CODE_SUFFIXES)
    )


def discover_modules(live_paths: list[str], rules: dict) -> tuple[str, list[tuple[str, str, list[str]]]]:
    """Backwards-compatible alias for 4D module discovery."""
    return discover_4d_modules(live_paths, rules)


def module_paths_map(snapshot) -> dict[str, list[str]]:
    """Return {moduleId: sorted live code paths} matching build_graph()."""
    nodes_by_path: dict[str, list[dict]] = defaultdict(list)
    for node in snapshot.nodes:
        nodes_by_path[node["path"]].append(node)
    live = _live_code_paths(snapshot.files, nodes_by_path, {})
    _, modules = discover_4d_modules(live, snapshot.rules)
    return {mid: paths for mid, _, paths in modules}


def submodule_paths_map(snapshot, *, annotations=None) -> dict[str, list[str]]:
    """Return {submoduleId: sorted live paths} matching build_graph() for relation anchoring."""
    nodes_by_path: dict[str, list[dict]] = defaultdict(list)
    sym_by_id = {}
    for node in snapshot.nodes:
        sym_by_id[node["id"]] = node
        nodes_by_path[node["path"]].append(node)
    live = _live_code_paths(snapshot.files, nodes_by_path, {})
    live_set = set(live)
    pair_edges: dict[tuple[str, str], dict] = {}
    for edge in snapshot.edges:
        src = sym_by_id.get(edge["source"])
        dst = sym_by_id.get(edge["target"])
        if not src or not dst or src["path"] == dst["path"]:
            continue
        sp, dp = src["path"], dst["path"]
        if sp not in live_set or dp not in live_set:
            continue
        rec = pair_edges.setdefault((sp, dp), {"calls": 0, "imports": 0})
        if edge["kind"] in _CALL_EDGES:
            rec["calls"] += 1
        else:
            rec["imports"] += 1
    _, modules = discover_4d_modules(live, snapshot.rules)
    ann_subs = (annotations or {}).get("submodules") or {}
    out: dict[str, list[str]] = {}
    for mid, _, paths in modules:
        for sub in discover_3d_submodules(mid, paths, pair_edges, ai_submodules=ann_subs.get(mid)):
            out[sub["id"]] = sub["paths"]
    return out


def _file_facts(symbols: list[dict]) -> tuple[list[str], list[str], list[str]]:
    callables = [
        sym for sym in symbols
        if sym["kind"] in _CALLABLE_KINDS and sym["name"] != "<module>" and not sym["name"].startswith("_")
    ]
    exported = [sym for sym in callables if sym.get("exported")]
    chosen = sorted(exported or callables, key=lambda s: (s.get("startLine", 0), s["id"]))
    facts = [sym["name"] for sym in chosen[:3]]
    entrypoints = []
    for sym in symbols:
        ep = sym.get("entrypoint")
        if ep:
            label = f"{ep['kind'].upper()} {ep['name']}"
            if label not in entrypoints:
                entrypoints.append(label)
    effects = sorted({eff for sym in symbols for eff in sym.get("effects", ())})
    return facts, entrypoints[:3], effects


def _clean_doc_line(text: str, limit: int = 128) -> str:
    cleaned = _MD_LINK_RE.sub(r"\1", text or "")
    cleaned = _MD_LEAD_RE.sub("", cleaned.strip())
    cleaned = cleaned.replace("`", "").replace("**", "").replace("__", "").replace("~~", "")
    cleaned = " ".join(cleaned.split()).strip(" -–—:：*")
    if not cleaned:
        return ""
    return cleaned if len(cleaned) <= limit else cleaned[:limit - 1].rstrip() + "…"


def _manifest_doc(project_root_str: str | None, scope_dir: str, mod_id: str) -> str:
    """Safely extract real description from package.json, pyproject.toml, or README.md inside a module dir."""
    if not project_root_str:
        return ""
    root = Path(project_root_str)
    if not root.is_dir():
        return ""
    prefix = "" if scope_dir in ("", ".", "./") else scope_dir.strip("/") + "/"

    def read_small(rel: str) -> str:
        if is_excluded(rel):
            return ""
        try:
            with open_source(root, rel) as handle:
                return handle.read(16384).decode("utf-8", errors="replace")
        except (OSError, BoundaryError, ValueError):
            return ""

    # 1. package.json "description"
    pkg_text = read_small(f"{prefix}package.json")
    if pkg_text:
        try:
            pkg = json.loads(pkg_text)
            if isinstance(pkg, dict) and isinstance(pkg.get("description"), str):
                desc = _clean_doc_line(pkg["description"])
                if len(desc) >= 4:
                    return desc
        except ValueError:
            pass

    # 2. pyproject.toml description
    pyp_text = read_small(f"{prefix}pyproject.toml")
    if pyp_text:
        match = _TOML_DESC_RE.search(pyp_text)
        if match:
            desc = _clean_doc_line(match.group(1))
            if len(desc) >= 4:
                return desc

    # 3. README.md first descriptive heading or intro paragraph
    for readme_name in ("README.md", "readme.md"):
        md = read_small(f"{prefix}{readme_name}")
        if not md:
            continue
        heading = ""
        for raw_line in md.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("![", "[![", "<img", "<div", "<p", "|", "---", "```")):
                continue
            if line.startswith("#"):
                cand = _clean_doc_line(line.lstrip("#").strip())
                if cand and cand.casefold() != mod_id.casefold():
                    if len(cand) >= 10 or any("\u4e00" <= ch <= "\u9fff" for ch in cand):
                        return cand
                    if not heading:
                        heading = cand
                continue
            para = _clean_doc_line(line)
            if len(para) >= 8:
                return f"{heading}：{para}" if heading and heading.casefold() not in para.casefold() else para
        if heading:
            return heading
    return ""


def _module_doc(
    paths: list[str],
    module_doc_by_path: dict[str, str],
    file_in_deg: Counter[str] | None = None,
    file_out_deg: Counter[str] | None = None,
    *,
    allow_core_fallback: bool = True,
) -> str:
    if len(paths) == 1:
        return module_doc_by_path.get(paths[0], "")
    candidates = [
        (len(path.split("/")), path, module_doc_by_path[path])
        for path in paths
        if Path(path).name.lower() in _PACKAGE_DOC_NAMES and path in module_doc_by_path
    ]
    if candidates:
        candidates.sort()
        return candidates[0][2]
    if not allow_core_fallback:
        return ""
    # Fall back to the highest-priority entrypoint or highest-centrality file that has a real docstring.
    scored = []
    for path in paths:
        doc = module_doc_by_path.get(path)
        if not doc:
            continue
        is_entry = 0 if _ENTRY_STEM_RE.match(Path(path).stem) else 1
        deg = (file_in_deg[path] if file_in_deg else 0) + (file_out_deg[path] if file_out_deg else 0)
        scored.append((is_entry, len(path.split("/")), -deg, path, doc))
    if scored:
        scored.sort()
        return scored[0][4]
    return ""


_ENTRYPOINT_ZH = {
    "HTTP": "接口入口",
    "CLI": "命令入口",
    "MCP": "MCP 工具",
    "UI": "界面视图",
    "SCRIPT": "脚本入口",
    "IPC": "进程通信",
    "RPC": "远程调用",
    "EVENT": "事件入口",
}
_EFFECT_ZH = {
    "file_read": "读文件",
    "file_write": "写文件",
    "network": "网络通信",
    "subprocess": "调用子进程",
    "env": "读环境变量",
    "db": "数据库操作",
    "fs": "文件操作",
    "shell": "执行命令",
}


def _zh_effect(name: str) -> str:
    return _EFFECT_ZH.get(name, name)


def _zh_entrypoint(tag: str) -> str:
    return _ENTRYPOINT_ZH.get(tag.upper(), tag)


def _auto_module_summary(
    mid: str,
    paths: list[str],
    symbols_by_path: dict[str, list[dict]],
    capabilities: list[str],
    mod_edges: dict[tuple[str, str], dict],
    is_test_map: dict[str, bool],
) -> str:
    """Build a concise, beginner-friendly Chinese factual digest when no authored/AI prose exists yet."""
    entry_tags: list[str] = []
    effects: set[str] = set()
    has_ui = any(_UI_PATH_RE.search(p) for p in paths)
    for p in paths:
        for sym in symbols_by_path.get(p, ()):
            ep = sym.get("entrypoint")
            if ep and ep.get("kind"):
                tag = _zh_entrypoint(ep["kind"])
                if tag not in entry_tags:
                    entry_tags.append(tag)
            for eff in sym.get("effects", ()):
                effects.add(_zh_effect(eff))
    if has_ui and "界面视图" not in entry_tags:
        entry_tags.append("界面视图")

    out_peers = [dm for (sm, dm), _ in sorted(mod_edges.items(), key=lambda kv: (-kv[1]["weight"], kv[0]))
                 if sm == mid and not is_test_map.get(dm)]
    in_peers = [sm for (sm, dm), _ in sorted(mod_edges.items(), key=lambda kv: (-kv[1]["weight"], kv[0]))
                if dm == mid and not is_test_map.get(sm)]

    parts: list[str] = []
    if entry_tags:
        parts.append(" / ".join(entry_tags[:2]))
    clean_caps = [c for c in capabilities if c and c not in {"其他/独立文件", "顶层主干/入口"}][:3]
    if clean_caps:
        parts.append(f"含 {'、'.join(clean_caps)}")
    if out_peers:
        parts.append(f"依赖 {'、'.join(out_peers[:2])}")
    elif in_peers:
        parts.append(f"被 {'、'.join(in_peers[:2])} 调用")
    if effects:
        parts.append(f"涉及{'、'.join(sorted(effects)[:2])}")
    return " · ".join(parts) or f"包含 {len(paths)} 个源码文件"


def _auto_sub_summary(sub: dict, facts: list[str], ext_in: list[dict], ext_out: list[dict]) -> str:
    parts: list[str] = []
    if facts:
        parts.append(f"含 {'、'.join(facts[:3])}")
    if ext_in:
        parts.append(f"被 {ext_in[0]['moduleId']} 调用")
    if ext_out:
        parts.append(f"依赖 {ext_out[0]['moduleId']}")
    return " · ".join(parts) or f"包含 {len(sub['paths'])} 个源码文件"


def _auto_file_summary(
    syms: list[dict],
    facts: list[str],
    entrypoints: list[str],
    effects: list[str],
    in_cnt: int,
    out_cnt: int,
) -> str:
    # Prefer the first exported callable's authentic docstring if the file itself had no top comment.
    for sym in syms:
        if sym.get("exported") and sym["kind"] in _CALLABLE_KINDS and sym.get("doc"):
            return sym["doc"]
    parts = []
    if entrypoints:
        parts.append(f"入口：{'、'.join(entrypoints[:2])}")
    if facts:
        parts.append(f"含 {'、'.join(facts[:3])}")
    if effects:
        parts.append(f"涉及{'、'.join(_zh_effect(e) for e in effects[:2])}")
    if not parts:
        bits = []
        if in_cnt > 0:
            bits.append(f"被 {in_cnt} 处引用")
        if out_cnt > 0:
            bits.append(f"依赖 {out_cnt} 个文件")
        parts.append(" · ".join(bits) if bits else "独立源码文件")
    return " · ".join(parts)


def _module_facts(paths: list[str], file_in_deg: Counter[str], symbols_by_path: dict[str, list[dict]]) -> list[str]:
    ranked = sorted(paths, key=lambda p: (-file_in_deg[p], p))
    facts = []
    for path in ranked:
        for sym in symbols_by_path.get(path, ()):
            if sym.get("exported") and sym["kind"] in _CALLABLE_KINDS and not sym["name"].startswith("_"):
                if sym["name"] not in facts:
                    facts.append(sym["name"])
                if len(facts) >= 4:
                    return facts
    if not facts:
        facts = [Path(path).name for path in ranked[:4]]
    return facts


def _boundary_violations(rules: dict, pairs, path_to_mod: dict[str, str]) -> dict[tuple, dict]:
    """Index violations by rule and file pair, independent of the number of calls."""
    violations = {}
    allow = rules.get("allow")
    deny = rules.get("deny") or []
    sensitive = rules.get("sensitive") or []
    if allow is None and not deny and not sensitive:
        return violations
    allow_set = {(r["from"], r["to"]) for r in allow} if allow is not None else None
    for sp, dp in sorted(pairs):
        sm, dm = path_to_mod.get(sp), path_to_mod.get(dp)
        info = dict(kind="boundary", path=sp, targetPath=dp, source="static")
        if allow_set is not None and sm and dm and sm != dm and (sm, dm) not in allow_set:
            violations["allow", sp, dp] = dict(
                info, severity="high", note=f"跨板块依赖 {sm} -> {dm}（不在 atlas.boundaries.json allow 规则中）",
            )
        for rule in deny:
            if sm != rule.get("from"):
                continue
            hit = (dm == rule.get("to")) if "to" in rule else path_matches(dp, rule["toPath"])
            if hit:
                violations["deny", sp, dp] = dict(
                    info, severity="high", note=f"禁止依赖 {sp} -> {dp}（触发 deny 边界规则）",
                )
        for s_rule in sensitive:
            if any(path_matches(dp, prefix) for prefix in s_rule["paths"]) and not any(
                path_matches(sp, prefix) for prefix in s_rule["paths"]
            ):
                violations["sensitive", sp, dp, s_rule["label"]] = dict(
                    info, severity="warn", note=f"对敏感区域「{s_rule['label']}」的引用（{sp} -> {dp}）",
                )
    return violations


def _change_projection(
    before, delta, by_id, modules, submodules, removed_paths, old_modules, annotations,
) -> dict:
    """Keep only changed functions and the endpoints of added/removed static relations.

    The architecture omits deleted files and links. Work from both snapshots here so
    an old caller can still point at a deleted definition, with its original location.
    """
    old = {node["id"]: node for node in before.nodes}
    old_submodules = {}
    if removed_paths:
        groups = submodule_paths_map(before, annotations=annotations)
        old_submodules = {path: sid for sid, paths in groups.items() for path in paths}
    groups = {
        path: dict(moduleId=old_modules.get(path, "root"), submoduleId=old_submodules.get(path))
        for path in removed_paths
    }
    links = {}
    endpoints = set()
    for edge in delta["edges"]:
        # graph_delta has already matched occurrences by caller, target and kind.
        # A line offset alone marks a matched occurrence modified, not added.
        change = edge["change"]
        if change not in {"added", "removed"}:
            continue
        source, target, kind = edge["source"], edge["target"], edge["kind"]
        sp, dp = by_id[source]["path"], by_id[target]["path"]
        if sp == dp and kind == "export":
            continue  # The extractor marks declarations as exported, not called.
        key = (source, target, kind, change)
        if key not in links:
            links[key] = dict(
                source=source, target=target, kind=kind, change=change, line=edge["line"],
                sourcePath=sp, targetPath=dp, count=0,
            )
        links[key]["count"] += 1
        endpoints.update((source, target))

    nodes = []
    for node in delta["nodes"]:
        sid, path = node["id"], node["path"]
        change = node["change"]
        # Changes to line numbers do not mean that every subsequent function changed.
        if change == "modified" and node.get("fingerprint") == old[sid].get("fingerprint"):
            change = "unchanged"
        if sid not in endpoints and (change == "unchanged" or node["kind"] not in _CALLABLE_KINDS):
            continue
        fields = {k: node[k] for k in ("id", "path", "name", "qualifiedName", "kind", "startLine", "endLine")}
        group = groups.get(path) or dict(moduleId=modules.get(path, "root"), submoduleId=submodules.get(path))
        nodes.append(dict(fields, **group, change=change))
    return {
        "available": True, "nodes": nodes, "edges": list(links.values()),
        "removedFiles": [dict(path=p, **group, change="removed") for p, group in groups.items()],
        "risks": [],
    }


def _unwired(snapshot):
    """Static clue only. An exported symbol may have callers outside the repository."""
    called = {edge["target"] for edge in snapshot.edges if edge["kind"] in _CALL_EDGES}
    return {
        node["id"] for node in snapshot.nodes
        if node["kind"] in _CALLABLE_KINDS and node["exported"]
        and "entrypoint" not in node and node["id"] not in called
    }


def _scoped_risks(before, after, boundaries, old_modules, by_id, risks, changed_files, change_map):
    """Return repository clues and the subset introduced by this comparison separately."""
    current = list(boundaries.values())
    introduced = change_map["risks"]
    compare = change_map["available"]
    if compare and boundaries:
        old_pairs = set()
        for edge in before.edges:
            sp, dp = by_id[edge["source"]]["path"], by_id[edge["target"]]["path"]
            if sp != dp:
                old_pairs.add((sp, dp))
        prior = _boundary_violations(before.rules, old_pairs, old_modules)
        introduced.extend(row for key, row in boundaries.items() if key not in prior)

    prior_unwired = _unwired(before) if compare else set()
    for sid in sorted(_unwired(after)):
        node = by_id[sid]
        row = dict(
            kind="orphan", severity="warn", source="static", path=node["path"], symbolId=sid,
            note=f"导出符号 {node['name']} 未找到仓库内的静态调用方",
        )
        current.append(row)
        if compare and sid not in prior_unwired:
            introduced.append(row)
    if compare:
        changed_ids = {n["id"] for n in change_map["nodes"] if n["change"] != "unchanged"}
        for row in risks:
            kind, sid = row["kind"], row.get("symbolId")
            if kind == "effect" or (kind == "bypass" and sid in changed_ids):
                introduced.append(row)
            elif kind == "ai_risk" and not row["stale"] and row["path"] in changed_files:
                if not sid or (sid in changed_ids and by_id[sid]["path"] == row["path"]):
                    introduced.append(row)
    return current


def _synthesize_static_flows(
    changed_paths: list[str],
    symbols_by_path: dict[str, list[dict]],
    sym_by_id: dict[str, dict],
    call_out: dict[str, list[str]],
    call_in: dict[str, list[str]],
    path_to_mod: dict[str, str],
    path_to_sub: dict[str, str],
) -> list[dict]:
    """Build up to 3 concise, verified call-chain flows through changed code when no AI flow exists."""
    if not changed_paths:
        return []

    changed_syms = [
        sym for path in changed_paths for sym in symbols_by_path.get(path, ())
        if sym["kind"] in _CALLABLE_KINDS and sym.get("change", "unchanged") != "unchanged"
    ]
    if not changed_syms:
        changed_syms = [
            sym for path in changed_paths for sym in symbols_by_path.get(path, ())
            if sym["kind"] in _CALLABLE_KINDS
        ]

    changed_sym_ids = {s["id"] for s in changed_syms}
    if not changed_sym_ids:
        # Pure module-level / config / non-callable changes: single compact grouped flow.
        steps = []
        for path in changed_paths[:6]:
            steps.append({
                "path": path,
                "moduleId": path_to_mod.get(path, "root"),
                "submoduleId": path_to_sub.get(path),
                "label": Path(path).name,
                "changeNote": "文件内容改动",
                "change": "modified",
                "verifiedLink": "semantic",
            })
        return [{
            "id": "static-flow-1",
            "title": "改动文件脉络",
            "trigger": f"共 {len(changed_paths)} 个文件变更",
            "source": "static",
            "steps": steps,
        }]

    # Rank candidate roots: changed symbols with no changed callers (or entrypoints).
    roots = [
        s for s in changed_syms
        if not any(caller in changed_sym_ids for caller in call_in.get(s["id"], ()))
    ] or list(changed_syms)
    roots.sort(key=lambda s: (
        0 if s.get("entrypoint") else 1,
        -sum(1 for nxt in call_out.get(s["id"], ()) if nxt in changed_sym_ids),
        -len(call_out.get(s["id"], ())),
        s["path"],
        s["startLine"],
    ))

    flows: list[dict] = []
    visited_global: set[str] = set()

    for root in roots:
        if len(flows) >= 3:
            break
        if root["id"] in visited_global:
            continue
        chain: list[dict] = []
        # Optionally prepend 1 upstream entrypoint/caller for context.
        upstream = [sym_by_id[c] for c in call_in.get(root["id"], ()) if c in sym_by_id and c != root["id"]]
        upstream.sort(key=lambda s: (0 if s.get("entrypoint") else 1, s["path"], s["startLine"]))
        if upstream and upstream[0]["kind"] in _CALLABLE_KINDS:
            chain.append(upstream[0])

        cur = root
        seen_local = {s["id"] for s in chain}
        while cur is not None and len(chain) < 5:
            if cur["id"] not in seen_local:
                chain.append(cur)
                seen_local.add(cur["id"])
                visited_global.add(cur["id"])
            outs = [sym_by_id[t] for t in call_out.get(cur["id"], ()) if t in sym_by_id and t not in seen_local]
            outs.sort(key=lambda s: (
                0 if s["id"] in changed_sym_ids else 1,
                0 if s["path"] != cur["path"] else 1,
                -len(s.get("effects", ())),
                s["path"],
                s["startLine"],
            ))
            nxt = next((s for s in outs if s["id"] in changed_sym_ids), None)
            if nxt is None and outs and len(chain) < 4:
                # Include 1 downstream sink for clear outcome context.
                chain.append(outs[0])
                seen_local.add(outs[0]["id"])
                break
            cur = nxt

        if not chain:
            continue
        steps = []
        for idx, sym in enumerate(chain):
            ep = sym.get("entrypoint")
            tag = f"{ep['kind'].upper()} {ep['name']}" if ep else (sym.get("qualifiedName") or sym["name"])
            change_kind = sym.get("change", "unchanged")
            note = (
                "新增符号" if change_kind == "added"
                else "逻辑改动" if change_kind == "modified"
                else ("上游入口" if idx == 0 else "下游落点")
            )
            step_doc = _clean_doc_line(sym.get("doc") or "", 96)
            step_row = {
                "path": sym["path"],
                "symbolId": sym["id"],
                "symbolName": sym["name"],
                "moduleId": path_to_mod.get(sym["path"], "root"),
                "submoduleId": path_to_sub.get(sym["path"]),
                "label": tag,
                "changeNote": note,
                "change": change_kind,
                "verifiedLink": "direct" if idx > 0 else "start",
            }
            if step_doc and step_doc != tag:
                step_row["summary"] = step_doc
            steps.append(step_row)
        head_sym = chain[0]
        flows.append({
            "id": f"static-flow-{len(flows) + 1}",
            "title": f"{head_sym['name']} 变更链路",
            "trigger": f"起点：{head_sym['path']}#{head_sym['name']}",
            "source": "static",
            "steps": steps,
        })

    return flows


def build_graph(
    before,
    after,
    *,
    annotations=None,
    turn_bundle=None,
    run_id=None,
    legacy_before=None,
    legacy_relation_baselines: dict[str, str] | None = None,
    verified_legacy_keys: set[str] | None = None,
    observed_legacy_baselines: dict[str, str] | None = None,
    comparison_available: bool | None = None,
) -> dict:
    """Build 4D->3D->2D->1D architecture graph + orthogonal impact + hybrid change flows."""
    delta = graph_delta(before, after, run_id=run_id)
    code_graph = delta["codeGraph"]
    nodes = code_graph["nodes"]
    edges = code_graph["edges"]
    raw_files = code_graph["files"]
    # A first scan without a Git revision may use the current snapshot or an
    # empty placeholder. The host can identify a verified empty baseline explicitly.
    if comparison_available is None:
        comparison_available = before is not after and bool(before.files or turn_bundle)
    change_map = dict(available=comparison_available, nodes=[], edges=[], removedFiles=[], risks=[])

    file_change: dict[str, str] = {}
    file_fp: dict[str, str] = dict(after.files)
    removed_code_paths: list[str] = []
    for row in raw_files:
        file_change[row["path"]] = row["change"]
        if row["change"] == "removed":
            if Path(row["path"]).suffix.casefold() in _CODE_SUFFIXES:
                removed_code_paths.append(row["path"])
        else:
            file_fp.setdefault(row["path"], row["fingerprint"])

    before_effects_by_id = {n["id"]: set(n.get("effects", ())) for n in before.nodes}
    sym_by_id: dict[str, dict] = {}
    symbols_by_path: dict[str, list[dict]] = defaultdict(list)
    module_doc_by_path: dict[str, str] = {}
    for sym in nodes:
        sym_by_id[sym["id"]] = sym
        if sym.get("change") == "removed":
            continue
        symbols_by_path[sym["path"]].append(sym)
        if sym["kind"] == "module" and sym.get("doc"):
            cleaned_mod_doc = _clean_doc_line(sym["doc"], 180)
            if cleaned_mod_doc:
                module_doc_by_path[sym["path"]] = cleaned_mod_doc

    live_paths = _live_code_paths(file_fp, symbols_by_path, file_change)
    live_set = set(live_paths)

    if not live_paths and not removed_code_paths:
        return {
            "version": ATLAS_GRAPH_VERSION,
            "scope": delta["scope"],
            "overview": {
                "mode": "2d",
                "summary": "当前范围暂无可解析的源码文件。",
                "impact": {
                    "scale": "local",
                    "label": _SCALE_LABELS["local"],
                    "changedFileCount": 0,
                    "changedModuleCount": 0,
                    "addedModules": [],
                    "retiredModules": [],
                    "bypassCallerCount": 0,
                    "orphanCount": 0,
                    "boundaryViolationCount": 0,
                    "newEffectCount": 0,
                },
                "turn": None,
                "layers": [],
                "modules": [],
                "relations": [],
                "submodules": [],
                "submoduleRelations": [],
                "files": [],
                "fileEdges": [],
                "changeFlows": [],
                "changeMap": change_map,
                "architectureRisks": [],
                "risks": [],
                "stats": {"fileCount": 0, "changedFileCount": 0, "moduleCount": 0, "changedModuleCount": 0},
            },
            "symbols": {
                "nodes": [],
                "internalEdges": [],
                "externalEdges": [],
                "blastRadius": [],
                "unresolvedCount": len(code_graph["unresolved"]),
            },
        }

    # Build file-to-file edges, intra-file 1D edges, external symbol edges, and call graphs.
    sym_in: Counter[str] = Counter()
    sym_out: Counter[str] = Counter()
    sym_non_export_in: Counter[str] = Counter()
    call_out: dict[str, list[str]] = defaultdict(list)
    call_in: dict[str, list[str]] = defaultdict(list)
    pair_edges: dict[tuple[str, str], dict] = {}
    file_in_deg: Counter[str] = Counter()
    file_out_deg: Counter[str] = Counter()
    internal_edges: list[dict] = []
    external_edges: list[dict] = []
    seen_internal: set[tuple[str, str]] = set()
    seen_external: set[tuple[str, str]] = set()

    for edge in edges:
        if edge.get("change") == "removed":
            continue
        sym_out[edge["source"]] += 1
        sym_in[edge["target"]] += 1
        if edge["kind"] != "export":
            sym_non_export_in[edge["target"]] += 1
        src = sym_by_id.get(edge["source"])
        dst = sym_by_id.get(edge["target"])
        if not src or not dst:
            continue
        sp, dp = src["path"], dst["path"]
        is_call = edge["kind"] in _CALL_EDGES
        if is_call and sp in live_set and dp in live_set:
            if edge["target"] not in call_out[edge["source"]]:
                call_out[edge["source"]].append(edge["target"])
            if edge["source"] not in call_in[edge["target"]]:
                call_in[edge["target"]].append(edge["source"])
        if sp == dp:
            if is_call and sp in live_set and src["id"] != dst["id"]:
                ek = (src["id"], dst["id"])
                if ek not in seen_internal:
                    seen_internal.add(ek)
                    internal_edges.append({
                        "path": sp,
                        "source": src["id"],
                        "target": dst["id"],
                        "kind": edge["kind"],
                        "line": edge["line"],
                        "change": edge.get("change", "unchanged"),
                    })
            continue
        if sp not in live_set or dp not in live_set:
            continue
        if is_call:
            ek = (src["id"], dst["id"])
            if ek not in seen_external:
                seen_external.add(ek)
                external_edges.append({
                    "source": src["id"],
                    "target": dst["id"],
                    "sourcePath": sp,
                    "targetPath": dp,
                    "sourceName": src["name"],
                    "targetName": dst["name"],
                    "kind": edge["kind"],
                    "line": edge["line"],
                    "change": edge.get("change", "unchanged"),
                })
        rec = pair_edges.get((sp, dp))
        if rec is None:
            rec = {
                "from": sp, "to": dp, "calls": 0, "imports": 0, "added": 0,
                "toNames": [], "toSeen": set(), "fromSymbols": [], "fromSeen": set(),
                "samples": [],
            }
            pair_edges[(sp, dp)] = rec
        if is_call:
            rec["calls"] += 1
            if dst["name"] != "<module>" and dst["name"] not in rec["toSeen"]:
                rec["toSeen"].add(dst["name"])
                rec["toNames"].append(dst["name"])
            if src["id"] not in rec["fromSeen"]:
                rec["fromSeen"].add(src["id"])
                rec["fromSymbols"].append(src["id"])
            if len(rec["samples"]) < 4 and src["name"] != "<module>" and dst["name"] != "<module>":
                sample = f"{src['name']} -> {dst['name']}"
                if sample not in rec["samples"]:
                    rec["samples"].append(sample)
        else:
            rec["imports"] += 1
        if edge.get("change") == "added":
            rec["added"] += 1

    for sp, dp in pair_edges:
        file_out_deg[sp] += 1
        file_in_deg[dp] += 1

    # 4D discovery on live paths + detect retired 4D modules from `before`.
    mode, module_items = discover_4d_modules(live_paths, after.rules)
    live_mod_ids = {mid for mid, _, _ in module_items}
    before_nodes_by_path: dict[str, list[dict]] = defaultdict(list)
    for n in before.nodes:
        before_nodes_by_path[n["path"]].append(n)
    before_live = _live_code_paths(before.files, before_nodes_by_path, {})
    _, before_modules = discover_4d_modules(before_live, before.rules)
    before_mod_ids = {mid for mid, _, _ in before_modules}

    retired_modules = [
        (mid, dname, sorted(p for p in paths if p in set(removed_code_paths)))
        for mid, dname, paths in before_modules
        if mid not in live_mod_ids and any(p in set(removed_code_paths) for p in paths)
    ]
    added_module_ids = sorted(live_mod_ids - before_mod_ids) if before_live else []
    retired_module_ids = sorted(mid for mid, _, _ in retired_modules)

    path_to_mod = {path: mid for mid, _, paths in module_items for path in paths}

    # Annotations lookup.
    ann_files = (annotations or {}).get("files") or {}
    ann_modules = (annotations or {}).get("modules") or {}
    ann_submodules = (annotations or {}).get("submodules") or {}
    ann_relations = (annotations or {}).get("relations") or {}
    ann_symbols = (annotations or {}).get("symbols") or {}

    # Pre-index structural boundaries once so 4D/3D staleness ignores internal body-only edits.
    struct_index = StructuralIndex(after)

    # 3D submodule discovery per 4D module (pure-code + AI overlay).
    submodules_raw: list[dict] = []
    sub_by_module: dict[str, list[dict]] = defaultdict(list)
    path_to_sub: dict[str, str] = {}
    hub_paths: set[str] = set()
    for mid, _, paths in module_items:
        ai_subs = ann_submodules.get(mid)
        if ai_subs:
            enriched_ai = []
            for item in ai_subs:
                live_sub_paths = [p for p in item["paths"] if p in file_fp]
                stale = fingerprint_stale(
                    item["fingerprint"],
                    struct_index.fingerprint(live_sub_paths),
                    legacy_fp=module_fingerprint(live_sub_paths, file_fp),
                    saved_path_fps=item.get("pathFps"),
                    current_path_fps=struct_index.path_boundary_map(live_sub_paths) if item.get("pathFps") else None,
                )
                enriched_ai.append({**item, "stale": stale})
            subs = discover_3d_submodules(mid, paths, pair_edges, ai_submodules=enriched_ai)
        else:
            subs = discover_3d_submodules(mid, paths, pair_edges)
        for sub in subs:
            submodules_raw.append(sub)
            sub_by_module[mid].append(sub)
            for p in sub["paths"]:
                path_to_sub[p] = sub["id"]
                if sub.get("isHub"):
                    hub_paths.add(p)

    # Inter-4D module edges & intra-4D 3D submodule edges.
    # Embedded test scripts inside a production module (e.g. desktop/.../test_*.py) should not
    # fabricate production 4D dependencies onto another production module.
    mod_is_peripheral = {mid: is_peripheral_group(mid, paths) for mid, _, paths in module_items}
    mod_edges: dict[tuple[str, str], dict] = {}
    mod_internal: Counter[str] = Counter()
    sub_edges: dict[tuple[str, str, str], dict] = {}
    sub_ext_in: dict[str, dict[str, dict]] = defaultdict(dict)
    sub_ext_out: dict[str, dict[str, dict]] = defaultdict(dict)

    for (sp, dp), rec in pair_edges.items():
        sm, dm = path_to_mod.get(sp), path_to_mod.get(dp)
        if not sm or not dm:
            continue
        weight = rec["calls"] * 3 + rec["imports"]
        if sm == dm:
            mod_internal[sm] += weight
            ss, ds = path_to_sub.get(sp), path_to_sub.get(dp)
            if ss and ds and ss != ds:
                se = sub_edges.setdefault(
                    (sm, ss, ds), {"calls": 0, "imports": 0, "weight": 0, "added": 0, "samples": []},
                )
                se["calls"] += rec["calls"]
                se["imports"] += rec["imports"]
                se["weight"] += weight
                se["added"] += rec["added"]
                for sample in rec["samples"]:
                    if len(se["samples"]) < 4 and sample not in se["samples"]:
                        se["samples"].append(sample)
            continue
        if is_test_path(sp) and not mod_is_peripheral.get(sm) and not mod_is_peripheral.get(dm):
            continue
        entry = mod_edges.setdefault(
            (sm, dm),
            {"calls": 0, "imports": 0, "weight": 0, "added": 0, "samples": [], "subBreakdown": {}},
        )
        entry["calls"] += rec["calls"]
        entry["imports"] += rec["imports"]
        entry["weight"] += weight
        entry["added"] += rec["added"]
        for sample in rec["samples"]:
            if len(entry["samples"]) < 4 and sample not in entry["samples"]:
                entry["samples"].append(sample)
        ss, ds = path_to_sub.get(sp), path_to_sub.get(dp)
        if ss or ds:
            sb = entry["subBreakdown"].setdefault(
                (ss or "", ds or ""),
                {"fromSub": ss, "toSub": ds, "calls": 0, "imports": 0, "weight": 0, "samples": []},
            )
            sb["calls"] += rec["calls"]
            sb["imports"] += rec["imports"]
            sb["weight"] += weight
            for sample in rec["samples"]:
                if len(sb["samples"]) < 2 and sample not in sb["samples"]:
                    sb["samples"].append(sample)
        if ss:
            ext = sub_ext_out[ss].setdefault(
                dm, {"moduleId": dm, "calls": 0, "imports": 0, "weight": 0, "samples": [], "otherSubs": set()},
            )
            ext["calls"] += rec["calls"]
            ext["imports"] += rec["imports"]
            ext["weight"] += weight
            if ds:
                ext["otherSubs"].add(ds)
            for sample in rec["samples"]:
                if len(ext["samples"]) < 3 and sample not in ext["samples"]:
                    ext["samples"].append(sample)
        if ds:
            ext = sub_ext_in[ds].setdefault(
                sm, {"moduleId": sm, "calls": 0, "imports": 0, "weight": 0, "samples": [], "otherSubs": set()},
            )
            ext["calls"] += rec["calls"]
            ext["imports"] += rec["imports"]
            ext["weight"] += weight
            if ss:
                ext["otherSubs"].add(ss)
            for sample in rec["samples"]:
                if len(ext["samples"]) < 3 and sample not in ext["samples"]:
                    ext["samples"].append(sample)

    # Explicit cross-language runtime protocol edges declared via relation annotations (never falsify AST counts).
    protocol_pairs: list[tuple[str, str]] = []
    for rel_key in sorted(ann_relations):
        if "->" not in rel_key:
            continue
        sm, dm = (part.strip() for part in rel_key.split("->", 1))
        if sm in live_mod_ids and dm in live_mod_ids and sm != dm and (sm, dm) not in mod_edges:
            protocol_pairs.append((sm, dm))

    # Classify 4D modules into 1..3 non-empty neutral layers (+ peripheral tests/scratch band).
    layers: list[dict] = []
    mod_layer: dict[str, str] = {}
    is_test_mod: dict[str, bool] = {}
    if mode != "2d":
        all_test = {mid: bool(paths) and all(is_test_path(p) for p in paths) for mid, _, paths in module_items}
        for mid, _, paths in module_items:
            test_ratio = sum(1 for p in paths if is_test_path(p)) / max(1, len(paths))
            non_test_callers = sum(
                rec["weight"] for (sm, dm), rec in mod_edges.items()
                if dm == mid and not all_test.get(sm, False)
            )
            is_peripheral_dir = mid.startswith(".") or mid.casefold() in _PERIPHERAL_MOD_NAMES or is_peripheral_group(mid, paths)
            is_test_mod[mid] = (test_ratio >= 0.6 or is_peripheral_dir) and non_test_callers == 0

        mod_in: Counter[str] = Counter()
        mod_out: Counter[str] = Counter()
        for (sm, dm), rec in mod_edges.items():
            if not is_test_mod.get(sm):
                mod_out[sm] += rec["weight"]
                mod_in[dm] += rec["weight"]
        for sm, dm in protocol_pairs:
            if not is_test_mod.get(sm):
                mod_out[sm] += 1
                mod_in[dm] += 1

        prod_mods = [item for item in module_items if not is_test_mod[item[0]]]
        test_mods = [item for item in module_items if is_test_mod[item[0]]]

        entry_ids: set[str] = set()
        core_ids: set[str] = set()
        support_ids: set[str] = set()

        if len(prod_mods) <= 2:
            core_ids = {item[0] for item in prod_mods}
        else:
            for mid, _, paths in prod_mods:
                in_w, out_w = mod_in[mid], mod_out[mid]
                has_entry = (
                    any(_UI_PATH_RE.search(p) for p in paths)
                    or any("entrypoint" in sym and sym["entrypoint"]["kind"] in {"http", "cli", "ui", "mcp"}
                           for p in paths for sym in symbols_by_path.get(p, ()))
                    or any(_ENTRY_STEM_RE.match(Path(p).stem) for p in paths)
                )
                if (has_entry and out_w > 0 and out_w >= in_w * 1.5) or (in_w == 0 and out_w > 0):
                    entry_ids.add(mid)
            remaining = [item for item in prod_mods if item[0] not in entry_ids]
            if not remaining:
                remaining = list(prod_mods)
                entry_ids.clear()
            ranked = sorted(
                remaining,
                key=lambda item: (
                    -(mod_in[item[0]] * 2.0 + min(mod_in[item[0]], mod_out[item[0]]) * 2.0
                      + mod_internal[item[0]] * 0.25 + math.log1p(len(item[2]))),
                    item[0],
                ),
            )
            core_count = max(1, min(4, math.ceil(len(ranked) * 0.5)))
            core_ids = {item[0] for item in ranked[:core_count]}
            support_ids = {item[0] for item in ranked[core_count:]}

        rank = 0
        if entry_ids:
            layers.append({"id": "layer:entry", "title": "入口与交互", "emphasis": "standard", "rank": rank})
            for mid in entry_ids:
                mod_layer[mid] = "layer:entry"
            rank += 1
        if core_ids:
            layers.append({"id": "layer:core", "title": "核心主干", "emphasis": "primary", "rank": rank})
            for mid in core_ids:
                mod_layer[mid] = "layer:core"
            rank += 1
        if support_ids:
            layers.append({"id": "layer:support", "title": "支撑与扩展", "emphasis": "standard", "rank": rank})
            for mid in support_ids:
                mod_layer[mid] = "layer:support"
            rank += 1
        if test_mods:
            layers.append({"id": "layer:tests", "title": "测试与验证", "emphasis": "peripheral", "rank": rank})
            for mid, _, _ in test_mods:
                mod_layer[mid] = "layer:tests"
        if retired_modules:
            if not any(l["id"] == "layer:support" for l in layers):
                layers.append({"id": "layer:support", "title": "支撑与扩展", "emphasis": "standard", "rank": rank})
            for mid, _, _ in retired_modules:
                mod_layer[mid] = "layer:support"

    # Build 4D module rows (with capabilities & fingerprints for relation staleness).
    layer_ranks = {layer["id"]: layer["rank"] for layer in layers}
    ordered_modules = sorted(
        module_items,
        key=lambda item: (layer_ranks.get(mod_layer.get(item[0], ""), 9), -len(item[2]), item[0]),
    )
    mod_fp_map: dict[str, str] = {}
    mod_legacy_fp_map: dict[str, str] = {}
    modules_out = []
    changed_modules = 0
    for mid, display_name, paths in ordered_modules:
        mod_fp = struct_index.fingerprint(paths)
        legacy_mod_fp = module_fingerprint(paths, file_fp)
        mod_fp_map[mid] = mod_fp
        mod_legacy_fp_map[mid] = legacy_mod_fp
        changed_count = sum(1 for p in paths if file_change.get(p, "unchanged") != "unchanged")
        mod_change = "added" if mid in added_module_ids else _change_aggregate(file_change.get(p, "unchanged") for p in paths)
        if changed_count or mod_change != "unchanged":
            changed_modules += 1

        ai_rec = ann_modules.get(mid)
        config_desc = _clean_doc_line(module_description(after.rules, mid) or "", 180)
        scope_dir = _common_scope(paths)
        manifest_desc = "" if (ai_rec or config_desc) else _manifest_doc(after.project_root, scope_dir, mid)
        doc_desc = "" if (ai_rec or config_desc or manifest_desc) else _module_doc(
            paths, module_doc_by_path, file_in_deg, file_out_deg, allow_core_fallback=True,
        )
        detail = None
        stale = False
        custom_name = None
        capabilities: list[str] = []
        if ai_rec:
            summary = ai_rec["summary"]
            detail = ai_rec.get("detail")
            custom_name = ai_rec.get("name")
            capabilities = list(ai_rec.get("capabilities") or [])
            source = "ai"
            stale = fingerprint_stale(
                ai_rec["fingerprint"],
                mod_fp,
                legacy_fp=legacy_mod_fp,
                saved_path_fps=ai_rec.get("pathFps"),
                current_path_fps=struct_index.path_boundary_map(paths) if ai_rec.get("pathFps") else None,
            )
        elif config_desc:
            summary = config_desc
            source = "config"
        elif manifest_desc:
            summary = manifest_desc
            source = "doc"
        elif doc_desc:
            summary = doc_desc
            source = "doc"
        else:
            summary = ""
            source = "facts"

        subs = sub_by_module.get(mid, [])
        if not capabilities:
            if subs:
                named = [s["name"] for s in subs if not s["isHub"] and not s["isTest"] and s["name"] not in {"其他/独立文件", "独立模块"}]
                capabilities = (named or [s["name"] for s in subs if not s["isHub"] and not s["isTest"]])[:4]
            else:
                capabilities = _module_facts(paths, file_in_deg, symbols_by_path)[:4]

        auto_summary = _auto_module_summary(mid, paths, symbols_by_path, capabilities, mod_edges, is_test_mod)
        row = {
            "id": mid,
            "layerId": mod_layer.get(mid, "layer:flat"),
            "name": custom_name or display_name,
            "rawName": display_name,
            "scope": scope_dir,
            "summary": summary,
            "autoSummary": auto_summary,
            "capabilities": capabilities,
            "annotationSource": source,
            "stale": stale,
            "facts": _module_facts(paths, file_in_deg, symbols_by_path),
            "change": mod_change,
            "fileCount": len(paths),
            "changedCount": changed_count,
            "hasSubmodules": bool(subs),
            "submoduleCount": len(subs),
            "paths": paths,
        }
        if detail:
            row["detail"] = detail
        modules_out.append(row)

    for mid, display_name, r_paths in retired_modules:
        changed_modules += 1
        modules_out.append({
            "id": mid,
            "layerId": mod_layer.get(mid, "layer:support"),
            "name": display_name,
            "rawName": display_name,
            "scope": _common_scope(r_paths),
            "summary": "本次已退役/移除板块",
            "capabilities": [Path(p).name for p in r_paths[:3]],
            "annotationSource": "facts",
            "stale": False,
            "facts": [Path(p).name for p in r_paths[:3]],
            "change": "removed",
            "fileCount": len(r_paths),
            "changedCount": len(r_paths),
            "hasSubmodules": False,
            "submoduleCount": 0,
            "paths": r_paths,
        })

    # Build 3D submodule output rows.
    sub_fp_map: dict[str, str] = {}
    sub_legacy_fp_map: dict[str, str] = {}
    submodules_out = []
    for sub in submodules_raw:
        sfp = struct_index.fingerprint(sub["paths"])
        sub_fp_map[sub["id"]] = sfp
        sub_legacy_fp_map[sub["id"]] = module_fingerprint(sub["paths"], file_fp)
        c_cnt = sum(1 for p in sub["paths"] if file_change.get(p, "unchanged") != "unchanged")
        s_change = _change_aggregate(file_change.get(p, "unchanged") for p in sub["paths"])
        s_doc = sub["summary"] or _module_doc(sub["paths"], module_doc_by_path, file_in_deg, file_out_deg, allow_core_fallback=True)
        summary = s_doc
        source = sub["annotationSource"] if sub["summary"] else ("doc" if s_doc else "facts")
        s_facts = _module_facts(sub["paths"], file_in_deg, symbols_by_path)[:3]
        ext_in_rows = [
            {
                "moduleId": ext["moduleId"],
                "calls": ext["calls"],
                "imports": ext["imports"],
                "weight": ext["weight"],
                "samples": ext["samples"],
                "otherSubmodules": sorted(ext["otherSubs"])[:4],
            }
            for ext in sorted(sub_ext_in[sub["id"]].values(), key=lambda item: (-item["weight"], item["moduleId"]))[:6]
        ]
        ext_out_rows = [
            {
                "moduleId": ext["moduleId"],
                "calls": ext["calls"],
                "imports": ext["imports"],
                "weight": ext["weight"],
                "samples": ext["samples"],
                "otherSubmodules": sorted(ext["otherSubs"])[:4],
            }
            for ext in sorted(sub_ext_out[sub["id"]].values(), key=lambda item: (-item["weight"], item["moduleId"]))[:6]
        ]
        submodules_out.append({
            "id": sub["id"],
            "moduleId": sub["moduleId"],
            "name": sub["name"],
            "summary": summary,
            "autoSummary": _auto_sub_summary(sub, s_facts, ext_in_rows, ext_out_rows),
            "annotationSource": source,
            "stale": sub["stale"],
            "isHub": sub["isHub"],
            "isTest": sub["isTest"],
            "change": s_change,
            "fileCount": len(sub["paths"]),
            "changedCount": c_cnt,
            "paths": sub["paths"],
            "newPaths": sub["newPaths"],
            "facts": s_facts,
            "externalIn": ext_in_rows,
            "externalOut": ext_out_rows,
        })

    mod_paths_lookup = {m["id"]: m["paths"] for m in modules_out}
    mod_fresh_lookup = {m["id"]: (m["annotationSource"] == "ai" and not m["stale"]) for m in modules_out}
    sub_paths_lookup = {s["id"]: s["paths"] for s in submodules_out}
    sub_fresh_lookup = {s["id"]: (s["annotationSource"] == "ai" and not s["stale"]) for s in submodules_out}
    before_struct_index = (
        StructuralIndex(before)
        if ann_relations and before is not after and getattr(before, "revision", None) != getattr(after, "revision", None)
        else None
    )
    before_mod_paths_lookup = module_paths_map(before) if before_struct_index is not None else None
    before_sub_paths_lookup = submodule_paths_map(before) if before_struct_index is not None else None
    legacy_before_struct_index = legacy_before_mod_paths_lookup = legacy_before_sub_paths_lookup = None
    if ann_relations and legacy_before is not None:
        if legacy_before.revision == after.revision:
            legacy_before_struct_index = struct_index
            legacy_before_mod_paths_lookup, legacy_before_sub_paths_lookup = mod_paths_lookup, sub_paths_lookup
        elif legacy_before is before:
            legacy_before_struct_index = before_struct_index
            legacy_before_mod_paths_lookup = before_mod_paths_lookup
            legacy_before_sub_paths_lookup = before_sub_paths_lookup
        else:
            legacy_before_struct_index = StructuralIndex(legacy_before)
            legacy_before_mod_paths_lookup = module_paths_map(legacy_before)
            legacy_before_sub_paths_lookup = submodule_paths_map(legacy_before, annotations=annotations)
    sym_fp_live = {
        s["id"]: symbol_fingerprint(s, file_fp)
        for s in nodes
        if s.get("change") != "removed" and s["path"] in file_fp
    } if ann_relations else {}

    def _relation_note(
        src_id: str,
        dst_id: str,
        fp_lookup: dict[str, str],
        legacy_lookup: dict[str, str] | None = None,
        paths_lookup: dict[str, list[str]] | None = None,
        fresh_lookup: dict[str, bool] | None = None,
        before_paths_lookup: dict[str, list[str]] | None = None,
        legacy_before_paths_lookup: dict[str, list[str]] | None = None,
    ) -> tuple[str, bool]:
        rec = ann_relations.get(f"{src_id}->{dst_id}")
        if not rec:
            return "", False
        boundary_fp = None
        boundary_changed = False
        if paths_lookup and src_id in paths_lookup and dst_id in paths_lookup:
            src_paths = paths_lookup[src_id]
            dst_paths = paths_lookup[dst_id]
            boundary_fp = struct_index.relation_boundary_fingerprint(src_paths, dst_paths)
            if not rec["fingerprint"].startswith("rel:"):
                # 旧标注只记了两端的结构。必须匹配当时的结构，才能用那一版调用关系纠正误记。
                legacy_key = f"{src_id}->{dst_id}\0{rec['fingerprint']}"
                pinned_bfp = (legacy_relation_baselines or {}).get(legacy_key)

                def matching_boundary(index, paths):
                    if index is None or not paths:
                        return None
                    src, dst = paths.get(src_id), paths.get(dst_id)
                    if not src or not dst:
                        return None
                    if relation_fingerprint(index.fingerprint(src), index.fingerprint(dst)) != rec["fingerprint"]:
                        return None
                    return index.relation_boundary_fingerprint(src, dst)

                if legacy_before_struct_index is not None and legacy_key not in (verified_legacy_keys or ()):
                    historical = matching_boundary(legacy_before_struct_index, legacy_before_paths_lookup)
                    if historical:
                        pinned_bfp = historical
                        if observed_legacy_baselines is not None:
                            observed_legacy_baselines[legacy_key] = historical
                # 本次差异的起点只能用于本次比较，不一定是写下白话的版本。
                reference = pinned_bfp or matching_boundary(before_struct_index, before_paths_lookup)
                boundary_changed = bool(reference and reference != boundary_fp)
                # 已核对的调用边和目标签名比文件字节更精确。注释改动可以
                # 让文件说明过期，但不能推翻一条仍有相同调用依据的关系。
                if not reference:
                    dst_set = set(dst_paths)
                    for sp in src_paths:
                        for dp, src_sym, dst_sym, _ in struct_index.cross_edges_by_src.get(sp, ()):
                            if dp not in dst_set:
                                continue
                            f_src = ann_files.get(sp)
                            f_dst = ann_files.get(dp)
                            if (f_src and f_src["fingerprint"] != file_fp.get(sp)) or (
                                f_dst and f_dst["fingerprint"] != file_fp.get(dp)
                            ):
                                boundary_changed = True
                                break
                            s_src = ann_symbols.get(src_sym)
                            s_dst = ann_symbols.get(dst_sym)
                            if (s_src and s_src["fingerprint"] != sym_fp_live.get(src_sym) and s_src["fingerprint"] != file_fp.get(sp)) or (
                                s_dst and s_dst["fingerprint"] != sym_fp_live.get(dst_sym) and s_dst["fingerprint"] != file_fp.get(dp)
                            ):
                                boundary_changed = True
                                break
                        if boundary_changed:
                            break
        endpoints_fresh = bool(fresh_lookup and fresh_lookup.get(src_id) and fresh_lookup.get(dst_id))
        stale = relation_stale(
            rec["fingerprint"],
            fp_lookup.get(src_id),
            fp_lookup.get(dst_id),
            legacy_src_fp=legacy_lookup.get(src_id) if legacy_lookup else None,
            legacy_dst_fp=legacy_lookup.get(dst_id) if legacy_lookup else None,
            boundary_fp=boundary_fp,
            boundary_changed=boundary_changed,
            endpoints_fresh=endpoints_fresh,
        )
        return rec["summary"], stale

    # 4D relations (mark top 3 outgoing per module + added as primary backbone).
    by_src: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for (sm, dm), rec in mod_edges.items():
        by_src[sm].append((dm, rec))
    primary_pairs: set[tuple[str, str]] = set()
    kept_pairs: set[tuple[str, str]] = set()
    for sm, out_list in by_src.items():
        out_list.sort(key=lambda item: (-item[1]["weight"], item[0]))
        for idx, (dm, _) in enumerate(out_list[:5]):
            kept_pairs.add((sm, dm))
            if idx < 3:
                primary_pairs.add((sm, dm))
    for (sm, dm), rec in mod_edges.items():
        if rec["added"] > 0:
            kept_pairs.add((sm, dm))
            primary_pairs.add((sm, dm))

    relations_out = []
    for sm, dm in sorted(kept_pairs):
        rec = mod_edges[(sm, dm)]
        label, label_stale = _relation_note(
            sm, dm, mod_fp_map, mod_legacy_fp_map, mod_paths_lookup, mod_fresh_lookup,
            before_mod_paths_lookup, legacy_before_mod_paths_lookup,
        )
        breakdown = sorted(
            rec["subBreakdown"].values(),
            key=lambda item: (-item["weight"], item["fromSub"] or "", item["toSub"] or ""),
        )[:10]
        relations_out.append({
            "from": sm,
            "to": dm,
            "label": label,
            "labelStale": label_stale,
            "calls": rec["calls"],
            "imports": rec["imports"],
            "weight": max(1, rec["weight"]),
            "primary": (sm, dm) in primary_pairs,
            "protocol": False,
            "samples": rec["samples"],
            "subBreakdown": breakdown,
            "change": "added" if rec["added"] == (rec["calls"] + rec["imports"])
                      else ("modified" if rec["added"] > 0 else "unchanged"),
        })
    for sm, dm in protocol_pairs:
        label, label_stale = _relation_note(
            sm, dm, mod_fp_map, mod_legacy_fp_map, mod_paths_lookup, mod_fresh_lookup,
            before_mod_paths_lookup, legacy_before_mod_paths_lookup,
        )
        relations_out.append({
            "from": sm,
            "to": dm,
            "label": label,
            "labelStale": label_stale,
            "calls": 0,
            "imports": 0,
            "weight": 1,
            "primary": True,
            "protocol": True,
            "samples": [],
            "subBreakdown": [],
            "change": "unchanged",
        })

    # 3D submodule relations (intra-module).
    sub_relations_out = []
    for (mid, ss, ds), rec in sorted(sub_edges.items()):
        label, label_stale = _relation_note(
            ss, ds, sub_fp_map, sub_legacy_fp_map, sub_paths_lookup, sub_fresh_lookup,
            before_sub_paths_lookup, legacy_before_sub_paths_lookup,
        )
        sub_relations_out.append({
            "moduleId": mid,
            "from": ss,
            "to": ds,
            "label": label,
            "labelStale": label_stale,
            "calls": rec["calls"],
            "imports": rec["imports"],
            "weight": max(1, rec["weight"]),
            "samples": rec["samples"],
            "change": "added" if rec["added"] == (rec["calls"] + rec["imports"])
                      else ("modified" if rec["added"] > 0 else "unchanged"),
        })

    # 2D file rows & file edges.
    files_out = []
    changed_files: list[str] = []
    for path in live_paths:
        change = file_change.get(path, "unchanged")
        if change != "unchanged":
            changed_files.append(path)
        syms = symbols_by_path.get(path, [])
        facts, entrypoints, effects = _file_facts(syms)
        ai_rec = ann_files.get(path)
        doc_desc = module_doc_by_path.get(path, "")
        detail = None
        stale = False
        if ai_rec:
            summary = ai_rec["summary"]
            detail = ai_rec.get("detail")
            source = "ai"
            stale = ai_rec["fingerprint"] != file_fp.get(path)
        elif doc_desc:
            summary = doc_desc
            source = "doc"
        else:
            summary = ""
            source = "facts"

        parent = str(Path(path).parent).replace("\\", "/")
        row = {
            "path": path,
            "moduleId": path_to_mod[path],
            "submoduleId": path_to_sub.get(path),
            "dir": "." if parent == "." else parent,
            "summary": summary,
            "autoSummary": _auto_file_summary(syms, facts, entrypoints, effects, file_in_deg[path], file_out_deg[path]),
            "annotationSource": source,
            "stale": stale,
            "facts": facts,
            "change": change,
            "inCount": file_in_deg[path],
            "outCount": file_out_deg[path],
            "isHub": path in hub_paths,
        }
        if detail:
            row["detail"] = detail
        if entrypoints:
            row["entrypoints"] = entrypoints
        if effects:
            row["effects"] = effects
        files_out.append(row)

    file_edges_out = []
    for _, rec in sorted(pair_edges.items()):
        label, label_stale = _relation_note(rec["from"], rec["to"], file_fp)
        file_edges_out.append({
            "from": rec["from"],
            "to": rec["to"],
            "label": label,
            "labelStale": label_stale,
            "calls": rec["calls"],
            "imports": rec["imports"],
            "added": rec["added"],
            "toNames": rec["toNames"][:3],
            "fromSymbols": rec["fromSymbols"][:12],
            "samples": rec["samples"],
        })

    # Attach verified function-level (1D) relation labels using per-symbol fingerprints (with legacy file fallback).
    sym_fp_map = {
        s["id"]: symbol_fingerprint(s, file_fp)
        for s in nodes
        if s.get("change") != "removed" and s["path"] in file_fp
    }
    sym_legacy_fp_map = {
        s["id"]: file_fp[s["path"]]
        for s in nodes
        if s.get("change") != "removed" and s["path"] in file_fp
    }
    for ie in internal_edges:
        label, label_stale = _relation_note(ie["source"], ie["target"], sym_fp_map, sym_legacy_fp_map)
        if label:
            ie["label"] = label
            ie["labelStale"] = label_stale
    for ee in external_edges:
        label, label_stale = _relation_note(ee["source"], ee["target"], sym_fp_map, sym_legacy_fp_map)
        if label:
            ee["label"] = label
            ee["labelStale"] = label_stale

    # 1D symbol index (live + removed symbols on changed files).
    orphan_set = set(code_graph["orphanSymbols"])
    symbols_out = []
    for path in live_paths:
        syms = symbols_by_path.get(path, [])
        inner = [s for s in syms if s["kind"] not in {"module", "file"}]
        has_callables = any(s["kind"] in {"function", "method", "class", "component"} for s in inner)
        if has_callables:
            filtered = [
                s for s in inner
                if not (
                    s["kind"] == "variable"
                    and sym_non_export_in[s["id"]] == 0
                    and sym_out[s["id"]] == 0
                    and not s.get("entrypoint")
                    and not s.get("effects")
                    and not s.get("doc")
                    and s["id"] not in ann_symbols
                    and not (len(s["name"]) >= 2 and s["name"].isupper())
                )
            ]
            chosen = filtered or inner
        else:
            chosen = inner or syms
        for sym in sorted(chosen, key=lambda s: (s["startLine"], s["id"])):
            ai_sym = ann_symbols.get(sym["id"])
            cleaned_sym_doc = _clean_doc_line(sym.get("doc") or "", 180)
            if ai_sym:
                sym_summary = ai_sym["summary"]
                sym_source = "ai"
                sym_stale = fingerprint_stale(
                    ai_sym["fingerprint"],
                    sym_fp_map.get(sym["id"], ""),
                    legacy_fp=sym_legacy_fp_map.get(sym["id"]),
                )
                sym_detail = ai_sym.get("detail")
            elif cleaned_sym_doc:
                sym_summary = cleaned_sym_doc
                sym_source = "doc"
                sym_stale = False
                sym_detail = None
            else:
                sym_summary = ""
                sym_source = "facts"
                sym_stale = False
                sym_detail = None
            item = {
                "id": sym["id"],
                "path": sym["path"],
                "moduleId": path_to_mod.get(sym["path"], "root"),
                "submoduleId": path_to_sub.get(sym["path"]),
                "name": sym["name"],
                "qualifiedName": sym["qualifiedName"],
                "kind": sym["kind"],
                "startLine": sym["startLine"],
                "endLine": sym["endLine"],
                "exported": bool(sym.get("exported")),
                "change": sym.get("change", "unchanged"),
                "inCount": sym_in[sym["id"]],
                "outCount": sym_out[sym["id"]],
                "orphan": sym["id"] in orphan_set,
                "summary": sym_summary,
                "annotationSource": sym_source,
                "stale": sym_stale,
            }
            if sym_detail:
                item["detail"] = sym_detail
            if sym.get("signature"):
                item["signature"] = sym["signature"]
            if cleaned_sym_doc:
                item["doc"] = cleaned_sym_doc
            if sym.get("entrypoint"):
                item["entrypoint"] = sym["entrypoint"]
            if sym.get("effects"):
                item["effects"] = sym["effects"]
            symbols_out.append(item)

    # Compute factual static risks (bypass callers, orphans, boundary violations, new sensitive effects).
    changed_file_set = set(changed_files) | set(removed_code_paths)
    risks: list[dict] = []
    bypass_caller_ids: set[str] = set()
    cross_module_bypass = False

    for sym in nodes:
        if sym.get("change") != "modified" or sym["kind"] not in _CALLABLE_KINDS:
            continue
        callers = []
        for cid in call_in.get(sym["id"], ()):
            c_node = sym_by_id.get(cid)
            if not c_node or c_node["path"] in changed_file_set or c_node["path"] == sym["path"]:
                continue
            callers.append({
                "id": c_node["id"],
                "path": c_node["path"],
                "name": c_node["name"],
                "moduleId": path_to_mod.get(c_node["path"], "root"),
            })
            bypass_caller_ids.add(c_node["id"])
            if path_to_mod.get(c_node["path"]) != path_to_mod.get(sym["path"]):
                cross_module_bypass = True
        if callers:
            sample_names = "、".join(c["name"] for c in callers[:3])
            more = f" 等 {len(callers)} 处" if len(callers) > 3 else ""
            risks.append({
                "kind": "bypass",
                "severity": "high" if len(callers) >= 4 else "warn",
                "path": sym["path"],
                "symbolId": sym["id"],
                "source": "static",
                "note": f"修改了 {sym['name']}，但未修改的旁路调用方（{sample_names}{more}）也在依赖它",
                "callers": callers[:8],
            })

    for oid in code_graph["orphanSymbols"][:12]:
        sym = sym_by_id.get(oid)
        if sym:
            risks.append({
                "kind": "orphan",
                "severity": "warn",
                "path": sym["path"],
                "symbolId": sym["id"],
                "source": "static",
                "note": f"新增导出符号 {sym['name']} 目前没有静态调用方接通",
            })

    new_effect_count = 0
    for sym in nodes:
        if sym.get("change") not in {"added", "modified"}:
            continue
        added_eff = sorted((set(sym.get("effects", ())) & _SENSITIVE_EFFECTS) - before_effects_by_id.get(sym["id"], set()))
        if added_eff:
            new_effect_count += len(added_eff)
            risks.append({
                "kind": "effect",
                "severity": "warn",
                "path": sym["path"],
                "symbolId": sym["id"],
                "source": "static",
                "note": f"{sym['name']} 新增敏感副作用：{', '.join(added_eff)}",
            })

    boundaries = _boundary_violations(after.rules, pair_edges, path_to_mod)
    # Keep the impact summary and existing flow annotations on their original rules.
    boundary_viols = [
        dict(row, note="新增" + row["note"]) for row in boundaries.values()
        if pair_edges[row["path"], row["targetPath"]]["added"]
    ][:16]
    risks.extend(boundary_viols)

    # Merge AI turn risks & flows (if a recorded turn/batch bundle is active).
    turn_meta = None
    ai_flows: list[dict] = []
    if turn_bundle:
        turn_meta = {
            "scopeId": turn_bundle.get("scopeId"),
            "title": turn_bundle.get("title", ""),
            "topicTitle": turn_bundle.get("topicTitle", ""),
            "kind": turn_bundle.get("kind", "behavior"),
            "summary": turn_bundle.get("summary", ""),
            "beforeAfter": turn_bundle.get("beforeAfter"),
            "turnCount": turn_bundle.get("turnCount", 1),
        }
        # Original ledger times are UTC. A topic spans records, not task runtime.
        for key in ("createdAt", "firstAt", "latestAt"):
            if turn_bundle.get(key):
                turn_meta[key] = turn_bundle[key]
        recorded_fps = turn_bundle.get("headFiles") or {}
        for r_item in turn_bundle.get("risks") or ():
            r_path = r_item["path"]
            stale = bool(recorded_fps and file_fp.get(r_path) != recorded_fps.get(r_path))
            risks.append({
                "kind": "ai_risk",
                "severity": r_item.get("severity", "warn"),
                "path": r_path,
                "symbolId": r_item.get("symbolId"),
                "source": "ai",
                "stale": stale,
                "note": r_item["note"],
            })

        for flow in turn_bundle.get("flows") or ():
            steps_out = []
            prev_sym = None
            prev_path = None
            for idx, step in enumerate(flow.get("steps") or ()):
                sp = step["path"]
                sid = step.get("symbolId")
                s_node = sym_by_id.get(sid) if sid else None
                link_state = "start"
                if idx > 0:
                    if prev_sym and sid and sid in call_out.get(prev_sym, ()):
                        link_state = "direct"
                    elif prev_path and (prev_path, sp) in pair_edges:
                        link_state = "indirect"
                    else:
                        link_state = "semantic"
                steps_out.append({
                    "path": sp,
                    "symbolId": sid,
                    "symbolName": s_node["name"] if s_node else Path(sp).name,
                    "moduleId": path_to_mod.get(sp, "root"),
                    "submoduleId": path_to_sub.get(sp),
                    "label": step["label"],
                    "changeNote": step.get("changeNote", ""),
                    "change": s_node.get("change", file_change.get(sp, "unchanged")) if s_node else file_change.get(sp, "unchanged"),
                    "verifiedLink": link_state,
                })
                prev_sym, prev_path = sid, sp
            if steps_out:
                ai_flows.append({
                    "id": flow["id"],
                    "title": flow["title"],
                    "trigger": flow.get("trigger", ""),
                    "source": "ai",
                    "steps": steps_out,
                })

    old_modules = {path: mid for mid, _, paths in before_modules for path in paths}
    if comparison_available:
        change_map = _change_projection(
            before, code_graph, sym_by_id, path_to_mod, path_to_sub, removed_code_paths, old_modules, annotations,
        )
    architecture_risks = _scoped_risks(
        before, after, boundaries, old_modules, sym_by_id, risks, changed_file_set, change_map,
    )
    change_flows = ai_flows or _synthesize_static_flows(
        changed_files, symbols_by_path, sym_by_id, call_out, call_in, path_to_mod, path_to_sub,
    )

    # Attach matching risks directly to each flow step for inline visualization.
    risks_by_sym: dict[str, list[dict]] = defaultdict(list)
    risks_by_path: dict[str, list[dict]] = defaultdict(list)
    for r in risks:
        if r.get("symbolId"):
            risks_by_sym[r["symbolId"]].append(r)
        risks_by_path[r["path"]].append(r)

    for flow in change_flows:
        for step in flow["steps"]:
            sid = step.get("symbolId")
            matched = risks_by_sym.get(sid, []) if sid else risks_by_path.get(step["path"], [])
            step["riskCount"] = len(matched)
            step["highRisk"] = any(r.get("severity") == "high" for r in matched)

    # Orthogonal Host-Measured Impact Scale: local (版内变更) / cross_module (多板块变更) / architectural (架构变更).
    changed_4d_ids = sorted({path_to_mod[p] for p in changed_files if p in path_to_mod} | set(retired_module_ids))
    hub_touched = any(p in hub_paths for p in changed_files)
    if (
        added_module_ids
        or retired_module_ids
        or boundary_viols
        or len(changed_4d_ids) >= 4
        or len(bypass_caller_ids) >= 6
        or (hub_touched and len(changed_4d_ids) >= 2)
    ):
        scale = "architectural"
    elif len(changed_4d_ids) >= 2 or cross_module_bypass:
        scale = "cross_module"
    else:
        scale = "local"

    impact = {
        "scale": scale,
        "label": _SCALE_LABELS[scale],
        "changedFileCount": len(changed_files) + len(removed_code_paths),
        "changedModuleCount": len(changed_4d_ids),
        "changedModules": changed_4d_ids,
        "addedModules": added_module_ids,
        "retiredModules": retired_module_ids,
        "bypassCallerCount": len(bypass_caller_ids),
        "orphanCount": len(code_graph["orphanSymbols"]),
        "boundaryViolationCount": len(boundary_viols),
        "newEffectCount": new_effect_count,
    }

    # Measure AI semantic annotation coverage so Agents and UI know what still needs deep Chinese explanations.
    prod_mod_rows = [m for m in modules_out if m["change"] != "removed" and m["layerId"] != "layer:tests"]
    ai_mods = [m for m in prod_mod_rows if m["annotationSource"] == "ai" and not m["stale"]]
    unannotated_mods = [m["id"] for m in prod_mod_rows if m["annotationSource"] != "ai" or m["stale"]][:12]
    prod_mod_id_set = {m["id"] for m in prod_mod_rows}
    prod_rel_rows = [r for r in relations_out if r["from"] in prod_mod_id_set and r["to"] in prod_mod_id_set]
    ai_rels = [r for r in prod_rel_rows if r.get("label") and not r.get("labelStale")]
    unannotated_rels = [f"{r['from']}->{r['to']}" for r in prod_rel_rows if not r.get("label") or r.get("labelStale")][:12]
    annotation_coverage = {
        "modulesAnnotated": len(ai_mods),
        "modulesTotal": len(prod_mod_rows),
        "relationsAnnotated": len(ai_rels),
        "relationsTotal": len(prod_rel_rows),
        "unannotatedModules": unannotated_mods,
        "unannotatedRelations": unannotated_rels,
    }

    summary = (
        f"{len(live_paths)} 文件（单层平铺）"
        if mode == "2d"
        else f"{len(layers)} 层 · {len(modules_out)} 大板块 · {len(live_paths)} 文件"
    )
    return {
        "version": ATLAS_GRAPH_VERSION,
        "scope": delta["scope"],
        "overview": {
            "mode": mode,
            "summary": summary,
            "impact": impact,
            "turn": turn_meta,
            "annotationCoverage": annotation_coverage,
            "layers": layers,
            "modules": modules_out,
            "relations": relations_out,
            "submodules": submodules_out,
            "submoduleRelations": sub_relations_out,
            "files": files_out,
            "fileEdges": file_edges_out,
            "changeFlows": change_flows,
            "changeMap": change_map,
            "architectureRisks": architecture_risks,
            "risks": risks,
            "stats": {
                "fileCount": len(live_paths),
                "changedFileCount": len(changed_files) + len(removed_code_paths),
                "moduleCount": len(modules_out),
                "changedModuleCount": changed_modules,
            },
        },
        "symbols": {
            "nodes": symbols_out,
            "internalEdges": internal_edges,
            "externalEdges": external_edges,
            "blastRadius": code_graph["blastRadius"],
            "unresolvedCount": len(code_graph["unresolved"]),
        },
    }


_PLAN_LAYER_MAP = {
    "all": "all",
    "functional": "functional",
    "4d": "functional",
    "structural": "structural",
    "3d": "structural",
    "code": "code",
    "2d": "code",
    "function": "function",
    "1d": "function",
}


def _status_for_node(row: dict) -> str:
    if row.get("annotationSource") == "ai":
        return "stale" if row.get("stale") else "fresh"
    return "missing"


def _status_for_edge(row: dict) -> str:
    if row.get("label"):
        return "stale" if row.get("labelStale") else "fresh"
    return "missing"


def _progress_of(rows: list[dict]) -> dict:
    total = len(rows)
    fresh = sum(1 for r in rows if r["status"] == "fresh")
    stale = sum(1 for r in rows if r["status"] == "stale")
    return {
        "annotated": fresh,
        "total": total,
        "remaining": total - fresh,
        "stale": stale,
    }


def _slice_plan(rows: list[dict], *, only_missing: bool, offset: int, limit: int) -> dict:
    progress = _progress_of(rows)
    filtered = [r for r in rows if r["status"] != "fresh"] if only_missing else rows
    page = filtered[offset : offset + limit]
    next_offset = offset + len(page) if (offset + len(page)) < len(filtered) else None
    return {
        "progress": progress,
        "items": page,
        "hasMore": next_offset is not None,
        "nextOffset": next_offset,
    }


def build_annotation_plan(
    graph: dict,
    *,
    layer: str = "all",
    module_id: str | None = None,
    include_tests: bool = True,
    symbol_scope: str = "core",
    only_missing: bool = True,
    offset: int = 0,
    limit: int = 120,
) -> dict:
    """Build a compact, resumable 4-layer annotation checklist directly from a built Atlas graph."""
    norm_layer = _PLAN_LAYER_MAP.get(str(layer or "all").lower(), "all")
    norm_sym_scope = "all" if str(symbol_scope or "core").lower() == "all" else "core"
    offset = max(0, int(offset))
    limit = max(1, min(300, int(limit)))

    overview = graph.get("overview") or {}
    symbols_sec = graph.get("symbols") or {}

    peripheral_layers = {
        row["id"] for row in overview.get("layers", ())
        if row.get("emphasis") == "peripheral"
    }
    test_mod_ids = {
        row["id"] for row in overview.get("modules", ())
        if row.get("layerId") in peripheral_layers
    }

    live_modules = [
        m for m in overview.get("modules", ())
        if m.get("change") != "removed" and (include_tests or m["id"] not in test_mod_ids)
    ]
    if module_id is not None:
        scoped_modules = [m for m in live_modules if m["id"] == module_id]
        if not scoped_modules:
            known = [m["id"] for m in live_modules]
            raise ValueError(f"Unknown moduleId {module_id!r}. Available modules: {', '.join(known[:20])}")
    else:
        scoped_modules = live_modules
    allowed_mod_ids = {m["id"] for m in scoped_modules}

    # 1. Functional Layer (4D): modules + cross-module relations.
    mod_rows = [
        {
            "target": m["id"],
            "name": m["name"],
            "scope": m.get("scope", ""),
            "isTest": m["id"] in test_mod_ids,
            "fileCount": m.get("fileCount", 0),
            "hasSubmodules": bool(m.get("hasSubmodules")),
            "status": _status_for_node(m),
        }
        for m in sorted(
            scoped_modules,
            key=lambda m: (m["id"] in test_mod_ids, -m.get("fileCount", 0), m["id"]),
        )
    ]
    rel4_rows = []
    for rel in sorted(
        overview.get("relations", ()),
        key=lambda r: (not r.get("primary", False), -(r.get("weight", 0)), r["from"], r["to"]),
    ):
        if module_id is None:
            if rel["from"] not in allowed_mod_ids or rel["to"] not in allowed_mod_ids:
                continue
        else:
            if rel["from"] != module_id and rel["to"] != module_id:
                continue
        rel4_rows.append({
            "target": f"{rel['from']}->{rel['to']}",
            "primary": bool(rel.get("primary")),
            "protocol": bool(rel.get("protocol")),
            "calls": rel.get("calls", 0),
            "imports": rel.get("imports", 0),
            "samples": list(rel.get("samples", ()))[:2],
            "status": _status_for_edge(rel),
        })

    # 2. Structural Layer (3D): submodules + intra-module submodule relations.
    sub_rows = [
        {
            "target": s["id"],
            "moduleId": s["moduleId"],
            "name": s["name"],
            "fileCount": s.get("fileCount", 0),
            "isHub": bool(s.get("isHub")),
            "isTest": bool(s.get("isTest")),
            "samplePaths": list(s.get("paths", ()))[:6],
            "status": _status_for_node(s),
        }
        for s in sorted(
            (row for row in overview.get("submodules", ()) if row["moduleId"] in allowed_mod_ids),
            key=lambda s: (s["moduleId"], bool(s.get("isTest")), -s.get("fileCount", 0), s["id"]),
        )
    ]
    rel3_rows = [
        {
            "target": f"{r['from']}->{r['to']}",
            "moduleId": r["moduleId"],
            "calls": r.get("calls", 0),
            "imports": r.get("imports", 0),
            "samples": list(r.get("samples", ()))[:2],
            "status": _status_for_edge(r),
        }
        for r in sorted(
            (row for row in overview.get("submoduleRelations", ()) if row["moduleId"] in allowed_mod_ids),
            key=lambda r: (r["moduleId"], -r.get("weight", 0), r["from"], r["to"]),
        )
    ]

    # 3. Code Layer (2D): files + top core intra-container file relations (up to 10 per container).
    scoped_files = sorted(
        (f for f in overview.get("files", ()) if f.get("moduleId") in allowed_mod_ids),
        key=lambda f: (
            f.get("moduleId", "") in test_mod_ids,
            f.get("change", "unchanged") == "unchanged",
            -(f.get("inCount", 0) + f.get("outCount", 0)),
            f["path"],
        ),
    )
    file_by_path = {f["path"]: f for f in scoped_files}
    allowed_paths = set(file_by_path)
    file_rows = [
        {
            "target": f["path"],
            "moduleId": f.get("moduleId", "root"),
            "submoduleId": f.get("submoduleId"),
            "inCount": f.get("inCount", 0),
            "outCount": f.get("outCount", 0),
            "status": _status_for_node(f),
        }
        for f in scoped_files
    ]

    edges_by_container: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for fe in overview.get("fileEdges", ()):
        sf = file_by_path.get(fe["from"])
        df = file_by_path.get(fe["to"])
        if sf is None or df is None:
            continue
        if sf.get("moduleId") == df.get("moduleId") and sf.get("submoduleId") == df.get("submoduleId"):
            edges_by_container[(sf.get("moduleId", "root"), sf.get("submoduleId") or "")].append(fe)

    rel2_rows = []
    for container_key in sorted(edges_by_container):
        ranked = sorted(
            edges_by_container[container_key],
            key=lambda e: (-(e.get("calls", 0) * 3 + e.get("imports", 0)), e["from"], e["to"]),
        )[:10]
        for fe in ranked:
            rel2_rows.append({
                "target": f"{fe['from']}->{fe['to']}",
                "moduleId": container_key[0],
                "calls": fe.get("calls", 0),
                "imports": fe.get("imports", 0),
                "samples": list(fe.get("samples", ()))[:2],
                "status": _status_for_edge(fe),
            })

    # 4. Function Layer (1D): core (exported / externally-referenced / entrypoint / changed) or all symbols + core call relations.
    ext_edges_all = symbols_sec.get("externalEdges", ())
    int_edges_all = symbols_sec.get("internalEdges", ())
    ext_touch: set[str] = set()
    for ee in ext_edges_all:
        ext_touch.add(ee["source"])
        ext_touch.add(ee["target"])

    syms_by_file: dict[str, list[dict]] = defaultdict(list)
    for sym in symbols_sec.get("nodes", ()):
        if sym["path"] in allowed_paths and sym.get("change") != "removed" and sym.get("kind") not in {"module", "file"}:
            syms_by_file[sym["path"]].append(sym)

    selected_syms: list[dict] = []
    for f in scoped_files:
        file_syms = syms_by_file.get(f["path"], [])
        if not file_syms:
            continue
        if norm_sym_scope == "all":
            picked = file_syms
        else:
            picked = []
            for sym in file_syms:
                if sym.get("kind") == "variable":
                    is_core = (
                        sym["id"] in ext_touch
                        or bool(sym.get("effects"))
                        or (bool(sym.get("exported")) and len(sym.get("name", "")) >= 2 and sym["name"].isupper())
                    )
                else:
                    is_core = (
                        bool(sym.get("exported"))
                        or sym["id"] in ext_touch
                        or bool(sym.get("entrypoint"))
                        or bool(sym.get("effects"))
                        or sym.get("change") == "modified"
                    )
                if is_core:
                    picked.append(sym)
            if not picked:
                # Standalone script/file with no explicit exports: keep up to 4 top-level non-private callables/classes.
                picked = [
                    sym for sym in file_syms
                    if sym.get("kind") in {"function", "class", "component", "method"}
                    and not str(sym.get("name", "")).startswith("_")
                ][:4]
        selected_syms.extend(picked)

    selected_sym_ids = {s["id"] for s in selected_syms}
    sym_rows = [
        {
            "target": s["id"],
            "path": s["path"],
            "moduleId": s.get("moduleId") or file_by_path[s["path"]].get("moduleId", "root"),
            "kind": s.get("kind", "function"),
            "exported": bool(s.get("exported")),
            "inCount": s.get("inCount", 0),
            "outCount": s.get("outCount", 0),
            "status": _status_for_node(s),
        }
        for s in selected_syms
    ]

    # Core 1D call relations: deduplicated cross-file calls involving core symbols (cap 8/file) + core intra-file calls (cap 4/file).
    seen_sym_rel: set[tuple[str, str]] = set()
    ext_per_file: Counter[str] = Counter()
    int_per_file: Counter[str] = Counter()
    rel1_rows = []
    for ee in sorted(
        ext_edges_all,
        key=lambda e: (e["source"].endswith("#<module>"), e["sourcePath"], e.get("line", 0), e["target"]),
    ):
        src_in = ee["sourcePath"] in allowed_paths
        dst_in = ee["targetPath"] in allowed_paths
        if module_id is None and not (src_in and dst_in):
            continue
        if module_id is not None and not (src_in or dst_in):
            continue
        if norm_sym_scope == "core" and ee["source"] not in selected_sym_ids and ee["target"] not in selected_sym_ids:
            continue
        pair = (ee["source"], ee["target"])
        if pair in seen_sym_rel:
            continue
        anchor_path = ee["sourcePath"] if src_in else ee["targetPath"]
        if ext_per_file[anchor_path] >= 8:
            continue
        seen_sym_rel.add(pair)
        ext_per_file[anchor_path] += 1
        rel1_rows.append({
            "target": f"{ee['source']}->{ee['target']}",
            "scope": "external",
            "moduleId": file_by_path[anchor_path].get("moduleId", "root"),
            "line": ee.get("line"),
            "status": _status_for_edge(ee),
        })

    for ie in sorted(int_edges_all, key=lambda e: (e["path"], e.get("line", 0), e["source"], e["target"])):
        if ie["path"] not in allowed_paths:
            continue
        if norm_sym_scope == "core" and (ie["source"] not in selected_sym_ids or ie["target"] not in selected_sym_ids):
            continue
        pair = (ie["source"], ie["target"])
        if pair in seen_sym_rel or int_per_file[ie["path"]] >= 4:
            continue
        seen_sym_rel.add(pair)
        int_per_file[ie["path"]] += 1
        rel1_rows.append({
            "target": f"{ie['source']}->{ie['target']}",
            "scope": "internal",
            "moduleId": file_by_path[ie["path"]].get("moduleId", "root"),
            "line": ie.get("line"),
            "status": _status_for_edge(ie),
        })

    # Compact per-module work breakdown for parallel subagent partitioning on large repos.
    miss_files_by_mod: Counter[str] = Counter(r["moduleId"] for r in file_rows if r["status"] != "fresh")
    miss_syms_by_mod: Counter[str] = Counter(r["moduleId"] for r in sym_rows if r["status"] != "fresh")
    miss_rels_by_mod: Counter[str] = Counter(r["moduleId"] for r in (*rel3_rows, *rel2_rows, *rel1_rows) if r["status"] != "fresh")
    modules_summary = [
        {
            "moduleId": m["target"],
            "name": m["name"],
            "isTest": m["isTest"],
            "status": m["status"],
            "fileCount": m["fileCount"],
            "missingFiles": miss_files_by_mod[m["target"]],
            "missingSymbols": miss_syms_by_mod[m["target"]],
            "missingRelations": miss_rels_by_mod[m["target"]],
        }
        for m in mod_rows
    ]

    progress_all = {
        "functionalModules": _progress_of(mod_rows),
        "functionalRelations": _progress_of(rel4_rows),
        "structuralSubmodules": _progress_of(sub_rows),
        "structuralRelations": _progress_of(rel3_rows),
        "codeFiles": _progress_of(file_rows),
        "codeRelations": _progress_of(rel2_rows),
        "functionSymbols": _progress_of(sym_rows),
        "functionRelations": _progress_of(rel1_rows),
    }
    total_remaining = sum(p["remaining"] for p in progress_all.values())

    plan: dict = {
        "layer": norm_layer,
        "moduleId": module_id,
        "includeTests": bool(include_tests),
        "symbolScope": norm_sym_scope,
        "onlyMissing": bool(only_missing),
        "totalRemaining": total_remaining,
        "progress": progress_all,
        "modulesSummary": modules_summary,
    }
    if norm_layer in {"all", "functional"}:
        plan["functional"] = {
            "modules": _slice_plan(mod_rows, only_missing=only_missing, offset=offset, limit=limit),
            "relations": _slice_plan(rel4_rows, only_missing=only_missing, offset=offset, limit=limit),
        }
    if norm_layer in {"all", "structural"}:
        plan["structural"] = {
            "submodules": _slice_plan(sub_rows, only_missing=only_missing, offset=offset, limit=limit),
            "relations": _slice_plan(rel3_rows, only_missing=only_missing, offset=offset, limit=limit),
        }
    if norm_layer in {"all", "code"}:
        plan["code"] = {
            "files": _slice_plan(file_rows, only_missing=only_missing, offset=offset, limit=limit),
            "relations": _slice_plan(rel2_rows, only_missing=only_missing, offset=offset, limit=limit),
        }
    if norm_layer in {"all", "function"}:
        plan["function"] = {
            "symbols": _slice_plan(sym_rows, only_missing=only_missing, offset=offset, limit=limit),
            "relations": _slice_plan(rel1_rows, only_missing=only_missing, offset=offset, limit=limit),
        }
    return plan
