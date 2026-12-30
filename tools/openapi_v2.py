"""Public v2 host routes. Response types refer to loop.workbench_protocol by name."""

from __future__ import annotations

import re

STR = {"type": "string"}
BOOL = {"type": "boolean"}
INT = {"type": "integer", "minimum": 0}
OBJECT = {"type": "object"}


def _component(value):
    if isinstance(value, list):
        return [_component(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: item.replace("#/$defs/", "#/components/schemas/") if key == "$ref" else _component(item)
        for key, item in value.items()
    }


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def obj(**fields):
    return {"type": "object", "properties": fields, "required": list(fields)}


def array(items):
    return {"type": "array", "items": items}


def parameter(name, schema, where="query", required=False):
    return {"name": name, "in": where, "required": required, "schema": schema}


def content(schema):
    return {"application/json": {"schema": ref(schema) if isinstance(schema, str) else schema}}


def build_openapi(defs):
    schemas = _component(defs)
    paths = {}
    error = {"type": "object", "properties": {"error": STR, "code": STR, "errorCode": STR, "ok": BOOL}}
    version = parameter("X-Harness-Client-Version", {"type": "string", "const": "2"}, "header")
    request_id = parameter("X-Request-ID", {"type": "string", "pattern": "^[A-Za-z0-9_-]{8,128}$"}, "header")

    def route(method, path, operation, response=OBJECT, *, body=None, status=200, params=(), description=""):
        params = list(params)
        section = paths.setdefault("/api/v2/" + path, {})
        names = re.findall(r"{(\w+)}", path)
        if names:
            section["parameters"] = [parameter(name, STR, "path", True) for name in names]
        success = {"description": "Success", "content": content(response)}
        responses = {
            str(status): success,
            "401": {"description": "Missing or invalid token", "content": content(error)},
            "default": {"description": "Request failed", "content": content(error)},
        }
        op = {"operationId": operation, "responses": responses}
        if description:
            op["description"] = description
        if method in ("post", "put"):
            op["requestBody"] = {"required": True, "content": content(body if body is not None else OBJECT)}
            if method == "post" and path not in ("events/callbacks", "voice/transcribe", "onboarding/complete"):
                params.extend((version, request_id))
                responses["202"] = {"description": "Operation pending. Check the original request ID.",
                                    "content": content(OBJECT)}
        if params:
            op["parameters"] = params
        section[method] = op
        return op

    def get(*args, **kwargs):
        return route("get", *args, **kwargs)

    def post(*args, **kwargs):
        return route("post", *args, **kwargs)

    get("bootstrap", "bootstrap", obj(version={"const": 2}, workspaces=array({
        "anyOf": [ref("Workspace"), ref("WorkspaceSummary")]})), params=[parameter("includeGit", STR)])
    get("lifecycle", "getLifecycle", obj(processes=array(OBJECT), debuggers=array(STR), threads=array(STR)))
    post("lifecycle", "shutdown", "HostShutdown", body=obj(action={"const": "shutdown"}, confirm={"const": True}),
         description="Stop owned processes and drain receipts. Wait for the server process to exit.")

    mcp = "host/mcp-servers"
    service = obj(ok=BOOL, server=ref("HostMcpService"))
    services = obj(ok=BOOL, servers=array(ref("HostMcpService")))
    removed = obj(ok=BOOL, removed=STR)
    registration = {**ref("HostMcpRegistration"), "oneOf": [
        {"required": ["command"]}, {"required": ["url"]}]}
    get(mcp, "listMcpServers", services)
    post(mcp, "registerMcp", {"anyOf": [service, services, removed]}, body={"anyOf": [
        registration, obj(servers=array(registration)), obj(mcpServers=OBJECT), obj(remove=STR)]})
    get(mcp + "/{id}", "getMcpServer", service)
    route("delete", mcp + "/{id}", "removeMcpServer", removed)

    threads = "conversations/threads"
    thread = threads + "/{sessionId}"
    get(threads, "listConversations", obj(threads=array(ref("Conversation"))))
    post(threads, "createConversation", "Conversation",
         body={"type": "object", "properties": {"title": STR, "projectId": STR}})
    get(thread, "getConversation", "Conversation")
    post(thread + "/send", "sendMessage", body=obj(text=STR))
    post(thread + "/stop", "stopConversation")
    get(thread + "/events", "getHistory", "ThreadEventsPage", params=[
        parameter("generation", STR), parameter("after_offset", INT), parameter("before_offset", INT),
        parameter("tail", INT), parameter("limit", INT)])
    slot = thread + "/host-context"
    get(slot, "getHostContext", "HostContext")
    route("put", slot, "setHostContext", "HostContext", body={"anyOf": [OBJECT, array({})]},
          description="Use {context, entries, merge} to merge or replace non-chat data. Never appends messages.")
    route("delete", slot, "clearHostContext", "HostContext")

    stream = get("events/stream", "streamEvents", params=[
        parameter("Last-Event-ID", INT, "header"), parameter("lastEventId", INT),
        parameter("types", STR), parameter("sessionId", STR), parameter("keepalive", {"type": "number"})],
        description="UTF-8 SSE. Header cursor takes precedence over query cursor. Filter types with commas. "
                    "IDs are scoped to the server instance. Replay is limited to the retained ring.")
    stream["responses"]["200"]["content"] = {"text/event-stream": {
        "schema": {"type": "string"}, "x-event-data": ref("OutboundEvent")}}
    cb = "events/callbacks"
    callback = obj(ok=BOOL, callback=ref("HostCallback"))
    deleted = obj(ok=BOOL, deleted=BOOL, id=STR)
    get(cb, "listCallbacks", obj(ok=BOOL, callbacks=array(ref("HostCallback"))))
    post(cb, "registerCallback", callback, status=201, body={
        "type": "object", "properties": {"url": STR, "callbackUrl": STR, "id": STR, "sessionId": STR,
            "types": {"anyOf": [STR, array(STR)]}, "secret": {"type": "string", "writeOnly": True}},
        "anyOf": [{"required": ["url"]}, {"required": ["callbackUrl"]}]},
        description="Loopback HTTP(S) only. The server posts OutboundEvent JSON directly without redirects.")
    get(cb + "/{id}", "getCallback", callback)
    route("delete", cb + "/{id}", "removeCallback", deleted)
    route("delete", cb, "removeCallbackByQuery", deleted, params=[parameter("id", STR, required=True)])
    post("events/trigger", "triggerEvent", "EventReceipt", body={
        **ref("EventTrigger"), "anyOf": [{"required": [key]} for key in ("event", "planId", "conversationId")]})
    get("permissions", "getPermissions")
    approval = "permissions/requests/{requestId}"
    get(approval, "getApproval", obj(id=STR, state=STR, fingerprint=STR))
    post(approval + "/decide", "decideApproval", obj(ok=BOOL), body="ApprovalDecision")
    schedules = "scheduled-tasks"
    get(schedules, "listSchedules", obj(plans=array(OBJECT)))
    post(schedules, "createSchedule", status=201)
    get(schedules + "/{planId}", "getSchedule")
    post(schedules + "/{planId}", "updateSchedule")
    post(schedules + "/{planId}/trigger", "triggerSchedule", "EventReceipt", body="EventTrigger")
    get(schedules + "/{planId}/runs", "listScheduledRuns")
    get(schedules + "/runs/{runId}", "getScheduledRun")

    # Other stable views consumed by the renderer use the exact same component schemas.
    for suffix, name in {
        "context": "ContextView", "context/evidence": "ContextEvidencePage", "execution": "ExecutionView",
        "changes": "SourceChangePage", "changes/{changeId}": "SourceChange",
        "integrations": "IntegrationPage", "subtasks": "SubtaskPage", "subtasks/overview": "SubtaskOverview",
        "progress": "StageOverview", "evidence": "EvidencePage", "evidence/{actionId}": "EvidenceAction",
        "evidence/{actionId}/output": "EvidenceOutput", "delegations": "DelegationCurrent",
        "discussions": "DiscussionBackground", "delivery": "DeliveryOverview", "corrections": "CorrectionPage",
        "restorations": "RestorationPage", "artifacts/{artifactId}/versions/{versionId}": "ArtifactRead",
        "atlas-preview/sidecar": "NativeAtlasSidecarStatus",
    }.items():
        get(thread + "/" + suffix, "get" + name, name)
    post(thread + "/rewind", "rewind", "RewindReply")
    post(thread + "/rewind/undo", "undoRewind", "RewindUndoReply")
    get(thread + "/artifacts", "listArtifacts", obj(artifacts=array(ref("Artifact"))))
    post(thread + "/artifacts", "publishArtifact", "ArtifactPublished")
    get(thread + "/attachments", "listAttachments", obj(attachments=array(ref("Attachment"))))
    get(thread + "/usage", "getUsage")
    get("projects", "listProjects", "ProjectDirectory")
    post("projects", "createProject", "Project")
    post("workspaces", "registerWorkspace", "Workspace", body=obj(path=STR))
    get("workspaces/{workspaceId}", "getWorkspace", "Workspace")
    get("workspaces/{workspaceId}/threads", "listWorkspaceThreads", obj(threads=array(ref("Thread"))))
    get("workspaces/{workspaceId}/threads/{threadId}/events", "getWorkspaceHistory", "ThreadEventsPage")
    get("workspaces/{workspaceId}/checks", "listChecks", obj(processes=array(ref("ProcessRun"))))
    get("plugins", "getPlugins", "PluginPage")
    post("plugins/{pluginId}/tools", "inspectPluginTools", "PluginToolsPage", body=obj(server=STR))
    get("plugins/contributions", "getContributions", "InstalledContributionPage")
    get("memory", "getMemory", "MemoryView")
    get("memory/inventory", "getMemoryInventory", "MemoryInventory")
    get("human-actions", "getHumanActions", "HumanActionPage")
    get("atlas/shared-projects", "getSharedProjects", "AtlasSharedProjects")
    get("atlas/sidecar/activity", "getSidecarActivity", "NativeAtlasSidecarActivity")
    get("cli-engines", "listCliEngines")
    get("onboarding/status", "getOnboardingStatus")
    post("onboarding/complete", "completeOnboarding")
    post("voice/transcribe", "transcribeVoice", obj(ok=BOOL, text=STR), body=obj(audioBase64=STR, mimeType=STR))
    get("desktop/trace/{sessionId}", "getDesktopTrace")
    get("desktop/trace/{sessionId}/frame/{stepId}", "getDesktopTraceFrame")
    post("desktop/trace/{sessionId}/export-bench", "exportDesktopTrace")

    return {
        "openapi": "3.1.0",
        "info": {"title": "Modot embedded host API", "version": "2.0.0"},
        "servers": [{"url": "http://127.0.0.1:{port}", "variables": {"port": {"default": "8788"}}}],
        "security": [{"BearerAuth": []}, {"HarnessToken": []}],
        "paths": paths,
        "components": {"securitySchemes": {
            "BearerAuth": {"type": "http", "scheme": "bearer"},
            "HarnessToken": {"type": "apiKey", "in": "header", "name": "X-Harness-Token"},
        }, "schemas": schemas},
    }
