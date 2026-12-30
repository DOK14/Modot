"""Conversation, session runtime, process spawn/continue, and legacy session route handlers."""

from __future__ import annotations

import base64
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse

from loop import win_efficiency


def is_sess_dir(d: Path) -> bool:
    """这像个会话目录吗。"""
    return any((d / f).exists() for f in ("events.jsonl", "run.log", "task.md"))


def is_visible(sv, d: Path) -> bool:
    """要不要出现在左栏列表里：看得见 ⊆ 打得开。"""
    try:
        rel = d.relative_to(sv.RUNS)
    except ValueError:
        return False
    if len(rel.parts) != 1:
        return False
    if any(part.startswith("_") for part in rel.parts):
        return False
    return sv._is_sess_dir(d)


def resolve_sid(sv, sid: str) -> Path | None:
    """会话 id → 目录。只允许 runs/ 下面一层，不许 `../` 跳出去。"""
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    d = sv.RUNS / sid
    return d if d.is_dir() and sv._is_sess_dir(d) else None


def legacy_events(d: Path, after: int) -> list[dict]:
    """把老格式轨迹（`trace.jsonl`）折成事件列表。"""
    p = d / "trace.jsonl"
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    acts = raw.get("actions") or []
    if not isinstance(acts, list):
        return []
    out: list[dict] = []
    seq = 0
    last_say = ""
    for a in acts:
        if not isinstance(a, dict):
            continue
        seq += 1
        r = dict(a)
        r["seq"] = seq
        r["legacy"] = True
        if r.get("act") == "say":
            last_say = str(r.get("text") or "")
        out.append(r)
    fin = str(raw.get("final") or "")
    if fin and fin.strip() != last_say.strip():
        seq += 1
        out.append({"seq": seq, "t": "", "act": "say", "text": fin, "legacy": True})
    if raw.get("status"):
        seq += 1
        out.append({
            "seq": seq, "t": "", "act": "end",
            "status": raw.get("status"), "why": raw.get("why") or "",
            "turns": raw.get("turns") or 0, "legacy": True,
        })
    return [r for r in out if (r.get("seq") or 0) > after]


def events(sv, d: Path, after: int, limit: int = 0) -> list[dict]:
    """从持久事件流按原游标返回可重放页，不以现有进程是否启动决定历史可用性。"""
    out = []
    p = d / "events.jsonl"
    if not p.exists():
        rows = sv._legacy_events(d, after)
        for r in rows:
            r["line"] = sv.fmt_event(r)
        return rows
    indexed, _ = sv.EI.rows(p, after=after, limit=limit)
    for r in indexed:
        r["line"] = sv.fmt_event(r)
        out.append(r)
    return out


def tail_status(ev: Path, size: int = 8192) -> str:
    """从事件文件尾部推断这个会话现在是什么状态。"""
    try:
        with ev.open("rb") as f:
            f.seek(0, 2)
            total = f.tell()
            f.seek(max(0, total - size))
            raw = f.read()
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if total > size and lines:
        lines = lines[1:]
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        act = e.get("act")
        if act == "end":
            return str(e.get("status") or "")
        if act == "ask_human":
            return "needs_human"
    return ""


def sessions(sv, limit: int) -> list[dict]:
    """汇总可见的历史会话与当前运行记录，保留分页与归属。"""
    rows = []
    if not sv.RUNS.is_dir():
        return rows
    for d in sorted(sv.RUNS.iterdir() if sv.RUNS.is_dir() else []):
        if not d.is_dir() or not sv._is_visible(d):
            continue
        stamps = [
            (d / f).stat().st_mtime for f in ("events.jsonl", "run.log", "task.md")
            if (d / f).exists()
        ]
        n = 0
        count_info = {}
        ev = d / "events.jsonl"
        if ev.exists():
            try:
                count_info = sv.EI.count_snapshot(ev)
                n = count_info["count"]
            except OSError:
                pass
        else:
            n = len(sv._legacy_events(d, 0))
        proc = sv._active_proc(d)
        _cwd = ""
        _sj = d / "session.json"
        if _sj.exists():
            try:
                _cwd = json.loads(_sj.read_text(encoding="utf-8")).get("cwd") or ""
            except Exception:
                pass
        _title = ""
        try:
            _nf = d / "title.txt"
            if _nf.exists():
                _t1 = _nf.read_text(encoding="utf-8", errors="replace").strip()
                _title = (_t1.splitlines() or [""])[0].strip()[:40]
        except Exception:
            _title = ""
        if not _title:
            try:
                _tk = d / "task.md"
                if _tk.exists():
                    _t0 = _tk.read_text(encoding="utf-8", errors="replace").strip()
                    _title = (_t0.splitlines() or [""])[0].strip()[:28]
            except Exception:
                _title = ""
        _status = ""
        if ev.exists():
            _status = sv._tail_status(ev)
        elif (d / "trace.jsonl").exists():
            try:
                _tj = json.loads((d / "trace.jsonl").read_text(encoding="utf-8", errors="replace"))
                _status = str(_tj.get("status") or "") if isinstance(_tj, dict) else ""
            except Exception:
                _status = ""
        if sv.RT.status(d)["state"] == "unknown":
            _status = "unknown"
        rows.append({
            "id": d.name,
            "title": _title or "新对话",
            "dir": str(d),
            "events": n,
            "eventsCountIncomplete": bool(
                count_info.get("catchingUp")
                or count_info.get("incompleteLine")
                or count_info.get("skippedLines")
            ),
            "cwd": _cwd or str(sv.APP),
            "mtime": int(max(stamps) if stamps else 0),
            "running": bool(proc and proc.poll() is None),
            "runtime": sv.RT.status(d),
            "effective_policy": sv.RT.read(d).get("policy"),
            "pending_unknown": (d / sv.PENDING_CLAIMED).exists() and not (d / sv.PENDING_RESULT).exists(),
            "status": _status,
            "legacy": (not ev.exists()) and (d / "trace.jsonl").exists(),
            "pinned": (d / "pinned").exists(),
            "empty": n == 0,
            "crew": (
                (d / "crew.txt").read_text(encoding="utf-8").strip()
                if (d / "crew.txt").exists() else ""
            ),
            "benni": (d / "benni-record.json").exists(),
        })
    rows.sort(key=lambda x: -x["mtime"])
    return rows[:limit]


