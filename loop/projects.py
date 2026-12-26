"""Project membership and explicit read scopes, shared by user API and model tools."""

# 主要引用方包括 `workbench.py` 和 `tools.py`。
# 项目登记提供资料来源；会话选择决定当前范围；运行快照记录本轮开始时见到的授权。
# 工作间展示当前范围，Agent 读写还会与运行快照交叉核对。

from pathlib import Path
from .windows_paths import io_path, resolve_path
import time
import uuid
import json
import hashlib
import os
import stat
from . import workbench as W
from .filelock import read_text


def project(ident, *, active=False):
    value = W.registry().get("projects", {}).get(ident)
    if not value:
        raise W.Problem("not_found", "项目不存在", 404)
    if active and value.get("removed"):
        raise W.Problem("project_removed", "该项目已从列表移除，请先恢复", 409)
    return value


def _snapshot_path(ident):
    return W.home() / "conversation-snapshots" / (W.digest(ident.encode("utf-8")) + ".json")


def resource_snapshot(thread):
    """Read the captured grants for this conversation, including older inline records."""
    ident = thread["id"]
    try:
        row = json.loads(read_text(_snapshot_path(ident)))
        value = row["snapshot"]
        if (row["conversationId"] != ident or not isinstance(value, dict)
                or not isinstance(value.get("resources"), list)):
            raise ValueError("invalid conversation snapshot")
        return value
    except FileNotFoundError:
        return thread.get("resourceSnapshot")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise W.Problem("snapshot_unavailable", "本轮资料快照不可读取，请核对后重试", 503) from error


def with_resource_snapshot(thread):
    captured = resource_snapshot(thread)
    return dict(thread, resourceSnapshot=captured) if captured is not None else thread


def conversation(ident):
    value = W.registry()["threads"].get(ident)
    if not value or not value.get("projectless"):
        raise W.Problem("not_found", "对话不存在", 404)
    if value.get("deletionPending"):
        raise W.Problem("archive_cleanup_pending", "会话正在删除", 409)
    return with_resource_snapshot(value)


def checkout_bindings(thread):
    """同一项目根可以保留多个任务的工作树，只有当前绑定可以参与本轮读写。"""
    yield from thread.get("codeWorktrees", {}).items()
    for origin, parked in thread.get("parkedWorktrees", {}).items():
        for binding in parked.values():
            yield origin, binding


# resource 是会话工作树绑定的 ID，origin 是它在项目中替代的资料 ID。
# 当前范围只解析 active 绑定，证据回读可解析 used 记录。
def code_checkout(thread, resource, *, historical=False):
    for origin, binding in checkout_bindings(thread):
        if binding["id"] != resource or binding["projectId"] != thread.get("projectId"):
            continue
        source = project(binding["projectId"])["resources"].get(origin)
        if (not source or source["path"] != binding["sourcePath"]
                or origin not in thread.get("resourceIds", [])
                or not (binding.get("used") if historical else binding.get("active"))):
            return None
        return dict(source, id=resource, path=binding["path"], worktreeOf=origin,
                    name=binding.get("name") or source["name"])
    return None


def retained_code(ident, resource_id):
    thread = conversation(ident)
    own = thread.get('workResource')
    if own and own['id'] == resource_id and own.get('permission') == 'read':
        if scheduled := thread.get("scheduledRun"):
            from .scheduled_execution import scoped_resource

            return scoped_resource(scheduled, None, own)
        return own
    if not thread.get("projectId"):
        return None
    resource = code_checkout(thread, resource_id, historical=True)
    if not resource and resource_id in thread.get("resourceIds", []):
        resource = project(thread["projectId"])["resources"].get(resource_id)
    if resource:
        resource = _preset_resources(thread, project(thread['projectId']), {resource_id:resource})[resource_id]
    if resource and resource["kind"] == "code" and resource["permission"] == "read":
        if scheduled := thread.get("scheduledRun"):
            from .scheduled_execution import scoped_resource

            return scoped_resource(scheduled, thread["projectId"], resource)
        return resource
    return None


def switched_code(thread, resource_id):
    return any(binding.get("used") and binding["projectId"] == thread.get("projectId")
               and resource_id in {origin, binding["id"]}
               for origin, binding in checkout_bindings(thread))


# 项目成员关系不等于资料授权：这里只返回会话明确选中的资源，读取/写入仍分别校验能力。
def scope(ident):
    return _scope(conversation(ident))


def _preset_resources(thread, owner, available):
    """Directory flags from old clients do not override the current chat preset."""
    from .project_download import accepts_thread
    from .permissions import profile

    if not accepts_thread(dict(thread, archived=False)):
        return available
    full = profile(thread["id"])["mode"] == "full"
    primary = (owner or {}).get("folderResourceId")
    result = {}
    for key, resource in available.items():
        main = (resource.get("worktreeOf") or resource["id"]) == primary
        if resource["kind"] != "attachment" and (main or full):
            resource = dict(resource, permission="read")
            resource.pop("permissionAt", None)
            if resource['kind'] == 'code' and thread.get('archived'):
                resource.update(write=False, execute=False)
            elif full and not main and resource["kind"] == "code":
                resource.update(write=True, execute=True)
        result[key] = resource
    return result


# t 是已加载资料快照的会话记录。resourceIds 仍按项目原资料 ID 选择；
# 对已绑定工作树的项，实际返回的资源 ID 和路径来自该检出目录。
def _scope(t):
    p = project(t["projectId"]) if t.get("projectId") else None
    selected = t.get("resourceIds", [])
    available = dict((p or {}).get("resources", {}))
    if not p and t.get('workResource'):
        available[t['workResource']['id']] = t['workResource']
    available.update(t.get("attachments", {}))
    for origin, binding in t.get("codeWorktrees", {}).items():
        checkout = code_checkout(t, binding["id"])
        if checkout:
            available[origin] = checkout
    available = _preset_resources(t, p, available)
    scheduled = t.get("scheduledRun")
    if scheduled:
        from .scheduled_execution import scoped_resource

        available = {key: limited for key, resource in available.items()
                     if (limited := scoped_resource(scheduled, t.get("projectId"), resource)) is not None}
    # 历史工作树只为回查旧证据保留，不能替代当前 active 工作树成为新的执行目标。
    historic = []
    for origin, binding in checkout_bindings(t):
        if not binding.get("used") or origin not in selected or origin not in available:
            continue
        item = (p or {}).get("resources", {}).get(origin) if binding.get("active") else code_checkout(t, binding["id"], historical=True)
        if item:
            item = _preset_resources(t, p, {origin:item})[origin]
        if item and scheduled:
            item = scoped_resource(scheduled, t.get("projectId"), item)
        if item and item["permission"] == "read":
            historic.append(dict(item, name=item["name"] + (" · 历史工作树" if item.get("worktreeOf") else " · 历史本地")))
    value = {
        "projectId": p["id"] if p else None,
        "resources": [item for rid, item in available.items() if rid in selected],
        "historicCode": historic,
        "lastRun": t.get("resourceSnapshot"),
        "loaded": False,
    }
    if p and not p.get("removed") and p.get("folderResourceId"):
        value["folderResourceId"] = p["folderResourceId"]
    value["revision"] = W.digest(
        json.dumps(
            {
                "projectId": value["projectId"],
                "ids": selected,
                # Reading a resource or completing a parser job does not change
                # the user's selection or grant. Only scope-bearing fields do.
                "resources": [
                    {
                        key: r[key]
                        for key in (
                            "id",
                            "path",
                            "file",
                            "hash",
                            "mime",
                            "kind",
                            "permission",
                            "permissionAt",
                            "status",
                            "write",
                            "execute",
                        )
                        if key in r
                    }
                    for r in value["resources"]
                ],
            },
            sort_keys=True,
        ).encode()
    )
    if folder_id := value.get("folderResourceId"):
        access = _checkout_access(t, value["resources"], folder_id)
        if access:
            value["checkoutAccess"] = access
    return value


def _checkout_access(thread, resources, folder_id):
    """Resolve the selected ordinary project's primary checkout for this preset."""
    if any(thread.get(key) for key in (
        "readonlyEvidence", "subtaskOf", "scheduledPlanId", "scheduledRun",
        "archived", "activeDelegation",
    )):
        return None
    root = next((row for row in resources
                 if row["kind"] == "code" and row["permission"] == "read"
                 and (row.get("worktreeOf") or row["id"]) == folder_id), None)
    if root is None:
        return None
    from .permissions import profile

    if profile(thread["id"])["sandboxMode"] != "read-only":
        return dict(resourceId=root["id"])
    return None


def checkout_grant_changed(scope, resource):
    """Honor legacy additional-scope records, without reviving a primary-directory gate."""
    frozen = (scope.get("lastRun") or {}).get("checkoutAccess")
    return bool(frozen and "permissionAt" in frozen and frozen["resourceId"] == resource["id"]
                and scope.get('checkoutAccess', {}).get('resourceId') != resource['id']
                and frozen.get("permissionAt") != resource.get("permissionAt"))


