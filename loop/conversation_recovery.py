"""Restart ordinary desktop conversations after the process owning a run disappears."""

import atexit
from pathlib import Path

from . import control, permissions, runtime, workbench as W
from .filelock import atomic_json


def _tickets(runs):
    return Path(runs) / "workbench" / "active-conversations"


def track(session):
    # Only current desktop sends opt in. Never revive stale sessions from an
    # earlier installation by searching every historical "running" snapshot.
    directory = session.dir
    folder = _tickets(directory.parent)
    folder.mkdir(parents=True, exist_ok=True)
    ticket = folder / (session.run_id + ".json")
    atomic_json(ticket, {"session": directory.name})
    atexit.register(ticket.unlink, missing_ok=True)


def ordinary(thread):
    return (thread.get("projectless") and not any(thread.get(key) for key in (
        "archived", "deletionPending", "subtaskOf", "scheduledPlanId", "scheduledRun",
        "activeDelegation", "readonlyEvidence")))


def candidates(runs):
    return list(_tickets(runs).glob("*.json"))


def before_shutdown(server):
    # Stopping background jobs can revoke their pending approvals. Remember
    # that the user still had a decision to make before that cleanup begins.
    for ticket in candidates(server.RUNS):
        if permissions.waiting_for_run(ticket.stem, recovering=True):
            ticket.unlink(missing_ok=True)


def eligible(directory, run, checkpoint, server):
    """Called inside the same launch lock as sends, before clearing control.json."""
    current = runtime.read(directory)
    if current.get("run_id") != run or current.get("state") != "running" or current.get("phase") == "finished":
        return False
    if (checkpoint.get("run_id") != run or checkpoint.get("status") != "running"
            or not checkpoint.get("msgs") or not checkpoint.get("taskInput", {}).get("id")
            or checkpoint["taskInput"].get("suspendedOperation")):
        return False
    if not ordinary(W.registry()["threads"].get(directory.name, {})):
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
            if directory and runtime.read(directory).get("run_id") == ticket.stem:
                if server._active_proc(directory):
                    continue
                code, result = server._continue(directory, "", user_input=False, restart_run=ticket.stem)
                if code != 200:
                    print("上次会话未续跑", ident, result.get("code", code))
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


def resume_context(session, state, messages, bindings, root, withheld, unconfirmed, target):
    from .provider import Msg
    from .task_handoff import TaskHandoff
    from .task_receipt_facts import visible_writes
    from .working_context import append_update

    task = state["taskInput"]
    run = state["run_id"]
    session.task_handoff = TaskHandoff(root, task["id"], run, session.run_id)
    writes = list(visible_writes(state.get("interruptedWrites", []), task.get("readBindings"), bindings))
    note = ("应用在任务执行中退出，现在继续原任务。沿用原要求和已有回执。"
            "已成功的动作不要重复执行，结果不确定的先核对实际状态。")
    if unconfirmed:
        note += "\n以下写入未留下完整回执。先重新读取文件核对，勿自动重放。\n" + unconfirmed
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