def start(
    sv,
    task: str,
    min_reads=None,
    min_chars=None,
    max_turns=None,
    policy: str = "workspace",
    cwd: str = "",
    blank: bool = False,
    ctx=None,
    crew: str = "l0",
    *,
    reserved_sid=None,
) -> tuple[int, dict]:
    """启动前经 `workbench.py` 按实际工作区核对是否已有写入者。"""
    from loop import workbench
    with workbench._lock:
        if reserved_sid is not None:
            if not blank or not re.fullmatch(r"app-schedule-[a-f0-9]{32}", reserved_sid):
                return 400, {"error": "定时任务会话身份无效"}
            return sv._start_unlocked(task, policy=policy, cwd=cwd, blank=True, reserved_sid=reserved_sid)
        if not blank and policy != "readonly" and crew != "l4":
            with sv.FileLock(workbench.writer_lock_path(cwd or sv.APP)):
                try:
                    workbench.guard_workspace_writer(cwd or sv.APP, sv)
                except workbench.Problem as e:
                    return e.status, {"error": e.message, "code": e.code}
                return sv._start_unlocked(task, min_reads, min_chars, max_turns, policy, cwd, blank, ctx, crew)
        return sv._start_unlocked(task, min_reads, min_chars, max_turns, policy, cwd, blank, ctx, crew)


def start_unlocked(
    sv,
    task: str,
    min_reads=None,
    min_chars=None,
    max_turns=None,
    policy: str = "workspace",
    cwd: str = "",
    blank: bool = False,
    ctx=None,
    crew: str = "l0",
    *,
    reserved_sid=None,
) -> tuple[int, dict]:
    """blank=True ⇒ 只建一个空会话，不启动进程。"""
    task = (task or "").strip()
    if not task and not blank:
        return 400, {"error": "任务不能是空的"}
    sid = reserved_sid or "app-" + time.strftime("%Y%m%d-%H%M%S")
    d = sv.RUNS / sid
    _n = 2
    while reserved_sid is None and d.exists():
        sid = "app-" + time.strftime("%Y%m%d-%H%M%S") + "-" + str(_n)
        d = sv.RUNS / sid
        _n += 1
    if reserved_sid and (d.is_symlink() or not d.resolve().is_relative_to(sv.RUNS.resolve())):
        return 409, {"error": "原定时会话目录已移动"}
    d.mkdir(parents=True, exist_ok=True)
    task_file = d / "task.md"
    if reserved_sid is None or not task_file.exists():
        task_file.write_text(task + "\n", encoding="utf-8", newline="\n")
    crew_file = d / "crew.txt"
    if reserved_sid is None or not crew_file.exists():
        try:
            crew_file.write_text(str(crew or "l0"), encoding="utf-8")
        except Exception:
            pass
    if blank:
        cwd_file = d / "cwd.txt"
        if cwd and (reserved_sid is None or not cwd_file.exists()):
            try:
                cwd_file.write_text(str(Path(cwd).resolve()), encoding="utf-8")
            except OSError:
                pass
        return 200, {"session": sid, "dir": str(d), "blank": True}
    args = sv.core_command(
        "run-task.py",
        "--task", str(d / "task.md"),
        "--out", str(d / "out.md"),
        "--session", str(d),
        "--stream",
        "--trace", str(d / "trace.jsonl"),
        "--policy", policy,
    )
    if min_reads is not None:
        args += ["--min-reads", str(int(min_reads))]
    if min_chars is not None:
        args += ["--min-chars", str(int(min_chars))]
    if max_turns is not None:
        args += ["--max-turns", str(int(max_turns))]
    if ctx:
        args += ["--ctx", str(int(ctx))]
    if cwd:
        _cd = Path(cwd)
        if not _cd.is_dir():
            return 400, {"error": "这个目录不存在：%s" % cwd}
        args += ["--cwd", str(_cd)]
    log_path = d / "run.log"
    from loop.process_log import spawn
    _env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    with sv._DESKTOP_EFFICIENCY.starting_run():
        p = spawn(args, cwd=str(sv.APP), log=log_path, env=_env)
        sv.PROCS[sid] = p
        sv._track_owned_proc(sid, p)
    reg = sv.RT.register(sv.RUNS / sid, p.pid, policy=policy)
    sv._emit_outbound_event(
        "run.started",
        session_id=sid,
        run_id=reg.get("run_id"),
        payload={"pid": p.pid, "policy": policy, "source": "start"},
    )
    return 200, {"session": sid, "dir": str(d), "pid": p.pid}


