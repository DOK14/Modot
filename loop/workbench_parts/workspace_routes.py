"""Workspace sub-route handlers extracted from loop/workbench.py."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

from .. import event_index as EI
from ..filelock import FileLock
from ..windows_paths import io_path


_SHUTDOWN_STOP_LOCK = threading.RLock()


def _has_active_owned_resources(sv) -> bool:
    """Return True when this backend still holds any unstopped owned resource requiring shutdown cleanup."""
    wb = _wb()
    if getattr(wb, "_processes", None):
        return True
    for d in list(getattr(wb, "_debuggers", {}).values()):
        if getattr(d, "closed", False):
            continue
        proc = getattr(d, "p", None)
        if proc is not None and hasattr(proc, "poll") and proc.poll() is not None:
            continue
        if proc is not None:
            return True
    try:
        from .. import check_sessions, delegations, project_processes, repository_import, subtasks

        if any(not job.cancel.is_set() for job in check_sessions.owned_jobs()):
            return True
        if any(not job.cancel.is_set() for job in project_processes.owned_jobs()):
            return True
        if getattr(subtasks, "_workers", None):
            return True
        if getattr(delegations, "_controllers", None):
            return True
        with repository_import._LOCK:
            if any(not stop.is_set() for stop in repository_import._IMPORTS.values()):
                return True
    except Exception:
        pass
    return False


def stop_owned_resources(sv) -> dict:
    """Idempotently stop all backend-owned tasks, processes, debuggers, scheduler, and warm pools.

    Always acquires workbench._lock before _SHUTDOWN_STOP_LOCK to prevent ABBA lock-order
    inversions across concurrent lifecycle and server-shutdown paths. Never waits on its own
    thread inside workbench._lock and never signals recovered bare PIDs.
    """
    wb = _wb()
    with wb._lock, _SHUTDOWN_STOP_LOCK:
        from .. import conversation_recovery

        conversation_recovery.before_shutdown(sv)
        scheduler = getattr(sv, "SCHEDULED_TASKS", None)
        if scheduler:
            scheduler.stop()
        from .. import delegations

        delegations.stop_all()
        from ..subtasks import stop_owned

        stop_owned(sv)
        from ..repository_import import stop_owned as stop_repository_imports
        from ..check_sessions import owned_jobs
        from .. import project_processes

        stop_repository_imports()
        for job in owned_jobs():
            job.cancel.set()
        for job in project_processes.owned_jobs():
            job.cancel.set()
        # Only handles owned by this backend are signalled; recovered PIDs are never killed.
        for ident in list(wb._processes):
            try:
                wb.stop_process(ident)
            except (wb.Problem, OSError):
                pass
        for d in list(wb._debuggers.values()):
            if getattr(d, "closed", False):
                continue
            try:
                d.close()
            except Exception:
                pass
        try:
            from .. import cli_warm_pool as _cwp_lifecycle

            _cwp_lifecycle.shutdown_all()
        except Exception:
            pass
        mark_done = getattr(sv, "_mark_owned_cleanup_done", None)
        if callable(mark_done):
            mark_done()
    return {"stopRequested": True}


def drain_owned_resources(sv, *, timeout: float = 8.0) -> dict:
    """Wait outside workbench._lock for owned processes/checks/commands to finish settling receipts."""
    wb = _wb()
    from .. import check_sessions, project_processes, verification_workspace

    deadline = time.monotonic() + max(0.0, float(timeout))
    while (
        wb._processes
        or check_sessions.owned_jobs(include_finalizing=True)
        or project_processes.owned_jobs()
    ) and time.monotonic() < deadline:
        time.sleep(0.05)
    pending_processes = list(wb._processes) + [job.id for job in project_processes.owned_jobs()]
    pending_checks = [job.operation_id for job in check_sessions.owned_jobs(include_finalizing=True)]
    receipt_read_error = None
    try:
        pending_checks = list(dict.fromkeys(pending_checks + check_sessions.unpublished_receipt_ids()))
    except (wb.Problem, OSError, sqlite3.Error) as error:
        receipt_read_error = str(getattr(error, "message", error))
    try:
        verification_workspace.cleanup()
    except Exception:
        pass
    complete = not (pending_processes or pending_checks) and receipt_read_error is None
    reply = dict(
        ok=complete,
        pendingProcessReceipts=pending_processes,
        pendingCheckReceipts=pending_checks,
    )
    if receipt_read_error is not None:
        reply["checkReceiptReadError"] = receipt_read_error
    return reply


def _wb():
    return sys.modules["loop.workbench"]


def _workspace_git_route(w, method, get, b):
    if method == "GET":
        if get("view") == "head":
            return 200, _wb().git_head(w)
        if get("view") == "revision":
            return 200, _wb().git_changes_revision(w, get("snapshot"))
        if get("view") == "changes":
            try:
                after = int(get("after", "0"))
            except ValueError:
                after = -1
            if after < 0:
                raise _wb().Problem("invalid_page", "变更列表位置无效")
            return 200, _wb().git_changes_page(w, after, get("snapshot"), defer_revision=get("deferRevision") == "1")
        return 200, _wb().git_status(w)
    with FileLock(_wb().home() / (w["id"] + ".git.lock")):
        verified = _wb().check_revision(w, b.get("expectedRevision"))
        cmd = b["action"]
        paths = b.get("paths") or []
        for p in paths:
            _wb().file_path(w, p)
        if cmd in {"stage", "unstage"}:
            if not paths:
                raise _wb().Problem("invalid_path", "请选择文件")
            _wb().git(
                w,
                (["add", "--"] if cmd == "stage" else ["reset", "HEAD", "--"])
                + paths,
            )
        elif cmd == "stagePatch":
            patch = str(b["patch"]).encode()
            _wb().git(w, ["apply", "--cached", "--check", "-"], patch)
            _wb().git(w, ["apply", "--cached", "-"], patch)
        elif cmd == "branch":
            branch = str(b.get("branch", ""))
            if (
                not branch.startswith("agent/")
                or _wb().git(
                    w, ["check-ref-format", "--branch", branch], check=False
                ).returncode
            ):
                raise _wb().Problem("invalid_branch", "请输入 agent/ 开头的新分支")
            _wb().git(w, ["switch", "-c", branch])
        elif cmd == "revert":
            if b.get("confirm") is not True or not paths:
                raise _wb().Problem("confirmation", "请确认撤回选中文件")
            # Refuse deletion of untracked files. Back up every target before
            # restoring any tracked path, including unstaged human edits.
            archive = _wb().home() / "revert-backups" / uuid.uuid4().hex
            archive.mkdir(parents=True)
            for name in paths:
                if _wb().git(
                    w, ["ls-files", "--error-unmatch", "--", name], check=False
                ).returncode:
                    raise _wb().Problem("untracked", "未跟踪文件不能自动撤回", 409)
                p = _wb().file_path(w, name)
                if p.is_file():
                    target = archive / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, target)
            _wb().atomic_json(
                archive / "manifest.json",
                {"workspace": w, "paths": paths, "revision": b["expectedRevision"]},
            )
            _wb().git(w, ["restore", "--worktree", "--", *paths])
        elif cmd == "applyCommit":
            if _wb().git_status(w)["files"]:
                raise _wb().Problem("dirty_target", "目标工作区必须先处理未提交改动", 409)
            if _wb().git_status(w)["protected"]:
                raise _wb().Problem("protected_branch", "请先选择功能分支", 403)
            source = _wb().workspace(b.get("sourceWorkspaceId"))
            if source.get("parent") != w["id"]:
                raise _wb().Problem(
                    "wrong_source", "来源必须是当前工作区创建的 worktree", 403
                )
            if _wb().git_status(source)["files"]:
                raise _wb().Problem("dirty_source", "请先提交来源工作区的改动", 409)
            commit = _wb().git(source, ["rev-parse", "HEAD"]).stdout.decode().strip()
            if commit != b.get("sourceCommit"):
                raise _wb().Problem("revision_conflict", "来源提交已经变化", 409)
            baseline = (
                source.get("baseCommit")
                or _wb().git(w, ["merge-base", "HEAD", commit]).stdout.decode().strip()
            )
            if _wb().git(
                source, ["rev-list", "--merges", baseline + ".." + commit]
            ).stdout.strip():
                raise _wb().Problem(
                    "merge_history", "含合并提交，请在外部 Git 工具审查引入", 409
                )
            commits = (
                _wb().git(source, ["rev-list", "--reverse", baseline + ".." + commit])
                .stdout.decode()
                .split()
            )
            if not commits:
                raise _wb().Problem("empty_change", "没有可引入的提交", 409)
            _wb().change_registry(
                lambda data: data["workspaces"][w["id"]].update(
                    pendingIntegration={"source": source["id"], "commit": commit}
                )
            )
            _wb().git(w, ["cherry-pick", *commits])

            def delivered(data):
                data["workspaces"][source["id"]]["deliveredCommit"] = commit
                data["workspaces"][w["id"]].pop("pendingIntegration", None)

            _wb().change_registry(delivered)
        elif cmd in {"continueIntegration", "abortIntegration"}:
            if _wb().git_status(w)["protected"]:
                raise _wb().Problem("protected_branch", "请在功能分支处理引入", 403)
            pending = w.get("pendingIntegration")
            if not pending:
                raise _wb().Problem("not_found", "没有工作台引入中的操作", 404)
            _wb().git(
                w,
                ["-c", "core.editor=true", "cherry-pick", "--continue"]
                if cmd == "continueIntegration"
                else ["cherry-pick", "--abort"],
            )

            def finish(data):
                if cmd == "continueIntegration":
                    data["workspaces"][pending["source"]]["deliveredCommit"] = (
                        pending["commit"]
                    )
                data["workspaces"][w["id"]].pop("pendingIntegration", None)

            _wb().change_registry(finish)
        elif cmd == "commit":
            if verified["protected"]:
                raise _wb().Problem("protected_branch", "请在功能分支提交", 403)
            if not str(b.get("message", "")).strip():
                raise _wb().Problem("invalid_command", "提交说明不能为空")
            _wb().git(w, ["commit", "-m", b["message"]])
        elif cmd == "push":
            if verified["protected"]:
                raise _wb().Problem("protected_branch", "禁止直接推送保护分支", 403)
            if b.get("confirm") is not True:
                raise _wb().Problem("confirmation", "请确认目标远端", 400)
            _wb().git(w, ["push", "-u", "origin", "HEAD"])
        else:
            raise _wb().Problem("invalid_command", "不支持的 Git 操作")
        _wb()._invalidate_git_changes_cache(w)
        return 200, _wb().git_status(w)


# 在已解析的工作区内分派文件浏览、内容搜索与差异读取。
def _workspace_file_read_route(w, op, method, get):
    if op == "files" and method == "GET":
        return 200, {"entries": _wb().files(w, get("path"))}
    if op == "file" and method == "GET":
        view = get("view")
        if view in {"page", "preview", "bytes"}:
            return 200, _wb().workspace_file_page(
                w, get("path"), get("revision", None), get("after", "0"), view
            )
        return 200, _wb().file_read(w, get("path"), editor=True)
    if op == "search":
        return 200, {"matches": _wb().search(w, get("q"), get("content") == "1")}
    if op == "diff":
        path = get("path") or None
        preview = get("view") == "preview"
        if preview and not path:
            raise _wb().Problem("invalid_path", "请选择要查看的文件")
        return 200, _wb().git_diff(w, path, get("staged") == "1", include_revision=not preview)
    return None


# 分派工作间宿主的初始化信息、存储概览和退出请求。
def _host_lifecycle_route(method, parts, q, b, sv):
    action = parts[0]
    if parts == ["local-storage"] and method == "GET":
        from .. import local_storage

        return local_storage.route()
    if action == "bootstrap":
        from .. import permissions

        profile = permissions.profile()
        include_git = (q.get("includeGit") or ["1"])[0] != "0"
        return 200, {
            "version": 2,
            "defaultPath": str(sv.APP),
            "workspaces": [
                _wb().capability(w, include_git=include_git)
                for w in _wb().registry()["workspaces"].values()
                if w.get("kind") != "conversation" and io_path(w["path"]).is_dir()
            ],
            "policy": sv.POLICY,
            "permissions": profile,
            "hostTransportBlocks": {
                kind: _wb().host_transport_block(kind, profile["sandboxMode"])
                for kind in ("terminal", "debug", "preview")
            },
        }
    if action == "lifecycle":
        if method == "GET":
            return 200, _wb().lifecycle(sv)
        if b.get("confirm") is not True:
            raise _wb().Problem("confirmation", "需要明确结束工作台进程")
        if b.get("shutdownServer") is True or b.get("action") == "shutdown":
            mark = getattr(sv, "_mark_shutting_down", None)
            if callable(mark):
                mark()
        return 200, stop_owned_resources(sv)
    return None


# 在已登记的工作区查看能力、旧任务和待处理事项，或关联只读历史会话。
def _workspace_registry_route(w, op, method, b, sv):
    if not op:
        return 200, _wb().capability(w)
    if op == "jobs":
        if method != "GET":
            raise _wb().Problem("execution_retired", "旧任务仅供查看，请在会话中建立持续委托", 410)
        return 200, sv._jobs_index(workspace=w["path"])
    if op == "inbox":
        items = []
        for t in _wb().registry()["threads"].values():
            if t["workspaceId"] != w["id"]:
                continue
            d = sv._resolve_sid(t["id"])
            if not d:
                continue
            approval = _wb().pending_approval(d)
            decision = t.get("approvalDecision") or {}
            if approval and decision.get("event") != _wb().digest(
                json.dumps(approval, sort_keys=True).encode()
            ):
                items.append({"kind": "approval", "thread": t, "approval": approval})
            if (d / sv.PENDING_CLAIMED).exists() and not (
                d / sv.PENDING_RESULT
            ).exists():
                items.append({"kind": "unknown", "thread": t})
        return 200, {"items": items}
    if op == "legacy-sessions":
        registered = _wb().registry()["threads"]
        if method == "GET":
            candidates = []
            for row in sv._sessions(200):
                if row["id"] in registered:
                    continue
                d = sv._resolve_sid(row["id"])
                session = _wb().read(d / "session.json") if d else {}
                cwd = session.get("cwd")
                if cwd and Path(cwd).resolve() == Path(w["path"]).resolve():
                    candidates.append(
                        {
                            "id": row["id"],
                            "title": row["title"],
                            "active": row["runtime"]["active"],
                        }
                    )
            return 200, {"sessions": candidates}
        d = sv._resolve_sid(str(b.get("sessionId", "")))
        session = _wb().read(d / "session.json") if d else {}
        if (
            not session.get("cwd")
            or Path(session["cwd"]).resolve() != Path(w["path"]).resolve()
        ):
            raise _wb().Problem("wrong_source", "历史会话没有明确匹配当前工作区的 cwd", 403)
        if _wb().RT.status(d)["active"]:
            raise _wb().Problem("active_run", "请先等待旧会话结束再关联", 409)
        ident = d.name
        if ident in registered:
            raise _wb().Problem("already_imported", "此会话已经关联", 409)
        # Default to read-only review; importing history never grants write permission.
        item = {
            "id": ident,
            "taskId": uuid.uuid4().hex,
            "workspaceId": w["id"],
            "kind": "review",
            "title": str(b.get("title") or "历史会话")[:100],
            "created": _wb().time.time(),
            "imported": True,
        }
        _wb().change_registry(lambda data: data["threads"].__setitem__(ident, item))
        return 200, item
    return None


# 列出当前工作区的会话并补充运行状态，或创建一条会话记录。
def _workspace_thread_collection_route(w, items, method, parts, b, sv):
    if method == "GET" and len(parts) == 3:
        for item in items:
            d = sv._resolve_sid(item["id"])
            item["runtime"] = (
                _wb().RT.status(d) if d else {"state": "unknown", "active": False}
            )
        return 200, {"threads": items}
    if len(parts) == 3:
        kind = b.get("kind", "implementation")
        if kind not in {"implementation", "question", "discussion", "review"}:
            raise _wb().Problem("invalid_thread", "未知会话类型")
        return _wb()._create_thread(w, b.get("title"), kind, sv)
    return None


# 读取已核对归属的会话历史或当前输出。
def _workspace_thread_read(thread, directory, action, get):
    if action == "events":
        limit = max(1, min(500, int(get("limit", "200"))))
        before = get("before")
        rows, total, history_meta = EI.page(
            directory / "events.jsonl",
            after=max(0, int(get("after", "0"))),
            limit=limit + 1,
            tail=get("tail") == "1",
            before=int(before) if before else None,
            after_position=int(get("after_offset"))
            if get("after_offset")
            else None,
            before_position=int(get("before_offset"))
            if get("before_offset")
            else None,
        )
        if (
            get("generation")
            and get("generation") != history_meta["generation"]
        ):
            raise _wb().Problem(
                "history_changed",
                "原始日志已重建，旧历史游标不能继续使用，请返回当前记录",
                409,
            )
        more = len(rows) > limit or bool(history_meta.get("pageClipped"))
        if more:
            rows = rows[-limit:] if get("tail") == "1" else rows[:limit]
        from ..conversation_record import timeline_events
        from ..evidence_redaction import redact

        rows = timeline_events(directory / "events.jsonl", rows, history_meta)
        if thread.get("projectless"):
            from ..action_review import timeline_event

            rows = [timeline_event(row) for row in rows]
        return 200, {
            **history_meta,
            "next_offset": max(
                (r["sourceOffset"] for r in rows),
                default=int(get("after_offset", "-1")),
            ),
            "events": redact(rows),
            "total": total,
            "has_more": more,
            "next_after": max(
                (r.get("seq", 0) for r in rows), default=int(get("after", "0"))
            ),
            "first": min((r.get("seq", 0) for r in rows), default=0),
        }
    if action == "live":
        from ..private_keys import live_tail
        text, truncated = live_tail(directory / "stream.txt")
        return 200, {"text": text, "truncated": truncated}
    raise _wb().Problem("invalid_method", "此会话命令需要 POST", 405)


def _parse_stop_children(b) -> bool:
    if not isinstance(b, dict) or "stopChildren" not in b or b["stopChildren"] is None:
        return False
    val = b["stopChildren"]
    if type(val) is not bool:
        raise _wb().Problem("invalid_command", "stopChildren 必须是布尔值")
    return val


def _stop_supervised_children(parent_id: str, sv, *, reason: str, code: str) -> list[str]:
    """级联停止由父会话通过 handoffFrom / forkOf 派生且当前活跃的子会话（含递归后代与防环）。"""
    from .. import control

    threads = _wb().registry().get("threads") or {}
    queue = [parent_id]
    visited = {parent_id}
    descendants: list[dict] = []
    while queue:
        cur = queue.pop(0)
        for tid, t in threads.items():
            if not isinstance(t, dict) or tid in visited or t.get("archived"):
                continue
            hf = t.get("handoffFrom") or {}
            fk = t.get("forkOf") or {}
            if (isinstance(hf, dict) and hf.get("conversationId") == cur) or (
                isinstance(fk, dict) and fk.get("conversationId") == cur
            ):
                visited.add(tid)
                descendants.append(t)
                queue.append(tid)

    stopped_ids: list[str] = []
    for child in descendants:
        cid = child["id"]
        cd = sv._resolve_sid(cid) if sv and hasattr(sv, "_resolve_sid") else None
        if not cd:
            continue
        c_proc = sv._active_proc(cd) if sv and hasattr(sv, "_active_proc") else None
        c_rt_status = _wb().RT.status(cd)
        if c_proc is None and not c_rt_status.get("active"):
            continue
        if child.get("projectless"):
            try:
                from ..repository_import import cancel_private_import

                cancel_private_import(cd, _wb().RT.read(cd).get("run_id"))
            except Exception:
                pass
        try:
            c_rt = _wb().RT.read(cd)
            control.request_stop(
                cd,
                why=reason,
                after_turn=not child.get("projectless"),
                target_pid=c_proc.pid if c_proc is not None else c_rt.get("pid"),
                target_run_id=c_rt.get("run_id"),
            )
            stopped_ids.append(cid)
        except OSError:
            pass
        try:
            from .. import cli_warm_pool as _cwp_child

            _cwp_child.abort_conversation_everywhere(cid)
        except Exception:
            pass
        if child.get("projectless"):
            try:
                from .. import debugging

                debugging.stop_conversation(cid)
            except Exception:
                pass
            try:
                from ..subtasks import cancel_all

                cancel_all(cid, sv, code=code, reason=reason)
            except Exception:
                pass
    return stopped_ids


def _stop_thread_run(
    thread,
    d,
    sv,
    *,
    why: str = "用户停止当前会话运行",
    after_turn: bool | None = None,
    interrupt_model: bool = False,
    cancel_reason: str = "用户停止了父任务",
) -> None:
    """触发会话运行停止：取消私有导入、写 control.json、中止外部 CLI 暖池并取消调试与活跃子任务。"""
    from .. import control

    if thread.get("projectless"):
        from ..repository_import import cancel_private_import

        cancel_private_import(d, _wb().RT.read(d).get("run_id"))
    proc = sv._active_proc(d) if sv and hasattr(sv, "_active_proc") else None
    rt = _wb().RT.read(d)
    control.request_stop(
        d,
        why=why,
        after_turn=(not thread.get("projectless") if after_turn is None else bool(after_turn)),
        interrupt_model=bool(interrupt_model),
        target_pid=proc.pid if proc is not None else rt.get("pid"),
        target_run_id=rt.get("run_id"),
    )
    try:
        from .. import cli_warm_pool as _cwp_stop

        _cwp_stop.abort_conversation_everywhere(thread["id"])
    except Exception:
        pass
    if thread.get("projectless"):
        from .. import debugging

        debugging.stop_conversation(thread["id"])
        from ..subtasks import cancel_all

        cancel_all(thread["id"], sv, code="user_stop", reason=cancel_reason)


# 处理已核对归属的会话控制、验收和人工决定。
def _workspace_thread_control_route(w, thread, d, action, b, sv):
    if action == "stop":
        stop_children = _parse_stop_children(b)
        try:
            _stop_thread_run(thread, d, sv)
        except OSError as error:
            return 503, {
                "ok": False,
                "code": "stop_write_failed",
                "error": f"停止指令未送达，无法写入会话控制文件（{error}）",
            }

        res = {"ok": True, "state": "stopping"}
        if stop_children:
            res["stoppedChildren"] = _stop_supervised_children(
                thread["id"], sv, reason="父会话已停止，级联停止子会话", code="user_stop"
            )
        return 200, res
    if action == "accept":
        if not _wb().git_status(w)["available"]:
            raise _wb().Problem(
                "revision_unavailable",
                "版本化验收需要 Git；此目录可编辑和运行，但无法绑定验收版本",
                409,
            )
        if _wb().RT.status(d)["active"]:
            raise _wb().Problem("active_run", "任务仍在运行，不能标记验收", 409)
        _wb().check_revision(w, b.get("expectedRevision"))
        if not str(b.get("reason", "")).strip():
            raise _wb().Problem("reason_required", "请输入验收依据")

        def accept(data):
            t = data["threads"][thread["id"]]
            t.update(
                acceptedAt=_wb().time.time(),
                acceptedRevision=b["expectedRevision"],
                acceptanceNote=b["reason"],
            )
            return t

        return 200, _wb().change_registry(accept)
    if action == "archive":
        from .. import operations
        stop_children = _parse_stop_children(b)
        if _wb().RT.status(d)["active"]:
            raise _wb().Problem("active_run", "运行中的任务不能归档", 409)
        archived = bool(b.get("archived", True))
        if thread.get("projectless") and archived:
            from .. import debugging

            debugging.stop_conversation(thread["id"])
            from ..subtasks import cancel_all

            cancel_all(thread["id"], sv,code='archived',reason='父会话已归档')
        stopped_children = []
        if archived and stop_children:
            stopped_children = _stop_supervised_children(
                thread["id"], sv, reason="父会话已归档，级联停止子会话", code="archived"
            )
        if thread.get("archived") and not archived:
            operations.cancel_waiting_inputs(_wb().P.data_root(), d)
        _wb().change_registry(lambda data: data["threads"][thread["id"]].update(archived=archived))
        if archived:
            try:
                from .. import cli_warm_pool as _cwp_arch
                _cwp_arch.close_conversation_everywhere(thread["id"], graceful=True)
            except Exception:
                pass
            operations.cancel_waiting_inputs(_wb().P.data_root(), d)
        res = {"ok": True}
        if archived and stop_children:
            res["stoppedChildren"] = stopped_children
        return 200, res
    if action == "resolve":
        if b.get("confirm") is not True:
            raise _wb().Problem("confirmation", "请先核对日志与实际产出")
        return sv._acknowledge_pending(d, wait_for_launch=False)
    if action == "approval":
        from .. import grants

        pending = _wb().pending_approval(d)
        if not pending or pending["sig"] != b.get("sig"):
            raise _wb().Problem("approval_expired", "审批已失效，请重新读取", 409)
        event = _wb().digest(json.dumps(pending, sort_keys=True).encode())
        if (thread.get("approvalDecision") or {}).get("event") == event:
            raise _wb().Problem("approval_expired", "该审批已经决定，请在会话中继续", 409)
        if b.get("decision") == "allow":
            result = grants.grant(
                pending["sig"],
                kind=pending.get("gkind", ""),
                mode=grants.ONCE,
                why="工作台用户仅允许这一次",
                src="ui",
                label=pending.get("label", ""),
            )
        elif b.get("decision") == "deny":
            result = grants.deny(
                pending["sig"],
                why="工作台用户拒绝",
                src="ui",
                label=pending.get("label", ""),
            )
        else:
            raise _wb().Problem("invalid_command", "请选择允许一次或拒绝")
        if result.get("ok") is False:
            return 409, result
        _wb().change_registry(
            lambda data: data["threads"][thread["id"]].update(
                approvalDecision={
                    "event": event,
                    "decision": b["decision"],
                    "at": _wb().time.time(),
                }
            )
        )
        # Do not silently resume with a broader server policy. The next send
        # still follows this thread's persisted kind and writer ownership.
        return 200, dict(
            result, note="决定已保存。请在该会话发送继续，仍使用原会话权限。"
        )
    return None


# w、thread 和 d 分别是已解析的工作区记录、目标会话记录及该会话的数据目录。
# b 包含用户输入、执行配置及传输层传入的 _request_id。已有运行时返回的 queued
# 表示输入已持久接收，后续由运行收尾或恢复入口接手启动。
def _workspace_thread_send(w, thread, d, workspace_threads, b, sv, *, conversation, scheduled_start):
    from ..private_keys import text as protect_text
    text = protect_text(str(b.get("text", ""))).strip()
    b = dict(b, text=text)
    has_attachments = bool(conversation and b.get("attachmentIds")) or bool(b.get("images"))
    if not text and not has_attachments:
        raise _wb().Problem("invalid_command", "请输入任务要求")
    readonly = thread["kind"] != "implementation"
    from ..protocol import validate_command

    validate_command(b)
    options = {
        name: b[name]
        for name in ("min_reads", "min_chars", "max_turns", "ctx")
        if b.get(name) is not None
    }
    if conversation:
        options["execution_config"] = b["executionConfig"]
        if b.get("attachmentIds"):
            options["attachment_ids"] = b["attachmentIds"]
        if b.get("githubPage"):
            options["github_context"] = b["githubPage"]
        if isinstance(b.get("_relayedFrom"), dict):
            options["relayed_from"] = b["_relayedFrom"]
    if scheduled_start:
        options["scheduled_start"] = True
    from .. import operations
    proc = sv._active_proc(d) if hasattr(sv, "_active_proc") else None
    waiting = operations.waiting_inputs(d)
    pending_claimed = getattr(sv, "PENDING_CLAIMED", "pending-after.claimed.json")
    pending_result = getattr(sv, "PENDING_RESULT", "pending-after.result.json")
    has_unconfirmed_claimed = (d / pending_claimed).exists() and not (d / pending_result).exists()
    if proc is None and has_unconfirmed_claimed:
        if not waiting:
            raise _wb().Problem(
                "pending_unknown",
                "存在上次中断未确认的待办请求，请先核对日志与产出并归档待办后再发送",
                409,
            )
        claimed_rec = _wb().read(d / pending_claimed) or {}
        disp = claimed_rec.get("dispatcher") or {}
        live_dispatch = (
            bool(disp.get("pid"))
            and disp.get("pid") == os.getpid()
            and disp.get("identity") == _wb().RT.identity(os.getpid())
        )
        if not live_dispatch:
            raise _wb().Problem(
                "pending_unknown",
                "存在上次中断未确认的待办请求，请先核对日志与产出并归档待办后再发送",
                409,
            )
    if proc is not None or waiting:
        if scheduled_start:
            raise _wb().Problem("active_run", "定时会话仍有运行正在执行", 409)
        if proc is not None and conversation and text in {'继续','继续。','continue','resume'} and not (b.get('images') or b.get('attachmentIds')):
            from ..subtasks import listing
            active_id=_wb().RT.read(d).get('run_id')
            if active_id and any((r.get('worker',{}).get('wakeClaim') or {}).get('runId')==active_id for r in listing(thread['id'])):
                return 200,dict(session=thread['id'],pid=proc.pid,alreadyRunning=True)
        mode = b.get("mode") or ("steer" if conversation else None)
        if (readonly and not conversation) or mode not in {"steer", "interrupt_now", "queued"}:
            raise _wb().Problem(
                "active_run", "运行中请使用旁问，或选择立即打断重审/步边界调整/排队补充", 409
            )
        kind = "interrupt" if mode in {"steer", "interrupt_now"} else "say"
        interrupt_now = mode == "interrupt_now"
        request = {
            "text": text,
            "crew": b.get("crew", "l0"),
            "_request_id": b.get("_request_id"),
            "policy": "readonly" if readonly else getattr(sv, "POLICY", None),
            **({"after_turn": True, "interrupt_model": interrupt_now} if kind == "interrupt" else {}),
            **options,
        }
        if not sv._queue_pending(d, proc, kind, request):
            raise _wb().Problem("queue_full", "已有待办，当前输入尚未接收", 409)
        if kind == "interrupt" and proc is not None:
            from .. import control

            control.request_stop(
                d,
                why="工作台用户立即插话重审" if interrupt_now else "工作台用户调整要求",
                after_turn=True,
                interrupt_model=interrupt_now,
                target_pid=proc.pid,
                target_run_id=_wb().RT.read(d).get("run_id"),
            )
            if interrupt_now:
                try:
                    from .. import cli_warm_pool as _cwp_int
                    _cwp_int.abort_conversation_everywhere(thread["id"])
                except Exception:
                    pass
                if thread.get("projectless"):
                    from ..subtasks import cancel_all

                    cancel_all(
                        thread["id"],
                        sv,
                        code="user_interrupt",
                        reason="用户立即打断重审",
                    )
                if _parse_stop_children(b):
                    _stop_supervised_children(
                        thread["id"], sv, reason="用户立即打断父会话，级联停止子会话", code="user_interrupt"
                    )
        return 200, operations.followup_receipt(request, {
            "queued": True,
            "note": "已持久保存；正在立即打断当前思考并重新审视任务"
            if mode == "interrupt_now" and proc is not None
            else "已持久保存；将在执行步边界调整"
            if kind == "interrupt" and proc is not None
            else "已持久排队，前面的运行结束后继续",
        })
    if not readonly:
        status = _wb().git_status(w)
        if status.get("protected"):
            raise _wb().Problem(
                "protected_branch",
                "请创建独立 worktree 或切到功能分支后执行修改",
                403,
            )
        for other in workspace_threads:
            od = sv._resolve_sid(other["id"])
            if (
                other["id"] != thread["id"]
                and other["kind"] == "implementation"
                and od
                and _wb().RT.status(od)["active"]
            ):
                raise _wb().Problem(
                    "writer_busy",
                    "已有自动写入任务，请使用旁问或独立 worktree",
                    409,
                )
    return sv._continue(
        d,
        text,
        crew=b.get("crew", "l0"),
        policy="readonly" if readonly else sv.POLICY,
        wait_for_launch=False,
        **options,
    )


# 分派已登记工作区的 PR 和工作树操作，沿用对应的版本校验与锁。
def _workspace_pr_worktree_route(w, op, method, b, sv):
    if op == "pull-request":
        if method == "GET":
            return _wb().pull_request(w, method, b)
        with FileLock(_wb().home() / (w["id"] + ".git.lock")):
            return _wb().pull_request(w, method, b)
    if op == "worktree":
        if method != "POST":
            raise _wb().Problem("invalid_method", "需要 POST")
        _wb().check_revision(w, b.get("expectedRevision"))
        branch = str(b.get("branch", ""))
        if (
            not branch.startswith("agent/")
            or _wb().git(w, ["check-ref-format", "--branch", branch], check=False).returncode
        ):
            raise _wb().Problem("invalid_branch", "请输入 agent/ 开头的合法新分支")
        base = b.get("base") or _wb().git_status(w)["head"]
        base = (
            _wb().git(w, ["rev-parse", "--verify", "--end-of-options", base + "^{commit}"])
            .stdout.decode()
            .strip()
        )
        target = _wb().home() / "worktrees" / uuid.uuid4().hex
        target.parent.mkdir(exist_ok=True)
        _wb().git(w, ["worktree", "add", "-b", branch, str(target), base])
        child = _wb().register(str(target), "worktree", w["id"])
        _wb().change_registry(
            lambda data: data["workspaces"][child["id"]].update(baseCommit=base)
        )
        return 200, _wb().capability(_wb().workspace(child["id"]))
    if op == "handoff":
        if not w.get("parent"):
            raise _wb().Problem("wrong_source", "当前工作区不是并行 worktree")
        parent = _wb().workspace(w["parent"])
        head = _wb().git_status(w)["head"]
        baseline = (
            w.get("baseCommit")
            or _wb().git(w, ["merge-base", "HEAD", _wb().git_status(parent)["head"]])
            .stdout.decode()
            .strip()
        )
        raw = _wb().git(w, ["diff", "--no-ext-diff", "--no-color", baseline, head]).stdout
        return 200, {
            "sourceCommit": head,
            "baseCommit": baseline,
            "parentId": parent["id"],
            "commits": _wb().git(w, ["log", "--format=%h %s", baseline + ".." + head])
            .stdout.decode("utf-8", "replace")
            .splitlines(),
            "text": raw[:_wb().LIMIT].decode("utf-8", "replace"),
            "truncated": len(raw) > _wb().LIMIT,
        }
    if op == "remove-worktree":
        if method != "POST" or b.get("confirm") is not True:
            raise _wb().Problem("confirmation", "请确认回收工作树，分支将保留")
        if w.get("kind") != "worktree" or not w.get("parent"):
            raise _wb().Problem("wrong_source", "只可回收工作台创建的 worktree", 403)
        _wb().check_revision(w, b.get("expectedRevision"))
        s = _wb().git_status(w)
        if s["files"]:
            raise _wb().Problem("dirty_source", "工作区有未提交改动，不能回收", 409)
        if s["head"] not in {w.get("baseCommit"), w.get("deliveredCommit")}:
            raise _wb().Problem("undelivered", "存在未交付提交，请先引入成果", 409)
        activity = _wb().lifecycle(sv)
        if (
            any(r["workspaceId"] == w["id"] for r in activity["processes"])
            or any(
                t["workspaceId"] == w["id"] and t["id"] in activity["threads"]
                for t in _wb().registry()["threads"].values()
            )
            or any(
                d.workspace["id"] == w["id"] and d.p.poll() is None
                for d in list(_wb()._debuggers.values())
            )
        ):
            raise _wb().Problem("active_run", "任务、终端或调试仍在运行，不能回收", 409)
        parent = _wb().workspace(w["parent"])
        _wb().git(parent, ["worktree", "remove", "--", w["path"]])
        _wb().change_registry(lambda data: data["workspaces"].pop(w["id"], None))
        return 200, {"ok": True, "parentId": parent["id"]}
    return None


# 读取运行输出并控制后端持有的终端和调试器。
def _workbench_runtime_io_route(action, method, parts, get, b):
    if action == "debug":
        d = _wb()._debuggers.get(parts[1]) if len(parts) > 1 else None
        if not d:
            raise _wb().Problem("not_found", "调试器不存在", 404)
        if method == "GET":
            after = max(0, int(get("after", "0")))
            with d.lock:
                start = max(after, d.first)
                rows = []
                size = 0
                for message in d.messages[start - d.first :]:
                    length = len(json.dumps(message).encode())
                    if rows and (size + length > _wb().LIMIT or len(rows) >= 200):
                        break
                    rows.append(message)
                    size += length
                cursor = start + len(rows)
                from ..evidence_redaction import redact

                return 200, {
                    "messages": redact(rows),
                    "next": cursor,
                    "hasMore": cursor < d.first + len(d.messages),
                    "gap": after < d.first,
                    "phase": d.phase,
                    "stoppedThread": d.stoppedThread,
                    "alive": d.p.poll() is None,
                }
        if b["command"] == "disconnect":
            d.close()
            return 200, dict(
                ok=True,
                id=d.id,
                seq=d.seq,
                state="interrupted",
                familyTerminationConfirmed=True,
            )
        return 200, d.send(b["command"], b.get("arguments") or {})
    if action == "processes":
        ident = parts[1]
        if method == "GET":
            return 200, _wb().process_output(ident, int(get("after", "0")))
        p = _wb()._processes.get(ident)
        r = _wb().process_record(ident)
        if parts[-1] == "stop":
            return 200, _wb().stop_process(ident)
        if not p or r["kind"] != "terminal":
            raise _wb().Problem("not_found", "交互终端已结束", 409)
        if parts[-1] == "input":
            text = str(b.get("text", ""))[:16384]
            if r.get("atPrompt") and ("\r" in text or "\n" in text):
                _wb()._terminal_prompt(ident, False)
            p.write(text)
            return 200, {"ok": True}
        if parts[-1] == "resize":
            p.setwinsize(max(2, min(200, b["rows"])), max(10, min(400, b["cols"])))
            return 200, {"ok": True}
    return None


def _side_terminal(w, argv, conversation_id):
    """侧栏沿用当前会话的目录和权限，包括子进程放行及运行期间的降权监听。"""
    from .. import project_workroom, tools

    view = project_workroom.context(conversation_id)
    if view["status"] == "readonly":
        raise _wb().Problem("readonly_evidence", view["notice"], 403)
    if not any(Path(root["path"]) == Path(w["path"]) for root in view["roots"]):
        raise _wb().Problem("resource_denied", "该目录已不在当前会话的工作区内，请重新选择。", 403)
    token = tools.set_call({"sessionId": conversation_id})
    try:
        return _wb().launch(w, argv, "terminal")
    finally:
        tools.reset_call(token)


# 在已登记的工作区内查看和启动检查、终端、调试器，并保存运行配置。
def _workspace_runtime_route(w, op, method, b):
    if op == "checks" or op == "terminals":
        if method == "GET":
            return 200, {
                "processes": [
                    _wb().process_record(p.stem)
                    for p in (_wb().home() / "processes").glob("*.json")
                    if _wb().read(p).get("workspaceId") == w["id"]
                ]
            } if (_wb().home() / "processes").exists() else {"processes": []}
        if op == "checks":
            return 200, _wb().launch(w, b["argv"])
        if b.get("confirm") is not True:
            raise _wb().Problem("confirmation", "交互终端按用户权限执行，请明确创建", 400)
        argv = b.get("argv") or (
            [os.environ.get("COMSPEC", "cmd.exe")] if os.name == "nt" else ["/bin/sh"]
        )
        if "conversationId" in b:
            return 200, _side_terminal(w, argv, b["conversationId"])
        return 200, _wb().launch(w, argv, "terminal")
    if op == "debuggers":
        if method == "GET":
            return 200, {
                "debuggers": [
                    {"id": d.id, "alive": d.p.poll() is None, "workspaceId": w["id"]}
                    for d in list(_wb()._debuggers.values())
                    if d.workspace["id"] == w["id"]
                ]
            }
        d = _wb().Debugger(w)
        _wb()._debuggers[d.id] = d
        try:
            _wb().atomic_json(
                _wb().record_path(d.id),
                dict(
                    id=d.id,
                    workspaceId=w["id"],
                    kind="debug",
                    actor="human",
                    pid=d.p.pid,
                    identity=_wb().RT.identity(d.p.pid),
                    ownerPid=os.getpid(),
                    ownerIdentity=_wb().RT.identity(os.getpid()),
                    state="running",
                    started=_wb().time.time(),
                    revision=_wb().current_revision(w),
                    exitCode=None,
                ),
            )
        except Exception:
            d.close()
            raise
        return 200, {"id": d.id, "workspaceId": w["id"]}
    if op == "presets":
        if method == "GET":
            return 200, {"presets": _wb().registry()["presets"].get(w["id"], [])}
        values = b.get("presets")
        if not isinstance(values, list):
            raise _wb().Problem("invalid_command", "运行配置应为数组")
        _wb().change_registry(lambda data: data["presets"].__setitem__(w["id"], values))
        return 200, {"presets": values}
    return None


# 读取审查意见，创建或处理时核对检出目录的版本并留下记录。
def _workspace_review_route(w, method, b):
    if method == "GET":
        return 200, {"reviews": _wb().registry()["reviews"].get(w["id"], [])}
    _wb().check_revision(w, b.get("expectedRevision"))
    if not _wb().git_status(w)["available"]:
        raise _wb().Problem("revision_unavailable", "版本化审查需要 Git", 409)
    if b.get("id"):
        if b.get("state") not in {"open", "resolved", "needs_review"}:
            raise _wb().Problem("invalid_review", "未知审查状态")
        if not str(b.get("reason", "")).strip():
            raise _wb().Problem("reason_required", "请输入复核依据")

        def resolve(data):
            finding = next(
                (r for r in data["reviews"].get(w["id"], []) if r["id"] == b["id"]),
                None,
            )
            if not finding:
                raise _wb().Problem("not_found", "发现不存在", 404)
            finding.update(
                state=b["state"],
                resolution=b["reason"],
                resolutionRevision=_wb().current_revision(w),
                resolvedAt=_wb().time.time(),
            )
            return finding

        return 200, _wb().change_registry(resolve)
    review = {
        "id": uuid.uuid4().hex,
        "revision": _wb().current_revision(w),
        "path": b.get("path"),
        "line": b.get("line"),
        "text": str(b.get("text", ""))[:8000],
        "state": b.get("state", "open"),
        "created": _wb().time.time(),
    }
    _wb().change_registry(
        lambda data: data["reviews"].setdefault(w["id"], []).append(review)
    )
    return 200, review
