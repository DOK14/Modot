#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面模拟焦点预览持久化与后台等待/单次唤醒监控器。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import threading
import time

from .. import desktop_backend as DB
from .. import desktop_coop as COOP
from .. import desktop_cursor as CURSOR
from .. import workbench as W
from ..filelock import FileLock, atomic_json, read_text

# ─────────────────────────── Modot 独立模拟焦点状态与预览存储 ───────────────────────────

_FOCUS_TARGET_LOCK = threading.Lock()
_LAST_FOCUS_BY_SESSION: dict[str, str] = {}
_MONITOR_FRAME_LOCK = threading.Lock()
_MONITOR_FRAME_CACHE: dict[str, tuple[float, dict]] = {}
_MONITOR_PREVIEW_SAVE_TS: dict[str, float] = {}

_ACTION_LABELS: dict[str, str] = {
    "invoke": "点击",
    "set_value": "输入",
    "toggle": "切换",
    "select": "选择",
    "expand": "展开",
    "collapse": "收起",
    "scroll": "滚动",
    "scroll_at": "滚动",
    "scroll_read": "滚动阅读",
    "scroll_until": "滚动查找",
    "navigate": "导航",
    "click": "点击",
    "click_at": "点击",
    "double_click": "双击",
    "right_click": "右键",
    "click_text": "点击文字",
    "double_click_text": "双击文字",
    "right_click_text": "右键文字",
    "type_text": "输入文字",
    "keypress": "按键",
    "drag": "拖拽",
    "move": "移动",
}


def _format_desktop_action_label(
    action_l: str,
    *,
    highlight_label: str = "",
    target_label: str = "",
    delivery_mode: str = "",
    focus_stolen: bool = False,
    preparing: bool = False,
) -> str:
    hl = str(highlight_label or "").strip()
    if hl:
        return hl[:100]
    verb = _ACTION_LABELS.get(str(action_l or "").strip().lower(), str(action_l or "").strip() or "操作")
    subj = str(target_label or "").strip()
    if len(subj) > 24:
        subj = subj[:23].rstrip() + "…"
    core = f"{verb}「{subj}」" if subj else verb
    if preparing:
        return f"准备{core}"[:100]
    mode = str(delivery_mode or "").strip().lower()
    if mode in {"ax_background", "background_pid"} and not focus_stolen:
        return f"后台{core}（不抢焦点）"[:100]
    if mode == "cooperative_foreground" or focus_stolen:
        return f"前台{core}（完成后归还焦点）"[:100]
    return core[:100]


def _focus_dir(session_dir: Path) -> Path:
    return Path(session_dir) / "desktop-focus"


def _coop_status_path(session_dir: Path) -> Path:
    return _focus_dir(session_dir) / "coop-state.json"


def _merge_coop_focus(session_dir: Path, focus_state: dict | None) -> dict | None:
    coop = COOP.read_coop_status(_coop_status_path(session_dir))
    if not coop or not coop.get("stage"):
        return focus_state
    merged = dict(focus_state) if isinstance(focus_state, dict) else dict(active=True, targetId=str(coop.get("targetId") or ""))
    merged["active"] = True
    merged["stage"] = str(coop.get("stage"))
    if coop.get("label"):
        merged["label"] = str(coop.get("label"))
    if coop.get("inputOwner"):
        merged["inputOwner"] = str(coop.get("inputOwner"))
    if coop.get("progress") is not None:
        merged["noticeProgress"] = float(coop.get("progress"))
    merged["updatedAt"] = max(float(merged.get("updatedAt") or 0), float(coop.get("updatedAt") or time.time()))
    return merged


def _load_focus(session_dir: Path) -> dict | None:
    p = _focus_dir(session_dir) / "latest.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(read_text(p))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _read_focus_preview(session_dir: Path) -> tuple[bytes, str] | None:
    fdir = _focus_dir(session_dir)
    old = _load_focus(session_dir) or {}
    pref_mime = str(old.get("previewMime") or "")
    candidates = [
        (fdir / "latest.jpg", "image/jpeg"),
        (fdir / "latest.png", "image/png"),
    ] if pref_mime == "image/jpeg" else [
        (fdir / "latest.png", "image/png"),
        (fdir / "latest.jpg", "image/jpeg"),
    ]
    for path, mime in candidates:
        if path.is_file():
            try:
                return path.read_bytes(), mime
            except OSError:
                continue
    return None