def save_images(d: Path, images) -> tuple[list, str]:
    """把前端传来的图片落成会话目录里的文件，返回（路径列表, 给任务用的附注）。"""
    out, notes = [], []
    for i, it in enumerate(images or [], 1):
        try:
            data = str((it or {}).get("data") or "")
            m = re.match(r"data:image/([a-z0-9.+-]+);base64,(.*)$", data, re.S)
            if not m:
                continue
            ext = m.group(1).lower()
            ext = {"jpeg": "jpg", "svg+xml": "svg"}.get(ext, ext)
            if ext not in ("png", "jpg", "gif", "webp", "bmp", "svg", "avif", "ico"):
                continue
            raw = base64.b64decode(m.group(2))
            if len(raw) > 8 * 1024 * 1024:
                continue
            f = d / ("img-%d.%s" % (i, ext))
            f.write_bytes(raw)
            out.append(f)
            notes.append(
                "（附图 %d：%s —— 这是我给的图，用 read_image 看它）" % (i, f)
            )
        except Exception:
            continue
    return out, ("\n\n" + "\n".join(notes) if notes else "")


def write_interrupt(d: Path, note: str, run_id=None) -> None:
    """把中断时做到哪了摆成材料，供重开时的规划者重新收揽。"""
    said, tools = [], []
    try:
        ev = d / "events.jsonl"
        if ev.exists():
            for ln in ev.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                if run_id and r.get("run_id") != run_id:
                    continue
                if r.get("act") == "say":
                    t = str(r.get("text") or "").strip()
                    if t:
                        said.append(t[:700])
                elif r.get("act") == "tool":
                    tools.append(
                        "%s(%s)" % (r.get("tool") or "?", "成" if r.get("ok") else "败")
                    )
    except OSError:
        pass
    obj = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": note,
        "runId": run_id,
        "said_tail": said[-6:],
        "tools_tail": tools[-12:],
    }
    (d / "interrupt.json").write_text(
        json.dumps(obj, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def active_proc(sv, d):
    """只认本服务仍持有且未退出的原子进程。"""
    p = sv.PROCS.get(d.name)
    if p and p.poll() is None:
        return p
    return sv.RT.RecoveredProcess(d) if sv.RT.status(d)["active"] else None


def active_run_count(sv) -> int:
    """统计本服务当前仍在执行的会话子进程数量，供桌面端决定闲置后台是否切入效率模式。"""
    return sum(1 for p in list(sv.PROCS.values()) if p is not None and p.poll() is None)


def desktop_work_active(sv) -> bool:
    from loop import check_sessions, project_processes, workbench

    atlas_sidecar = sys.modules.get("loop.atlas_sidecar")
    atlas_active = bool(atlas_sidecar and atlas_sidecar.active_summary()["active"])
    return bool(
        sv.PROCS
        or sv._ATLAS_WRITEBACK_JOBS
        or workbench._processes
        or check_sessions.owned_jobs(include_finalizing=True)
        or project_processes.owned_jobs()
        or atlas_active
        or any(pid != os.getpid() for pid in win_efficiency.job_process_ids())
    )


def spawn_conversation(sv, d, args, policy, launch_intent, *, stdin=None):
    """给实际会话子进程准备运行意图和工具桥身份，再由 `process_log.py` 启动。"""
    from loop import agent_gateway
    from loop.process_log import spawn

    if (previous := sv.PROCS.get(d.name)) is not None and previous.poll() is not None:
        sv._schedule_atlas_writeback(d, previous)
    sv.CTRL.clear(d)
    grant = agent_gateway.environment(d.name)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    env.pop("HARNESS_MAIN_PROFILE_ID", None)
    env.pop("HARNESS_CLI_ENGINE_BINDING", None)
    env.pop("MODOT_MCP_TOKEN", None)
    env.pop("MODOT_MCP_URL", None)
    env.update(grant)
    env.update(launch_intent or {})
    mcp_token = ""
    if env.get("HARNESS_CLI_ENGINE_BINDING") and agent_gateway.origin:
        from loop import cli_engines as _ce, permissions as _perm_tok
        eff_tok_pm = str(policy or "workspace")
        try:
            _p_prof = _perm_tok.profile(d.name)
            if isinstance(_p_prof, dict) and _p_prof.get("mode"):
                eff_tok_pm = str(_p_prof["mode"])
        except Exception:
            pass
        mcp_token = _ce.issue_run_mcp_token(
            d.name,
            run_id="",
            permission_mode=eff_tok_pm,
        )
        env["MODOT_MCP_TOKEN"] = mcp_token
        env["MODOT_MCP_URL"] = agent_gateway.origin.rstrip("/") + "/api/v2/cli-engines/mcp-call"
    try:
        with sv._DESKTOP_EFFICIENCY.starting_run():
            process = spawn(args, cwd=str(sv.APP), log=d / "run.log", env=env, stdin=stdin)
            sv.PROCS[d.name] = process
            sv._track_owned_proc(d.name, process)
    except BaseException:
        agent_gateway.retire(d.name, token=grant.get("HARNESS_AGENT_TOKEN"))
        if mcp_token:
            try:
                from loop import cli_engines as _ce
                _ce.revoke_run_mcp_token(token=mcp_token)
            except Exception:
                pass
        raise
    agent_gateway.bind(d.name, process)
    run_id = sv.RT.register(d, process.pid, policy=policy)["run_id"]
    sv._emit_outbound_event(
        "run.started",
        session_id=d.name,
        run_id=run_id,
        payload={"pid": process.pid, "policy": policy, "source": "conversation"},
    )
    if (launch_intent or {}).get("HARNESS_TRACK_CONVERSATION") == "1":
        from loop import conversation_recovery, workbench
        thread = workbench.registry()["threads"].get(d.name, {})
        if conversation_recovery.ordinary(thread):
            conversation_recovery.track_run(d, run_id)
    return process, run_id


def continue_turn(
    sv,
    d: Path,
    text: str,
    min_reads=None,
    min_chars=None,
    max_turns=None,
    images=None,
    ctx=None,
    crew: str = "l0",
    policy=None,
    execution_config=None,
    *,
    user_input=True,
    steering=False,
    worker_wake=None,
    scheduled_start=False,
    wait_for_launch=True,
    from_pending=False,
    attachment_ids=None,
    github_context=None,
    handoff_id=None,
    restart_run=None,
    allow_paused=False,
    relayed_from=None,
):
    """普通发送、转向和委派续接都核对原会话与工作区占用后，才走对应启动路径。"""
    from loop import execution_policy, workbench
    gate = nullcontext(True) if from_pending else workbench.launch_admission(d, wait_for_launch=wait_for_launch)
    with gate as admitted:
        if not admitted:
            return workbench.launch_busy()
        if not from_pending and sv.OPS.waiting_inputs(d):
            return 409, {"error": "会话已有排队消息，请等待按序派发。", "code": "input_queued"}
        if sv._active_proc(d):
            return 409, {"error": "当前运行尚未结束或状态待核对"}
        if not from_pending and (d / sv.PENDING_CLAIMED).exists() and not (d / sv.PENDING_RESULT).exists():
            return 409, {"error": "存在上次中断未确认的待办请求，请先核对日志与产出并归档待办后再发送", "code": "pending_unknown"}
        if worker_wake is not None:
            from loop.worker_plugins import claim_wake
            try:
                execution_config = claim_wake(d, worker_wake)
            except workbench.Problem as error:
                return error.status, {"error": error.message, "code": error.code}
        checkpoint = workbench.read(d / "session.json")
        saved = execution_policy.checkpoint_config(d, checkpoint)
        if restart_run:
            from loop import conversation_recovery
            if not conversation_recovery.eligible(
                d, restart_run, checkpoint, sv, allow_paused=allow_paused
            ):
                return 409, {"code": "not_resumable"}
            execution_config = saved
            policy = sv.RT.read(d).get("policy") or sv.POLICY
        config = execution_config or {}
        drafting = execution_policy.delegation_draft(config)
        jid = config.get("delegationId")
        native_message = bool(
            user_input and (text.strip() or attachment_ids or images) and crew == "l0" and execution_config
        )
        if (
            crew != "l0"
            or config.get("crew", crew) != crew
            or (execution_policy.retired_checkpoint(saved) and not native_message)
        ):
            return 409, {"error": "旧运行已退役，请发送新的 L0 任务", "code": "execution_retired"}
        delegated_input = None
        if jid:
            from loop import delegations
            material = delegations.controller_material(text, jid)
            if not delegations.controller_owns(jid) or not material:
                return 409, {"error": "请在会话的持续委托面板继续", "code": "delegation_required"}
            same = execution_policy.same_delegation(saved, jid, material["contract"]["version"])
            delegated_input = ("answer" if delegations.controller_answer() else "resume") if same else "new"
        fresh_native = native_message and (
            scheduled_start or execution_policy.legacy_checkpoint(saved) or delegated_input == "new"
        )
        changing_purpose = (
            drafting != execution_policy.delegation_draft(saved)
            or jid != saved.get("delegationId")
        )
        from loop.code_service import reconcile_interrupted_writes, selected_write_paths
        own_directory = workbench.recorded_directory(d, sv)
        targets = [own_directory] + selected_write_paths(d.name)
        parallel = workbench.parallel_project_chat(workbench.registry()["threads"].get(d.name))
        with ExitStack() as ownership:
            locks = {path: str(workbench.writer_lock_path(path)) for path in targets}
            held = set()
            for target in sorted(set(locks.values())):
                try:
                    ownership.enter_context(sv.FileLock(target, timeout=0))
                    held.add(target)
                except TimeoutError:
                    if not parallel or target == locks[own_directory]:
                        return 409, {"error": "检出目录正在写入或准备副本，请稍后继续", "code": "writer_busy"}
            try:
                settled_subtasks = []
                if restart_run:
                    from loop import subtasks as _subtasks
                    settled_subtasks = _subtasks.settle_interrupted_children(
                        d.name, sv, parent_run_id=restart_run
                    )
                policy = workbench.guard_continuation(d, policy or sv.POLICY, sv)
                recovered = reconcile_interrupted_writes(d.name, [p for p in targets if locks[p] in held])
                from loop import permissions, projects
                original = (
                    (text if (text and text.strip()) else ("[附件消息]" if (attachment_ids or images) else text))
                    if user_input else None
                )
                display = None
                if jid:
                    display = delegations.controller_display()
                    if display is not None:
                        original = delegations.controller_answer()
                launch_intent = permissions.launch_intent(d, original)
                if restart_run:
                    launch_intent["HARNESS_RESTART_RUN"] = restart_run
                    if allow_paused:
                        launch_intent["HARNESS_RESTART_ALLOW_PAUSED"] = "1"
                    if settled_subtasks:
                        launch_intent["HARNESS_RESTART_INTERRUPTED_SUBTASKS"] = json.dumps(
                            settled_subtasks, ensure_ascii=False
                        )
                if (restart_run or native_message) and not (jid or drafting or scheduled_start):
                    launch_intent["HARNESS_TRACK_CONVERSATION"] = "1"
                if delegated_input:
                    launch_intent["HARNESS_TASK_INPUT_KIND"] = delegated_input
                if github_context:
                    launch_intent["HARNESS_GITHUB_WORKROOM_PAGE"] = json.dumps(github_context, ensure_ascii=False)
                if isinstance(relayed_from, dict):
                    launch_intent["HARNESS_RELAYED_FROM"] = json.dumps(relayed_from, ensure_ascii=False)
                if scheduled_start:
                    launch_intent["HARNESS_SCHEDULE_NEW_TASK"] = "1"
                    sched_thread = workbench.registry()["threads"].get(d.name) or {}
                    sched_run = sched_thread.get("scheduledRun") or {}
                    sched_model_pid = sched_run.get("modelProfileId")
                    if isinstance(sched_model_pid, str) and sched_model_pid.strip():
                        mp = sched_model_pid.strip()
                        if mp.startswith("cli:"):
                            parts = mp.split(":", 2)
                            eng = parts[1].strip().lower() if len(parts) > 1 else ""
                            mod = parts[2].strip() if len(parts) > 2 else ""
                            if eng:
                                launch_intent["HARNESS_CLI_ENGINE_BINDING"] = json.dumps(
                                    {"kind": "cli", "engine": eng, "model": mod, "effort": ""}, ensure_ascii=False
                                )
                        else:
                            launch_intent["HARNESS_MAIN_PROFILE_ID"] = mp
                    sched_eb = sched_run.get("engineBinding")
                    if isinstance(sched_eb, dict) and sched_eb.get("kind") == "cli" and sched_eb.get("engine"):
                        launch_intent["HARNESS_CLI_ENGINE_BINDING"] = json.dumps(sched_eb, ensure_ascii=False)
                cur_thread = workbench.registry()["threads"].get(d.name) or {}
                cur_eb = cur_thread.get("engineBinding")
                if isinstance(cur_eb, dict):
                    if (
                        cur_eb.get("kind") == "cli"
                        and cur_eb.get("engine")
                        and "HARNESS_CLI_ENGINE_BINDING" not in launch_intent
                    ):
                        launch_intent["HARNESS_CLI_ENGINE_BINDING"] = json.dumps(cur_eb, ensure_ascii=False)
                    elif (
                        cur_eb.get("kind") == "api"
                        and cur_eb.get("profileId")
                        and "HARNESS_MAIN_PROFILE_ID" not in launch_intent
                    ):
                        launch_intent["HARNESS_MAIN_PROFILE_ID"] = str(cur_eb["profileId"]).strip()
                kind = None
                is_external_cli = bool(launch_intent.get("HARNESS_CLI_ENGINE_BINDING"))
                if steering and not is_external_cli and not (fresh_native or changing_purpose):
                    sv._write_interrupt(d, text, checkpoint.get("run_id"))
                if display is None and user_input:
                    from loop.task_input import classify
                    kind = (
                        "new" if fresh_native or changing_purpose
                        else classify(text, checkpoint, steering=steering, directory=d)
                    )
                    launch_intent["HARNESS_TASK_INPUT_KIND"] = kind
                if worker_wake is not None:
                    launch_intent["HARNESS_TASK_INPUT_KIND"] = "resume"
                if handoff_id:
                    launch_intent["HARNESS_TASK_INPUT_KIND"] = "handoff:" + handoff_id
                answer = original
                if restart_run:
                    text = json.dumps(recovered[:10], ensure_ascii=False) if recovered else ""
                else:
                    text = projects.prepare_turn(
                        d,
                        text,
                        user_input=user_input and bool(answer) and kind in {None, "answer", "answer_amend"},
                        answer_text=answer,
                        display_text=display,
                        recovered_writes=recovered,
                        attachment_ids=attachment_ids,
                    )
            except workbench.Problem as e:
                return e.status, {"error": e.message, "code": e.code}
            return sv._continue_unlocked(
                d, text, min_reads, min_chars, max_turns, images, ctx, crew, policy, execution_config,
                launch_intent=launch_intent, fresh_native=fresh_native,
            )


def continue_unlocked(
    sv,
    d: Path,
    text: str,
    min_reads=None,
    min_chars=None,
    max_turns=None,
    images=None,
    ctx=None,
    crew: str = "l0",
    policy=None,
    execution_config=None,
    *,
    launch_intent=None,
    fresh_native=False,
) -> tuple[int, dict]:
    """在已有会话里接着说一句。历史原样接上，末尾追加这条。"""
    from loop.session import ensure_event_capacity
    try:
        ensure_event_capacity(d)
    except RuntimeError as error:
        return 409, {"error": str(error), "code": "history_capacity"}
    _has_msgs = False
    try:
        if (d / "session.json").exists():
            _st0 = json.loads((d / "session.json").read_text(encoding="utf-8"))
            _has_msgs = bool(_st0.get("msgs"))
    except Exception:
        _has_msgs = False
    if not (_has_msgs or fresh_native):
        _t0 = ""
        try:
            _t0 = (d / "task.md").read_text(encoding="utf-8").strip()
        except OSError:
            _t0 = ""
        if not _t0:
            try:
                _files, _note = sv._save_images(d, images)
                (d / "task.md").write_text(text + (_note or "") + "\n", encoding="utf-8", newline="\n")
            except OSError as e:
                return 500, {"error": "任务书写不进去：%s" % e}
        else:
            try:
                _iw = d / "interview.json"
                _ob = json.loads(_iw.read_text(encoding="utf-8")) if _iw.exists() else {}
                if not isinstance(_ob, dict):
                    _ob = {}
                _ob["answer"] = text
                _files, _note = sv._save_images(d, images)
                if _note:
                    _ob["answer"] = text + _note
                _iw.write_text(json.dumps(_ob, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                try:
                    with (d / "task.md").open("a", encoding="utf-8") as f:
                        f.write("\n\n补充：%s\n" % text)
                except OSError:
                    pass
        args = sv.core_command(
            "run-task.py",
            "--task", str(d / "task.md"),
            "--out", str(d / "out.md"),
            "--session", str(d),
            "--policy", (policy or sv.POLICY),
            "--trace", str(d / "trace.jsonl"),
        )
        if execution_config is not None:
            args += ["--execution-config", json.dumps(execution_config)]
        from loop import workbench
        args += ["--cwd", workbench.recorded_directory(d, sv)]
        if min_reads is not None:
            args += ["--min-reads", str(int(min_reads))]
        if min_chars is not None:
            args += ["--min-chars", str(int(min_chars))]
        if max_turns is not None:
            args += ["--max-turns", str(int(max_turns))]
        if ctx:
            args += ["--ctx", str(int(ctx))]
        process, run_id = sv._spawn_conversation(d, args, policy or sv.POLICY, launch_intent)
        return 200, {"session": d.name, "pid": process.pid, "fresh": True, "runId": run_id}

    _files, _note = sv._save_images(d, images)
    if _note:
        text = text + _note

    args = sv.core_command("run-task.py", "--resume", str(d), "--say-stdin") + [
        "--out", str(d / "out.md"),
        "--policy", (policy or sv.POLICY),
        "--trace", str(d / "trace.jsonl"),
    ]
    if execution_config is not None:
        args += ["--execution-config", json.dumps(execution_config)]
    if min_reads is not None:
        args += ["--min-reads", str(int(min_reads))]
    if min_chars is not None:
        args += ["--min-chars", str(int(min_chars))]
    if max_turns is not None:
        args += ["--max-turns", str(int(max_turns))]
    if ctx:
        args += ["--ctx", str(int(ctx))]
    with tempfile.TemporaryFile() as followup:
        followup.write(text.encode("utf-8"))
        followup.seek(0)
        process, run_id = sv._spawn_conversation(d, args, policy or sv.POLICY, launch_intent, stdin=followup)
    return 200, {"session": d.name, "pid": process.pid, "continued": True, "runId": run_id}


def get_session_history(handler, sv, path, q):
    if "/diff/" in path:
        sid, _, fn = path[len("/api/sessions/"):].partition("/diff/")
        sid = urllib.parse.unquote(sid.strip("/"))
        fn = urllib.parse.unquote(fn.strip("/"))
        if not re.fullmatch(r"\d{4,}\.diff", fn or ""):
            return handler._json({"error": "文件名不对：%s" % fn}, 400)
        d = sv.ROOT / "runs" / sid / "diff" / fn
        if not d.is_file():
            return handler._json({"error": "没有这份 diff：%s" % fn}, 404)
        return handler._json({"ok": True, "text": d.read_text(encoding="utf-8", errors="replace")})

    if path == "/api/sessions":
        try:
            lim = max(1, min(int((q.get("limit") or ["50"])[0]), 200))
        except ValueError:
            lim = 50
        return handler._json({"sessions": sv._sessions(lim)})

    rest = path[len("/api/sessions/"):].split("/")
    d = sv._resolve_sid(rest[0])
    if d is None:
        return handler._json({"error": "没有这个会话"}, 404)
    if len(rest) == 2 and rest[1] == "runtime":
        runtime = sv.RT.status(d)
        return handler._json({
            "id": d.name,
            "running": sv._active_proc(d) is not None,
            "runtime": runtime,
            "status": "unknown" if runtime["state"] == "unknown" else sv._tail_status(d / "events.jsonl"),
            "pending_unknown": (d / sv.PENDING_CLAIMED).exists() and not (d / sv.PENDING_RESULT).exists(),
        })
    from loop import workbench
    if workbench.registry()["threads"].get(d.resolve().name, {}).get("projectless"):
        return handler._json({"error": "此会话请从工作台读取记录", "code": "use_workbench"}, 404)
    if len(rest) == 2 and rest[1] == "events":
        try:
            after = int((q.get("after") or ["0"])[0])
        except ValueError:
            after = 0
        try:
            limit = max(0, min(1000, int((q.get("limit") or ["0"])[0])))
        except ValueError:
            return handler._json({"error": "Invalid event limit"}, 400)
        rows = sv._events(d, after, limit + 1 if limit else 0)
        more = bool(limit and len(rows) > limit)
        if more:
            rows = rows[:limit]
        return handler._json({
            "events": rows,
            "has_more": more,
            "next_after": max((r.get("seq", 0) for r in rows), default=after),
        })
    if len(rest) == 2 and rest[1] == "summary":
        p = d / "summary.json"
        if not p.exists():
            return handler._json({"error": "这一轮还没写索引"}, 404)
        return handler._json(json.loads(p.read_text(encoding="utf-8")))
    if len(rest) == 2 and rest[1] == "live":
        def _rd(name):
            p = d / name
            return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        return handler._json({"think": _rd("think.txt"), "stream": _rd("stream.txt")})
    if len(rest) == 2 and rest[1] == "stream":
        p = d / "stream.txt"
        if not p.exists():
            return handler._json({"text": ""})
        return handler._json({"text": p.read_text(encoding="utf-8", errors="replace")})
    if len(rest) == 2 and rest[1] == "think":
        p = d / "think.txt"
        if not p.exists():
            return handler._json({"text": ""})
        txt = p.read_text(encoding="utf-8", errors="replace")
        return handler._json({"text": txt})
    if len(rest) >= 3 and rest[1] == "sub":
        no = rest[2]
        if not re.fullmatch(r"\d{1,4}", no):
            return handler._json({"error": "子任务号不对"}, 400)
        sd = d / "sub" / no
        if not sd.is_dir():
            return handler._json({"error": "没有这个子任务"}, 404)
        if len(rest) == 3:
            meta = {}
            mp = sd / "meta.json"
            if mp.exists():
                try:
                    meta = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            res = ""
            rp = sd / "result.md"
            if rp.exists():
                res = rp.read_text(encoding="utf-8", errors="replace")
            return handler._json({"sub": int(no), "meta": meta, "result": res})
        if len(rest) == 4 and rest[3] == "events":
            try:
                after = int((q.get("after") or ["0"])[0])
            except ValueError:
                after = 0
            return handler._json({"events": sv._events(sd, after)})
    if len(rest) == 2 and rest[1] == "log":
        p = d / "run.log"
        if not p.exists():
            return handler._json({"log": ""})
        from loop.process_log import status
        with p.open("rb") as stream:
            stream.seek(max(0, p.stat().st_size - 16000))
            txt = stream.read(16000).decode("utf-8", "replace")
        capacity = status(p)
        notice = capacity.get("notice", "")
        return handler._json({
            "log": (notice + "\n" if notice else "") + txt[-4000:],
            "size": p.stat().st_size,
            **capacity,
        })

    return handler._json({"error": "没有这个接口"}, 404)


def post_legacy_pending_resolution(handler, sv, session_id, body):
    d = sv._resolve_sid(session_id)
    if d is None:
        return handler._json({"error": "没有这个会话"}, 404)
    if body.get("confirm") is not True:
        return handler._json({"error": "核对日志和产出后才能确认归档"}, 400)
    code, out = sv._acknowledge_pending(d)
    return handler._json(out, code)


def post_legacy_child_apply(handler, sv, session_id, child_id):
    d = sv._resolve_sid(session_id)
    if d is None:
        return handler._json({"error": "没有这个会话"}, 404)
    sd = d / "sub" / child_id
    if not sd.is_dir():
        return handler._json({"error": "没有这个子任务"}, 404)
    dp = sd / "change.diff"
    if not dp.exists():
        return handler._json({"error": "这趟没有改动可应用"}, 400)
    diff = dp.read_text(encoding="utf-8")
    if not diff.strip() or "没有改任何文件" in diff:
        return handler._json({"error": "这趟没有改动可应用"}, 400)
    mp = sd / "meta.json"
    meta = {}
    if mp.exists():
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    if meta.get("applied"):
        return handler._json({"ok": True, "already": True, "note": "这份改动已经应用过了"})
    cwd = ""
    sj = d / "session.json"
    if sj.exists():
        try:
            cwd = json.loads(sj.read_text(encoding="utf-8")).get("cwd") or ""
        except Exception:
            cwd = ""
    cwd = cwd or str(sv.ROOT)

    def _git(args, data=None):
        return subprocess.run(
            ["git", "-C", cwd] + args,
            input=data,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    if _git(["rev-parse", "--is-inside-work-tree"]).returncode != 0:
        return handler._json({
            "error": "这个工作区不是 git 仓库，用不了 git apply。",
            "hint": "diff 在 %s，可以手动对比。" % dp,
        }, 400)
    chk = _git(["apply", "--check", "--whitespace=nowarn", "-"], diff)
    if chk.returncode != 0:
        return handler._json({
            "ok": False,
            "error": "这段 diff 现在应用不上（工作区可能已经变了）",
            "detail": (chk.stderr or "")[:1200],
            "hint": "让子任务重跑一遍，或者手动合并。",
        }, 409)
    got = _git(["apply", "--whitespace=nowarn", "-"], diff)
    if got.returncode != 0:
        return handler._json({
            "ok": False,
            "error": "应用时失败",
            "detail": (got.stderr or "")[:1200],
        }, 500)
    meta["applied"] = True
    meta["applied_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return handler._json({"ok": True, "note": "已应用到工作区（再 git diff 看一眼更安心）"})


def post_legacy_child_steer(handler, sv, session_id, child_id, body):
    d = sv._resolve_sid(session_id)
    if d is None:
        return handler._json({"error": "没有这个会话"}, 404)
    sd = d / "sub" / child_id
    if not sd.is_dir():
        return handler._json({"error": "没有这个子任务"}, 404)
    txt = str(body.get("text") or "").strip()
    if not txt:
        return handler._json({"error": "没写要说什么"}, 400)
    if len(txt) > 2000:
        return handler._json({
            "error": "插话上限 2000 字 —— 长的请叫停重派，插话只该改方向，不该重写任务"
        }, 413)
    meta = {}
    mp = sd / "meta.json"
    if mp.exists():
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    st = str(meta.get("status") or "")
    if st and st != "running":
        return handler._json({
            "ok": False,
            "late": True,
            "error": "它已经跑完了（%s），这句话没用上" % st,
        }, 409)
    try:
        with (sd / "steer.txt").open("a", encoding="utf-8") as f:
            f.write(txt + "\n")
    except Exception as e:
        return handler._json({"error": "没写进去：%s" % e}, 500)
    return handler._json({"ok": True, "note": "下一次模型调用前它会看到"})


def post_legacy_stop(handler, sv, path, body):
    child_stop = re.fullmatch(r"/api/sessions/([^/]+)/sub/(\d{1,4})/stop", path)
    if child_stop:
        d = sv._resolve_sid(child_stop.group(1))
        if d is None:
            return handler._json({"error": "没有这个会话"}, 404)
        sd = d / "sub" / child_stop.group(2)
        if not sd.is_dir():
            return handler._json({"error": "没有这个子任务"}, 404)
        try:
            (sd / "stop").write_text("1", encoding="utf-8")
        except Exception as e:
            return handler._json({"error": "叫停没落下去：%s" % e}, 500)
        return handler._json({
            "ok": True,
            "note": "下一轮开头就停；正在跑的那条命令要等它自己结束",
        })

    d = sv._resolve_sid(path[len("/api/sessions/"):-len("/stop")].strip("/"))
    if d is None:
        return handler._json({"error": "没有这个会话"}, 404)
    proc = sv._active_proc(d)
    if proc and proc.poll() is None:
        _req = {
            "note": "暂停前的任务继续；没有新增需求，先收揽已完成工作再接着做。",
            "_request_id": body.get("_request_id"),
        }
        if not sv._queue_pending(d, proc, "pause", _req):
            return handler._json({"error": "已经有一份暂停/插话在等待"}, 409)
        sv.CTRL.request_stop(
            d,
            why=body.get("why") or "界面请求步边界暂停",
            after_turn=True,
            target_pid=proc.pid,
            target_run_id=sv.RT.read(d).get("run_id"),
        )
        return handler._json({
            "ok": True,
            "queued": True,
            "note": "将在当前执行步完成后暂停；继续时会先收揽断点前的进度",
        })
    sv.CTRL.request_stop(d, why=body.get("why") or "界面请求步边界暂停", after_turn=True)
    return handler._json({"ok": True, "note": "当前没有在跑的任务"})