def run_code_permissions(scope, resource, captured, *, inherit_checkout=False):
    """Combine explicitly granted capabilities with the current, frozen preset grant."""
    planned = scope.get("checkoutAccess")
    frozen = (scope.get("lastRun") or {}).get("checkoutAccess")
    same_checkout = bool(frozen and planned and frozen['resourceId'] == planned['resourceId'])
    if frozen and frozen["resourceId"] == resource["id"] and not same_checkout:
        return dict(write=False, execute=False)
    inherited = bool(inherit_checkout and planned and planned["resourceId"] == resource["id"]
                     and same_checkout)
    return {
        key: inherited or bool(resource.get(key) and captured.get(key))
        for key in ("write", "execute")
    }


def history_read_resources(ident):
    """Intersect the selected live grants with the grants frozen for this run."""
    selected = scope(ident)
    return _live_reads(selected)


def _live_reads(selected):
    frozen = {r["id"]: r for r in (selected.get("lastRun") or {}).get("resources", [])}
    return {r["id"]: r for r in selected["resources"]
            if r.get("permission") == "read" and r["id"] in frozen
            and frozen[r["id"]].get("permission") == "read" and not checkout_grant_changed(selected, r)
            and r.get("path") and r["path"] == frozen[r["id"]].get("path")}


def reclaimed_receipts(thread, selected):
    """只核对已回收检出的历史身份。目录撤权、移出项目或改绑路径后，不再提供凭据。"""
    records = thread.get("reclaimedCheckouts")
    if not records or not thread.get("projectId"):
        return {}
    owner = project(thread["projectId"])
    if owner.get("removed"):
        return {}
    readable = {r.get("worktreeOf") or r["id"] for r in selected["resources"]
                if r["kind"] == "code" and r["permission"] == "read"}
    result = {}
    for rid, record in records.items():
        origin = record["origin"]
        source = owner["resources"].get(origin)
        if (record["projectId"] != thread["projectId"] or origin not in readable or not source
                or W.digest(source["path"].encode()) != record["sourceVersion"]):
            continue
        result[rid] = dict(id=rid, kind="code", permission="read", receiptOnly=True, worktreeOf=origin,
                           name=record["name"], pathVersion=record["pathVersion"])
    return result


def receipt_resources(ident, reader_id=None):
    """仅用于历史回执。共享项目根可核对来源会话用过的检出，不给调用者增加实时目录。"""
    thread = conversation(ident)
    selected = _scope(thread)
    allowed = _live_reads(selected)
    reader = history_read_resources(reader_id) if reader_id else allowed
    # 切树后两边的检出编号可能不同。逐仓取交集，主仓授权不能代替附加仓授权。
    roots = {r.get("worktreeOf") or r["id"]: r for r in selected["resources"]
             if r["kind"] == "code" and r["permission"] == "read"}
    shared = roots.keys() & {r.get("worktreeOf") or r["id"] for r in reader.values() if r["kind"] == "code"}
    owner = project(selected["projectId"]) if shared and selected["projectId"] else None
    if owner and not owner.get("removed"):
        # 来源会话手动切树后不必再发一轮消息。停放和已回收的树只供读取历史。
        for item in [*roots.values(), *selected["historicCode"], *reclaimed_receipts(thread, selected).values()]:
            rid = item["id"]
            origin = item.get("worktreeOf") or rid
            if origin not in shared:
                continue
            name = item["name"] if item is roots[origin] else item["name"].removesuffix(" · 历史工作树")
            grant = allowed.get(rid) or dict(item, receiptOnly=True)
            allowed[rid] = dict(grant, repositoryId=origin, repositoryName=owner["resources"][origin]["name"],
                                checkoutName=name if item.get("worktreeOf") else "项目原目录")
    else:
        shared.clear()
    if reader_id:
        allowed = {rid: r for rid, r in allowed.items()
                   if (r.get("worktreeOf") or rid) in shared
                   or (rid in reader and reader[rid]["path"] == r["path"])}
    return allowed


def read_bindings(resources):
    """Stable identity of each readable directory, without exposing its local path."""
    return {r["id"]: W.digest(r["path"].encode()) if r.get("path") else r.get("pathVersion")
            for r in resources if r.get("permission", "read") == "read"}


def request_snapshots(directory, run, role):
    """一次读出同一轮、同一角色的请求和资料身份，供历史动作与公开答复核对。"""
    import re
    if isinstance(run, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', run):
        for path in (Path(directory) / 'context-requests').glob(run + '-*.json'):
            try:
                snap = json.loads(read_text(path))
                if snap.get('runId') == run and snap.get('role') == role:
                    yield snap, read_bindings(snap['resourceScope']['resources'])
            except (OSError, ValueError, TypeError, KeyError):
                continue


def _request_grants(directory, run, role):
    for snap, reads in request_snapshots(directory, run, role):
        yield snap.get('at', 0), reads


def retained_run_reads(directory, run, role):
    """Read a frozen request scope. Older snapshots retained resource IDs only."""
    return next((reads for _, reads in _request_grants(directory, run, role)), None)


def action_reads(directory, action, cache):
    """同一运行可反复切树。按动作开始前的请求取证，回查一页只解析每轮一次。"""
    run, role = action.get('runId'), action.get('role')
    key = ('requests', run, role)
    if key not in cache:
        cache[key] = sorted(_request_grants(directory, run, role), key=lambda item: item[0], reverse=True)
    started = action.get('startedAt') or action.get('finishedAt')
    return next((grants for at, grants in cache[key] if not started or at <= started), None)


def covers_reads(current, previous):
    return all(rid in current and (binding is None or current[rid] == binding)
               for rid, binding in previous.items())


# 会话路由在 body 提交候选项目和资源清单。先确认会话允许调整且当前轮已结束，
# 再把前端传回的工作树 ID 归一到项目原资料 ID，保持 resourceIds 的持久化口径。
def set_scope(ident, body, sv):
    t = conversation(ident)
    if t.get("scheduledPlanId"):
        raise W.Problem("schedule_scope_managed", "请在计划设置里调整定时任务的资料范围", 409)
    from .subtasks import ensure_send
    ensure_send(ident)
    if t.get('activeDelegation'):
        from . import delegations
        delegations.ensure_send_allowed(ident)
    d = sv._resolve_sid(ident)
    if d and W.RT.status(d)["active"]:
        raise W.Problem("active_run", "请等待本轮结束后调整资料范围", 409)
    pid = body.get("projectId")
    p = project(pid) if pid else None
    ids = body.get("resourceIds", [])
    from .attachments import _max_attachment_count

    max_attachments = _max_attachment_count()
    if (
        not isinstance(ids, list)
        or len(ids) > 100 + max_attachments
        or any(not isinstance(i, str) for i in ids)
    ):
        raise W.Problem("invalid_scope", "资料选择无效")
    thread_attachments = t.get("attachments", {})
    non_attachment_ids = [rid for rid in ids if rid not in thread_attachments]
    attachment_ids_in_body = [rid for rid in ids if rid in thread_attachments]
    if len(non_attachment_ids) > 100 or len(attachment_ids_in_body) > max_attachments:
        raise W.Problem("invalid_scope", "资料选择无效")
    if pid == t.get("projectId"):
        origins = {binding["id"]: origin for origin, binding in t.get("codeWorktrees", {}).items()
                   if binding["projectId"] == pid}
        ids = [origins.get(rid, rid) for rid in ids]
    ids = list(
        dict.fromkeys(
            ids
            + [
                r["id"]
                for r in thread_attachments.values()
                if r["permission"] == "read"
            ]
        )
    )
    own = t.get('workResource') if not pid else None
    if own and own.get('permission') == 'read' and own['id'] not in ids:
        ids.append(own['id'])
    for ident_r in ids:
        r = (p or {}).get("resources", {}).get(ident_r) or t.get("attachments", {}).get(
            ident_r
        )
        if not r and own and own['id'] == ident_r:
            r = own
        if r:
            r = _preset_resources(t, p, {ident_r: r})[ident_r]
        if not r or r["permission"] != "read":
            raise W.Problem("resource_denied", "资料未获读取授权或不属于此项目", 403)
    def update(data):
        thread = data["threads"][t["id"]]
        if pid and pid != thread.get("projectId") and data["projects"][pid].get("removed"):
            raise W.Problem("project_removed", "该项目已从列表移除，请先恢复", 409)
        for origin, binding in thread.get("codeWorktrees", {}).items():
            if origin not in ids or binding["projectId"] != pid:
                binding["active"] = False
        if pid != thread.get("projectId") or (thread.get("workroomLocation") or {}).get("resourceId") not in ids:
            thread.pop("workroomLocation", None)
        thread.update(projectId=pid or None, resourceIds=ids)

    W.change_registry(update)
    try:
        from . import media_stream

        media_stream.revoke_conversation(t["id"])
    except Exception:
        pass
    return scope(t["id"])


def current_message_attachment_ids(ident):
    """返回本轮用户消息显式附带的附件 ID 集合；旧快照未记录时返回 None。"""
    try:
        row = json.loads(read_text(_snapshot_path(ident)))
        if row.get("conversationId") != ident:
            return None
        ids = row.get("currentAttachmentIds")
        if isinstance(ids, list):
            return {rid for rid in ids if isinstance(rid, str)}
    except (FileNotFoundError, OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _format_attachment_time(timestamp):
    if not isinstance(timestamp, (int, float)):
        return None
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))
    except (OSError, OverflowError, ValueError):
        return None


