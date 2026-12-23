"""Restart ordinary desktop conversations after the process owning a run disappears."""

import atexit
import json
import os
from pathlib import Path
import time

from . import control, permissions, runtime, workbench as W
from .filelock import atomic_json

_TRANSIENT_BUSY_CODES = {"launch_busy", "writer_busy"}


def _tickets(runs):
    return Path(runs) / "workbench" / "active-conversations"


def _cleanup_ticket(directory, run_id, ticket):
    """仅当该轮已进入非运行终态时清理票据，避免异常退出期间误删待续跑凭证。"""
    current = runtime.read(directory)
    if (
        current.get("run_id") == run_id
        and current.get("state") == "running"
        and current.get("phase") != "finished"
    ):
        return
    ticket.unlink(missing_ok=True)


def track_run(directory, run_id):
    """在宿主启动子进程注册 run_id 的同一瞬间写入恢复票据，消除启动期崩溃空窗。"""
    if not run_id:
        return None
    directory = Path(directory)
    folder = _tickets(directory.parent)
    folder.mkdir(parents=True, exist_ok=True)
    ticket = folder / (run_id + ".json")
    atomic_json(ticket, {"session": directory.name})
    return ticket


def track(session):
    # Only current desktop sends opt in. Never revive stale sessions from an
    # earlier installation by searching every historical "running" snapshot.
    ticket = track_run(session.dir, session.run_id)
    if ticket is not None:
        atexit.register(_cleanup_ticket, session.dir, session.run_id, ticket)


def ordinary(thread):
    return (thread.get("projectless") and not any(thread.get(key) for key in (
        "archived", "deletionPending", "subtaskOf", "scheduledPlanId", "scheduledRun",
        "activeDelegation", "readonlyEvidence")))


def candidates(runs):
    return list(_tickets(runs).glob("*.json"))


def before_shutdown(server):
    # Stopping background jobs can revoke their pending approvals. Remember
    # that the user still had a decision to make before that cleanup begins.
    runs = getattr(server, "RUNS", None)
    if not runs:
        return
    for ticket in candidates(runs):
        if permissions.waiting_for_run(ticket.stem, recovering=True):
            ticket.unlink(missing_ok=True)


def eligible(directory, run, checkpoint, server, *, allow_paused=False):
    """Called inside the same launch lock as sends, before clearing control.json."""
    current = runtime.read(directory)
    eb = checkpoint.get("engineBinding")
    is_cli_session = isinstance(eb, dict) and eb.get("kind") == "cli"
    task_input = checkpoint.get("taskInput") if isinstance(checkpoint.get("taskInput"), dict) else {}
    has_payload = bool(
        checkpoint.get("msgs")
        or (is_cli_session and (checkpoint.get("task") or (eb or {}).get("externalSessionId")))
    )
    if (
        checkpoint.get("run_id") != run
        or not has_payload
        or (not is_cli_session and not task_input.get("id"))
        or task_input.get("suspendedOperation")
    ):
        return False
    thread = W.registry()["threads"].get(directory.name, {})
    if allow_paused:
        if not thread or any(thread.get(key) for key in (
            "archived", "deletionPending", "subtaskOf", "scheduledPlanId", "scheduledRun",
            "activeDelegation", "readonlyEvidence")):
            return False
    elif not ordinary(thread):
        return False
    if allow_paused:
        if current.get("run_id") and current.get("run_id") != run:
            return False
        if checkpoint.get("status") not in ("running", "paused", "interrupted"):
            return False
    else:
        if current.get("run_id") != run or current.get("state") != "running" or current.get("phase") == "finished":
            return False
        if checkpoint.get("status") != "running":
            return False
        stop = W.read(control.path(directory))
        if stop.get("stop") and (stop.get("target_run_id") == run if stop.get("target_run_id")
                                 else stop.get("target_pid", current["pid"]) == current["pid"]):
            return False
    if (directory / server.PENDING_CLAIMED).exists() and not (directory / server.PENDING_RESULT).exists():
        return False
    return not permissions.waiting_for_run(run, recovering=True)


