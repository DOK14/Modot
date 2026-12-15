"""The Modot view of the local Atlas shared project library."""

from collections import defaultdict, OrderedDict
from concurrent.futures import Future
from threading import Lock
import json
import os

from . import native_atlas_preview, project_workroom, projects, workbench as W

from atlas_core.shared_projects import SharedProjects


_overview_pages = OrderedDict()
_symbol_pages = OrderedDict()
_indexes = OrderedDict()
_inflight = {}
_pages_lock = Lock()
_MAX_OVERVIEW_CACHE = 6
_MAX_SYMBOL_CACHE = 2


# project 是共享缓存里的条目，path 对应原检出。由用户确认打开时才进入 Modot 项目注册和会话资料绑定。
# sv 由工作间路由传入，复用现行会话创建和范围设置。
def _open(project, sv):
    if not project["available"]:
        raise W.Problem("resource_moved", "原检出目录已移动，当前只能预览保存的图谱。", 409)
    root = os.path.normcase(project["path"])
    owner = projects.open_folder(project["path"], True)
    threads = W.registry()["threads"].values()
    candidates = sorted(
        (row for row in threads if row.get("projectless") and row.get("projectId") == owner["id"]
         and not any(row.get(key) for key in ("archived", "readonlyEvidence", "subtaskOf", "scheduledRun", "deletionPending"))),
        key=lambda row: row.get("created", 0), reverse=True,
    )
    for row in candidates:
        context = project_workroom.context(row["id"])
        match = next((item for item in context["roots"] if os.path.normcase(item["path"]) == root), None)
        if match:
            return {"conversationId": row["id"], "resourceId": match["resourceId"],
                    "scopeRevision": context["scopeRevision"], "path": match["path"]}

    status, thread = W.conversation_route("POST", ["conversations", "threads"], {},
                                         {"projectId": owner["id"], "title": project["name"]}, sv)
    if status != 200:
        raise W.Problem("atlas_open_project", "无法为共享项目打开工作间。", status)
    context = project_workroom.context(thread["id"])
    match = next((item for item in context["roots"] if os.path.normcase(item["path"]) == root), None)
    if not match:
        resource = next(item for item in owner["resources"].values() if os.path.normcase(item["path"]) == root)
        projects.set_scope(thread["id"], {"projectId": owner["id"], "resourceIds": [resource["id"]]}, sv)
        context = project_workroom.context(thread["id"])
        match = next((item for item in context["roots"] if os.path.normcase(item["path"]) == root), None)
    if not match:
        raise W.Problem("resource_denied", "共享检出目录无法在 Modot 中打开。", 403)
    return {"conversationId": thread["id"], "resourceId": match["resourceId"],
            "scopeRevision": context["scopeRevision"], "path": match["path"]}


def _cached(cache, key, limit, build):
    # 只让同一版本的相同冷读等待。构建和等待期间都不持有全局锁。
    with _pages_lock:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        pending = _inflight.get(key)
        if pending is None:
            future = _inflight[key] = Future()
    if pending is not None:
        return pending.result()
    try:
        result = build()
        with _pages_lock:
            cache[key] = result
            while len(cache) > limit:
                cache.popitem(last=False)
        future.set_result(result)
        return result
    except BaseException as error:
        future.set_exception(error)
        raise
    finally:
        with _pages_lock:
            del _inflight[key]


def _changed():
    return W.Problem("atlas_changed", "共享图谱已更新，请重新读取。", 409)


def _preview(store, project, section):
    package = (store.read_overview if section == "overview" else store.read)(project["id"])
    if not package or package["project"]["revision"] != project["revision"]:
        raise _changed()
    if section == "symbols":
        return native_atlas_preview._SymbolPages(package["graph"]["symbols"], native_atlas_preview._redact_and_dump_json)
    graph = dict(package["graph"])
    impact = graph["overview"].get("impact", {})
    changed = impact.get("changedFileCount", 0)
    has_git = bool(graph.get("hasGit"))
    graph.update(
        revision=project["revision"], projectName=project["name"], activeScope="working",
        hasGit=has_git, canCompareMaster=False,
        timeline=dict(activeScope="working", hasGit=has_git, canCompareMaster=False,
                      workingChangedCount=changed, hasUnrecorded=bool(changed),
                      latestTurnId=None, batches=[]),
    )
    return native_atlas_preview._redact_and_dump_json(graph)


