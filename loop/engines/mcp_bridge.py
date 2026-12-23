#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot Local MCP 后端分发桥（反向向外部官方 CLI 暴露桌面操控、记忆、Atlas、定时任务与子会话派工）。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import time
import uuid
from typing import Any

from .. import modot_mcp_server as MODOT_MCP
from .. import workbench as W
from ..core_runtime import tool_python
from .common import (
    ENGINE_IDS, _all_roster_presets, enabled_mcp_groups, load_config,
)

def _ce():
    from .. import cli_engines
    return cli_engines

def dispatch_mcp_call(auth_ctx: dict[str, Any], body: dict[str, Any], sv) -> dict[str, Any]:
    """把来自 Modot Local MCP 的工具调用安全分发到 Modot 后端真实模块，100% 走既有权限与审批体系。"""
    tool_name = str(body.get("tool") or "").strip()
    args = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
    conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
    run_id = str(auth_ctx.get("runId") or body.get("runId") or "").strip()
    allowed_groups = set(auth_ctx.get("groups") or [])

    if tool_name == "_internal_clear_focus" and not auth_ctx.get("external"):
        from .. import desktop_tools
        d = sv._resolve_sid(conv_id) if (sv and conv_id) else None
        desktop_tools.clear_focus(Path(d) if d else None)
        return {"ok": True, "cleared": True}

    spec = next((t for t in MODOT_MCP.TOOL_CATALOG if t["name"] == tool_name), None)
    if spec is None:
        return {"ok": False, "code": "unknown_tool", "error": f"未知 Modot MCP 工具：{tool_name}"}
    if spec["group"] not in allowed_groups:
        return {"ok": False, "code": "group_disabled", "error": f"能力组「{spec['group']}」未启用，无法调用 {tool_name}"}

    if tool_name == "modot_list_engines":
        from .. import agent_gateway
        full = _ce().list_all_engines_summary(origin=str(agent_gateway.origin or ""), include_quota=False)
        lean_engines = []
        for e in full.get("engines") or []:
            q_raw = e.get("quota") if isinstance(e.get("quota"), dict) else None
            lean_q = {k: v for k, v in q_raw.items() if k != "raw"} if q_raw else None
            lean_engines.append({
                "id": e.get("id"),
                "name": e.get("name"),
                "installed": e.get("installed"),
                "version": e.get("version"),
                "authState": e.get("authState"),
                "defaultModel": e.get("defaultModel"),
                "defaultEffort": e.get("defaultEffort"),
                "supportsEffort": e.get("supportsEffort"),
                "efforts": e.get("efforts"),
                "roleNote": e.get("roleNote") or "",
                "costTier": e.get("costTier") or "",
                "models": (e.get("models") or [])[:24],
                **({"quota": lean_q} if lean_q else {}),
            })
        return {
            "ok": True,
            "engines": lean_engines,
            "apiProfiles": full.get("apiProfiles") or [],
            "mcpGroups": full.get("mcpGroups") or [],
            "dispatchPolicy": full.get("dispatchPolicy") or {},
        }

    if not conv_id:
        return {"ok": False, "code": "conversation_required", "error": "该工具需要绑定一个活动 Modot 会话（conversationId）。"}

    from .. import shared_conversations, permissions
    from ..tools import set_call, reset_call

    action_id = "mcp_" + uuid.uuid4().hex[:16]
    # 部分 Modot 宿主工具校验 current_call()["tool"]，按真实工具名映射
    internal_tool_map = {
        "modot_create_subtask": "create_subtask",
        "modot_fork_conversation": "fork_conversation",
        "modot_send_to_conversation": "send_to_conversation",
        "modot_delegate_plugin_worker": "delegate_plugin_worker",
    }
    resolved_run_id = run_id
    if not resolved_run_id and sv is not None:
        try:
            d_live = sv._resolve_sid(conv_id)
            if d_live:
                resolved_run_id = str((W.RT.read(d_live) or {}).get("run_id") or "")
        except Exception:
            resolved_run_id = ""
    call_ctx = {
        "sessionId": conv_id,
        "runId": resolved_run_id or ("mcp_ext_" + uuid.uuid4().hex[:8]),
        "actionId": action_id,
        "tool": internal_tool_map.get(tool_name, tool_name),
        "mcpOrigin": "external" if auth_ctx.get("external") else "cli_engine",
    }
    tok = set_call(call_ctx)
    try:
        permissions.effective_mode()

        if tool_name == "modot_list_conversations":
            rows = shared_conversations.list_threads(
                conv_id,
                query=str(args.get("query") or ""),
                scope=str(args.get("scope") or "project"),
                project_id=args.get("project_id"),
            )
            out_list = dict(rows, ok=True) if isinstance(rows, dict) else {"ok": True, "conversations": rows}
            out_list["currentConversationId"] = conv_id
            if bool(args.get("include_self", False)) and conv_id:
                convs = list(out_list.get("conversations") or [])
                if not any(isinstance(c, dict) and c.get("id") == conv_id for c in convs):
                    cur_th = (W.registry().get("threads") or {}).get(conv_id) or {}
                    convs.insert(0, {
                        "id": conv_id,
                        "title": str(cur_th.get("title") or "当前会话"),
                        "projectId": cur_th.get("projectId"),
                        "engineBinding": cur_th.get("engineBinding"),
                        "isCurrent": True,
                    })
                    out_list["conversations"] = convs
            return out_list

        if tool_name == "modot_read_conversation":
            raw_cid = str(args.get("conversation_id") or "").strip()
            resolved_cid = conv_id if raw_cid.lower() in {"", "self", "current"} else raw_cid
            read_kwargs: dict[str, Any] = {
                "conversation_id": resolved_cid,
                "offset": int(args.get("offset") or 0),
                "cross_project": bool(args.get("cross_project", False)),
                "wait_ms": int(args.get("wait_ms") or 0),
            }
            if args.get("before") is not None:
                read_kwargs["before"] = int(args["before"])
            if args.get("position") is not None:
                read_kwargs["position"] = int(args["position"])
            if args.get("generation") is not None:
                read_kwargs["generation"] = str(args["generation"])
            res = shared_conversations.read(conv_id, **read_kwargs)
            return dict(res, ok=True) if isinstance(res, dict) else {"ok": True, "data": res}

        if tool_name == "modot_inspect_conversation_diff":
            return shared_conversations.inspect_diff(
                conv_id,
                str(args.get("conversation_id") or ""),
                max_patch_chars=int(args.get("max_patch_chars") or 8000),
                include_untracked=bool(args.get("include_untracked", True)),
            )

        if tool_name == "modot_wait_for_conversations":
            return shared_conversations.wait_for_conversations(
                conv_id,
                list(args.get("conversation_ids") or []),
                timeout_ms=int(args.get("timeout_ms") or 90000),
                wait_all=bool(args.get("wait_all", False)),
            )

        if tool_name == "modot_create_project":
            return shared_conversations.create_project(conv_id, args, sv, lambda: None)

        if tool_name == "modot_fork_conversation":
            return shared_conversations.assign(conv_id, args, sv, lambda: None)

        if tool_name == "modot_send_to_conversation":
            return shared_conversations.relay(conv_id, args, sv, lambda: None)

        if tool_name == "modot_create_subtask":
            from .. import subtasks, projects
            sub_args = dict(args)
            sub_args.setdefault("request_key", "mcp-" + uuid.uuid4().hex[:12])
            sub_args.setdefault("kind", "report")
            sub_args.setdefault("resource_ids", [])
            if str(sub_args.get("kind") or "").lower() == "code":
                sc = projects.scope(conv_id)
                code_res = next(
                    (r for r in (sc.get("resources") or []) if r.get("kind") == "code" and r.get("path")),
                    None,
                )
                if not code_res:
                    return {
                        "ok": False,
                        "code": "git_repository_required",
                        "error": "代码子任务（kind='code'）需要在绑定 Git 代码仓库的项目会话中运行；当前会话未绑定代码仓库，请改用 kind='report' 或 modot_fork_conversation。",
                    }
                git_st = W.git_status(W.register(code_res["path"]), reuse=True)
                if not git_st.get("available"):
                    return {
                        "ok": False,
                        "code": "git_repository_required",
                        "error": "代码子任务（kind='code'）依赖 Git 快照隔离；当前普通会话目录不是 Git 仓库，请改用 kind='report' 或 modot_fork_conversation。",
                    }
                if not sub_args.get("resource_ids") and code_res.get("id"):
                    sub_args["resource_ids"] = [code_res["id"]]
                if not sub_args.get("expected_revision") and git_st.get("revision"):
                    sub_args["expected_revision"] = git_st["revision"]
            return subtasks.invoke(conv_id, "subtask-create", sub_args, sv, lambda: None)

        if tool_name == "modot_read_memory":
            from .. import memory_service
            rows, thread, pid = memory_service.scoped_rows(conv_id)
            q = str(args.get("query") or "").strip().lower()
            want_scope = str(args.get("scope") or "all")
            include_retired = bool(args.get("include_retired", False))
            items = []
            seen_ids: set[str] = set()
            for sc_name, _store, data in rows:
                if want_scope != "all" and sc_name != want_scope:
                    continue
                for nid, node in (data.get("nodes") or {}).items():
                    if not isinstance(node, dict) or not memory_service.permitted(node, thread, pid):
                        continue
                    if not include_retired and node.get("state") == "retired":
                        continue
                    title = str(node.get("title") or "")
                    body_txt = str(node.get("body") or "")
                    if q and q not in f"{title} {body_txt}".lower():
                        continue
                    seen_ids.add(nid)
                    items.append({
                        "id": nid,
                        "scope": sc_name,
                        "state": str(node.get("state") or "active"),
                        "title": title,
                        "body": body_txt[:2000],
                    })
            # 一次性子任务、交接子会话或冻结分支：只读继承父会话的 session 记忆节点，避免跨引擎派工丢失关键上下文
            parent_id = (
                (thread.get("subtaskOf") or {}).get("parentId")
                or (thread.get("handoffFrom") or {}).get("conversationId")
                or (thread.get("forkOf") or {}).get("conversationId")
            )
            if parent_id and parent_id != conv_id and want_scope in {"all", "session"}:
                try:
                    p_rows, p_thread, p_pid = memory_service.scoped_rows(parent_id)
                    for sc_name, _store, data in p_rows:
                        if sc_name != "session":
                            continue
                        for nid, node in (data.get("nodes") or {}).items():
                            if nid in seen_ids or not isinstance(node, dict) or not memory_service.permitted(node, p_thread, p_pid):
                                continue
                            if not include_retired and node.get("state") == "retired":
                                continue
                            title = str(node.get("title") or "")
                            body_txt = str(node.get("body") or "")
                            if q and q not in f"{title} {body_txt}".lower():
                                continue
                            seen_ids.add(nid)
                            items.append({
                                "id": nid,
                                "scope": "session",
                                "state": str(node.get("state") or "active"),
                                "title": title,
                                "body": body_txt[:2000],
                                "inheritedFromParent": True,
                                "parentConversationId": parent_id,
                            })
                except Exception:
                    pass
            return {"ok": True, "count": len(items), "nodes": items[:60]}

        if tool_name == "modot_delete_memory":
            from .. import memory_service
            nid = str(args.get("node_id") or "").strip()
            if not nid:
                return {"ok": False, "code": "invalid_arguments", "error": "请提供要停用/删除的记忆节点 node_id"}
            store, _thread, _pid = memory_service.node_target(conv_id, node_id=nid, scope="session")
            cur = store.load()
            if nid not in (cur.get("nodes") or {}):
                return {"ok": False, "code": "not_found", "error": f"当前会话记忆中未找到节点 {nid}"}
            res = memory_service.mutate(
                conv_id,
                {
                    "operation": "configure",
                    "id": nid,
                    "scope": "session",
                    "state": "retired",
                    "expectedRevision": cur.get("revision"),
                },
                actor="model",
                source=memory_service.source_for(conv_id, actor="model", action_id=action_id),
            )
            return dict(res, ok=True, nodeId=nid, state="retired", notice="已将该会话记忆节点标记为 retired（不再返回给默认读取，保留版本历史）。")

        if tool_name == "modot_write_memory":
            from .. import memory_service
            req_scope = str(args.get("scope") or "session").strip().lower()
            # Modot 治理规则：模型写入先落本会话记忆，跨项目长期知识可通过工作台记忆管理升格
            store, _thread, _pid = memory_service.node_target(conv_id, node_id=args.get("node_id"), scope="session")
            cur = store.load()
            existing_nid = str(args.get("node_id") or "").strip()
            was_retired = bool(existing_nid and (cur.get("nodes") or {}).get(existing_nid, {}).get("state") == "retired")
            mut_body: dict[str, Any] = {
                "operation": "upsert",
                "title": str(args.get("title") or "")[:120],
                "body": str(args.get("body") or "")[:8000],
                "scope": "session",
                "expectedRevision": cur.get("revision"),
            }
            if existing_nid:
                mut_body["id"] = existing_nid
            src_meta = memory_service.source_for(conv_id, actor="model", action_id=action_id)
            res = memory_service.mutate(
                conv_id,
                mut_body,
                actor="model",
                source=src_meta,
            )
            reactivated = False
            if was_retired and existing_nid:
                # 更新已停用（retired）节点时同步重新激活为 active，避免写入返回 ok:true 但读取仍不可见
                after_cur = store.load()
                memory_service.mutate(
                    conv_id,
                    {
                        "operation": "configure",
                        "id": existing_nid,
                        "scope": "session",
                        "state": "active",
                        "expectedRevision": after_cur.get("revision"),
                    },
                    actor="model",
                    source=src_meta,
                )
                reactivated = True
            note = res.get("notice") or ""
            if reactivated:
                note = "已更新并重新激活原停用（retired）记忆节点，现已恢复为 active 可读状态。"
            elif req_scope == "project":
                note = "已写入会话共享记忆（按 Modot 安全边界，模型写入默认先落会话层，待用户在记忆树一键升格至项目层）。"
            return dict(res, ok=True, scope="session", state="active", **({"reactivated": True} if reactivated else {}), notice=note)

        if tool_name.startswith("desktop_"):
            from .. import desktop_tools
            from ..tools import Registry
            from ..session import Session
            d = sv._resolve_sid(conv_id) if sv else None
            if not d:
                return {"ok": False, "code": "session_not_found", "error": "会话目录不存在"}
            reg = Registry()
            sess = Session(Path(d))
            desktop_tools.install(sess, Path(d), reg)
            tool_obj = reg.get(tool_name)
            if tool_obj is None:
                return {"ok": False, "code": "tool_unavailable", "error": f"桌面工具 {tool_name} 不可用"}
            call_args = dict(args)
            if tool_name == "desktop_act":
                act_l = str(call_args.get("action") or "").lower()
                if act_l == "set_value" and not call_args.get("value") and call_args.get("text"):
                    call_args["value"] = call_args["text"]
                # 统一把 drag 的 from_x/from_y/to_x/to_y 或 x/y 归并到 desktop_act 原生参数 from_xy / to_xy
                fx, fy = call_args.pop("from_x", None), call_args.pop("from_y", None)
                tx, ty = call_args.pop("to_x", None), call_args.pop("to_y", None)
                if "from_xy" not in call_args and fx is not None and fy is not None:
                    call_args["from_xy"] = [int(fx), int(fy)]
                elif act_l == "drag" and "from_xy" not in call_args and call_args.get("x") is not None and call_args.get("y") is not None:
                    call_args["from_xy"] = [int(call_args["x"]), int(call_args["y"])]
                if "to_xy" not in call_args and tx is not None and ty is not None:
                    call_args["to_xy"] = [int(tx), int(ty)]
            return tool_obj.fn(**call_args)

        if tool_name == "modot_inspect_plugin_tools":
            from .. import plugin_runtime, plugins
            pid = str(args.get("plugin_id") or "").strip()
            srv = str(args.get("server") or "").strip()
            q_kw = str(args.get("query") or "").strip().lower()
            if not pid:
                state = plugins.state()
                listed = []
                for p_id, meta in (state.get("plugins") or {}).items():
                    if not isinstance(meta, dict) or meta.get("removed"):
                        continue
                    servers = [s.get("name") for s in (meta.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                    name = str(meta.get("name") or p_id)
                    if q_kw and q_kw not in f"{p_id} {name} {' '.join(servers)}".lower():
                        continue
                    enabled_for_turn = False
                    if meta.get("remoteEnabled"):
                        try:
                            plugins.authorized(conv_id, p_id, "remoteEnabled")
                            enabled_for_turn = True
                        except Exception:
                            enabled_for_turn = False
                    listed.append({
                        "pluginId": p_id,
                        "name": name,
                        "remoteEnabled": bool(meta.get("remoteEnabled")),
                        "enabledForTurn": enabled_for_turn,
                        "servers": servers,
                    })
                return {
                    "ok": True,
                    "count": len(listed),
                    "plugins": listed,
                    "hint": "传入 plugin_id（及可选 server）即可查看该插件下的具体 MCP 工具与 schema_hash。",
                }
            if not srv:
                meta = (plugins.state().get("plugins") or {}).get(pid) or {}
                servers = [s.get("name") for s in (meta.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                if not servers:
                    return {"ok": False, "code": "plugin_no_server", "error": f"插件 {pid} 未声明可用 MCP 服务"}
                srv = servers[0]
            res = plugin_runtime.invoke(conv_id, "inspect", {"plugin_id": pid, "server": srv}, lambda: None)
            if q_kw and isinstance(res, dict) and isinstance(res.get("tools"), list):
                res = dict(res, tools=[
                    t for t in res["tools"]
                    if q_kw in f"{t.get('name', '')} {t.get('description', '')}".lower()
                ])
            return dict(res, ok=True) if isinstance(res, dict) else {"ok": True, "result": res}

        if tool_name == "modot_call_plugin_tool":
            from .. import plugin_runtime, plugins
            pid = str(args.get("plugin_id") or "").strip()
            t_name = str(args.get("tool") or "").strip()
            srv = str(args.get("server") or "").strip()
            shash = str(args.get("schema_hash") or "").strip()
            t_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
            if not srv:
                meta = (plugins.state().get("plugins") or {}).get(pid) or {}
                servers = [s.get("name") for s in (meta.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                if not servers:
                    return {"ok": False, "code": "plugin_no_server", "error": f"插件 {pid} 未找到可用 MCP 服务"}
                srv = servers[0]
            if not shash:
                insp = plugin_runtime.invoke(conv_id, "inspect", {"plugin_id": pid, "server": srv}, lambda: None)
                matched = next((t for t in (insp.get("tools") or []) if isinstance(t, dict) and t.get("name") == t_name), None)
                if not matched or not matched.get("schemaHash"):
                    return {"ok": False, "code": "plugin_tool_not_found", "error": f"插件 {pid}/{srv} 未暴露工具 {t_name}"}
                shash = str(matched["schemaHash"])
            return plugin_runtime.invoke(
                conv_id,
                "call",
                {"plugin_id": pid, "server": srv, "tool": t_name, "schema_hash": shash, "arguments": t_args},
                lambda: None,
            )

        if tool_name == "modot_list_scheduled_tasks":
            from .. import scheduled_tasks
            return scheduled_tasks.agent_invoke(conv_id, "schedule-list", {}, sv, lambda: None)

        if tool_name == "modot_create_scheduled_task":
            from .. import scheduled_tasks
            sched_obj = args.get("schedule") if isinstance(args.get("schedule"), dict) else {}
            instructions = str(args.get("instructions") or args.get("prompt") or "").strip()
            freq = str(args.get("frequency") or sched_obj.get("frequency") or sched_obj.get("kind") or "").strip().lower()
            t_str = str(args.get("time") or sched_obj.get("time") or "").strip()
            mapped: dict[str, Any] = {
                "title": str(args.get("title") or "").strip(),
                "instructions": instructions,
                "frequency": freq,
                "time": t_str,
            }
            for k in ("date", "weekday", "timezone", "enabled", "target_scope", "project_id", "use_current_worktree", "mode", "write", "execute"):
                val = args.get(k) if k in args else sched_obj.get(k)
                if val is not None:
                    mapped[k] = val
            mp_id = str(args.get("model_profile_id") or "").strip()
            if not mp_id and args.get("engine"):
                mp_id = f"cli:{str(args['engine']).strip().lower()}:"
            if mp_id:
                mapped["model_profile_id"] = mp_id
            res = scheduled_tasks.agent_invoke(conv_id, "schedule-create", mapped, sv, lambda: None)
            if isinstance(res, dict) and res.get("ok"):
                res = dict(res, approvedByHuman=True)
            return res

        if tool_name == "modot_delete_scheduled_task":
            from .. import scheduled_tasks
            del_args: dict[str, Any] = {
                "plan_id": str(args.get("plan_id") or "").strip(),
                "delete_conversation": bool(args.get("delete_conversation", True)),
            }
            if args.get("expected_revision") is not None:
                del_args["expected_revision"] = int(args["expected_revision"])
            res = scheduled_tasks.agent_invoke(conv_id, "schedule-delete", del_args, sv, lambda: None)
            if isinstance(res, dict) and res.get("ok"):
                res = dict(res, approvedByHuman=True)
            return res

        if tool_name == "modot_inspect_worker_plugins":
            from ..worker_plugins import invoke as wp_invoke
            return wp_invoke(conv_id, "worker-discover", {}, sv, validate_live=lambda: None)

        if tool_name == "modot_delegate_plugin_worker":
            from ..worker_plugins import invoke as wp_invoke
            return wp_invoke(conv_id, "worker-delegate", args, sv, validate_live=lambda: None)

        if tool_name == "modot_publish_artifact":
            from .. import artifacts
            mime = str(args.get("mime_type") or "").strip().lower()
            fname = str(args.get("filename") or "").strip().lower()
            if mime in {"text/html", "application/xhtml+xml"} or fname.endswith((".html", ".htm")):
                fmt = "html"
            elif mime == "image/svg+xml" or fname.endswith(".svg"):
                fmt = "svg"
            elif mime in {"application/json", "text/json"} or fname.endswith(".json"):
                fmt = "json"
            elif mime in {"text/csv", "application/csv"} or fname.endswith(".csv"):
                fmt = "csv"
            elif mime == "text/plain" or fname.endswith(".txt"):
                fmt = "text"
            else:
                fmt = "markdown"
            art_body = {
                "title": str(args.get("title") or "产物"),
                "text": str(args.get("content") or args.get("text") or ""),
                "format": fmt,
            }
            if args.get("artifact_id"):
                art_body["artifactId"] = str(args["artifact_id"])
            if args.get("expected_version"):
                art_body["expectedVersion"] = str(args["expected_version"])
            art_source = {
                "actor": "agent",
                "tool": "modot_publish_artifact",
                "actionId": action_id,
                "runId": call_ctx["runId"],
            }
            res = artifacts.publish(conv_id, art_body, art_source)
            return dict(res, ok=True) if isinstance(res, dict) else {"ok": True, "artifact": res}

        if tool_name == "modot_open_workroom_file":
            from .. import project_workroom, projects
            from ..session import Session
            d = sv._resolve_sid(conv_id) if sv else None
            if not d:
                return {"ok": False, "code": "session_not_found", "error": "会话目录不存在"}
            thread = W.registry()["threads"].get(conv_id) or {}
            ws_root = Path(W.workspace(thread["workspaceId"])["path"]) if thread.get("workspaceId") else Path(d)
            raw_req_path = str(args.get("path") or "").strip()
            if not raw_req_path:
                return {"ok": False, "code": "invalid_file_link", "error": "请提供要打开的文件路径", "httpStatus": 400}
            # P0 安全边界：无论传入相对路径还是系统绝对路径，解析后的真实路径必须落在当前会话或项目工作目录根路径之下
            allowed_roots: list[Path] = []
            try:
                sc = projects.scope(conv_id)
                for r in (sc.get("resources") or []):
                    if r.get("kind") == "code" and r.get("path"):
                        allowed_roots.append(Path(r["path"]).resolve())
            except Exception:
                pass
            if isinstance(thread.get("workResource"), dict) and thread["workResource"].get("path"):
                allowed_roots.append(Path(thread["workResource"]["path"]).resolve())
            try:
                att_dir = (W.home().resolve() / "attachments" / str(conv_id)).resolve()
                if att_dir.is_dir():
                    allowed_roots.append(att_dir)
            except OSError:
                pass
            allowed_roots.append(ws_root.resolve())
            primary_root = allowed_roots[0]
            cand = Path(raw_req_path).expanduser()
            if cand.is_absolute():
                resolved_target = cand.resolve(strict=False)
            else:
                resolved_target = (primary_root / cand).resolve(strict=False)
            in_allowed_root = False
            for ar in allowed_roots:
                try:
                    resolved_target.relative_to(ar)
                    in_allowed_root = True
                    break
                except ValueError:
                    continue
            if not in_allowed_root:
                return {
                    "ok": False,
                    "code": "invalid_file_link",
                    "error": "禁止打开当前会话/项目工作目录之外的路径（已拦截越界路径）",
                    "httpStatus": 403,
                }
            sess = Session(Path(d))
            sess.run_id = call_ctx["runId"]
            return project_workroom.request_file_open(sess, ws_root, raw_req_path, line=args.get("line"))

        if tool_name == "modot_start_application":
            from .. import previews, projects
            thread = W.registry()["threads"].get(conv_id) or {}
            root = W.workspace(thread["workspaceId"])["path"]
            allowed_keys = {
                "resource_id", "argv", "expected_revision", "requested_port",
                "ready_path", "entry_path", "directory", "env", "open_in_browser",
            }
            p_args = {k: v for k, v in args.items() if k in allowed_keys and v is not None}
            sc = projects.scope(conv_id)
            code_res = None
            if p_args.get("resource_id"):
                code_res = next((r for r in (sc.get("resources") or []) if r.get("id") == p_args["resource_id"]), None)
            else:
                code_res = next((r for r in (sc.get("resources") or []) if r.get("kind") == "code" and r.get("id")), None)
                if code_res:
                    p_args["resource_id"] = code_res["id"]
            if not code_res or not code_res.get("path"):
                return {
                    "ok": False,
                    "code": "no_code_resource",
                    "error": "当前会话未绑定代码仓库，无法托管应用预览。普通会话请直接启动本地服务后用 desktop_open_page 打开 URL。",
                }
            target_ws = W.register(code_res["path"])
            git_st = W.git_status(target_ws, reuse=True)
            if not git_st.get("available"):
                return {
                    "ok": False,
                    "code": "git_repository_required",
                    "error": "modot_start_application 仅支持托管 Git 项目仓库；当前普通会话目录不是 Git 仓库，请先自行启动本地服务后直接调用 desktop_open_page 打开对应 http://127.0.0.1:<端口> 地址。",
                }
            if not p_args.get("expected_revision"):
                p_args["expected_revision"] = git_st.get("revision") or "non-git"
            raw_argv = p_args.get("argv")
            if isinstance(raw_argv, list) and raw_argv and isinstance(raw_argv[0], str):
                cmd0 = raw_argv[0].strip()
                if cmd0.lower() in {"python", "python3", "py"}:
                    found_py = shutil.which(cmd0) or ""
                    if (not found_py) or ("windowsapps" in found_py.lower()):
                        bundled_py = tool_python() or sys.executable
                        if bundled_py:
                            p_args["argv"] = [bundled_py, *raw_argv[1:]]
            try:
                return previews.invoke(root, "preview-start", validate_live=lambda: None, **p_args)
            except W.Problem as pv_exc:
                if pv_exc.code == "sandbox_transport":
                    return {
                        "ok": False,
                        "code": "sandbox_transport",
                        "httpStatus": pv_exc.status,
                        "error": (
                            f"{pv_exc.message}请将该会话切换为「完全访问权限」（或在「设置 → 权限」开启「跨项目派生会话继承父会话权限」），"
                            "或自行启动本地服务后调用 desktop_open_page 打开对应 URL。"
                        ),
                    }
                raise

        if tool_name == "modot_test_workroom":
            from .. import projects, test_workroom
            d = sv._resolve_sid(conv_id) if sv else None
            state = W.read(Path(d) / "session.json") if d else {}
            task_id = (state.get("taskInput") or {}).get("id") or conv_id
            reg = W.registry()
            threads_map = reg.get("threads") or {}
            thread = threads_map.get(conv_id) or {}
            project_id = str(thread.get("projectId") or "").strip()
            # 优先使用当前会话实际绑定的代码目录 / Git Worktree 路径，而非内部对话记录目录，确保技术栈探测准确
            ws_path = None
            try:
                sc_tw = projects.scope(conv_id)
                code_tw = next((r for r in (sc_tw.get("resources") or []) if r.get("kind") == "code" and r.get("path")), None)
                if code_tw and Path(code_tw["path"]).is_dir():
                    ws_path = code_tw["path"]
            except Exception:
                ws_path = None
            if not ws_path:
                ws_path = (reg["workspaces"].get(thread.get("workspaceId")) or {}).get("path")

            op = str(args.get("operation") or "list").strip().lower()
            sc_id = args.get("scenario_id")
            sc_def = args.get("definition")
            exp_ver = args.get("expected_version")
            # 项目内会话默认共享 `project:<project_id>` 场景库，普通会话保留会话级桶
            primary_ident = f"project:{project_id}" if project_id else conv_id
            primary_task = "shared" if project_id else task_id

            def _related_buckets() -> list[tuple[str, str, str]]:
                """收集同项目历史会话桶与当前总控直接监督的子会话（及其项目）桶，用于只读共享。"""
                buckets: list[tuple[str, str, str]] = []
                seen_b: set[tuple[str, str]] = {(primary_ident, primary_task)}
                if project_id and (conv_id, task_id) not in seen_b:
                    seen_b.add((conv_id, task_id))
                    buckets.append((conv_id, task_id, "session"))
                for tid, th in threads_map.items():
                    if not isinstance(th, dict) or tid == conv_id:
                        continue
                    hf = th.get("handoffFrom") if isinstance(th.get("handoffFrom"), dict) else {}
                    so = th.get("subtaskOf") if isinstance(th.get("subtaskOf"), dict) else {}
                    is_child = (hf.get("conversationId") == conv_id or so.get("conversationId") == conv_id)
                    same_proj = bool(project_id and str(th.get("projectId") or "") == project_id)
                    if not (is_child or same_proj):
                        continue
                    c_pid = str(th.get("projectId") or "").strip()
                    if c_pid and (f"project:{c_pid}", "shared") not in seen_b:
                        seen_b.add((f"project:{c_pid}", "shared"))
                        buckets.append((f"project:{c_pid}", "shared", "project"))
                    c_dir = sv._resolve_sid(tid) if sv else None
                    c_state = W.read(Path(c_dir) / "session.json") if c_dir else {}
                    c_task = (c_state.get("taskInput") or {}).get("id") or tid
                    if (tid, c_task) not in seen_b:
                        seen_b.add((tid, c_task))
                        buckets.append((tid, c_task, "child" if is_child else "project"))
                    if (tid, tid) not in seen_b:
                        seen_b.add((tid, tid))
                        buckets.append((tid, tid, "child" if is_child else "project"))
                return buckets

            if op == "list":
                res = test_workroom.manage(
                    primary_ident, primary_task,
                    operation="list",
                    workspace_path=ws_path,
                )
                merged = list(res.get("scenarios") or [])
                seen_ids = {s.get("id") for s in merged if isinstance(s, dict)}
                for s in merged:
                    if isinstance(s, dict) and s.get("source") == "task" and project_id:
                        s["source"] = "project"
                for b_ident, b_task, b_scope in _related_buckets():
                    try:
                        extra = test_workroom.manage(b_ident, b_task, operation="list")
                    except Exception:
                        continue
                    for s in (extra.get("scenarios") or []):
                        if not isinstance(s, dict) or s.get("source") == "builtin":
                            continue
                        sid_k = s.get("id")
                        if sid_k and sid_k not in seen_ids:
                            seen_ids.add(sid_k)
                            s_copy = dict(s)
                            if b_scope in {"project", "child"}:
                                s_copy["source"] = "project" if b_scope == "project" else "child"
                            merged.append(s_copy)
                res["scenarios"] = merged
                return res

            if op == "read":
                try:
                    res = test_workroom.manage(
                        primary_ident, primary_task,
                        operation="read",
                        scenario_id=sc_id,
                        version=args.get("version"),
                        workspace_path=ws_path,
                    )
                    if project_id and res.get("source") == "task":
                        res["source"] = "project"
                    return res
                except W.Problem as err:
                    if err.code != "scenario_missing" or (isinstance(sc_id, str) and sc_id.startswith("builtin:")):
                        raise
                    for b_ident, b_task, b_scope in _related_buckets():
                        try:
                            res = test_workroom.manage(
                                b_ident, b_task,
                                operation="read",
                                scenario_id=sc_id,
                                version=args.get("version"),
                                workspace_path=ws_path,
                            )
                            if b_scope in {"project", "child"}:
                                res["source"] = "project" if b_scope == "project" else "child"
                            return res
                        except W.Problem:
                            continue
                    raise

            if op == "delete":
                try:
                    return test_workroom.manage(
                        primary_ident, primary_task,
                        operation="delete",
                        scenario_id=sc_id,
                        expected_version=exp_ver,
                        workspace_path=ws_path,
                    )
                except W.Problem as err:
                    if project_id and err.code == "scenario_missing":
                        return test_workroom.manage(
                            conv_id, task_id,
                            operation="delete",
                            scenario_id=sc_id,
                            expected_version=exp_ver,
                            workspace_path=ws_path,
                        )
                    raise

            res = test_workroom.manage(
                primary_ident, primary_task,
                operation=op,
                scenario_id=sc_id,
                definition=sc_def,
                expected_version=exp_ver,
                workspace_path=ws_path,
            )
            if project_id and isinstance(res, dict) and res.get("source") == "task":
                res["source"] = "project"
            return res

        if tool_name in {"modot_atlas_show_graph", "modot_atlas_record_turn"}:
            from .. import atlas_annotations, native_atlas, native_atlas_preview, projects
            scope = projects.scope(conv_id)
            code_res = next((r for r in (scope.get("resources") or []) if r.get("kind") == "code"), None)
            if not code_res:
                return {"ok": False, "code": "no_code_resource", "error": "当前会话未绑定代码仓库，无法操作 Atlas 图谱"}
            auth = native_atlas.authority(conv_id, code_res["id"], scope["revision"])
            if tool_name == "modot_atlas_show_graph":
                _, after, _, graph = native_atlas_preview.annotation_graph(auth)
                return {
                    "ok": True,
                    "revision": after.revision,
                    "overview": graph.get("overview"),
                    "modules": [
                        {
                            "id": m.get("id"),
                            "name": m.get("name"),
                            "summary": m.get("summary"),
                            "fileCount": m.get("fileCount"),
                        }
                        for m in (graph.get("modules") or [])[:40]
                    ],
                    "relationCount": len(graph.get("relations") or []),
                }
            from atlas_core.shared_projects import resolve_git_repository as _resolve_git_repo
            if _resolve_git_repo(Path(auth["path"])) is None:
                return {
                    "ok": False,
                    "code": "not_git_repo",
                    "error": "当前目录未绑定 Git 仓库：Atlas 仅将绑定 Git 的仓库纳入项目管理与变更轮次记录。",
                }
            ba = args.get("before_after")
            ba_obj = None
            if isinstance(ba, dict) and ba.get("before") and ba.get("after"):
                ba_obj = {"before": str(ba["before"]), "after": str(ba["after"])}
            elif isinstance(ba, str) and ba.strip():
                if "->" in ba:
                    left, right = ba.split("->", 1)
                    ba_obj = {"before": left.strip(), "after": right.strip()}
                else:
                    ba_obj = {"before": "修改前行为", "after": ba.strip()}
            rec_opts: dict[str, Any] = {}
            summary_parts: list[str] = []
            if args.get("summary"):
                summary_parts.append(str(args["summary"]).strip())
            if ba_obj:
                rec_opts["before_after"] = ba_obj
            raw_flows = list(args["flows"]) if isinstance(args.get("flows"), list) else []
            raw_risks = list(args["risks"]) if isinstance(args.get("risks"), list) else []
            if raw_flows or raw_risks:
                default_path = ""
                try:
                    before_snap, after_snap, _, _ = native_atlas_preview.workspace_sources(auth)
                    changed_candidates = sorted(
                        p for p in (set(after_snap.files) | set(before_snap.files))
                        if before_snap.files.get(p) != after_snap.files.get(p)
                    )
                    if changed_candidates:
                        default_path = changed_candidates[0]
                    elif after_snap.files:
                        default_path = sorted(after_snap.files)[0]
                except Exception:
                    default_path = ""
                norm_flows: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_flows[:6]):
                    if isinstance(item, dict) and item.get("title") and isinstance(item.get("steps"), list) and item["steps"]:
                        norm_flows.append(item)
                    elif isinstance(item, str) and item.strip():
                        txt = item.strip()
                        if default_path:
                            norm_flows.append({
                                "id": f"flow-{idx + 1}",
                                "title": txt[:100],
                                "steps": [{"path": default_path, "label": txt[:120]}],
                            })
                        else:
                            summary_parts.append(f"链路：{txt[:100]}")
                norm_risks: list[dict[str, Any]] = []
                for item in raw_risks[:12]:
                    if isinstance(item, dict) and item.get("path") and item.get("note"):
                        norm_risks.append(item)
                    elif isinstance(item, str) and item.strip():
                        txt = item.strip()
                        if default_path:
                            norm_risks.append({
                                "path": default_path,
                                "severity": "warn",
                                "note": txt[:220],
                            })
                        else:
                            summary_parts.append(f"风险：{txt[:100]}")
                if norm_flows:
                    rec_opts["flows"] = norm_flows
                if norm_risks:
                    rec_opts["risks"] = norm_risks
            if summary_parts:
                rec_opts["summary"] = "；".join(p for p in summary_parts if p)[:300]
            if args.get("topic_id"):
                rec_opts["topic_id"] = str(args["topic_id"])
            if args.get("topic_title"):
                rec_opts["topic_title"] = str(args["topic_title"])
            return {
                "ok": True,
                "turn": atlas_annotations.record_turn(
                    auth,
                    title=str(args.get("title") or "外部 CLI 轮次"),
                    kind=str(args.get("kind") or "behavior"),
                    **rec_opts,
                ),
            }

        return {"ok": False, "code": "unhandled_tool", "error": f"暂未实现该 MCP 桥接工具：{tool_name}"}
    except W.Problem as prob:
        return {"ok": False, "code": prob.code, "error": prob.message, "httpStatus": prob.status}
    except Exception as exc:
        return {"ok": False, "code": "mcp_tool_error", "error": str(exc)}
    finally:
        reset_call(tok)
