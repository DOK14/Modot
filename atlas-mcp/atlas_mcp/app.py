"""Host-rendered MCP App serving the unified v0.3 Atlas viewer."""

from functools import lru_cache

from . import ServiceError
from .session import _PAGE_CHARS, _section_json


GRAPH_URI = "ui://modot-atlas/graph.html"
PICKER_URI = "ui://modot-atlas/picker.html"
HTML_MIME = "text/html;profile=mcp-app"
RESOURCE = {"uri": GRAPH_URI, "name": "Atlas 图谱", "mimeType": HTML_MIME}


class AtlasApp:
    def __init__(self, sessions, ui_root, host, *, codex_catalog=None, antigravity_catalog=None):
        self.sessions = sessions
        self.ui_root = ui_root
        self.host = host
        self.catalog = antigravity_catalog if host == "antigravity" else codex_catalog
        self.uses_picker = self.catalog is not None or (host == "antigravity" and sessions.worktree_mode)
        self.resources = {GRAPH_URI: dict(RESOURCE, uri=GRAPH_URI)}
        if self.uses_picker:
            self.resources[PICKER_URI] = dict(RESOURCE, uri=PICKER_URI)

    def read_resource(self, uri):
        css = (self.ui_root / "viewer.css").read_text(encoding="utf-8")
        viewer = (self.ui_root / "viewer.js").read_text(encoding="utf-8")
        bridge = (self.ui_root / "mcp-app.js").read_text(encoding="utf-8")
        entry = ""
        if uri == PICKER_URI:
            entry_name = "workspaces" if self.catalog is not None else "opened-worktrees"
            entry = f' data-atlas-entry="{entry_name}"'
        html = (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Atlas 图谱</title><style>' + css + '</style></head>'
            f'<body><div id="atlas-app-root"{entry}></div><script type="module">'
            + (viewer + "\n" + bridge).replace("</script", r"<\/script")
            + '</script></body></html>'
        )
        content = {"uri": uri, "mimeType": HTML_MIME, "text": html}
        if self.host == "codex":
            content["_meta"] = {"openai/ui": {
                "availableDisplayModes": ["inline", "fullscreen"],
                "preferredDisplayMode": "inline",
            }}
        return {"contents": [content]}

    def tool_metadata(self, name):
        if name in ("atlas_annotate", "atlas_record_turn"):
            return {}
        if name in ("atlas_pin_baseline", "atlas_annotation_plan"):
            # Visible to both model AND app UI!
            return {"ui": {"visibility": ["model", "app"]}}
        if name == "atlas_thread":
            return {
                "ui": {"resourceUri": GRAPH_URI, "visibility": ["app"]},
                "openai/ui": {"entrypoints": [{"type": "thread"}]},
            }
        if name == "atlas_home":
            target_uri = PICKER_URI if self.uses_picker else GRAPH_URI
            if self.host == "antigravity":
                return {
                    "ui": {"resourceUri": target_uri, "visibility": ["app"]},
                    "com.google.antigravity/ui": {
                        "entrypoints": [
                            {"type": "aux_pane", "title": "Atlas 图谱"},
                            {"type": "global", "title": "Atlas 图谱"},
                        ],
                    },
                }
            return {
                "ui": {"resourceUri": target_uri, "visibility": ["app"]},
                "openai/ui": {"entrypoints": [{"type": "global"}]},
            }
        if name == "atlas_show_graph":
            metadata = {"ui": {"resourceUri": GRAPH_URI}}
            if self.host == "antigravity" and not self.sessions.worktree_mode:
                metadata["com.google.antigravity/ui"] = {
                    "entrypoints": [
                        {"type": "aux_pane", "title": "Atlas 图谱"},
                        {"type": "global", "title": "Atlas 图谱"},
                    ],
                }
            elif self.host == "codex":
                metadata["openai/ui"] = {"preferredModelDisplayMode": "inline"}
            return metadata
        return {"ui": {"visibility": ["app"]}}

    @lru_cache(maxsize=4)
    def _shared_view(self, project_id, revision):
        saved = self.sessions.shared_projects.read(project_id)
        if saved is None:
            raise ServiceError("这个共享图谱已不在缓存中。")
        if saved["project"]["revision"] != revision:
            raise ServiceError("共享图谱已经更新，请重新打开。")
        return saved["graph"], {}

    def _read_shared_page(self, arguments):
        project_id, revision = arguments["projectId"], arguments["revision"]
        section, offset, path = arguments["section"], arguments["offset"], arguments.get("path")
        if (section == "fileSymbols") != (path is not None):
            raise ServiceError("只有单文件符号分页需要指定文件路径。")
        graph, sections = self._shared_view(project_id, revision)
        key = (section, path)
        if key not in sections:
            value = (self.sessions._file_symbols_slice(graph, sections, revision, path)
                     if section == "fileSymbols" else graph[section])
            sections[key] = _section_json(value)
        data = sections[key]
        if offset >= len(data):
            raise ServiceError("续读位置已超出当前图谱分页。")
        end = offset + _PAGE_CHARS
        return {**arguments, "nextOffset": end if end < len(data) else None, "chunk": data[offset:end]}

    def call(self, name, arguments):
        try:
            if name == "atlas_list_shared_projects":
                return {"projects": self.sessions.shared_projects.list_projects()}
            if name == "atlas_open_shared_project":
                project = self.sessions.shared_projects.metadata(arguments["projectId"])
                if project is None:
                    raise ServiceError("这个共享图谱已不在缓存中。")
                return project
            if name == "atlas_read_shared_project_page":
                return self._read_shared_page(arguments)
            if name == "atlas_search_shared_project":
                graph, _ = self._shared_view(arguments["projectId"], arguments["revision"])
                return self.sessions._search_graph(
                    graph, arguments.get("query", ""), arguments.get("filter", "all"), arguments.get("limit", 40),
                )
            if name == "atlas_home":
                if self.catalog is not None:
                    return {"workspacePicker": True}
                if self.sessions.worktree_mode:
                    if self.host == "codex":
                        return {"notice": "在项目聊天右侧的新建标签菜单中打开「Atlas 图谱」。"}
                    return {"openedWorktrees": self.sessions.opened_worktrees()}
                return self.sessions.open(arguments, saved=False)
            if name in ("atlas_show_graph", "atlas_thread"):
                return self.sessions.open(arguments, saved=self.sessions.worktree_mode, preview_first=name == "atlas_thread")
            if name == "atlas_annotate":
                return self.sessions.annotate(
                    arguments["annotations"],
                    run_id=arguments.get("runId") or arguments.get("worktreeTicket"),
                    project_path=arguments.get("projectPath"),
                    clear=bool(arguments.get("clear", False)),
                )
            if name == "atlas_annotation_plan":
                return self.sessions.annotation_plan(arguments)
            if name == "atlas_pin_baseline":
                return self.sessions.pin_baseline(arguments)
            if name == "atlas_record_turn":
                return self.sessions.record_turn(arguments)
            if name == "atlas_select_scope":
                return self.sessions.select_scope(arguments["runId"], arguments["scope"])
            if name == "atlas_read_graph":
                return self.sessions.read_graph(arguments["runId"])
            if name == "atlas_read_graph_page":
                return self.sessions.read_page(
                    arguments["runId"],
                    arguments["revision"],
                    arguments["section"],
                    arguments["offset"],
                    symbol_id=arguments.get("symbolId"),
                    path=arguments.get("path"),
                )
            if name == "atlas_refresh_graph":
                return self.sessions.refresh(
                    arguments["runId"],
                    incremental=self.sessions.worktree_mode,
                    async_mode=bool(arguments.get("asyncMode", False)),
                )
            if name == "atlas_poll_job":
                return self.sessions.poll_job(arguments["jobId"])
            if name == "atlas_search":
                return self.sessions.search(
                    arguments["runId"],
                    query=arguments.get("query", ""),
                    filter_mode=arguments.get("filter", "all"),
                    limit=int(arguments.get("limit", 40)),
                )
            if name == "atlas_update_worktree":
                return self.sessions.update_worktree(arguments["runId"], arguments.get("updateId"))
            if name == "atlas_compare_master":
                return self.sessions.compare_master(arguments["runId"], arguments["revision"])
            if name == "atlas_list_chats":
                return self.catalog.list_threads(arguments.get("cursor"))
            if name == "atlas_list_worktrees":
                return self.catalog.list_worktrees(arguments["threadId"])
            if name == "atlas_open_worktree":
                thread = arguments["threadId"]
                root = self.catalog.resolve_worktree(thread, arguments["worktreeId"])
                async_mode = bool(arguments.get("asyncMode", False))
                options = {"async_mode": True, "preview_first": True} if async_mode else {}
                if self.host == "antigravity":
                    opened = self.sessions.open_bound_checkout(root, thread, **options)
                else:
                    opened = self.sessions.open_checkout(root, saved=True, **options)
                self.sessions.bind_worktree_list(
                    opened["runId"], lambda: self.catalog.list_worktrees(thread)["worktrees"],
                )
                return opened
            raise ServiceError("Unknown Atlas tool.")
        except LookupError as error:
            raise ServiceError(str(error)) from error