def recover(server, tickets):
    """A ticket belongs to one physical run. A resumed run gets its own ticket."""
    for ticket in tickets:
        try:
            ident = W.read(ticket).get("session")
            directory = server._resolve_sid(ident) if ident else None
            keep_ticket = False
            if directory and runtime.read(directory).get("run_id") == ticket.stem:
                if server._active_proc(directory):
                    continue
                code, result = 409, {"code": "launch_busy"}
                for attempt in range(3):
                    code, result = server._continue(directory, "", user_input=False, restart_run=ticket.stem)
                    if code == 200 or result.get("code") not in _TRANSIENT_BUSY_CODES:
                        break
                    if attempt < 2:
                        time.sleep(0.35 * (attempt + 1))
                if code != 200:
                    print("上次会话未续跑", ident, result.get("code", code))
                    if result.get("code") in _TRANSIENT_BUSY_CODES:
                        keep_ticket = True
            if not keep_ticket:
                ticket.unlink(missing_ok=True)
        except (OSError, ValueError, TimeoutError, W.Problem) as error:
            print("无法恢复会话", ticket.stem, error)


def join_restart(prefix, tail):
    """续写时只核对模型被要求重述的完整末行，不能靠模糊相似度裁正文。"""
    last = prefix.rsplit("\n", 1)[-1]
    if tail.startswith(prefix):
        return tail
    if last.strip() and tail.startswith(last):
        return prefix + tail[len(last):]
    return prefix + tail


def _interrupted_subtasks_note():
    raw = os.environ.get("HARNESS_RESTART_INTERRUPTED_SUBTASKS", "").strip()
    if not raw:
        return ""
    try:
        items = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(items, list) or not items:
        return ""
    lines = []
    for item in items[:8]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("nickname") or item.get("id") or "子任务").strip()
        kind = "代码子任务（隔离副本未自动合并）" if item.get("kind") == "code" else "只读子任务"
        goal = str(item.get("goal") or "").strip()[:120]
        lines.append(f"- {name}（{kind}）：{goal}" if goal else f"- {name}（{kind}）")
    if not lines:
        return ""
    return (
        "\n上次中断时以下子任务尚未完成且子进程已退出，已收束为取消状态（未自动重放）：\n"
        + "\n".join(lines)
        + "\n请结合当前进展决定是否重新派发或直接继续主任务。"
    )


def resume_context(session, state, messages, bindings, root, withheld, unconfirmed, target):
    from .provider import Msg
    from .task_handoff import TaskHandoff
    from .task_receipt_facts import visible_writes
    from .working_context import append_update

    task = state["taskInput"]
    run = state["run_id"]
    session.task_handoff = TaskHandoff(root, task["id"], run, session.run_id)
    writes = list(visible_writes(state.get("interruptedWrites", []), task.get("readBindings"), bindings))
    if state.get("status") in {"paused", "interrupted"}:
        note = ("上次任务已暂停，现在按用户要求继续原任务。沿用原要求和已有回执。"
                "已成功的动作不要重复执行，结果不确定的先核对实际状态。")
    else:
        note = ("应用在任务执行中退出，现在继续原任务。沿用原要求和已有回执。"
                "已成功的动作不要重复执行，结果不确定的先核对实际状态。")
    if unconfirmed:
        note += "\n以下写入未留下完整回执。先重新读取文件核对，勿自动重放。\n" + unconfirmed
    note += _interrupted_subtasks_note()
    target["resumedWrites"] = writes
    prefix = "" if withheld else state.get("interruptedAnswer", "")
    runs = [run] if prefix else []
    # 再次中断时，上一段还在临时续写消息中。完成后执行循环会撤下这对消息。
    if not withheld and task.get("continuedRuns"):
        for i in range(len(messages) - 1, 0, -1):
            prompt = messages[i].content
            if (isinstance(prompt, str) and prompt.startswith("[context-update:restart:")
                    and messages[i - 1].role == "assistant" and not messages[i - 1].tool_calls):
                prefix = join_restart(messages[i - 1].content, prefix)
                runs = task["continuedRuns"] + runs
                del messages[i - 1:i + 1]
                break
    if prefix:
        target["continuedRuns"] = runs
        messages.append(Msg("assistant", content=prefix))
        note += ("\n上一条助手消息是退出前的未完成正文。若末行未完，从该行开头逐字接上并补完；"
                 "否则直接续写。保留换行和缩进，不要复述其他行或解释中断。")
    append_update(messages, "restart", note, prefix="应用恢复记录", category="handoff")
    if prefix:
        session.restart_continuation = (messages[-2], messages[-1])