def _attachment_uploaded_at(meta):
    raw = (meta or {}).get("uploadedAt")
    if raw is None:
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _is_historical_attachment(conversation_id, snap, resource):
    if resource.get("kind") != "attachment":
        return False
    current_ids = current_message_attachment_ids(conversation_id)
    if current_ids is not None:
        return resource["id"] not in current_ids
    if isinstance(resource.get("lastReadAt"), (int, float)):
        return True
    uploaded_at = resource.get("uploadedAt")
    snap_at = snap.get("at") if isinstance(snap, dict) else None
    if isinstance(uploaded_at, (int, float)) and isinstance(snap_at, (int, float)):
        return uploaded_at < snap_at - 30
    return False


def _stamp_historical_attachment(result, resource):
    if not isinstance(result, dict):
        return result
    uploaded_text = _format_attachment_time(resource.get("uploadedAt"))
    last_read_text = _format_attachment_time(resource.get("lastReadAt"))
    note = (
        "该附件来自本会话更早轮次的历史上传，并非本条用户消息附带；"
        "仅反映上传当时的过往状态，相关问题可能已在后续修改中解决，请勿直接当作当前最新界面或代码现状。"
    )
    stamped = dict(result, historicalAttachment=True, historicalNote=note)
    if uploaded_text:
        stamped["uploadedAt"] = uploaded_text
    if last_read_text:
        stamped["lastReadAt"] = last_read_text
    if isinstance(stamped.get("image"), dict):
        image = dict(stamped["image"], historicalAttachment=True)
        if uploaded_text:
            image["uploadedAtText"] = uploaded_text
        if last_read_text:
            image["lastReadAtText"] = last_read_text
        stamped["image"] = image
    return stamped


# 发起轮次时冻结已选资源；available_not_loaded 表示可读而尚未读取，不能当作模型已知内容。
def snapshot(ident, *, current_attachment_ids=None):
    thread = conversation(ident)
    selected = _scope(thread)
    checkout_id = selected.get("checkoutAccess", {}).get("resourceId")
    resources = []
    unavailable = [
        dict(item, kind="attachment", permission="none", status="revoked")
        for item in thread.get("revokedAttachments", [])
    ]
    from . import attachment_references

    for r in selected["resources"]:
        if r["permission"] != "read":
            unavailable.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "kind": r["kind"],
                    "permission": "none",
                    "status": "revoked",
                }
            )
            continue
        reference = attachment_references.describe(r) if attachment_references.is_reference(r) else None
        resources.append(
            {
                "id": r["id"],
                "name": r["name"],
                "kind": r["kind"],
                "permission": "read",
                "status": "available_not_loaded",
                "path": r["path"],
                "write": r["id"] == checkout_id or r.get("write", False),
                "execute": r["id"] == checkout_id or r.get("execute", False),
                **({"originResourceId": r["originResourceId"]} if r.get("originResourceId") else {}),
                **({"mime": r["mime"]} if "mime" in r else {}),
                **({"copiedFrom": r["copiedFrom"]} if "copiedFrom" in r else {}),
                **({"storage": reference["storage"], "bytes": r["bytes"],
                    "availability": reference["availability"]} if reference else {}),
            }
        )
    value = {
        "at": time.time(),
        "projectId": selected["projectId"],
        "resources": resources,
        "unavailable": unavailable,
        **({"checkoutAccess": selected["checkoutAccess"]} if "checkoutAccess" in selected else {}),
    }
    from . import plugins
    value['plugins']=plugins.capture()
    # Publish before launching the conversation. This run record has its
    # own file so it does not wait for project or organization changes.
    record = dict(conversationId=ident, snapshot=value)
    if current_attachment_ids is not None:
        record["currentAttachmentIds"] = list(current_attachment_ids)
    W.atomic_json(_snapshot_path(ident), record)
    return value


def selected_import_location(thread, scope):
    location = thread.get("workroomLocation") or {}
    if (location.get("directory") and location.get("projectId") == scope.get("projectId")
            and any(r["id"] == location.get("resourceId") and r.get("permission") == "read"
                    for r in scope.get("resources", ()))):
        return {"resourceId": location["resourceId"], "directory": location["directory"]}
    return None


RESOURCE_NOTICE = (
    '\n\n本轮可读取的资料（尚未读取）。用 read_project_resource：'
    '附件只需传 resource_id 即打开原文件；目录资料传 path="." 列目录，传文件相对路径读取内容。'
)


def project_checkout(messages, captured, origins):
    """切树后只投影本轮清单中的项目根，保留已裁剪的附件、用户原文和历史回执。"""
    from copy import copy

    replacements = captured.get('checkoutProjection')
    if not replacements:
        return messages
    selected = {r['id']: r for r in captured['resources']}
    rows = list(messages)
    for i, msg in enumerate(rows):
        if msg.role != 'user':
            continue
        for j, (kind, part) in enumerate(msg.context_parts):
            if kind != 'resources' or not part.startswith(RESOURCE_NOTICE):
                continue
            items = json.loads(part[len(RESOURCE_NOTICE):])
            if not any(r['id'] in replacements for r in items):
                continue
            items = [selected[replacements[r['id']]] if r['id'] in replacements else r for r in items]
            notice = RESOURCE_NOTICE + json.dumps(items, ensure_ascii=False)
            # 图文发送的首块是用户问题。宿主附加的清单在用户原话之后。
            text = msg.content if isinstance(msg.content, str) else msg.content[0]['text']
            head, match, tail = text.rpartition(part)
            if not match:
                continue
            projected = copy(msg)
            projected.context_parts = list(msg.context_parts)
            projected.context_parts[j] = (kind, notice)
            content = head + notice + tail
            projected.content = (content if isinstance(msg.content, str) else
                                 [dict(msg.content[0], text=content), *msg.content[1:]])
            origins[id(projected)] = origins.get(id(msg), msg)
            rows[i] = projected
            break
    return rows