def _write_focus_preview_bytes(session_dir: Path, image_data_url: str) -> tuple[str, str] | None:
    if not isinstance(image_data_url, str):
        return None
    if image_data_url.startswith("data:image/png;base64,"):
        mime, fname, stale = "image/png", "latest.png", "latest.jpg"
    elif image_data_url.startswith("data:image/jpeg;base64,"):
        mime, fname, stale = "image/jpeg", "latest.jpg", "latest.png"
    else:
        return None
    try:
        raw = base64.b64decode(image_data_url.split(",", 1)[1])
        if not raw:
            return None
        fdir = _focus_dir(session_dir)
        fdir.mkdir(parents=True, exist_ok=True)
        prev_path = fdir / fname
        tmp = prev_path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, prev_path)
        try:
            (fdir / stale).unlink(missing_ok=True)
        except OSError:
            pass
        return hashlib.sha1(raw).hexdigest()[:12], mime
    except Exception:
        return None


def _save_focus(session_dir: Path, state: dict, image_data_url: str | None = None) -> dict:
    fdir = _focus_dir(session_dir)
    fdir.mkdir(parents=True, exist_ok=True)
    written = _write_focus_preview_bytes(session_dir, image_data_url) if image_data_url else None
    if written is not None:
        ver, mime = written
        state["hasPreview"] = True
        state["previewVersion"] = ver
        state["previewMime"] = mime
    elif ((fdir / "latest.png").is_file() or (fdir / "latest.jpg").is_file()) and state.get("targetId"):
        old = _load_focus(session_dir) or {}
        if old.get("targetId") == state.get("targetId") and old.get("hasPreview"):
            state["hasPreview"] = True
            state["previewVersion"] = old.get("previewVersion") or ""
            if old.get("previewMime"):
                state["previewMime"] = old["previewMime"]
        else:
            state["hasPreview"] = False
    else:
        state["hasPreview"] = False
    state["updatedAt"] = time.time()
    atomic_json(fdir / "latest.json", state)
    return state


def _update_focus(
    session_dir: Path,
    backend,
    target_id: str,
    *,
    stage: str,
    label: str = "",
    title: str = "",
    element_id: str = "",
    element_bounds=None,
    pointer_xy=None,
    target_bounds=None,
    viewport=None,
    window_state: str = "",
    delivery_mode: str = "",
    pulse: bool = False,
    relative_to_window: bool = False,
    overlay_visibility: str = "",
    image_data_url: str | None = None,
    skip_backend_call: bool = False,
) -> dict:
    """同步更新 Modot 独立模拟焦点（切换目标先清旧标记；不抢焦点/不吃点击；永不阻断主操作）。"""
    sid = session_dir.name
    with _FOCUS_TARGET_LOCK:
        prev_target = _LAST_FOCUS_BY_SESSION.get(sid)
        _LAST_FOCUS_BY_SESSION[sid] = target_id
    if prev_target and prev_target != target_id:
        try:
            # 内置页的 cdpAct 已清掉其他标签并画好当前落点，回执阶段只需清其他后端。
            DB.clear_all_focus(exclude_backend=backend if skip_backend_call else None)
        except Exception:
            pass

    overlay_vis = overlay_visibility or ("occluded" if window_state == "visible_background" else ("minimized" if window_state == "minimized" else "visible"))
    ov_res: dict = {}
    if window_state == "minimized":
        try:
            DB.clear_all_focus()
        except Exception:
            pass
        overlay_vis = "minimized"
    elif (not skip_backend_call) and backend is not None and hasattr(backend, "focus"):
        try:
            ov_res = backend.focus(
                target_id,
                dict(
                    stage=stage,
                    label=str(label or "")[:80],
                    elementId=element_id or "",
                    elementBounds=element_bounds,
                    bounds=element_bounds,
                    pointerXY=pointer_xy,
                    relativeToWindow=bool(relative_to_window),
                    pulse=bool(pulse),
                ),
            ) or {}
            if ov_res.get("overlayVisibility"):
                overlay_vis = str(ov_res["overlayVisibility"])
        except Exception:
            pass

    eff_bounds = ov_res.get("elementBounds") or element_bounds
    eff_ptr = ov_res.get("pointerXY") or pointer_xy
    eff_win = ov_res.get("windowBounds") or target_bounds
    eff_vp = ov_res.get("viewport") or viewport

    saved = _save_focus(
        session_dir,
        dict(
            active=True,
            targetId=target_id,
            title=str(title or "")[:140],
            stage=stage,
            label=str(label or "")[:100],
            overlayVisibility=overlay_vis,
            windowState=window_state or ("visible" if overlay_vis == "visible" else overlay_vis),
            **({"deliveryMode": delivery_mode} if delivery_mode else {}),
            targetBounds=eff_win,
            elementBounds=eff_bounds,
            pointerXY=eff_ptr,
            viewport=eff_vp,
        ),
        image_data_url=image_data_url,
    )
    out = dict(
        stage=saved["stage"],
        label=saved["label"],
        overlayVisibility=saved["overlayVisibility"],
        targetBounds=saved.get("targetBounds"),
        elementBounds=saved.get("elementBounds"),
        pointerXY=saved.get("pointerXY"),
        viewport=saved.get("viewport"),
        hasPreview=bool(saved.get("hasPreview")),
        previewVersion=saved.get("previewVersion") or "",
    )
    if saved.get("deliveryMode"):
        out["deliveryMode"] = saved["deliveryMode"]
    return out


