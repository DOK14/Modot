"""Event stream parsing, clean history extraction, CLI continuation context, session rebuild, process stopping, queue cancellation, fork/lock guards, and diff summary refresh."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

from . import _tr

def _scan_event_lines(events_path: Path) -> list[tuple[int, int, dict[str, Any] | None]]:
    if not _tr().io_path(events_path).is_file():
        return []
    rows: list[tuple[int, int, dict[str, Any] | None]] = []
    with _tr().io_path(events_path).open("rb") as stream:
        while True:
            pos = stream.tell()
            line = stream.readline()
            if not line:
                break
            parsed: dict[str, Any] | None = None
            stripped = line.strip()
            if stripped:
                try:
                    val = json.loads(stripped)
                    if isinstance(val, dict):
                        parsed = val
                except Exception:
                    parsed = None
            rows.append((pos, len(line), parsed))
    return rows


def _is_top_level_user(row: dict[str, Any] | None) -> bool:
    return (
        isinstance(row, dict)
        and row.get("act") == "user"
        and not row.get("agent_id")
        and not row.get("childId")
    )


def _locate_last_user_turn(events_path: Path) -> dict[str, Any] | None:
    """定位 `events.jsonl` 中最后一轮顶层用户消息及其前导同 `run_id` 配置行起始偏移。"""
    lines = _tr()._scan_event_lines(events_path)
    user_indices = [idx for idx, (_, _, row) in enumerate(lines) if _tr()._is_top_level_user(row)]
    if not user_indices:
        return None

    last_idx = user_indices[-1]
    user_pos, _, user_row = lines[last_idx]
    assert isinstance(user_row, dict)

    rewound_run_id = str(user_row.get("run_id") or "").strip()
    cut_idx = last_idx

    # 回溯紧邻在该 user 之前、属于同一 run_id 的前导配置/模型行，避免留下孤立 run_config/execution_config
    j = last_idx - 1
    while j >= 0:
        _, _, prev_row = lines[j]
        if not isinstance(prev_row, dict):
            break
        if prev_row.get("agent_id") or prev_row.get("childId"):
            break
        prev_act = str(prev_row.get("act") or "")
        prev_rid = str(prev_row.get("run_id") or "").strip()
        if rewound_run_id:
            if prev_rid == rewound_run_id and prev_act in _tr()._PRELUDE_ACTS:
                cut_idx = j
                j -= 1
                continue
        else:
            if not prev_rid and prev_act in _tr()._PRELUDE_ACTS:
                cut_idx = j
                j -= 1
                continue
        break

    cut_offset = lines[cut_idx][0]

    # 识别该轮次使用的外部 CLI 引擎（若存在）
    rewound_engine = ""
    for k in range(cut_idx, len(lines)):
        _, _, r = lines[k]
        if not isinstance(r, dict):
            continue
        if rewound_run_id and str(r.get("run_id") or "").strip() != rewound_run_id:
            continue
        if r.get("act") == "run_config" and r.get("crew") == "cli" and r.get("engine"):
            rewound_engine = str(r["engine"]).strip().lower()
            break

    full_text = user_row.get("recordText")
    if not isinstance(full_text, str) or not full_text:
        full_text = str(user_row.get("text") or "")
    raw_atts = user_row.get("attachments")
    attachments = copy.deepcopy(raw_atts) if isinstance(raw_atts, list) else []

    return {
        "cutOffset": cut_offset,
        "userOffset": user_pos,
        "runId": rewound_run_id,
        "rewoundEngine": rewound_engine,
        "restoredText": full_text,
        "restoredAttachments": attachments,
        "remainingTurns": len(user_indices) - 1,
        "userEvent": user_row,
    }


def _normalize_excluded_run_ids(exclude_run_id: str | Iterable[str] | None) -> set[str]:
    if not exclude_run_id:
        return set()
    if isinstance(exclude_run_id, str):
        val = exclude_run_id.strip()
        return {val} if val else set()
    out: set[str] = set()
    for item in exclude_run_id:
        val = str(item or "").strip()
        if val:
            out.add(val)
    return out


def extract_clean_turns_from_events(
    events_path: Path | str,
    *,
    exclude_run_id: str | Iterable[str] = "",
) -> list[dict[str, Any]]:
    """从 `events.jsonl` 提取干净的顶层对话轮次列表 `[{role, text, runId, engine}]`。"""
    p = Path(events_path)
    lines = _tr()._scan_event_lines(p)
    if not lines:
        return []

    ex_rids = _tr()._normalize_excluded_run_ids(exclude_run_id)
    run_engines: dict[str, str] = {}
    items: list[dict[str, Any]] = []

    for _, _, row in lines:
        if not isinstance(row, dict):
            continue
        if row.get("agent_id") or row.get("childId"):
            continue
        rid = str(row.get("run_id") or "").strip()
        if ex_rids and rid in ex_rids:
            continue
        act = str(row.get("act") or "")
        if act == "run_config" and rid and row.get("crew") == "cli" and row.get("engine"):
            run_engines[rid] = f"cli:{str(row['engine']).strip().lower()}"
        elif act == "user":
            txt = row.get("recordText") if isinstance(row.get("recordText"), str) and row.get("recordText") else str(row.get("text") or "")
            txt = txt.strip()
            if not txt:
                atts = row.get("attachments")
                if isinstance(atts, list) and atts:
                    names = [str(a.get("name") or "").strip() for a in atts if isinstance(a, dict) and str(a.get("name") or "").strip()]
                    if names:
                        txt = f"[附件：{'、'.join(names[:5])}]"
            if txt:
                items.append({
                    "role": "user",
                    "text": txt,
                    "runId": rid,
                    "engine": run_engines.get(rid, ""),
                })
        elif act == "say":
            if row.get("toolPreludeFallback"):
                continue
            txt = str(row.get("text") or "").strip()
            if not txt:
                continue
            if txt.startswith("外部引擎 `") and "执行未完成" in txt:
                continue
            # 同一 run 的多个 say 仅保留/合并最新一条正式回复，避免重复堆叠
            if items and items[-1]["role"] == "assistant" and items[-1]["runId"] == rid and rid:
                items[-1]["text"] = txt
            else:
                items.append({
                    "role": "assistant",
                    "text": txt,
                    "runId": rid,
                    "engine": run_engines.get(rid, ""),
                })
        elif act == "ask_human":
            q_txt = str(row.get("question") or row.get("text") or "").strip()
            if q_txt:
                items.append({
                    "role": "assistant",
                    "text": q_txt,
                    "runId": rid,
                    "engine": run_engines.get(rid, ""),
                })
    return items


def build_clean_cli_continuation_context(
    run_dir: Path | str,
    prior_msgs: list[dict[str, Any]] | None = None,
    *,
    exclude_run_id: str | Iterable[str] = "",
    after_rewind: bool = False,
    max_chars: int = 6000,
) -> str:
    """将剩余干净历史轮次（1..N-1）整理为简洁前序对话上下文，供外部 CLI 新会话干净续接。"""
    rdir = Path(run_dir)
    turns = _tr().extract_clean_turns_from_events(rdir / "events.jsonl", exclude_run_id=exclude_run_id)

    # 若 events.jsonl 没有提取到（如极简测试只写了 prior_msgs），回退读取 prior_msgs
    if not turns and prior_msgs:
        for m in prior_msgs:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            raw_c = m.get("content")
            if isinstance(raw_c, list):
                txt = "\n".join(
                    str(part.get("text") or "")
                    for part in raw_c
                    if isinstance(part, dict) and part.get("type") == "text"
                ).strip()
            else:
                txt = str(raw_c or "").strip()
            if not txt or (role == "user" and txt.startswith("[context-update:")):
                continue
            turns.append({
                "role": role,
                "text": txt,
                "runId": "",
                "engine": str(m.get("engine") or ""),
            })

    if not turns:
        return ""

    user_turn_count = sum(1 for t in turns if t["role"] == "user")
    selected: list[str] = []
    total_chars = 0
    for item in reversed(turns):
        role_cn = "用户" if item["role"] == "user" else "助手"
        budget = 1600 if len(selected) < 4 else 700
        body = item["text"]
        snippet = body if len(body) <= budget else (body[:budget] + "…(已截断)")
        entry = f"- [{role_cn}] {snippet}"
        if (total_chars + len(entry) > max_chars or len(selected) >= 16) and selected:
            break
        selected.append(entry)
        total_chars += len(entry)
    selected.reverse()

    if not selected:
        return ""

    if after_rewind:
        header = (
            f"[撤回后干净上下文续接 — 此前已保留的 {user_turn_count} 轮有效对话"
            "（被撤回的轮次已彻底移除，请仅基于以下历史与当前磁盘状态继续）]"
        )
    else:
        header = f"[会话前序历史续接 — 本会话已有 {user_turn_count} 轮对话摘要]"
    return header + "\n" + "\n".join(selected)


def clear_cli_rewind_context_flag(run_dir: Path | str, conversation_id: str | None = None) -> None:
    """在外部 CLI 新会话启动后清除 `cliRewindNeedsContext` 标志。"""
    rdir = Path(run_dir)
    cid = str(conversation_id or rdir.name).strip()
    if cid:
        try:
            def _clear_reg(data):
                th = (data.get("threads") or {}).get(cid)
                if isinstance(th, dict):
                    th.pop("cliRewindNeedsContext", None)

            _tr().W.change_registry(_clear_reg)
        except Exception:
            pass
    sp = rdir / "session.json"
    if _tr().io_path(sp).is_file():
        try:
            with _tr().FileLock(rdir / "runtime.lock"), _tr().FileLock(rdir / "state.lock"):
                st = json.loads(_tr().read_text(sp))
                if isinstance(st, dict) and st.get("cliRewindNeedsContext"):
                    st.pop("cliRewindNeedsContext", None)
                    _tr().atomic_json(sp, st)
        except Exception:
            pass


def _rebuild_session_from_events(run_dir: Path, existing_session: dict[str, Any], remaining_turns: int) -> dict[str, Any]:
    """老历史轮次无检查点时，根据截断后剩余 `events.jsonl` 重建干净的 `session.json`（绝不残留被撤回轮次）。"""
    base: dict[str, Any] = {}
    for k in ("id", "created", "cwd", "out", "effective_policy", "model", "profile", "contract", "round", "job", "engineBinding"):
        if k in existing_session:
            base[k] = copy.deepcopy(existing_session[k])
    base.setdefault("id", run_dir.name)

    if remaining_turns <= 0:
        base.update({
            "run_id": "",
            "status": "idle",
            "why": "",
            "final": "",
            "task": "",
            "msgs": [],
            "public_reply_persisted": False,
        })
        return base

    turns = _tr().extract_clean_turns_from_events(run_dir / "events.jsonl")
    msgs: list[dict[str, Any]] = []
    last_user_text = ""
    last_assistant_text = ""
    last_run_id = ""
    user_entries: list[dict[str, str]] = []
    for item in turns:
        row: dict[str, Any] = {"role": item["role"], "content": item["text"]}
        if item.get("engine"):
            row["engine"] = item["engine"]
        msgs.append(row)
        if item.get("runId"):
            last_run_id = item["runId"]
        if item["role"] == "user":
            last_user_text = item["text"]
            user_entries.append({
                "kind": "goal" if not user_entries else "amend",
                "text": item["text"],
            })
        elif item["role"] == "assistant":
            last_assistant_text = item["text"]

    # 查找最后一个 end 事件状态
    last_status = "success"
    last_why = ""
    for _, _, ev in reversed(_tr()._scan_event_lines(run_dir / "events.jsonl")):
        if isinstance(ev, dict) and ev.get("act") == "end" and not ev.get("agent_id") and not ev.get("childId"):
            last_status = str(ev.get("status") or "success")
            last_why = str(ev.get("why") or "")
            if not last_run_id and ev.get("run_id"):
                last_run_id = str(ev["run_id"])
            break

    base.update({
        "run_id": last_run_id,
        "status": last_status,
        "why": last_why,
        "final": last_assistant_text,
        "task": last_user_text[:2000],
        "msgs": msgs,
        "public_reply_persisted": bool(last_assistant_text),
    })
    if user_entries:
        from .. import task_input as _TI

        eff = {
            "taskId": last_run_id or uuid.uuid4().hex,
            "revision": len(user_entries),
            "entries": user_entries,
        }
        eff["contentHash"] = _TI.requirements_hash(eff)
        base["taskInput"] = {
            "id": eff["taskId"],
            "revision": eff["revision"],
            "kind": "new" if len(user_entries) == 1 else "amend",
            "messageStart": 0,
        }
        base["effectiveRequirements"] = eff
    return base


@contextmanager
def _session_launch_lock(run_dir: Path, *, timeout: float | None = None):
    """仅占用单会话 `launch.lock`（绝不持有全局 `workbench._lock`），避免阻塞无关会话写操作或回调互锁。"""
    wait_sec = float(getattr(_tr().W, "_LAUNCH_LOCK_TIMEOUT", 10.0) if timeout is None else timeout)
    gate = _tr().FileLock(run_dir / "launch.lock", timeout=wait_sec)
    if not gate.acquire():
        yield False
        return
    try:
        yield True
    finally:
        gate.release()


def _assert_forks_allow_cut(
    cid: str,
    cut_offset: int,
    scanned_lines: list[tuple[int, int, dict[str, Any] | None]],
) -> None:
    """若存在引用被截断前缀的下游 `forkOf` 子分支，撤回前直接返回清晰 409 拒绝破坏下游分支。"""
    threads = (_tr().W.registry().get("threads") or {})
    for tid, th in threads.items():
        if tid == cid or not isinstance(th, dict) or th.get("deletionPending"):
            continue
        fk = th.get("forkOf")
        if not isinstance(fk, dict) or fk.get("conversationId") != cid:
            continue
        fk_before = fk.get("before")
        if not isinstance(fk_before, int) or fk_before <= 0:
            continue
        if cut_offset < fk_before:
            raise _tr().W.Problem(
                "fork_prefix_protected",
                "该轮次已被下游分支会话引用，无法撤回分叉点及之前的历史",
                409,
            )
        for pos, length, _ in scanned_lines:
            if pos < fk_before and pos + length > cut_offset:
                raise _tr().W.Problem(
                    "fork_prefix_protected",
                    "该轮次已被下游分支会话引用，无法撤回分叉点及之前的历史",
                    409,
                )


def _sync_downstream_fork_generations(
    cid: str,
    *,
    max_preserved_offset: int,
    old_generations: set[str],
    new_generation: str,
) -> list[dict[str, Any]]:
    """截断或恢复 `events.jsonl` 后，原子同步所有前缀完整保留的下游 `forkOf` 子分支代际号。"""
    updates: list[dict[str, Any]] = []

    def _update(data):
        threads = data.get("threads") or {}
        for tid, th in threads.items():
            if tid == cid or not isinstance(th, dict) or th.get("deletionPending"):
                continue
            fk = th.get("forkOf")
            if not isinstance(fk, dict) or fk.get("conversationId") != cid:
                continue
            fk_before = fk.get("before")
            if not isinstance(fk_before, int) or fk_before < 0 or fk_before > max_preserved_offset:
                continue
            cur_gen = str(fk.get("generation") or "")
            if fk_before == 0 or not old_generations or cur_gen in old_generations:
                if cur_gen != new_generation:
                    fk["generation"] = new_generation
                    updates.append({
                        "childId": tid,
                        "before": fk_before,
                        "previousGeneration": cur_gen,
                        "newGeneration": new_generation,
                    })

    _tr().W.change_registry(_update)
    return updates


def _sync_conversation_record_safe(run_dir: Path) -> None:
    try:
        from .. import conversation_record as _CR

        _CR.sync_after_history_rewrite(run_dir)
    except Exception:
        pass


def _assert_rewind_allowed(thread: dict[str, Any]) -> None:
    if thread.get("subtaskOf"):
        raise _tr().W.Problem("managed_child", "子任务会话只供审查，不能直接撤回", 403)
    if thread.get("readonlyEvidence"):
        raise _tr().W.Problem("readonly_evidence", "只读证据会话不支持撤回操作", 403)
    if thread.get("scheduledPlanId") or thread.get("scheduledRun"):
        raise _tr().W.Problem("scheduled_managed", "定时任务会话不支持撤回操作", 403)
    if thread.get("archived"):
        raise _tr().W.Problem("archived_conversation", "已归档会话不支持撤回操作，请先恢复会话", 403)


def _is_run_active(run_dir: Path, sv: Any) -> bool:
    if sv is not None and hasattr(sv, "_active_proc"):
        try:
            proc = sv._active_proc(run_dir)
            if proc is not None and proc.poll() is None:
                return True
        except Exception:
            pass
    try:
        return bool(_tr().W.RT.status(run_dir).get("active"))
    except Exception:
        return False


def _current_generation(events_path: Path) -> str:
    if not _tr().io_path(events_path).is_file():
        return "empty"
    _, _, meta = _tr().EI.page(events_path, limit=1, tail=True, background_verify=False)
    return str(meta.get("generation") or "empty")


def _resolve_attachment_meta(thread: dict[str, Any], attachment_ids: Any) -> list[dict[str, Any]]:
    if not isinstance(attachment_ids, list) or not attachment_ids:
        return []
    att_map = thread.get("attachments") if isinstance(thread.get("attachments"), dict) else {}
    out: list[dict[str, Any]] = []
    for aid in attachment_ids:
        if not isinstance(aid, str) or not aid:
            continue
        meta = att_map.get(aid)
        if isinstance(meta, dict):
            out.append({
                k: meta[k]
                for k in ("id", "name", "mime", "size", "kind", "file")
                if k in meta
            } or {"id": aid})
        else:
            out.append({"id": aid})
    return out


def _cancel_all_waiting_queued(run_dir: Path, *, code: str = "rewound", error: str = "会话已撤回，排队消息已取消") -> None:
    """原子取消并清理所有待执行排队输入，防止正在停止的进程退出后立即触发 `_run_pending`。"""
    with _tr().FileLock(run_dir / "pending.lock"):
        for path in _tr().OPS.waiting_inputs(run_dir):
            try:
                rec = json.loads(_tr().read_text(path))
            except Exception:
                rec = {}
            req = rec.get("request") if isinstance(rec, dict) else {}
            if not isinstance(req, dict):
                req = {}
            req_id = req.get("_request_id")
            if req_id:
                try:
                    _tr().OPS.finish(
                        _tr().W.P.data_root(),
                        req_id,
                        409,
                        _tr().OPS.followup_receipt(req, {"ok": False, "code": 409, "out": {"code": code, "error": error}}),
                        "not_dispatched",
                    )
                except Exception:
                    pass
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _cancel_single_queued(thread: dict[str, Any], run_dir: Path, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """`target == "queued"` 分支：锁定 `pending.lock`，安全取消等待中的排队输入而不影响运行中回合或磁盘。"""
    req_filter = str(body.get("requestId") or "").strip()
    with _tr().FileLock(run_dir / "pending.lock"):
        waiting = _tr().OPS.waiting_inputs(run_dir)
        candidates: list[tuple[Path, dict[str, Any]]] = []
        for p in waiting:
            try:
                rec = json.loads(_tr().read_text(p))
            except Exception:
                continue
            if not isinstance(rec, dict) or rec.get("cancelled") is True:
                continue
            if rec.get("kind") not in {"say", "interrupt"}:
                continue
            candidates.append((p, rec))

        chosen: tuple[Path, dict[str, Any]] | None = None
        if req_filter:
            for item in candidates:
                rid = str((item[1].get("request") or {}).get("_request_id") or "").strip()
                if rid == req_filter:
                    chosen = item
                    break
        elif candidates:
            chosen = candidates[-1]

        if chosen is None:
            claimed = run_dir / "pending-after.claimed.json"
            result_f = run_dir / "pending-after.result.json"
            if _tr().io_path(claimed).is_file() and not _tr().io_path(result_f).is_file():
                raise _tr().W.Problem("queued_already_claimed", "排队中的消息已被抢占开始执行，无法按排队态撤回", 409)
            raise _tr().W.Problem("no_queued_message", "当前没有等待执行的排队消息", 409)

        target_path, rec = chosen
        req = rec.get("request") if isinstance(rec.get("request"), dict) else {}
        restored_text = str(req.get("text") or "")
        restored_attachments = _tr()._resolve_attachment_meta(thread, req.get("attachment_ids"))
        req_id = req.get("_request_id")

        # 确认目标文件尚未被抢占改名，直接安全移除；若移除的是队首且队尾仍有项，维持 FIFO 队首
        try:
            target_path.unlink()
        except FileNotFoundError as exc:
            raise _tr().W.Problem("queued_already_claimed", "排队中的消息已被抢占开始执行", 409) from exc

        remaining = _tr().OPS.waiting_inputs(run_dir)
        head_path = run_dir / _tr().OPS.PENDING_HEAD
        if not head_path.is_file() and remaining:
            try:
                os.replace(remaining[0], head_path)
            except OSError:
                pass

        if req_id:
            try:
                _tr().OPS.finish(
                    _tr().W.P.data_root(),
                    req_id,
                    409,
                    _tr().OPS.followup_receipt(
                        req,
                        {"ok": False, "code": 409, "out": {"code": "rewound_queued", "error": "用户已撤回排队中的消息"}},
                    ),
                    "not_dispatched",
                )
            except Exception:
                pass

    return 200, {
        "ok": True,
        "cancelledQueued": True,
        "restoredText": restored_text,
        "restoredAttachments": restored_attachments,
    }


def _stop_running_for_rewind(thread: dict[str, Any], run_dir: Path, sv: Any, *, timeout_sec: float | None = None) -> None:
    """停止正在运行的回合，取消活跃子任务/暖池，并在有限时间内等待进程退出（全程无外层全局锁）。"""
    if timeout_sec is None:
        timeout_sec = _tr().STOP_WAIT_TIMEOUT_SEC
    from ..workbench_parts.workspace_routes import _stop_thread_run

    # 先清理排队消息，避免当前进程退出时立刻触发下一条排队输入
    _tr()._cancel_all_waiting_queued(run_dir)

    try:
        _stop_thread_run(
            thread,
            run_dir,
            sv,
            why="用户撤回最后一条消息，停止当前运行",
            after_turn=False,
            interrupt_model=True,
            cancel_reason="用户撤回最后一条消息",
        )
    except OSError as exc:
        raise _tr().W.Problem("stop_write_failed", f"无法写入停止信号（{exc}）", 503) from exc

    deadline = time.monotonic() + max(0.2, float(timeout_sec))
    while _tr()._is_run_active(run_dir, sv):
        if time.monotonic() >= deadline:
            raise _tr().W.Problem("stop_timeout", "停止当前运行超时，请稍后重试撤回", 409)
        time.sleep(_tr().STOP_POLL_INTERVAL_SEC)


def _strip_cli_ext_sid_from_session(session_data: dict[str, Any], rewound_engine: str = "") -> bool:
    """从恢复后的 `session.json` 中清除全部外部 CLI 历史会话 ID 并标记 `cliRewindNeedsContext`。"""
    changed = False
    is_cli_bound = False
    for key in ("engineBinding", "cliEngineBinding"):
        eb = session_data.get(key)
        if isinstance(eb, dict):
            if eb.get("kind") == "cli" or (key == "cliEngineBinding" and eb.get("engine")):
                is_cli_bound = True
            if eb.pop("externalSessionId", None):
                changed = True
            nested_ext = eb.get("externalSessions")
            if isinstance(nested_ext, dict):
                if any(v for v in nested_ext.values()):
                    changed = True
                eb.pop("externalSessions", None)
    top_ext = session_data.get("externalSessions")
    if isinstance(top_ext, dict):
        if any(v for v in top_ext.values()):
            changed = True
        session_data.pop("externalSessions", None)
    wm = session_data.get("engineWatermarks")
    if isinstance(wm, dict):
        for k in [k for k in list(wm.keys()) if str(k).startswith("cli:") or (rewound_engine and k == f"cli:{rewound_engine}")]:
            wm.pop(k, None)
    if changed or is_cli_bound:
        session_data["cliRewindNeedsContext"] = True
    return changed


def _refresh_thread_diff_summary(cid: str, workspaces: list[dict[str, Any]] | None) -> None:
    """在文件回滚后刷新 `thread.lastDiffSummary`：Git 工作区只读重算，非 Git 工作区清空残留摘要。"""
    git_root = next(
        (ws.get("root") for ws in (workspaces or ()) if isinstance(ws, dict) and ws.get("mode") == "git" and ws.get("root")),
        None,
    )
    if not git_root or not _tr().io_path(Path(git_root)).is_dir() or not _tr()._is_git_repo_root(Path(git_root)):
        try:
            _tr().W.change_registry(
                lambda data: data["threads"][cid].pop("lastDiffSummary", None)
                if cid in data.get("threads", {})
                else None
            )
        except Exception:
            pass
        return
    root = Path(git_root)
    try:
        from .. import change_history as _CH_RW

        imported_raw = _CH_RW.imported_paths_for_conversation(cid, str(root))
        ci_root = _CH_RW._path_is_case_insensitive(str(root))
        imported_lookup = {
            (_tr()._normalize_rel(p).casefold() if ci_root else _tr()._normalize_rel(p))
            for p in imported_raw
            if p
        }
        rc_b, br_b, _ = _tr()._git_run(root, "rev-parse", "--abbrev-ref", "HEAD")
        branch = br_b.decode("utf-8", errors="replace").strip() if rc_b == 0 else "HEAD"
        rc_s, st_b, _ = _tr()._git_run(root, "status", "--porcelain=v1", "-uall", "-z")
        status_map = _tr()._parse_git_status_z(st_b) if rc_s == 0 else {}
        rc_n, num_b, _ = _tr()._git_run(root, "diff-index", "--numstat", "HEAD")
        if rc_n != 0:
            num_b = b""
        stats_by_path: dict[str, tuple[int, int]] = {}
        for ln in num_b.decode("utf-8", errors="replace").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 3:
                a_n = int(parts[0]) if parts[0].isdigit() else 0
                d_n = int(parts[1]) if parts[1].isdigit() else 0
                p_k = parts[2].strip().replace("\\", "/")
                if _tr()._should_ignore_rel(root, p_k, is_git=True):
                    continue
                stats_by_path[p_k] = (a_n, d_n)
        genuine_files: list[dict[str, Any]] = []
        imported_files: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        added_total = 0
        deleted_total = 0
        for rel, xy in sorted(status_map.items()):
            if _tr()._should_ignore_rel(root, rel, is_git=True):
                continue
            seen_paths.add(rel)
            rel_key = _tr()._normalize_rel(rel).casefold() if ci_root else _tr()._normalize_rel(rel)
            a_n, d_n = stats_by_path.get(rel, (0, 0))
            st_code = "untracked" if xy == "??" else (xy.strip() or "M")
            is_imported = rel_key in imported_lookup and (
                xy == "??" or (d_n == 0 and st_code.startswith("A"))
            )
            if is_imported:
                imported_files.append({
                    "path": rel,
                    "status": "imported",
                    "added": 0,
                    "deleted": 0,
                })
                continue
            added_total += a_n
            deleted_total += d_n
            genuine_files.append({
                "path": rel,
                "status": st_code,
                "added": a_n,
                "deleted": d_n,
            })
        for p_k, (a_n, d_n) in stats_by_path.items():
            if p_k in seen_paths:
                continue
            p_key = _tr()._normalize_rel(p_k).casefold() if ci_root else _tr()._normalize_rel(p_k)
            if p_key in imported_lookup and d_n == 0:
                continue
            added_total += a_n
            deleted_total += d_n
        all_files = genuine_files + imported_files
        summary: dict[str, Any] = {
            "available": True,
            "filesChanged": len(genuine_files),
            "added": added_total,
            "removed": deleted_total,
            "branch": branch,
            "files": all_files[:20],
        }
        if imported_files:
            summary["importedCount"] = len(imported_files)
        _tr().W.change_registry(
            lambda data: data["threads"][cid].__setitem__("lastDiffSummary", summary)
            if cid in data.get("threads", {})
            else None
        )
    except Exception:
        pass