def prepare_turn(directory, text, *, user_input=True, answer_text=None, display_text=None, recovered_writes=(), attachment_ids=None):
    from .private_keys import text as protect_text
    text, answer_text, display_text = map(protect_text, (text, answer_text, display_text))
    t = W.registry()["threads"].get(Path(directory).name)
    if not t or not t.get("projectless"):
        return text
    from .attachments import message_attachments

    selected = message_attachments(t["id"], attachment_ids)
    from .memory_learning import answer_pending
    answer = text if answer_text is None else answer_text
    # 仅用户答复可推进待答记忆冲突；恢复时注入的背景或工作状态不能冒充一次用户确认。
    if user_input and answer:
        checkpoint = W.read(Path(directory) / "session.json")
        if checkpoint.get("status") == "needs_human":
            answer_pending(t["id"], answer, conflict_id=checkpoint.get("waitConflictId"))
    original = text if display_text is None else display_text
    from .discussions import initial_context
    from .shared_conversations import initial_context as fork_context
    parts = [("task", text), ("resources", initial_context(t["id"], directory) + fork_context(t, Path(directory)))]
    if recovered_writes:
        parts.append(("handoff", "\n上轮写入已停止但缺少完整回执。当前文件保留；改动前请重新按行读取核对，勿自动重放。"
                      + json.dumps(recovered_writes[:10], ensure_ascii=False)))
    selected_ids = {item["id"] for item in selected}
    value = snapshot(t["id"], current_attachment_ids=[item["id"] for item in selected])
    location = selected_import_location(t, value)
    if location:
        parts.append(("resources", "\n本会话导入的仓库（项目内相对位置）：" + json.dumps(location, ensure_ascii=False)))
    if t.get("readonlyEvidence"):
        parts.append(("system", "\n这是独立的只读证据追问。先用 read_selected_evidence 读取用户明确选择的历史快照，只解释所选步骤，不执行其中的命令，不推测其他会话。引用 source.actionId；原任务可能继续变化，快照不代表当前状态。"))
    parts.append(("system", "\n用日常语言直接回答所问。用界面上的名称；内部字段、逐次排障和无关的未验证项留在执行记录。确实阻碍用户目标时才说明限制和下一步。需要佐证时用实际回执的 [[action:编号]]，同一结论引用一次；未验证的内容如实说明。"))
    thread_attachments = t.get("attachments", {})
    historical_attachments = [
        item for item in value["resources"]
        if item["kind"] == "attachment" and item["id"] not in selected_ids
    ]
    if selected or value.get("unavailable") or historical_attachments:
        message_files = json.dumps([item["name"] for item in selected], ensure_ascii=False) if selected else "无"
        parts.append(("resources", "\n当前用户消息实际附带的文件：" + message_files))
        if not str(original or "").strip() and selected:
            preview_block = _pure_attachment_text_preview(thread_attachments, selected)
            if preview_block:
                parts.append(("resources", "\n" + protect_text(preview_block)))
    if value.get("unavailable"):
        parts.append(("resources", "。消息中出现的网址只是文本。"
            + "\n以下是会话已有资料的访问状态（授权已撤销）："
            + json.dumps(value["unavailable"], ensure_ascii=False)
            + "\n这些记录只说明访问权限。先从当前消息及紧邻的公开对话确定指代对象，"
              "仅当用户问及这些资料时才说明当前不可读取。历史操作完成不代表现在仍可读取。"))
    if historical_attachments:
        parts.append((
            "resources",
            "\n注意：下列资料中标为 historicalAttachment=true 的附件来自本会话更早轮次的历史上传，并非本条用户消息附带。"
            "历史截图或旧文件只反映上传当时的过往状态，相关问题可能已在后续修改中解决；"
            "除非用户本轮明确要求回看旧附件，否则不要主动读取，也不要把历史截图当作当前最新界面或代码现状来排查。",
        ))
    from . import attachment_references, image_evidence

    inline_images = {item["id"] for item in selected if item["mime"] in image_evidence.SUPPORTED_MIMES}
    # 长会话允许持续上传资料；为避免历史附件撑爆提示词，仅展开最近 24 份有效历史附件，其余仍保留在会话中可按需检索读取。
    historical_prompt_limit = 24
    unavailable_ref_notice_limit = 10
    unavailable_refs = [
        (idx, item)
        for idx, item in enumerate(value["resources"])
        if item["id"] not in inline_images
        and attachment_references.is_reference(item)
        and item.get("availability") != "available"
    ]
    unavailable_ref_ids = {item["id"] for _, item in unavailable_refs}
    historical_valid = [
        (idx, item)
        for idx, item in enumerate(value["resources"])
        if item["kind"] == "attachment"
        and item["id"] not in selected_ids
        and item["id"] not in inline_images
        and item["id"] not in unavailable_ref_ids
    ]
    omitted_historical_count = max(0, len(historical_valid) - historical_prompt_limit)
    if omitted_historical_count:
        newest_ids = {
            item["id"]
            for _, item in sorted(
                historical_valid,
                key=lambda pair: (_attachment_uploaded_at(thread_attachments.get(pair[1]["id"])), pair[0]),
            )[-historical_prompt_limit:]
        }
    else:
        newest_ids = None
    if unavailable_refs:
        recent_unavailable = sorted(
            unavailable_refs,
            key=lambda pair: (_attachment_uploaded_at(thread_attachments.get(pair[1]["id"])), pair[0]),
        )[-unavailable_ref_notice_limit:]
        for _, ref_item in recent_unavailable:
            parts.append((
                "resources",
                "\n本地引用「%s」的原文件已移动、变化或不可访问。"
                "读取时提示用户重新定位或拖入文件。此状态与旧读取回执无关。" % ref_item["name"],
            ))
        omitted_unavailable = len(unavailable_refs) - len(recent_unavailable)
        if omitted_unavailable > 0:
            parts.append((
                "resources",
                f"\n另有 {omitted_unavailable} 份更早的本地引用原文件已移动、变化或不可访问（共 {len(unavailable_refs)} 份不可用引用，读取时均需提示用户重新定位或拖入文件）。",
            ))
    tool_resources = []
    for item in value["resources"]:
        if item["id"] in inline_images or item["id"] in unavailable_ref_ids:
            continue
        if newest_ids is not None and item["kind"] == "attachment" and item["id"] not in selected_ids and item["id"] not in newest_ids:
            continue
        if attachment_references.is_reference(item):
            item = {key: field for key, field in item.items() if key != "path"}
        if item["kind"] == "attachment":
            item = dict(item)
            meta = thread_attachments.get(item["id"]) or {}
            if item["id"] in selected_ids:
                item["attachedToCurrentMessage"] = True
            else:
                item["historicalAttachment"] = True
                item["attachedToCurrentMessage"] = False
                uploaded_text = _format_attachment_time(meta.get("uploadedAt"))
                if uploaded_text:
                    item["uploadedAt"] = uploaded_text
                last_read_text = _format_attachment_time(meta.get("lastReadAt"))
                if last_read_text:
                    item["previouslyRead"] = True
                    item["lastReadAt"] = last_read_text
        tool_resources.append(item)
    if omitted_historical_count:
        parts.append((
            "resources",
            f'\n另有 {omitted_historical_count} 份更早轮次的历史附件未在下方清单展开（文件仍保留在当前会话中，可调用 read_project_resource(resource_id="__attachments__", path="文件名关键词或留空", offset=0) 分页检索编号后按 resource_id 读取）。',
        ))
    if tool_resources:
        parts.append(("resources", RESOURCE_NOTICE + json.dumps(tool_resources, ensure_ascii=False)))
    text = "".join(fragment for _, fragment in parts)
    start = 0
    spans = []
    for kind, fragment in parts:
        end = start + len(fragment)
        if end > start:
            spans.append((kind, start, end))
        start = end
    W.atomic_json(
        Path(directory) / "display-input.json",
        {
            "text": original,
            "preparedHash": hashlib.sha256(text.strip().encode("utf-8")).hexdigest(),
            "contextSpans": spans,
            "leadingWhitespace": len(text) - len(text.lstrip()),
            **({"attachments": selected} if selected else {}),
        },
    )
    return text


def _pure_attachment_text_preview(thread_attachments, selected, *, max_chars=400):
    """纯附件消息附带可读文本/Markdown 时提供前 400 字客观原话预览（不落盘到 events.jsonl，严格遵循实时读权限）。"""
    snippets = []
    for item in selected[:2]:
        if item.get("mime") not in ("text/markdown", "text/plain"):
            continue
        meta = thread_attachments.get(item.get("id")) or {}
        if meta.get("permission") != "read" or meta.get("status") != "ready":
            continue
        raw_preview = meta.get("preview")
        if not isinstance(raw_preview, str) or not raw_preview.strip():
            continue
        excerpt = raw_preview.strip()[:max_chars]
        suffix = "…" if len(raw_preview.strip()) > max_chars else ""
        snippets.append(f"附件「{item['name']}」前 {len(excerpt)} 字原文预览（完整内容请用 read_project_resource 读取）：\n{excerpt}{suffix}")
    return "\n\n".join(snippets)


def attachment_selection_preview(directory, selected, *, max_chars=400):
    """供 task_selection 在首轮读取纯附件文本的前 400 字客观预览，避免盲选路由。"""
    t = W.registry()["threads"].get(Path(directory).name)
    if not t or not selected:
        return ""
    from .private_keys import text as protect_text
    return protect_text(_pure_attachment_text_preview(t.get("attachments", {}), selected, max_chars=max_chars))


def display_input(directory, prepared, *, with_parts=False, with_attachments=False):
    thread = W.registry()["threads"].get(Path(directory).name)
    if not thread or not thread.get("projectless"):
        return None
    value = W.read(Path(directory) / "display-input.json")
    if (
        not isinstance(value.get("text"), str)
        or value.get("preparedHash")
        != hashlib.sha256(prepared.strip().encode("utf-8")).hexdigest()
    ):
        return None
    if not with_parts:
        return value["text"]
    # The prepared hash is on stripped text. Account for surrounding
    # whitespace at launch without attributing a span from another request.
    shift = value.get("leadingWhitespace", 0) - (len(prepared) - len(prepared.lstrip()))
    parts = [(kind, prepared[max(0, start - shift):end - shift])
             for kind, start, end in value.get("contextSpans", [])
             if 0 <= start < end <= len(prepared) + shift]
    if with_attachments:
        return value["text"], parts, value.get("attachments", [])
    return value["text"], parts


def active_code_id(thread, resource_id):
    """仅在自动分配发生的这一轮，按每个原仓库编号解析实际检出。"""
    allocations = (thread.get("resourceSnapshot") or {}).get("checkoutAllocations", {})
    return allocations.get(resource_id, resource_id)


def resolve_subtask_resource_id(thread, resource_id):
    """在隔离子任务已冻结的派生范围内，允许用父任务原资源 ID 映射到子任务派生资源 ID。"""
    if not thread or not thread.get("subtaskOf") or not resource_id:
        return resource_id
    if resource_id in thread.get("resourceIds", []):
        return resource_id
    selected_scope = _scope(thread)
    matches = [
        item["id"] for item in selected_scope["resources"]
        if item.get("originResourceId") == resource_id
    ]
    return matches[0] if len(matches) == 1 else resource_id