class _SharedIndex:
    """保留检索文本和共享包内的偏移，不常驻整图，也不访问原检出目录。"""

    def __init__(self, store, project):
        records = store.indexed_rows(project)
        if records is None:
            raise _changed()
        self.nodes = defaultdict(list)
        self.internal = defaultdict(list)
        self.external = defaultdict(list)
        self.by_id = {}
        self.entries = []
        for name, item, span in records:
            if name == "overview":
                self.overview = native_atlas_preview._redact_graph(
                    {key: item.get(key, []) for key in ("modules", "submodules", "files")})
                self.paths = {file["path"] for file in self.overview["files"]}
            elif name == "nodes":
                node = native_atlas_preview._redact_graph(item)
                self.nodes[node["path"]].append(span)
                self.by_id[item["id"]] = span
                self.entries.append(native_atlas_preview._search_entry(node, span, shared_kind="symbol"))
            elif name == "internalEdges":
                self.internal[native_atlas_preview._redact_graph(item["path"])].append(span)
            elif name == "externalEdges":
                for path in {item["sourcePath"], item["targetPath"]}:
                    self.external[native_atlas_preview._redact_graph(path)].append(span)

    def read(self, store, project, args):
        with store.open_revision(project["id"], project["revision"]) as handle:
            if handle is None:
                raise _changed()
            base = handle.tell()

            def read_row(span):
                offset, size = span
                handle.seek(base + offset)
                return json.loads(handle.read(size))

            if args["section"] == "search":
                return native_atlas_preview._search_graph(
                    self.overview, self.entries, args["query"], args.get("filter", "all"),
                    lambda span: native_atlas_preview._redact_graph(read_row(span)), shared=True,
                )

            path = args["path"]
            if path not in self.paths:
                raise W.Problem("atlas_symbol", "此文件不属于所选图谱版本", 404)
            nodes = [read_row(span) for span in self.nodes.get(path, ())]
            internal = [read_row(span) for span in self.internal.get(path, ())]
            external = [read_row(span) for span in self.external.get(path, ())]
            peers = {edge[key] for edge in external for key in ("source", "target")}
            peers.difference_update(node["id"] for node in nodes)
            spans = sorted(self.by_id[peer] for peer in peers if peer in self.by_id)
            peer_nodes = [native_atlas_preview._peer(read_row(span)) for span in spans]
        return native_atlas_preview._redact_and_dump_json(dict(
            path=path, nodes=nodes, internalEdges=internal, externalEdges=external, peerNodes=peer_nodes))


def route(method, parts, query, body, sv, *, page_chars):
    store = SharedProjects()
    if not parts and method == "GET":
        return 200, {"projects": store.list_projects(), "cachePath": str(store.cache_root)}
    if parts == ["prune"] and method == "POST":
        if body.get("confirm") is not True:
            raise W.Problem("confirmation", "请确认后再清理失效的共享图谱记录。")
        return 200, store.prune_unavailable()
    if not parts or len(parts) > 2:
        raise W.Problem("not_found", "没有这个共享图谱接口。", 404)
    project = store.metadata(parts[0])
    if not project:
        raise W.Problem("not_found", "共享项目图谱不存在。", 404)
    if parts[1:] == ["open"] and method == "POST":
        if body.get("confirm") is not True:
            raise W.Problem("confirmation", "请选择要打开的共享检出目录。")
        return 200, _open(project, sv)
    if len(parts) == 1 and method == "GET":
        section = (query.get("section") or [None])[0]
        required = {"section", "revision"}
        if section == "search":
            args = native_atlas_preview._query_args(query)
            required.add("query")
            if (not required <= args.keys() <= required | {"filter"}
                    or args.get("filter", "all") not in {"all", "changed", "orphan"}):
                raise W.Problem("atlas_arguments", "图谱搜索参数无效。")
        elif section in {"overview", "symbols", "fileSymbols"}:
            if section == "fileSymbols":
                required.add("path")
            args, offset = native_atlas_preview._page_arguments(query, required)
        else:
            raise W.Problem("atlas_arguments", "请选择图谱总览、搜索或符号。")
        if project["revision"] != args["revision"]:
            raise _changed()
        key = (store.cache_root, project["id"], project["revision"])
        if section in {"fileSymbols", "search"}:
            index = _cached(_indexes, (*key, "index"), _MAX_SYMBOL_CACHE, lambda: _SharedIndex(store, project))
            if section == "search":
                return 200, index.read(store, project, args)
            content = _cached(_symbol_pages, (*key, section, args["path"]), _MAX_SYMBOL_CACHE,
                              lambda: index.read(store, project, args))
        else:
            cache, limit = ((_overview_pages, _MAX_OVERVIEW_CACHE) if section == "overview"
                            else (_symbol_pages, _MAX_SYMBOL_CACHE))
            content = _cached(cache, (*key, section), limit, lambda: _preview(store, project, section))
        return 200, native_atlas_preview._page(content, project["revision"], section, args, offset, page_chars)
    raise W.Problem("not_found", "没有这个共享图谱接口。", 404)