def clear_focus(session_dir: Path | None = None) -> None:
    """接管、停止、切换或轮次结束时立即清除全部模拟焦点，避免屏幕上或悬浮卡里留下旧指针。"""
    try:
        DB.clear_all_focus()
    except Exception:
        pass
    if session_dir is not None:
        with _FOCUS_TARGET_LOCK:
            _LAST_FOCUS_BY_SESSION.pop(Path(session_dir).name, None)
        old = _load_focus(Path(session_dir))
        if old and old.get("active"):
            try:
                old.update(active=False, stage="cleared", overlayVisibility="cleared", updatedAt=time.time())
                atomic_json(_focus_dir(Path(session_dir)) / "latest.json", old)
            except Exception:
                pass


# ─────────────────────────── 桌面后台等待与单次唤醒 ───────────────────────────

def _wait_dir(session_dir: Path) -> Path:
    return Path(session_dir) / "desktop-waits"


def _wait_record_path(session_dir: Path, op_id: str) -> Path:
    return _wait_dir(session_dir) / f"{op_id}.json"


def _save_wait(session_dir: Path, record: dict) -> None:
    d = _wait_dir(session_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = _wait_record_path(session_dir, record["id"])
    with FileLock(path.with_suffix(".lock"), timeout=2):
        atomic_json(path, record)


def _load_wait(session_dir: Path, op_id: str) -> dict | None:
    path = _wait_record_path(session_dir, op_id)
    if not path.is_file():
        return None
    try:
        return json.loads(read_text(path))
    except (OSError, ValueError):
        return None


def handoff_state(session_dir: Path, operation_id: str) -> str:
    """交还自己的步骤就继续，用户先交还另一项时让出当前运行位置。"""
    from .. import operations

    record = _load_wait(session_dir, operation_id)
    if not record or record.get("state") != "running":
        return "ready"
    queue = operations.waiting_inputs(session_dir)
    if queue:
        head = W.read(queue[0])
        if head.get("kind") == "desktop_resume" and head["request"]["operationId"] != operation_id:
            return "interrupted"
    return "waiting"


def _check_wait_condition(record: dict) -> tuple[bool, dict]:
    """检测等待条件是否满足；返回 (是否进入终态, 观测结果字典)。"""
    until = record.get("until")
    target_id = record.get("targetId")
    if record.get("userResumed"):
        return True, dict(
            ok=True,
            status="satisfied",
            operationId=record["id"],
            until=until,
            observedFacts=dict(resumedBy="user", note=record.get("resumeNote") or ""),
        )
    if until == "user_resumed":
        return False, {}
    if until == "file_ready":
        watch_path = record.get("watchPath")
        if watch_path:
            p = Path(watch_path)
            if p.is_file():
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                if size > 0:
                    prev_size = record.get("_lastSize")
                    prev_at = record.get("_lastStableAt", 0.0)
                    now = time.time()
                    if prev_size == size and (now - prev_at) >= 0.4:
                        # 导出程序可能已写完内容但还没放开读取。交回原轮询，沿用本次等待的截止时间。
                        try:
                            with p.open("rb") as stream:
                                sha = hashlib.file_digest(stream, "sha256").hexdigest()
                        except PermissionError:
                            return False, {}
                        return True, dict(
                            ok=True,
                            status="satisfied",
                            operationId=record["id"],
                            until=until,
                            observedFacts=dict(fileExists=True, path=str(p), sizeBytes=size, sha256=sha),
                        )
                    if prev_size != size:
                        record["_lastSize"] = size
                        record["_lastStableAt"] = now
        return False, {}

    backend = DB.resolve_backend(target_id or "")
    if backend is None:
        return True, dict(ok=False, status="window_closed", operationId=record["id"], error="目标后端不可用")
    obs = backend.observe(target_id, capture="none", max_nodes=80)
    if not obs.get("ok"):
        if obs.get("errorCode") == "window_closed":
            return True, dict(ok=True if until == "dialog_closed" else False,
                              status="satisfied" if until == "dialog_closed" else "window_closed",
                              operationId=record["id"], observedFacts=dict(windowClosed=True))
        return False, {}
    if until == "dialog_closed" and str(target_id or "").startswith("tab:"):
        open_dialogs = obs.get("openDialogCount")
        if isinstance(open_dialogs, int) and open_dialogs == 0:
            return True, dict(
                ok=True,
                status="satisfied",
                operationId=record["id"],
                until=until,
                observedFacts=dict(dialogClosed=True, openDialogCount=0),
            )
    if until == "control_changed":
        el_id = record.get("elementId") or ""
        baseline = record.get("baselineFingerprint")
        hit = next((c for c in (obs.get("controls") or []) if c.get("elementId") == el_id or c.get("aid") == el_id or c.get("name") == el_id), None)
        cur_fp = json.dumps(hit, sort_keys=True, ensure_ascii=False) if hit else None
        if baseline is None:
            record["baselineFingerprint"] = cur_fp
            return False, {}
        if cur_fp != baseline:
            return True, dict(ok=True, status="satisfied", operationId=record["id"], until=until,
                              observedFacts=dict(controlChanged=True, control=hit))
    return False, {}


def _spawn_wait_monitor(session_dir: Path, record: dict) -> None:
    """后台线程低频轮询等待条件，终态落盘后由 `awaited_desktop_operations` 单次唤醒主循环。"""
    op_id = record["id"]
    deadline = float(record.get("deadline") or (time.time() + 30.0))

    def _run():
        while True:
            cur = _load_wait(session_dir, op_id)
            if not cur or cur.get("state") != "running":
                return
            done, result = _check_wait_condition(cur)
            if done:
                cur["state"] = "completed"
                cur["finishedAt"] = time.time()
                cur["result"] = result
                _save_wait(session_dir, cur)
                return
            if time.time() >= deadline:
                cur["state"] = "timeout"
                cur["finishedAt"] = time.time()
                cur["result"] = dict(
                    ok=False,
                    status="timeout",
                    operationId=op_id,
                    until=cur.get("until"),
                    error="等待桌面条件超时，请重新观测目标当前状态后再决定下一步。",
                )
                _save_wait(session_dir, cur)
                return
            # The user button owns this transition. Polling must never write
            # an old "running" snapshot over the user's completed handoff.
            if cur.get("until") != "user_resumed":
                _save_wait(session_dir, cur)
            time.sleep(0.2)

    threading.Thread(target=_run, daemon=True).start()


def resume_wait(session_id: str, operation_id: str | None = None, note: str = "", *, server=None) -> dict:
    """用户点击「我操作完了，继续」后仅唤醒人工交接（until=user_resumed）等待，绝不误触发文件/弹窗等待。"""
    from .. import paths
    session_dir = paths.data_root() / "runs" / session_id
    wdir = _wait_dir(session_dir)
    if not wdir.is_dir():
        raise W.Problem("desktop_wait_not_found", "当前会话没有等待用户交回的桌面操作", 404)
    targets = []
    if operation_id:
        p = _wait_record_path(session_dir, operation_id)
        if p.is_file():
            targets.append(p)
    else:
        targets = sorted(wdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    for path in targets:
        with FileLock(path.with_suffix(".lock"), timeout=2):
            rec = json.loads(read_text(path))
            if rec.get("state") == "running" and rec.get("until") == "user_resumed":
                rec["userResumed"] = True
                rec["resumeNote"] = str(note or "")[:400]
                rec["state"] = "completed"
                rec["finishedAt"] = time.time()
                rec["result"] = dict(
                    ok=True,
                    status="satisfied",
                    operationId=rec["id"],
                    until=rec.get("until"),
                    targetId=rec["targetId"],
                    observedFacts=dict(resumedBy="user_button", note=rec["resumeNote"]),
                )
                if rec["targetId"].startswith("tab:"):
                    # 交接按钮只能证明用户已经交还。重启后即使重开同一网址，也不是原来的标签。
                    tabs, status = DB.browser_backend().list_targets_with_status()
                    if status["status"] in {"ready", "empty"} and not any(t["targetId"] == rec["targetId"] for t in tabs):
                        rec["state"] = "failed"
                        rec["result"]["observedFacts"]["windowClosed"] = True
                        rec["result"].update(ok=False, status="window_closed", errorCode="window_closed",
                                             error="用户已交还操作，原页面已关闭。")
                atomic_json(path, rec)
            else:
                continue
        # A steering message can finish the original runner before the user
        # returns the tab. In that case wake the owner through the normal FIFO.
        if server and rec.get("taskId") and rec.get("awaitResult"):
            from .. import operations
            proc = server._active_proc(session_dir)
            owner = (rec.get("source") or {}).get("runId")
            if (proc is None or W.RT.read(session_dir).get("run_id") != owner
                    or operations.waiting_inputs(session_dir)):
                if not server._queue_pending(session_dir, proc, "desktop_resume", {"operationId": rec["id"]}):
                    raise W.Problem("queue_full", "已交还操作，续跑未入队，请在原会话继续。", 409)
        return dict(ok=True, operationId=rec["id"], status="resumed")
    raise W.Problem("desktop_wait_not_found", "未找到正在等待用户人工交回的桌面操作", 404)


def _belongs_to_turn(record, task_id, owner):
    if task_id and record.get("taskId") and record["taskId"] != task_id:
        return False
    if owner is None or record.get("until") != "user_resumed":
        return True
    # 追问与原操作属于同一任务，但只有发起交接的那轮（或按钮唤醒的那轮）等这个结果。
    origin = (record.get("source") or {}).get("runId")
    return (not origin or origin == owner.run_id
            or record["id"] == getattr(owner, "handoff_id", None))


def awaited_desktop_operations(session_dir: Path, task_id: str | None, messages: list, *, owner=None) -> tuple[list[str], dict]:
    """供 `ExecutorCore.awaited_background` 汇总进行中与已完成（未投递过）的桌面后台等待项。"""
    wdir = _wait_dir(session_dir)
    if not wdir.is_dir():
        return [], {}
    observed_terminal: set[str] = set()
    for msg in messages:
        if getattr(msg, "role", "") != "tool" or not isinstance(getattr(msg, "content", None), str):
            continue
        try:
            val = json.loads(msg.content)
        except ValueError:
            continue
        if isinstance(val, dict) and val.get("operationId") and not val.get("background"):
            observed_terminal.add(val["operationId"])

    pending: list[str] = []
    facts: dict[str, dict] = {}
    for path in sorted(wdir.glob("*.json")):
        try:
            rec = json.loads(read_text(path))
        except (OSError, ValueError):
            continue
        if not rec.get("awaitResult"):
            continue
        if not _belongs_to_turn(rec, task_id, owner):
            continue
        oid = rec.get("id")
        if not oid or oid in observed_terminal:
            continue
        if rec.get("state") == "running":
            pending.append(oid)
            continue
        res = dict(rec.get("result") or dict(ok=False, status=rec.get("state", "unknown"), operationId=oid))
        if rec.get("source"):
            res["_harnessEvidence"] = dict(actionId=rec["source"].get("actionId"), runId=rec["source"].get("runId"))
        facts[oid] = res
    return pending, facts


def stop_wait(session_id: str, operation_id: str | None = None, note: str = "") -> dict:
    """用户点击停止桌面操作时中止等待记录并立即关闭可能仍在运行的桌面执行助手。"""
    from .. import paths
    session_dir = paths.data_root() / "runs" / session_id
    wdir = _wait_dir(session_dir)
    stopped_ids: list[str] = []
    if wdir.is_dir():
        targets = []
        if operation_id:
            p = _wait_record_path(session_dir, operation_id)
            if p.is_file():
                targets.append(p)
        else:
            targets = sorted(wdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        for path in targets:
            with FileLock(path.with_suffix(".lock"), timeout=2):
                try:
                    rec = json.loads(read_text(path))
                except (OSError, ValueError):
                    continue
                if rec.get("state") == "running":
                    rec["state"] = "stopped"
                    rec["finishedAt"] = time.time()
                    rec["result"] = dict(
                        ok=False,
                        status="stopped",
                        operationId=rec["id"],
                        until=rec.get("until"),
                        error=str(note or "用户已手动停止该桌面等待任务；已启动的外部操作状态请按实际窗口核对。")[:300],
                    )
                    atomic_json(path, rec)
                    stopped_ids.append(rec["id"])
    try:
        clear_focus(session_dir)
    except Exception:
        pass
    try:
        DB.host_backend().shutdown()
    except Exception:
        pass
    try:
        CURSOR.restore_system_cursors()
    except Exception:
        pass
    return dict(ok=True, stoppedIds=stopped_ids, status="stopped")


def reconcile_completed_waits(session_dir: Path, record_fn, turn: int, *, owner=None) -> list[str]:
    """主循环线程调用：把已进入终态但尚未回写时间线的桌面等待记录回写为终态 action 事件（幂等、无并发锁冲突）。"""
    wdir = _wait_dir(session_dir)
    if not wdir.is_dir():
        return []
    reconciled: list[str] = []
    for path in sorted(wdir.glob("*.json")):
        try:
            with FileLock(path.with_suffix(".lock"), timeout=1):
                rec = json.loads(read_text(path))
                if not _belongs_to_turn(rec, (getattr(owner, "task_input", None) or {}).get("id"), owner):
                    continue
                if not rec.get("awaitResult") or rec.get("state") == "running" or rec.get("reconciledEvent"):
                    continue
                src = rec.get("source") or {}
                action_id = src.get("actionId")
                if not action_id:
                    rec["reconciledEvent"] = True
                    atomic_json(path, rec)
                    continue
                res = rec.get("result") or {}
                state_raw = str(rec.get("state") or "unknown")
                final_state = "completed" if res.get("ok") else "failed"
                check_state = "cancelled" if state_raw == "stopped" else ("timed_out" if state_raw == "timeout" else None)
                tool_name = str(rec.get("toolName") or "desktop_wait")
                from .routes import event_meta
                meta = event_meta(tool_name, dict(target_id=rec.get("targetId"), until=rec.get("until")), dict(
                    res,
                    targetId=rec.get("targetId"),
                    until=rec.get("until"),
                    reason=rec.get("reason") or "",
                    resumeHint=rec.get("resumeHint") or "",
                    watchPath=rec.get("watchPath") or "",
                    background=False,
                ))
                record_fn(
                    "action",
                    action_id=action_id,
                    run_id=src.get("runId"),  # 插话后可能由另一次运行收尾，仍更新原来的操作卡。
                    tool=tool_name,
                    state=final_state,
                    ok=bool(res.get("ok")),
                    error=res.get("error"),
                    checkState=check_state,
                    role="executor",
                    turn=turn,
                    backgroundProcess=True,
                    backgroundPending=False,
                    operationId=rec.get("id"),
                    desktopMeta=meta,
                    finishedAt=rec.get("finishedAt") or time.time(),
                )
                rec["reconciledEvent"] = True
                atomic_json(path, rec)
                reconciled.append(rec["id"])
        except Exception:
            continue
    return reconciled