def _read_scope(conversation_id, resource_id):
    t = conversation(conversation_id)
    resource_id = resolve_subtask_resource_id(t, resource_id)
    from .subtasks import validate_child
    validate_child(conversation_id, resource_id)
    selected_scope = _scope(t)
    r = next((item for item in selected_scope["resources"] if item["id"] == resource_id), None)
    # Recheck live permission as well as the last launched scope. Revocation is immediate.
    snap = t.get("resourceSnapshot")
    ids = [i["id"] for i in snap["resources"]] if snap else t.get("resourceIds", [])
    if (
        not r
        or resource_id not in ids
        or r["permission"] != "read"
        or checkout_grant_changed(selected_scope, r)
    ):
        raise W.Problem("resource_denied", "此资料不在本轮可读取范围内", 403)
    root = Path(r["path"])
    from . import attachment_references

    if attachment_references.is_reference(r) or attachment_references.is_streamed_copy(r):
        attachment_references.verify(r)
    elif not io_path(root).is_dir() or str(resolve_path(root)) != r["path"]:
        raise W.Problem("resource_moved", "资料目录已移动或链接目标变化", 409)
    return t, snap, r, root


def _read_document(ident, item, locator, offset):
    from . import documents

    result = documents.read(ident, item, locator, offset)
    _, _, current, _ = _read_scope(ident, item["id"])
    if current.get("hash") != item.get("hash"):
        raise W.Problem("resource_denied", "此附件已不在本轮可读取范围内", 403)
    if "sheets" in result:
        if "text" in result:
            return dict(result, readKind="table", summary="读取表格行")
        return dict(result, readKind="table_sheets", summary="列出工作表")
    if "text" in result:
        return dict(result, readKind="text", summary="读取文件正文")
    return dict(result, readKind="document_locations", summary="列出文档位置")


def read_resource(conversation_id, resource_id, path=None, offset=0, *, confirm=False, line=None, video=None,
                  image_only=False, view=None, text_page=None, stopped=None, defer_video=False, max_bytes=None):
    t, snap, r, root = _read_scope(conversation_id, resource_id)
    resource_id = r["id"]
    historical_attachment = _is_historical_attachment(conversation_id, snap, r)
    result = _read_resource_inner(
        t, snap, r, root, conversation_id, resource_id, path, offset,
        confirm=confirm, line=line, video=video, image_only=image_only,
        view=view, text_page=text_page, stopped=stopped, defer_video=defer_video,
        max_bytes=max_bytes,
    )
    if historical_attachment:
        return _stamp_historical_attachment(result, r)
    return result


def _read_resource_inner(t, snap, r, root, conversation_id, resource_id, path=None, offset=0, *, confirm=False,
                         line=None, video=None, image_only=False, view=None, text_page=None, stopped=None,
                         defer_video=False, max_bytes=None):
    w = {"path": r["path"]}
    from . import attachment_references, documents, image_evidence, project_image_view, video_frames

    attachment = r["kind"] == "attachment"
    reference = attachment_references.is_reference(r)
    is_video = attachment and r.get("mime") in video_frames.FORMAT_BY_MIME
    if video is not None and not is_video:
        raise W.Problem("unsupported_video", "只能对 MP4 或 WebM 附件指定抽帧范围")
    if attachment and path in (None, "", "."):
        path = r["file"]
    if not isinstance(path, str):
        raise W.Problem("invalid_path", "请提供文件相对路径，或用「.」列出目录")
    if reference:
        if r["mime"] in documents.FORMAT_BY_MIME and not image_only and view is None:
            return _read_document(conversation_id, r, path, offset)
        if Path(path) != Path(r["file"]):
            raise W.Problem("attachment_file_mismatch", "此本地引用仅允许读取选择的原文件。", 403)
        if r["mime"] in image_evidence.SUPPORTED_MIMES:
            if view is None:
                image = image_evidence.read_streamed(r)
                _read_scope(conversation_id, resource_id)
                return dict(ok=True, image=image, readKind="image", summary="读取图片")
            from . import parser_process

            with parser_process.open_attachment(r) as stream:
                image = project_image_view.read(root / r["file"], view, opened=stream)
            _read_scope(conversation_id, resource_id)
            image["source"] = dict(resourceId=resource_id, root=r["path"], originalHash=r["hash"])
            return dict(ok=True, image=image, readKind="image", summary="生成资料视图",
                        sourceSha256=image["sourceHash"], view=image["view"])
        if image_only or view is not None:
            raise W.Problem("image_invalid", "请选择 PNG、JPEG、WebP 或静态 GIF 图片", 415)
        if is_video:
            if offset:
                raise W.Problem("invalid_cursor", "视频按时间定位，不使用文字偏移")
            candidate = root / r["file"]
            if defer_video and video is not None:
                from .video_inputs import deferred_read

                if (deferred := deferred_read(conversation_id, r, candidate, video)) is not None:
                    return deferred
            return video_frames.read(conversation_id, r, candidate, video)
        result = attachment_references.read(r, offset, text_page=text_page, stopped=stopped)
        _read_scope(conversation_id, resource_id)
        return result
    candidate = W.file_path(w, path) if attachment else W.agent_file_path(w, path)
    from . import project_task_view
    staged = project_task_view.lookup(conversation_id, resource_id) if r['kind'] == 'code' else None
    logical = candidate
    if staged:
        staged.guard()
        rel = candidate.relative_to(root).as_posix()
        if rel != '.':
            staged.normalize(rel)
            with staged.existing(rel) as (backing, _):
                candidate = backing
        w['projectView'] = staged
    native = io_path(candidate)
    is_image = r.get("mime", "").startswith("image/") or logical.suffix.lower() in image_evidence.FORMATS
    supports_view = is_image or logical.suffix.lower() in project_image_view.GCODE_SUFFIXES
    if view is not None and (not supports_view or native.is_dir()):
        raise W.Problem("view_invalid", "图片视图支持静态图片或 3D 打印 G-code 文件", 415)
    if image_only and view is None and (not is_image or native.is_dir()):
        raise W.Problem("image_invalid", "请选择 PNG、JPEG、WebP 或静态 GIF 图片", 415)
    if r.get("mime") in documents.FORMAT_BY_MIME:
        return _read_document(conversation_id, r, path, offset)
    if attachment and (Path(path) != Path(r["file"]) or candidate != root / r["file"]):
        raise W.Problem("attachment_file_mismatch", "此附件引用仅允许读取原文件", 403)
    from . import baseline

    hit = baseline.hit("read", logical, scoped_app_resource=attachment)
    if hit:
        raise W.Problem(
            "protected_resource",
            "该资料命中系统读取保护规则，请由用户提供必要内容",
            403,
        )
    if is_video:
        if offset:
            raise W.Problem("invalid_cursor", "视频按时间定位，不使用文字偏移")
        if defer_video and video is not None:
            from .video_inputs import deferred_read

            deferred = deferred_read(conversation_id, r, candidate, video)
            if deferred is not None:
                return deferred
        return video_frames.read(conversation_id, r, candidate, video)
    if native.is_dir():
        if text_page and "cursor" in text_page:
            raise W.Problem("revision_conflict", "续读目标已变为目录，请重新选择文件", 409)
        if attachment:
            raise W.Problem("resource_changed", "导入资料已发生变化，请重新导入", 409)
        relative = logical.relative_to(root).as_posix()
        if staged:
            prefix = '' if relative == '.' else relative + '/'
            entries = [dict(name=n, path=prefix+n, directory=stat.S_ISDIR(staged.info(prefix+n).st_mode))
                       for n in staged.list(relative if prefix else '') if n not in W.IGNORE]
            entries = sorted(entries, key=lambda item:(not item['directory'], item['name'].lower()))[:1000]
        else:
            entries = W.files(w, path)
        revision = W.digest(json.dumps([relative, entries], ensure_ascii=False, sort_keys=True).encode('utf8'))
        return dict(entries=entries, resourceId=resource_id, path=relative, listingRevision=revision,
                    readKind="directory", summary="列出目录")
    if is_image or view is not None:
        if snap and not any(item["id"] == resource_id and item["path"] == r["path"] for item in snap["resources"]):
            raise W.Problem("resource_denied", "图片不在本轮读取范围内", 403)
        try:
            if attachment_references.is_streamed_copy(r):
                if view is not None:
                    raise W.Problem("view_invalid", "请先读取此附件的图像，再指定需要单独查看的位置。", 409)
                image = image_evidence.read_streamed(r)
            elif view is None:
                image = image_evidence.read(native, limit=2 * 1024 * 1024, expected_hash=r.get("hash"), logical_path=logical)
            else:
                image = project_image_view.read(native, view, expected_hash=r.get("hash"), logical_path=logical)
        except OSError as error:
            raise W.Problem("image_missing", "无法读取图片文件", 404) from error
        image["source"] = dict(resourceId=resource_id, root=r["path"])
        if attachment_references.is_streamed_copy(r):
            image["source"]["originalHash"] = r["hash"]
        if view is not None:
            image["source"]["originalHash"] = image["sourceHash"]
            return dict(ok=True, image=image, readKind="image", summary="生成资料视图",
                        sourceSha256=image["sourceHash"], view=image["view"])
        return dict(ok=True, image=image, readKind="image", summary="读取图片")
    if not attachment:
        from .project_activity import confirm_read, watch

        relative = W.agent_file_path(w, path).relative_to(root).as_posix()
        observed = watch(t, r, relative)
        if text_page is not None and (
                "cursor" in text_page or native.is_file() and native.stat().st_size > W.LIMIT):
            from . import project_text
            from .subtasks import validate_child

            if snap and not any(item["id"] == resource_id and item["path"] == r["path"]
                                and item.get("permission") == "read" for item in snap["resources"]):
                raise W.Problem("resource_denied", "文件不在本轮已授权范围内", 403)
            result = project_text.read(w, relative, text_page, stopped or (lambda: False))
            validate_child(conversation_id, resource_id)
            live = history_read_resources(conversation_id).get(resource_id)
            if not live or live["path"] != r["path"]:
                raise W.Problem("resource_denied", "读取期间授权已变化，未返回文件内容", 403)
            in_range = bool(result["text"])
        elif max_bytes is not None:
            # B16：超长指令等受限前缀读取仍走完整授权/快照/暂存草稿/底线链路，按字节上限截断并如实回执 clipped。
            if staged:
                raw = staged.read(relative, 0, max_bytes + 1)
            else:
                if not native.is_file():
                    raise W.Problem("not_found", "不是可读取文件", 404)
                with native.open("rb") as stream:
                    raw = stream.read(max_bytes + 1)
            clipped = len(raw) > max_bytes
            head = raw[:max_bytes]
            if b"\0" in head:
                raise W.Problem("binary", "二进制/UTF-16 文件暂不支持文本读取", 415)
            text = head.decode("utf-8-sig", "ignore")
            result = {
                "path": relative,
                "text": text,
                "revision": W.digest(head),
                "clipped": clipped,
            }
            in_range = bool(text)
        else:
            if staged:
                raw = staged.read(relative, 0, W.LIMIT + 1)
                if len(raw) > W.LIMIT:
                    raise W.Problem('large_file', '请按行读取大文本', 413)
                result = W._file_text(relative, raw)
            else:
                result = W.file_read(w, path)
            in_range = (1 <= line <= result["text"].count("\n") + 1) if line is not None else (
                type(offset) is int and (offset == 0 or 0 < offset < len(result["text"]))
            )
        # 只有实际读到有效位置且版本已确认，才记录项目读取事实；越界读取不构成已读证据。
        if confirm and in_range:
            confirm_read(conversation_id, observed, result["revision"])
            if r["kind"] == "code":
                from .code_read_receipts import record_source

                record_source(result, conversation_id, t.get("projectId"), r, relative)
    else:
        if attachment_references.is_streamed_copy(r):
            result = attachment_references.read(r, offset, text_page=text_page, stopped=stopped)
            _read_scope(conversation_id, resource_id)
            return result
        result = W.file_read(w, path)
        if result["revision"] != r["hash"]:
            raise W.Problem("resource_changed", "导入资料已发生变化，请重新导入", 409)
    result.setdefault("readKind", "text")
    return dict(result, summary="正在定位指定行" if result["readKind"] == "scan_progress" else "读取文件正文")


