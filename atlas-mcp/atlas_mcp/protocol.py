"""Lean JSON-RPC 2.0 and stdio MCP transport for the Atlas v0.3 MCP App."""

import json
import sys

from .app import RESOURCE
from .session import PAGE_SECTIONS


PROTOCOL_VERSION = "2025-06-18"
COMPATIBLE_VERSIONS = frozenset({PROTOCOL_VERSION, "2024-11-05"})
_TEXT = {"type": "string", "minLength": 1}
_META = {"type": "object"}
_TYPES = {"object": dict, "array": list, "boolean": bool, "null": type(None), "string": str}


class ProtocolError(ValueError):
    """Invalid MCP request structure or tool arguments."""


def _object(required, optional=None):
    return {
        "type": "object",
        "properties": {**required, **(optional or {})},
        "required": list(required),
        "additionalProperties": False,
    }


def _validate(value, schema, path="$"):
    kinds = schema.get("type")
    if kinds is not None:
        kinds = (kinds,) if isinstance(kinds, str) else tuple(kinds)
        actual = type(value)
        allowed = tuple(_TYPES[k] for k in kinds if k != "integer")
        is_int = "integer" in kinds and actual is int
        if actual not in allowed and not is_int:
            raise ProtocolError(f"{path} must be {' or '.join(kinds)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ProtocolError(f"{path} must be one of {schema['enum']!r}")
    if "minimum" in schema and value < schema["minimum"]:
        raise ProtocolError(f"{path} must be at least {schema['minimum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise ProtocolError(f"{path} must not be empty")
    elif isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", ()):
            if req not in value:
                raise ProtocolError(f"{path}.{req} is required")
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            if not isinstance(key, str):
                raise ProtocolError(f"{path} keys must be strings")
            if key in props:
                _validate(item, props[key], f"{path}.{key}")
            elif additional is False:
                raise ProtocolError(f"{path}.{key} is not a recognized property")
            elif isinstance(additional, dict):
                _validate(item, additional, f"{path}.{key}")
    elif isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                _validate(item, item_schema, f"{path}[{idx}]")
    return value


_SUBMODULE_SPEC = _object(
    {"name": _TEXT, "paths": {"type": "array", "items": _TEXT}},
    {"id": _TEXT, "summary": {"type": ["string", "null"]}, "isHub": {"type": "boolean"}, "isTest": {"type": "boolean"}},
)
_ANNOTATION_ITEM = _object(
    {
        "targetType": {"type": "string", "enum": ["file", "module", "relation", "submodule", "symbol"]},
        "target": _TEXT,
    },
    {
        "summary": {"type": ["string", "null"]},
        "name": {"type": ["string", "null"]},
        "capabilities": {"type": "array", "items": _TEXT},
        "detail": {"type": ["string", "null"]},
        "submodules": {"type": ["array", "null"], "items": _SUBMODULE_SPEC},
    },
)
_FLOW_STEP = _object(
    {"path": _TEXT, "label": _TEXT},
    {"symbolId": _TEXT, "changeNote": {"type": ["string", "null"]}},
)
_FLOW_SPEC = _object(
    {"title": _TEXT, "steps": {"type": "array", "items": _FLOW_STEP}},
    {"id": _TEXT, "trigger": {"type": ["string", "null"]}},
)
_RISK_SPEC = _object(
    {"path": _TEXT, "note": _TEXT},
    {"symbolId": _TEXT, "severity": {"type": "string", "enum": ["info", "warn", "high"]}},
)

_OPEN_FIXED_TOOL = (
    "Open the interactive Atlas 4D->1D code graph and change-flow reviewer for the configured project. "
    "Check annotationCoverage in the result: if 4D modules or primary relations are unannotated, inspect key entry files "
    "and call atlas_annotate in the user's conversation language.",
    _object({}),
)
_OPEN_WORKTREE_TOOL = (
    "Open the interactive Atlas 4D->1D code graph and change-flow reviewer for the current chat's project or nested child repository. "
    "Check annotationCoverage in the result: if 4D modules or primary relations are unannotated, inspect key entry files "
    "and call atlas_annotate in the user's conversation language.",
    _object({}, {"projectPath": dict(_TEXT, description="Optional child directory/repository path inside the current workspace.")}),
)
_OPEN_ANTIGRAVITY_TOOL = (
    _OPEN_WORKTREE_TOOL[0],
    _object({}, {
        "projectPath": dict(_TEXT, description="Optional child directory/repository path inside the current workspace."),
        "runId": _TEXT,
        "worktreeTicket": dict(_TEXT, description="Supplied by the host hook. Omit when opening Atlas."),
    }),
)
_ANNOTATE_TOOL = (
    "Record or clear verified 1D-4D architectural abstractions in Atlas using the user's conversation language: "
    "4D module responsibilities & 2-4 capability anchors ('module'), 3D submodule naming/regrouping ('submodule'), "
    "2D file summaries ('file'), 1D symbol summaries ('symbol', target '<path>#<symbol>'), and "
    "'A relies on B for X' relation labels ('relation', target '<from>-><to>'). "
    "All entries are verified against live code and auto-marked stale when files change.",
    _object(
        {"annotations": {"type": "array", "items": _ANNOTATION_ITEM}},
        {
            "runId": _TEXT,
            "projectPath": dict(_TEXT, description="Optional child directory/repository path inside the current workspace."),
            "clear": {"type": "boolean"},
            "worktreeTicket": dict(_TEXT, description="Supplied by the host hook. Omit."),
        },
    ),
)
_ANNOTATION_PLAN_TOOL = (
    "Return a compact, resumable 4-layer annotation checklist (Functional -> Structural -> Code -> Function) "
    "listing exact Atlas target IDs that are still missing or stale, along with per-module work counts for "
    "parallel batching. Defaults to full-repo coverage including tests (includeTests: true) and core exported/"
    "externally-referenced functions & relations (symbolScope: 'core').",
    _object(
        {},
        {
            "runId": _TEXT,
            "projectPath": dict(_TEXT, description="Optional child directory/repository path inside the current workspace."),
            "worktreeTicket": dict(_TEXT, description="Supplied by the host hook. Omit."),
            "layer": {"type": "string", "enum": ["all", "functional", "structural", "code", "function", "4d", "3d", "2d", "1d"]},
            "moduleId": dict(_TEXT, description="Optional Functional Layer module ID to scope the checklist to one module."),
            "includeTests": {"type": "boolean"},
            "symbolScope": {"type": "string", "enum": ["core", "all"]},
            "onlyMissing": {"type": "boolean"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1},
        },
    ),
)
_PIN_BASELINE_TOOL = (
    "Pin the current working tree as a clean Vibe Coding baseline checkpoint in Atlas without running git commit or touching Git. "
    "Call this whenever the user explicitly asks to treat the current state or this turn as a fresh starting baseline; "
    "subsequent edits and atlas_record_turn diffs will compare cleanly against this pinned baseline instead of messy historical Git changes.",
    _object(
        {},
        {
            "title": dict(_TEXT, description="Short label for this pinned baseline in the user's conversation language."),
            "runId": _TEXT,
            "projectPath": dict(_TEXT, description="Optional child directory/repository path inside the current workspace."),
            "worktreeTicket": dict(_TEXT, description="Supplied by the host hook. Omit."),
        },
    ),
)
_RECORD_TURN_TOOL = (
    "Record the current Agent turn's code changes into the Atlas turn ledger for Vibe Coding review using the user's "
    "conversation language. Captures an isolated content-addressed checkpoint, groups multi-turn work under a topic, "
    "declares change kind ('behavior' | 'fix' | 'architecture'), explains before->after behavior, and attaches "
    "verified change flows & risk checkpoints.",
    _object(
        {
            "title": _TEXT,
            "kind": {"type": "string", "enum": ["behavior", "fix", "architecture"]},
        },
        {
            "runId": _TEXT,
            "projectPath": dict(_TEXT, description="Optional child directory/repository path inside the current workspace."),
            "worktreeTicket": dict(_TEXT, description="Supplied by the host hook. Omit."),
            "topicId": _TEXT,
            "topicTitle": _TEXT,
            "summary": {"type": ["string", "null"]},
            "beforeAfter": _object({"before": _TEXT, "after": _TEXT}),
            "flows": {"type": "array", "items": _FLOW_SPEC},
            "risks": {"type": "array", "items": _RISK_SPEC},
        },
    ),
)
_READ_GRAPH_TOOL = ("Read metadata and revision for an open Atlas graph.", _object({"runId": _TEXT}))
_READ_PAGE_TOOL = (
    "Read a section chunk of an open Atlas graph at its pinned revision.",
    _object(
        {
            "runId": _TEXT,
            "revision": _TEXT,
            "section": {"type": "string", "enum": list(PAGE_SECTIONS)},
            "offset": {"type": "integer", "minimum": 0},
        },
        {"symbolId": _TEXT, "path": _TEXT},
    ),
)
_SELECT_SCOPE_TOOL = (
    "Switch timeline scope: working, baseline, unrecorded, master, turn:<id>, topic:<id>, range:<a..b>, "
    "or a read-only repo: scopeId from timeline.repositoryTurns.",
    _object({"runId": _TEXT, "scope": _TEXT}),
)
_REFRESH_TOOL = ("Refresh the open Atlas graph and Git status from the working copy.", _object({"runId": _TEXT}, {"asyncMode": {"type": "boolean"}}))
_POLL_JOB_TOOL = ("Poll an async Atlas scan/refresh job for live stage progress and final result.", _object({"jobId": _TEXT}))
_SEARCH_TOOL = (
    "Search modules, submodules, files, and symbols on the server without transferring the full symbol table.",
    _object(
        {"runId": _TEXT},
        {
            "query": {"type": "string"},
            "filter": {"type": "string", "enum": ["all", "changed", "orphan"]},
            "limit": {"type": "integer", "minimum": 1},
        },
    ),
)
_UPDATE_WORKTREE_TOOL = ("Start or poll a background worktree graph check.", _object({"runId": _TEXT}, {"updateId": _TEXT}))
_COMPARE_MASTER_TOOL = ("Compare the open graph against the current local master commit.", _object({"runId": _TEXT, "revision": _TEXT}))
_HOME_TOOL = ("Open Atlas from the app sidebar.", _object({}))
_THREAD_TOOL = ("Open Atlas in the current Codex chat tab.", _object({}))
_PICKER_TOOLS = {
    "atlas_list_chats": ("List saved local chats for the Atlas sidebar.", _object({}, {"cursor": _TEXT})),
    "atlas_list_worktrees": ("List the Git worktrees of the selected chat.", _object({"threadId": _TEXT})),
    "atlas_open_worktree": ("Open the selected worktree in the Atlas sidebar.", _object({"threadId": _TEXT, "worktreeId": _TEXT}, {"asyncMode": {"type": "boolean"}})),
}
_SHARED_TOOLS = {
    "atlas_list_shared_projects": ("List shared Atlas projects independently of the selected chat.", _object({})),
    "atlas_open_shared_project": ("Find the latest saved revision for a shared project.", _object({"projectId": _TEXT})),
    "atlas_read_shared_project_page": (
        "Read a page of a saved shared graph.",
        _object({"projectId": _TEXT, "revision": _TEXT,
                 "section": {"type": "string", "enum": ["overview", "symbols", "fileSymbols"]},
                 "offset": {"type": "integer", "minimum": 0}}, {"path": _TEXT}),
    ),
    "atlas_search_shared_project": (
        "Search the saved shared graph.",
        _object({"projectId": _TEXT, "revision": _TEXT}, {
            "query": {"type": "string"},
            "filter": {"type": "string", "enum": ["all", "changed", "orphan"]},
            "limit": {"type": "integer", "minimum": 1},
        }),
    ),
}

_INITIALIZE = _object({"protocolVersion": _TEXT, "capabilities": _META, "clientInfo": _META}, {"_meta": _META})
_TOOL_CALL = _object({"name": _TEXT}, {"arguments": {"type": "object"}, "_meta": _META})
_TOOL_LIST = _object({}, {"cursor": _TEXT, "_meta": _META})
_RESOURCE_READ = _object({"uri": _TEXT}, {"_meta": _META})
_PING = _object({}, {"_meta": _META})


def _format_json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _reply(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _content(text):
    return [{"type": "text", "text": text}]


class Protocol:
    """Validate MCP App requests and dispatch admitted tools."""

    def __init__(self, app):
        self.app = app
        sessions = app.sessions
        if sessions.worktree_mode:
            open_tool = _OPEN_ANTIGRAVITY_TOOL if app.host == "antigravity" else _OPEN_WORKTREE_TOOL
        else:
            open_tool = _OPEN_FIXED_TOOL

        self.tools = {
            "atlas_show_graph": open_tool,
            "atlas_annotate": _ANNOTATE_TOOL,
            "atlas_annotation_plan": _ANNOTATION_PLAN_TOOL,
            "atlas_pin_baseline": _PIN_BASELINE_TOOL,
            "atlas_record_turn": _RECORD_TURN_TOOL,
            "atlas_read_graph": _READ_GRAPH_TOOL,
            "atlas_read_graph_page": _READ_PAGE_TOOL,
            "atlas_select_scope": _SELECT_SCOPE_TOOL,
            "atlas_refresh_graph": _REFRESH_TOOL,
            "atlas_poll_job": _POLL_JOB_TOOL,
            "atlas_search": _SEARCH_TOOL,
        }
        if sessions.worktree_mode:
            self.tools["atlas_update_worktree"] = _UPDATE_WORKTREE_TOOL
        if sessions.git:
            self.tools["atlas_compare_master"] = _COMPARE_MASTER_TOOL
        if app.host == "codex" or sessions.worktree_mode:
            self.tools["atlas_home"] = _HOME_TOOL
        if app.host == "codex" and sessions.worktree_mode:
            self.tools["atlas_thread"] = _THREAD_TOOL
        if app.catalog is not None:
            self.tools.update(_PICKER_TOOLS)
        if sessions.shared_projects is not None:
            self.tools.update(_SHARED_TOOLS)

    def _tool_description(self, name, description, schema):
        result = {"name": name, "description": description, "inputSchema": schema}
        meta = self.app.tool_metadata(name)
        if meta:
            result["_meta"] = meta
        if name in ("atlas_show_graph", "atlas_home", "atlas_thread"):
            result["title"] = RESOURCE["name"]
        return result

    def dispatch(self, request):
        if (
            not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str) or not request["method"]
        ):
            return _error(None, -32600, "Invalid JSON-RPC request.")
        if "id" not in request:
            return None
        request_id = request["id"]
        if type(request_id) not in (int, str):
            return _error(None, -32600, "A request id must be a string or integer.")
        method = request["method"]
        params = request.get("params", {})
        try:
            if method == "initialize":
                _validate(params, _INITIALIZE)
                version = params["protocolVersion"]
                return _reply(request_id, {
                    "protocolVersion": version if version in COMPATIBLE_VERSIONS else PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": "modot-project-atlas", "version": "0.3.0"},
                })
            if method == "ping":
                _validate(params, _PING)
                return _reply(request_id, {})
            if method == "tools/list":
                _validate(params, _TOOL_LIST)
                if "cursor" in params:
                    raise ProtocolError("The Atlas tool list has no additional page.")
                return _reply(request_id, {"tools": [
                    self._tool_description(name, description, schema)
                    for name, (description, schema) in self.tools.items()
                ]})
            if method == "tools/call":
                return self._call(request_id, params)
            if method == "resources/list":
                _validate(params, _TOOL_LIST)
                if "cursor" in params:
                    raise ProtocolError("The Atlas resource list has no additional page.")
                return _reply(request_id, {"resources": [dict(res) for res in self.app.resources.values()]})
            if method == "resources/read":
                _validate(params, _RESOURCE_READ)
                if params["uri"] not in self.app.resources:
                    raise ProtocolError("Unknown Atlas UI resource.")
                return _reply(request_id, self.app.read_resource(params["uri"]))
            return _error(request_id, -32601, "Method not found.")
        except ProtocolError as error:
            return _error(request_id, -32602, str(error))
        except Exception:
            return _error(request_id, -32603, "Atlas could not complete the request.")

    def _call(self, request_id, params):
        _validate(params, _TOOL_CALL)
        name = params["name"]
        if name not in self.tools:
            raise ProtocolError("Unknown Atlas tool name.")
        arguments = params.get("arguments", {})
        _validate(arguments, self.tools[name][1], path="$.arguments")
        try:
            result = self.app.call(name, arguments)
        except ValueError as error:
            return _reply(request_id, {"content": _content(str(error)), "isError": True})
        if not isinstance(result, dict):
            raise TypeError("An Atlas tool result must be a JSON object.")
        if name in ("atlas_read_graph_page", "atlas_read_shared_project_page"):
            sec = arguments.get("section")
            label = "已读取 Atlas 源码。" if sec == "source" else "已读取 Atlas 图谱。"
            content = _content(label)
        else:
            content = _content(_format_json(result))
        return _reply(request_id, {
            "content": content,
            "structuredContent": result,
            "isError": False,
        })


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


def _invalid_number(_value):
    raise ValueError("Invalid JSON number.")


def decode_request(message: bytes):
    """Decode one UTF-8 JSON frame with duplicate keys and non-JSON numbers rejected."""
    return json.loads(
        message.decode("utf-8"),
        object_pairs_hook=_unique_fields,
        parse_constant=_invalid_number,
    )


def serve_stdio(protocol, stdin=None, stdout=None):
    """Serve one MCP message per line on binary standard streams."""
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    for line in stdin:
        try:
            result = protocol.dispatch(decode_request(line))
        except (ValueError, RecursionError):
            result = _error(None, -32700, "Invalid UTF-8 JSON message.")
        if result is not None:
            stdout.write((_format_json(result) + "\n").encode("utf-8"))
            stdout.flush()