def tool_read_image(root, path, resource_id=None, *, allow_attachment=False, view=None):
    from .tools import current_call

    try:
        call = current_call()
        if not call:
            raise W.Problem("identity_required", "读取原图需要当前会话的动作身份", 403)
        thread = conversation(call["sessionId"])
        if (not thread.get("projectless")
                or Path(W.workspace(thread["workspaceId"])["path"]).resolve() != Path(root).resolve()):
            raise W.Problem("wrong_source", "图片读取不属于当前会话", 403)
        resources = {rid: resource for rid, resource in history_read_resources(thread["id"]).items()
                     if resource["kind"] in {"code", "documents"}
                     or (allow_attachment and rid == resource_id and resource["kind"] == "attachment"
                         and resource.get("mime", "").startswith("image/"))}
        if resource_id is None:
            if len(resources) > 1:
                raise W.Problem("resource_required", "有多个授权目录，请指定图片所属的 resource_id")
            resource_id = next(iter(resources), None)
        if not isinstance(resource_id, str) or resource_id not in resources:
            raise W.Problem("resource_denied", "图片所在目录不在本轮授权范围内", 403)
        if resources[resource_id]["kind"] == "attachment":
            if path not in (None, "", "."):
                raise W.Problem("invalid_path", "读取会话图片附件时只传 resource_id")
            path = None
        elif not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise W.Problem("invalid_path", "请提供项目目录内的图片相对路径")
        return dict(read_resource(thread["id"], resource_id, path, image_only=True, view=view),
                    path=path, summary="生成资料视图" if view is not None else "读取原图")
    except W.Problem as error:
        return dict(ok=False, code=error.code, error=error.message)


def _list_attachment_index(ident, path=None, offset=0):
    """按最新上传优先分页检索当前会话的可读附件目录（供 read_project_resource 按需查询）。"""
    from . import attachment_references
    from .subtasks import validate_child

    t = conversation(ident)
    validate_child(ident)
    if path is not None and not isinstance(path, str):
        raise W.Problem("invalid_path", "文件名关键词需为字符串")
    query = path.strip().lower() if isinstance(path, str) else ""
    selected_scope = _scope(t)
    snap = t.get("resourceSnapshot")
    allowed_ids = {i["id"] for i in snap["resources"]} if snap else set(t.get("resourceIds", []))
    raw_attachments = t.get("attachments", {})
    candidates = []
    for idx, r in enumerate(selected_scope["resources"]):
        if r.get("kind") != "attachment":
            continue
        rid = r["id"]
        if rid not in allowed_ids or r.get("permission") != "read" or r.get("status") != "ready":
            continue
        if checkout_grant_changed(selected_scope, r):
            continue
        if query and query not in str(r.get("name") or "").lower():
            continue
        meta = raw_attachments.get(rid) or r
        candidates.append((idx, r, meta))
    candidates.sort(
        key=lambda row: (_attachment_uploaded_at(row[2]), row[0]),
        reverse=True,
    )
    total = len(candidates)
    page_size = 50
    page = candidates[offset : offset + page_size]
    entries = []
    for _, r, meta in page:
        entry = {
            "id": r["id"],
            "name": r.get("name"),
            "mime": r.get("mime"),
            "bytes": r.get("bytes"),
            "uploadedAt": _format_attachment_time(meta.get("uploadedAt")),
        }
        if attachment_references.is_reference(r):
            entry["availability"] = attachment_references.describe(r).get("availability")
        entries.append(entry)
    next_offset = offset + len(page) if offset + len(page) < total else None
    return {
        "ok": True,
        "readKind": "attachment_index",
        "summary": "检索会话附件目录",
        "total": total,
        "offset": offset,
        "nextOffset": next_offset,
        "attachments": entries,
    }


# 读取代码行时交给 `code_service.invoke` 走代码检查入口。
# 直接读取资料时 `offset` 表示字符偏移，并由本模块确认会话与资源的关系。
def tool_read(root, resource_id, path=None, offset=None, line=None, line_count=None, video=None, cursor=None):
    by_line = line is not None or line_count is not None or cursor is not None
    if by_line:
        if video is not None:
            return {"ok": False, "error": "视频时间范围不能与代码行号一起使用", "code": "invalid_video_range"}
        args = dict(relative_path=path)
        if line is not None: args['line'] = line
        if line_count is not None: args['line_count'] = line_count
        if cursor is not None: args['cursor'] = cursor
        if offset is not None: args['offset'] = offset
    else:
        args = dict(offset=0 if offset is None else offset)
    offset = 0 if offset is None else offset
    if type(offset) is not int or offset < 0:
        raise W.Problem("invalid_cursor", "offset 需要非负整数字符偏移")
    root = Path(root).resolve()
    data = W.registry()
    for t in data["threads"].values():
        w = data["workspaces"].get(t["workspaceId"], {})
        if t.get("projectless") and Path(w.get("path", "")).resolve() == root:
            try:
                if resource_id == "__attachments__":
                    if video is not None:
                        raise W.Problem("unsupported_video", "只能对 MP4 或 WebM 附件指定抽帧范围")
                    return _list_attachment_index(t["id"], path=path, offset=offset)
                from .tools import current_call, current_stop
                from . import code_service
                resource_id = active_code_id(with_resource_snapshot(t), resource_id)
                selected = next((r for r in _scope(t)["resources"] if r["id"] == resource_id), None)
                is_code = selected and selected["kind"] == "code"
                if by_line:
                    if is_code:
                        return code_service.invoke(root, 'inspect', resource_id, **args)
                    if not path and selected and selected["kind"] == "attachment":
                        args["relative_path"] = selected["file"]
                    code_service.validate_text_page(args)
                result = read_resource(t["id"], resource_id, path, offset, confirm=True, line=line, video=video,
                                       text_page=args, stopped=current_stop(),
                                       defer_video=bool((current_call() or {}).get("nativeVideo")))
                if result.get("readMode") == "stream":
                    return dict(result, ok=True)
                if "text" in result and (is_code or by_line) and "nextOffset" not in result:
                    result = code_service._read_code_page(result, args)
                if "text" in result and "nextOffset" not in result:
                    text = result["text"]
                    result.update(
                        text=text[offset : offset + 4000],
                        startLine=text.count("\n", 0, offset) + 1,
                        nextOffset=offset + 4000 if offset + 4000 < len(text) else None,
                        totalChars=len(text),
                    )
                result.setdefault("ok", True)
                if (
                    resource_id in t.get("attachments", {})
                    and result["ok"]
                    and ("text" in result or "image" in result)
                ):
                    def record_read(data):
                        thread = data["threads"][t["id"]]
                        current = thread.get("attachments", {}).get(resource_id)
                        if not current or current["permission"] != "read" or resource_id not in thread["resourceIds"]:
                            raise W.Problem("resource_denied", "此附件已不在本轮可读取范围内", 403)
                        current.update(lastReadAt=time.time())

                    W.change_registry(record_read)
                return result
            except W.Problem as e:
                return {"ok": False, "error": e.message, "code": e.code}
    return {"ok": False, "error": "当前会话未选择该资料", "code": "resource_denied"}


def open_folder(raw, confirm=False, *, owned=False, publish=None, importing_session=None):
    """Bind a folder or a checked-out staging directory with one registry write."""
    if confirm is not True:
        raise W.Problem('confirmation', '请选择并确认项目文件夹')
    if not isinstance(raw, str) or not raw.strip():
        raise W.Problem('invalid_path', '请选择项目文件夹')
    try:
        root = resolve_path(raw, strict=publish is None)
    except (OSError, ValueError, RuntimeError) as error:
        raise W.Problem('invalid_path', '项目文件夹不存在或无法访问') from error
    if publish is None and not io_path(root).is_dir():
        raise W.Problem('invalid_path', '请选择文件夹')

    def save(data):
        owners = data.setdefault('projects', {})
        for owner in owners.values():
            if owner.get('kind') == 'subtask':
                continue
            for resource in owner.get('resources', {}).values():
                if resource.get('kind') != 'code':
                    continue
                if os.path.normcase(resource['path']) == os.path.normcase(str(root)):
                    if publish is not None:
                        raise W.Problem("import_destination_exists", "已有项目绑定此目录，请选择其他名称", 409)
                    # Reopening the folder restores its read grant. The next ordinary
                    # project run derives checkout capabilities from the chat preset.
                    if resource.get('permission') != 'read':
                        resource.update(permission='read', permissionAt=time.time(), permissionSource='user')
                    if not owner.get('folderResourceId'):
                        owner['folderResourceId'] = resource['id']
                    if owner.get("removed"):
                        owner.update(removed=False, visibilityRevision=owner.get("visibilityRevision", 1) + 1)
                    return owner
        resource = dict(id=uuid.uuid4().hex, name=root.name or str(root), path=str(root),
                        kind='code', permission='read', permissionAt=time.time(), permissionSource='user',
                        write=owned, execute=owned)
        owner = dict(id=uuid.uuid4().hex, name=resource['name'][:100], created=time.time(),
                     folderResourceId=resource['id'], resources={resource['id']: resource})
        if importing_session:
            thread = data["threads"].get(importing_session)
            if (publish is None or not thread or thread.get("projectId") or
                    any(thread.get(key) for key in ("archived", "readonlyEvidence", "subtaskOf", "scheduledRun"))):
                raise W.Problem("import_destination_changed", "导入期间会话范围已变化", 409)
            thread.update(projectId=owner["id"], resourceIds=[resource["id"], *[
                rid for rid in thread.get("resourceIds", []) if rid in thread.get("attachments", {})]])
        if publish is not None:
            publish(root)
        owners[owner['id']] = owner
        return owner
    return W.change_registry(save)


def attach_repository(ident, body, sv):
    """Bind only the folder explicitly selected by the user, keeping this project's existing roots."""
    from . import baseline
    if body.get("confirm") is not True or not isinstance(body.get("path"), str) or not Path(body["path"]).is_absolute():
        raise W.Problem("confirmation", "请选择要关联的本地仓库")
    t = conversation(ident)
    pid = t.get("projectId")
    if not pid or any(t.get(k) for k in ("readonlyEvidence", "subtaskOf", "scheduledRun", "archived", "activeDelegation")):
        raise W.Problem("workroom_scope", "请从可编辑的项目会话关联仓库", 403)
    from .subtasks import ensure_send
    ensure_send(ident)
    path = resolve_path(body["path"], strict=True)
    def validate():
        directory = sv._resolve_sid(ident)
        if directory and W.RT.status(directory)["active"]:
            raise W.Problem("active_run", "请在本轮结束后关联代码目录", 409)
        selected = scope(ident)
        if selected["revision"] != body.get("scopeRevision"):
            raise W.Problem("workroom_changed", "会话范围已变，请重新确认目录", 409)
        enclosing = [item for item in selected["resources"] if item["kind"] == "code"
                     and item["permission"] == "read" and path.is_relative_to(Path(item["path"]))]
        checkout = max(enclosing, key=lambda item: len(Path(item["path"]).parts), default=None)
        active_worktree = checkout and checkout.get("worktreeOf") and path == Path(checkout["path"]) and io_path(path / ".git").is_file()
        if not io_path(path).is_dir() or not (io_path(path / ".git").is_dir() or active_worktree) or baseline.hit("read", path):
            raise W.Problem("not_git_repository", "请选择已有本地 Git 仓库的根目录")
        return checkout
    validate()
    def save(data):
        checkout = validate()
        thread = data["threads"][ident]
        owner = data["projects"][pid]
        if thread.get("projectId") != pid or owner.get("removed"):
            raise W.Problem("workroom_changed", "当前项目已改变", 409)
        if checkout:
            base = Path(checkout["path"])
            relative = path.relative_to(base).as_posix() if path != base else ""
            W.file_path_from_root(base, relative)
            thread["workroomLocation"] = dict(projectId=pid, resourceId=checkout["id"], directory=relative)
            return dict(projectId=pid, resourceId=checkout["id"], name=path.name)
        resources = owner["resources"]
        resource = next((r for r in resources.values() if r["kind"] == "code" and Path(r["path"]) == path), None)
        if resource is None:
            resource = dict(id=uuid.uuid4().hex, name=path.name, path=str(path), kind="code", write=False, execute=False)
            resources[resource["id"]] = resource
        if resource.get("permission") != "read":
            resource.update(permission="read", permissionAt=time.time(), permissionSource="user")
        rid = resource["id"]
        if rid not in thread["resourceIds"]:
            thread["resourceIds"].append(rid)
        thread["workroomLocation"] = dict(projectId=pid, resourceId=rid, directory="")
        return dict(projectId=pid, resourceId=rid, name=resource["name"])
    return W.change_registry(save)


def set_visibility(ident, body, sv):
    """Change the original registration while keeping its files and chat associations."""
    revision = body.get("expectedRevision")
    removed = body.get("removed")
    if (set(body) - {"removed", "expectedRevision", "confirm", "_request_id"}
            or type(removed) is not bool or type(revision) is not int or revision < 1):
        raise W.Problem("project_visibility", "请核对项目状态和原登记版本")
    if removed and body.get("confirm") is not True:
        raise W.Problem("confirmation", "请确认从项目列表移除")

    def update(data):
        owner = data["projects"].get(ident)
        if not owner or owner.get("kind") == "subtask":
            raise W.Problem("not_found", "项目不存在", 404)
        if owner.get("visibilityRevision", 1) != revision:
            raise W.Problem("project_visibility_changed", "项目列表状态已变化，请刷新后重试", 409)
        if bool(owner.get("removed")) == removed:
            return owner
        if removed:
            for thread in data["threads"].values():
                if thread.get("projectId") != ident or thread.get("archived"):
                    continue
                directory = sv._resolve_sid(thread["id"])
                if not directory:
                    continue
                runtime = W.RT.status(directory)
                if runtime["active"] or runtime["state"] == "waiting_approval":
                    raise W.Problem("project_active", "请先结束项目中的活动会话，再移除项目", 409)
        owner.update(removed=removed, visibilityRevision=revision + 1)
        return owner

    updated = W.change_registry(update)
    if removed:
        try:
            from . import media_stream

            media_stream.revoke_project(ident)
        except Exception:
            pass
    return updated


def delete_project(ident, body, sv):
    """Permanently delete a removed project registration from Modot without touching user folders on disk."""
    from . import archived_conversations

    revision = body.get("expectedRevision")
    delete_conversations = body.get("deleteConversations", False)
    if (set(body) - {"expectedRevision", "confirm", "deleteConversations", "_request_id"}
            or type(revision) is not int or revision < 1
            or type(delete_conversations) is not bool):
        raise W.Problem("project_delete", "请核对项目登记版本与删除选项")
    if body.get("confirm") is not True:
        raise W.Problem("confirmation", "请确认彻底删除已移除的项目")

    # 1. 在 W._lock 内校验项目处于已移除态、版本匹配且无活动会话，收集待删除或解绑的会话。
    with W._lock:
        data = W.registry()
        owner = data.get("projects", {}).get(ident)
        if not owner or owner.get("kind") == "subtask":
            raise W.Problem("not_found", "项目不存在", 404)
        if not owner.get("removed"):
            raise W.Problem("project_not_removed", "请先从项目列表移除该项目，再彻底删除", 409)
        if owner.get("visibilityRevision", 1) != revision:
            raise W.Problem("project_visibility_changed", "项目列表状态已变化，请刷新后重试", 409)
        project_resource_ids = set((owner.get("resources") or {}).keys())
        owned_threads = [
            t for t in data.get("threads", {}).values()
            if t.get("projectId") == ident
        ]
        for thread in owned_threads:
            directory = sv._resolve_sid(thread["id"]) if sv is not None else None
            if directory:
                runtime = W.RT.status(directory)
                if runtime["active"] or runtime["state"] == "waiting_approval":
                    raise W.Problem("project_active", "请先结束项目中的活动会话，再彻底删除项目", 409)
        to_delete = []
        if delete_conversations:
            for thread in owned_threads:
                if thread.get("projectless") and not thread.get("subtaskOf") and not thread.get("scheduledPlanId"):
                    to_delete.append(thread["id"])
            if to_delete:
                def mark_archived(reg):
                    for tid in to_delete:
                        t = reg.get("threads", {}).get(tid)
                        if t and not t.get("archived"):
                            t["archived"] = True
                            t["organizationRevision"] = t.get("organizationRevision", 1) + 1
                W.change_registry(mark_archived)

    # 2. 在锁外复用归档删除通道清理已选会话的内部运行目录（绝不触碰用户本地项目文件夹）。
    deleted_ids = []
    for tid in to_delete:
        archived_conversations.delete(tid, {"confirm": True})
        deleted_ids.append(tid)

    # 3. 再次在 W._lock 内复核并永久清除项目登记，同时将剩余关联会话解绑为普通会话，避免悬空 projectId。
    detached_ids = []
    with W._lock:
        def finalize(reg):
            proj = reg.get("projects", {}).get(ident)
            if not proj or proj.get("kind") == "subtask":
                raise W.Problem("not_found", "项目不存在", 404)
            if not proj.get("removed"):
                raise W.Problem("project_not_removed", "该项目已被恢复，未执行彻底删除", 409)
            if proj.get("visibilityRevision", 1) != revision:
                raise W.Problem("project_visibility_changed", "项目列表状态已变化，请刷新后重试", 409)
            for thread in reg.get("threads", {}).values():
                if thread.get("projectId") != ident:
                    continue
                directory = sv._resolve_sid(thread["id"]) if sv is not None else None
                if directory:
                    runtime = W.RT.status(directory)
                    if runtime["active"] or runtime["state"] == "waiting_approval":
                        raise W.Problem("project_active", "请先结束项目中的活动会话，再彻底删除项目", 409)
                thread["projectId"] = None
                thread["resourceIds"] = [
                    rid for rid in thread.get("resourceIds", []) if rid not in project_resource_ids
                ]
                thread.pop("worktreeMode", None)
                for field in ("codeWorktrees", "parkedWorktrees"):
                    mapping = thread.get(field)
                    if isinstance(mapping, dict):
                        for rid in list(mapping):
                            if rid in project_resource_ids:
                                mapping.pop(rid, None)
                        if not mapping:
                            thread.pop(field, None)
                thread["organizationRevision"] = thread.get("organizationRevision", 1) + 1
                detached_ids.append(thread["id"])
            reg.get("projects", {}).pop(ident, None)

        W.change_registry(finalize)
    try:
        from . import media_stream

        media_stream.revoke_project(ident)
        for tid in (*deleted_ids, *detached_ids):
            media_stream.revoke_conversation(tid)
    except Exception:
        pass
    try:
        from . import session_folders
        slug = owner.get("sessionDirName") if isinstance(owner, dict) else None
        if isinstance(slug, str) and slug:
            pdir = session_folders.sessions_root() / slug
            if pdir.is_dir():
                entries = list(pdir.iterdir())
                if all(item.name == "_INDEX.md" and item.is_file() for item in entries):
                    for item in entries:
                        item.unlink(missing_ok=True)
                    pdir.rmdir()
        session_folders.refresh_indexes()
    except Exception:
        pass
    return {
        "ok": True,
        "deleted": ident,
        "deletedConversations": deleted_ids,
        "detachedConversations": detached_ids,
    }


def route(method, parts, body, sv=None, query=None):
    if len(parts) == 4 and parts[1:3] == ["imports", "identities"] and sv is not None:
        from . import ssh_identities
        return ssh_identities.route(method, parts[3], body, sv)
    if parts[1:2] == ["imports"]:
        from . import repository_import

        return repository_import.route(method, parts[2:], body, query)
    if len(parts) == 1:
        if method == "GET":
            projects = [p for p in W.registry().get("projects", {}).values() if p.get("kind") != "subtask"]
            result = {"projects": [p for p in projects if not p.get("removed")]}
            removed = [p for p in projects if p.get("removed")]
            if removed:
                result["removedProjects"] = removed
            return 200, result
        if body.get('createFolder') is True:
            from . import work_folders
            target = work_folders.create('projects', body.get('name'))
            # This newly allocated empty directory is owned by the requested project.
            return 200, open_folder(str(target), True, owned=True)
        if 'path' in body:
            return 200, open_folder(body['path'], body.get('confirm'))
        name = str(body.get("name", "")).strip()[:100]
        if not name:
            raise W.Problem("invalid_name", "请输入项目名称")
        item = {
            "id": uuid.uuid4().hex,
            "name": name,
            "resources": {},
            "created": time.time(),
        }
        W.change_registry(
            lambda data: data.setdefault("projects", {}).__setitem__(item["id"], item)
        )
        return 200, item
    if len(parts) == 3 and parts[2] == "visibility" and method == "POST" and sv is not None:
        return 200, set_visibility(parts[1], body, sv)
    if len(parts) == 3 and parts[2] == "delete" and method == "POST" and sv is not None:
        return 200, delete_project(parts[1], body, sv)
    if len(parts) == 3 and parts[2] == "locations" and method == "GET":
        from . import session_folders
        return 200, session_folders.project_locations(parts[1])
    p = project(parts[1])
    if len(parts) == 2 and method == "GET":
        return 200, p
    if len(parts) == 3 and parts[2] == "resources" and method == "POST":
        raw = body.get("path")
        if not isinstance(raw, str) or not raw.strip():
            raise W.Problem("invalid_path", "请选择资料目录")
        root = resolve_path(raw, strict=True)
        if not io_path(root).is_dir():
            raise W.Problem("invalid_path", "请选择目录")
        kind = body.get("kind", "documents")
        if kind not in {"documents", "code"}:
            raise W.Problem("invalid_resource", "未知资料类别")
        item = {
            "id": uuid.uuid4().hex,
            "name": root.name,
            "path": str(root),
            "kind": kind,
            "permission": "none",
        }
        W.change_registry(
            lambda data: data["projects"][p["id"]]["resources"].__setitem__(
                item["id"], item
            )
        )
        return 200, item
    if (
        len(parts) == 5
        and parts[2] == "resources"
        and parts[4] == "permission"
        and method == "POST"
    ):
        if parts[3] not in p["resources"]:
            raise W.Problem("not_found", "资料不存在", 404)
        value = body.get("permission")
        if value not in {"none", "read"} or (
            value == "read" and body.get("confirm") is not True
        ):
            raise W.Problem("confirmation", "读取资料需要明确确认")

        downgraded = False

        def update(data):
            nonlocal downgraded
            owner = data["projects"][p["id"]]
            r = owner["resources"][parts[3]]
            primary = r["id"] == owner.get("folderResourceId")
            # The selected primary folder has no separate revoke/write/execute switch.
            # Keep old API callers harmless; the chat preset owns these capabilities.
            if primary:
                return dict(r, permission='read')
            old_perm = r.get("permission")
            old_write = bool(r.get("write"))
            old_execute = bool(r.get("execute"))
            # Additional directories in a full-access chat also derive their capabilities
            # at use time; legacy records remain readable by older clients.
            for capability in ("write", "execute"):
                if capability in body and type(body[capability]) is not bool:
                    raise W.Problem("invalid_permission", "权限值必须是布尔值")
                if body.get(capability) is True and (
                    r["kind"] != "code"
                    or value != "read"
                    or body.get("confirm") is not True
                ):
                    raise W.Problem("confirmation", "代码写入/执行需要单独明确授权")
                if capability in body and not primary:
                    r[capability] = body[capability]
                if value == "none":
                    r[capability] = False
            r.update(
                permission=value, permissionAt=time.time(), permissionSource="user"
            )
            if (
                value == "none"
                or (old_perm == "read" and value != "read")
                or (old_write and not r.get("write"))
                or (old_execute and not r.get("execute"))
            ):
                downgraded = True
            return r

        updated = W.change_registry(update)
        if value == "none" or downgraded:
            try:
                from . import media_stream

                media_stream.revoke_resource(p["id"], parts[3])
            except Exception:
                pass
        return 200, updated
    raise W.Problem("not_found", "没有这个项目接口", 404)
