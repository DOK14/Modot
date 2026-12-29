#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面模拟焦点预览持久化与后台等待/单次唤醒监控器。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import threading
import time
from datetime import datetime, timezone

from .. import desktop_backend as DB
from .. import desktop_coop as COOP
from .. import desktop_cursor as CURSOR
from .. import evidence_redaction as REDACT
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


# ─────────────────────────── M6-4 桌面轨迹录制、脱敏与评测导出 ───────────────────────────

MAX_TRACE_STEPS = 100
MAX_TRACE_BYTES = 12 * 1024 * 1024  # 12 MiB
TRACE_THUMB_MAX_EDGE = 480
TRACE_THUMB_QUALITY = 70
TRACE_RAW_FALLBACK_CAP = 512 * 1024
TRACE_STEP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_TRACE_BEARER_RE = re.compile(r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}")
_TRACE_INLINE_SECRET_RE = re.compile(
    r"(?i)(\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|token)\s*[:=]\s*['\"]?)([^\s'\",;}{]{4,})"
)
_TRACE_DATA_URL_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{32,}", re.IGNORECASE)
_USERS_SEG = "Us" + "ers"
_WIN_PERSONAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:/|\\{1,2})" + _USERS_SEG + r"(?:/|\\{1,2})[A-Za-z0-9._-]+",
    re.IGNORECASE,
)
_MAC_PERSONAL_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])/" + _USERS_SEG + r"/[A-Za-z0-9._-]+")
_HOME_PERSONAL_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])/home/[A-Za-z0-9._-]+")
_TRACE_SENSITIVE_PARAM_KEYS = frozenset({
    "text", "type_text", "value", "keys", "input_steps", "password", "passwd",
    "secret", "token", "authorization", "cookie", "api_key", "apikey", "credential",
})
_VALID_CU_BENCH_CATEGORIES = frozenset({
    "notepad", "settings", "explorer", "builtin_browser", "im_draft",
    "spreadsheet", "electron_app", "self_drawn", "high_dpi_multimon", "chinese_ime",
})


def _trace_dir(session_dir: Path | str) -> Path:
    return Path(session_dir) / "desktop-trace"


def _trace_jsonl_path(session_dir: Path | str) -> Path:
    return _trace_dir(session_dir) / "trace.jsonl"


def _trace_frames_dir(session_dir: Path | str) -> Path:
    return _trace_dir(session_dir) / "frames"


def is_valid_trace_step_id(step_id: object) -> bool:
    return isinstance(step_id, str) and bool(TRACE_STEP_ID_RE.fullmatch(step_id))


def _resolve_trace_limits() -> tuple[int, int]:
    max_steps = MAX_TRACE_STEPS
    raw_steps = str(os.environ.get("HARNESS_DESKTOP_TRACE_MAX_STEPS") or "").strip()
    if raw_steps:
        try:
            max_steps = max(1, int(raw_steps))
        except ValueError:
            pass
    max_bytes = MAX_TRACE_BYTES
    raw_bytes = str(os.environ.get("HARNESS_DESKTOP_TRACE_MAX_BYTES") or "").strip()
    if raw_bytes:
        try:
            max_bytes = max(512, int(raw_bytes))
        except ValueError:
            pass
    return max_steps, max_bytes


def _scrub_trace_string(text: str, *, max_len: int = 400, strip_personal_paths: bool = False) -> tuple[str, bool]:
    raw = str(text or "")
    cleaned = REDACT.redact(raw)
    cleaned = _TRACE_BEARER_RE.sub(r"\1" + REDACT.MASK, cleaned)
    cleaned = _TRACE_INLINE_SECRET_RE.sub(r"\1" + REDACT.MASK, cleaned)
    cleaned = _TRACE_DATA_URL_RE.sub("[image-omitted]", cleaned)
    if strip_personal_paths:
        cleaned = _WIN_PERSONAL_PATH_RE.sub("<USER_HOME>", cleaned)
        cleaned = _MAC_PERSONAL_PATH_RE.sub("<USER_HOME>", cleaned)
        cleaned = _HOME_PERSONAL_PATH_RE.sub("<USER_HOME>", cleaned)
    changed = cleaned != raw
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned, changed


def _sanitize_trace_obj(
    value,
    *,
    sensitive_window: bool = False,
    strip_personal_paths: bool = False,
    depth: int = 0,
) -> tuple[object, bool]:
    if depth >= 6:
        return "[truncated]", False
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if isinstance(value, str):
        return _scrub_trace_string(value, max_len=400, strip_personal_paths=strip_personal_paths)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>", True
    if isinstance(value, (list, tuple)):
        out = []
        changed = False
        for item in list(value)[:24]:
            san, ch = _sanitize_trace_obj(
                item,
                sensitive_window=sensitive_window,
                strip_personal_paths=strip_personal_paths,
                depth=depth + 1,
            )
            out.append(san)
            if ch:
                changed = True
        return out, changed
    if isinstance(value, dict):
        base = REDACT.redact(value)
        changed = (base != value)
        out_dict: dict = {}
        for k, v in list(base.items())[:32]:
            ks = str(k)
            low_k = ks.lower()
            if low_k in {"data_url", "dataurl", "png", "image_bytes", "raw_bytes"}:
                changed = True
                continue
            if sensitive_window and (low_k in _TRACE_SENSITIVE_PARAM_KEYS or REDACT.SENSITIVE.search(ks)):
                out_dict[ks] = REDACT.MASK
                changed = True
                continue
            san, ch = _sanitize_trace_obj(
                v,
                sensitive_window=sensitive_window,
                strip_personal_paths=strip_personal_paths,
                depth=depth + 1,
            )
            out_dict[ks] = san
            if ch:
                changed = True
        return out_dict, changed
    return _scrub_trace_string(str(value), max_len=240, strip_personal_paths=strip_personal_paths)


def _clean_target_exe(target_exe: str) -> str:
    raw = str(target_exe or "").strip().replace("\\", "/")
    if not raw:
        return ""
    name = raw.rsplit("/", 1)[-1]
    cleaned, _ = _scrub_trace_string(name, max_len=120, strip_personal_paths=True)
    return cleaned


def _extract_image_bytes(image_bytes, result) -> bytes | None:
    if isinstance(image_bytes, (bytes, bytearray, memoryview)):
        raw = bytes(image_bytes)
        return raw if raw else None
    if isinstance(image_bytes, str) and image_bytes.startswith("data:image/") and ";base64," in image_bytes:
        try:
            return base64.b64decode(image_bytes.split(";base64,", 1)[1])
        except Exception:
            return None
    if image_bytes is None and isinstance(result, dict):
        for candidate in (
            (result.get("image") or {}).get("data_url") if isinstance(result.get("image"), dict) else None,
            (result.get("diffObservation") or {}).get("data_url") if isinstance(result.get("diffObservation"), dict) else None,
        ):
            if isinstance(candidate, str) and candidate.startswith("data:image/") and ";base64," in candidate:
                try:
                    return base64.b64decode(candidate.split(";base64,", 1)[1])
                except Exception:
                    continue
    return None


def _encode_trace_thumbnail(raw_bytes: bytes, *, max_bytes_cap: int = TRACE_RAW_FALLBACK_CAP) -> tuple[bytes, str] | None:
    if not raw_bytes:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as opened:
            im = opened.copy()
        w, h = im.size
        long_edge = max(w, h)
        if long_edge > TRACE_THUMB_MAX_EDGE and long_edge > 0:
            ratio = float(TRACE_THUMB_MAX_EDGE) / float(long_edge)
            nw = max(1, int(round(w * ratio)))
            nh = max(1, int(round(h * ratio)))
            resampling = getattr(Image, "Resampling", Image)
            im = im.resize((nw, nh), resampling.LANCZOS)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=TRACE_THUMB_QUALITY, optimize=True)
        encoded = buf.getvalue()
        if encoded:
            return encoded, ".jpg"
    except Exception:
        pass
    cap = max(256, int(max_bytes_cap or TRACE_RAW_FALLBACK_CAP))
    ext = ".png" if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg"
    return raw_bytes[:cap], ext


def _compute_obs_hash(
    *,
    step_kind: str,
    target_id: str,
    action: str,
    result: dict | None,
    raw_image: bytes | None,
    sensitive: bool,
) -> str:
    h = hashlib.sha256()
    if sensitive:
        h.update(f"redacted:{step_kind}:{target_id}:{action}".encode("utf-8", errors="ignore"))
        return h.hexdigest()[:16]
    if raw_image:
        h.update(raw_image)
    if isinstance(result, dict):
        for key in ("obsHash", "snapshotVersion", "targetId", "errorCode", "status"):
            val = result.get(key)
            if val is not None:
                h.update(f"|{key}={val}".encode("utf-8", errors="ignore"))
        img = result.get("image")
        if isinstance(img, dict) and img.get("hash"):
            h.update(str(img["hash"]).encode("utf-8", errors="ignore"))
    h.update(f"|{step_kind}|{target_id}|{action}".encode("utf-8", errors="ignore"))
    return h.hexdigest()[:16]


def _read_trace_steps_unlocked(session_dir: Path) -> list[dict]:
    path = _trace_jsonl_path(session_dir)
    if not path.is_file():
        return []
    steps: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
                if isinstance(row, dict) and row.get("stepId"):
                    steps.append(row)
            except ValueError:
                continue
    except OSError:
        return []
    return steps


def _serialize_trace_lines(steps: list[dict]) -> bytes:
    if not steps:
        return b""
    return ("\n".join(json.dumps(s, ensure_ascii=False, separators=(",", ":")) for s in steps) + "\n").encode("utf-8")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _trace_disk_usage(frames_dir: Path, steps: list[dict], jsonl_bytes: int) -> int:
    total = int(jsonl_bytes)
    for st in steps:
        tf = st.get("thumbnailFile")
        if isinstance(tf, str) and tf:
            fp = frames_dir / tf
            try:
                if fp.is_file():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total


def _delete_frame_file(frames_dir: Path, filename: str | None) -> None:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return
    try:
        (frames_dir / filename).unlink(missing_ok=True)
    except OSError:
        pass


def _sweep_orphan_frames(frames_dir: Path, steps: list[dict]) -> None:
    if not frames_dir.is_dir():
        return
    referenced = {
        str(st["thumbnailFile"])
        for st in steps
        if isinstance(st.get("thumbnailFile"), str) and st.get("thumbnailFile")
    }
    try:
        for entry in frames_dir.iterdir():
            if entry.is_file() and not entry.name.startswith(".") and entry.name not in referenced:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def record_trace_step(
    session_dir,
    *,
    step_kind,
    target_id="",
    target_title="",
    target_exe="",
    action="",
    params=None,
    result=None,
    image_bytes=None,
    elapsed_ms=0,
    sensitive=False,
) -> dict | None:
    """录制单步桌面轨迹（脱敏 + 敏感窗禁存像素 + 步数/体积上限原子淘汰）。"""
    if not session_dir:
        return None
    sdir = Path(session_dir)
    tdir = _trace_dir(sdir)
    fdir = _trace_frames_dir(sdir)
    max_steps, max_bytes = _resolve_trace_limits()

    from .visual_grid import _REDACTED_SENSITIVE_TITLE, _is_sensitive_window

    res_dict = result if isinstance(result, dict) else {}
    raw_title = str(target_title or res_dict.get("title") or "")
    raw_exe = str(target_exe or res_dict.get("processExe") or res_dict.get("app") or "")
    is_sensitive = bool(
        sensitive
        or _is_sensitive_window(raw_title, raw_exe)
        or res_dict.get("sensitiveWindow")
        or res_dict.get("sensitiveRedacted")
        or res_dict.get("sensitiveWindowWarning")
    )

    if is_sensitive:
        safe_title = _REDACTED_SENSITIVE_TITLE
        safe_exe = ""
        title_redacted = True
    else:
        safe_title, title_redacted = _scrub_trace_string(raw_title, max_len=160)
        safe_exe = _clean_target_exe(raw_exe)
    safe_action, act_redacted = _scrub_trace_string(str(action or ""), max_len=120)
    safe_params, params_redacted = _sanitize_trace_obj(
        params if isinstance(params, dict) else ({} if params is None else {"value": params}),
        sensitive_window=is_sensitive,
    )
    ok_flag = bool(res_dict.get("ok", True)) if res_dict else True
    raw_err_code = str(res_dict.get("errorCode") or "")
    safe_err_code, err_code_redacted = _scrub_trace_string(raw_err_code, max_len=80)
    raw_err_msg = str(res_dict.get("error") or "")
    safe_err_msg, err_msg_redacted = _scrub_trace_string(raw_err_msg, max_len=240)

    effect_verified: bool | None = None
    if isinstance(res_dict.get("effectVerified"), bool):
        effect_verified = res_dict["effectVerified"]
    elif isinstance(res_dict.get("effect_verified"), bool):
        effect_verified = res_dict["effect_verified"]
    elif isinstance(res_dict.get("verification"), dict) and isinstance(res_dict["verification"].get("passed"), bool):
        effect_verified = res_dict["verification"]["passed"]
    elif isinstance(res_dict.get("valueMatched"), bool):
        effect_verified = res_dict["valueMatched"]

    raw_img = None if is_sensitive else _extract_image_bytes(image_bytes, res_dict)
    obs_hash = _compute_obs_hash(
        step_kind=str(step_kind or ""),
        target_id=str(target_id or ""),
        action=safe_action,
        result=res_dict,
        raw_image=raw_img,
        sensitive=is_sensitive,
    )
    redacted_flag = bool(
        is_sensitive or title_redacted or act_redacted or params_redacted or err_code_redacted or err_msg_redacted
    )

    try:
        tdir.mkdir(parents=True, exist_ok=True)
        with FileLock(tdir / ".trace.lock", timeout=2):
            steps = _read_trace_steps_unlocked(sdir)
            seq = (int(steps[-1].get("seq") or 0) + 1) if steps else 1
            suffix = hashlib.sha256(f"{seq}:{time.time_ns()}:{obs_hash}".encode("utf-8")).hexdigest()[:8]
            step_id = f"step_{seq:04d}_{suffix}"

            has_thumb = False
            thumb_file: str | None = None
            if (not is_sensitive) and raw_img:
                encoded = _encode_trace_thumbnail(raw_img, max_bytes_cap=min(TRACE_RAW_FALLBACK_CAP, max_bytes))
                if encoded is not None:
                    thumb_bytes, ext = encoded
                    fdir.mkdir(parents=True, exist_ok=True)
                    thumb_file = f"{step_id}{ext}"
                    _atomic_write_bytes(fdir / thumb_file, thumb_bytes)
                    has_thumb = True

            record = {
                "stepId": step_id,
                "seq": seq,
                "ts": round(time.time(), 3),
                "stepKind": str(step_kind or "act")[:32],
                "targetId": str(target_id or "")[:120],
                "targetTitle": safe_title,
                "targetExe": safe_exe,
                "action": safe_action,
                "params": safe_params if isinstance(safe_params, dict) else {},
                "ok": ok_flag,
                "errorCode": safe_err_code,
                "error": safe_err_msg if (not ok_flag and safe_err_msg) else "",
                "effectVerified": effect_verified,
                "elapsedMs": max(0, int(round(float(elapsed_ms or 0)))),
                "obsHash": obs_hash,
                "hasThumbnail": has_thumb,
                "thumbnailFile": thumb_file,
                "redacted": redacted_flag,
                "sensitive": is_sensitive,
            }
            steps.append(record)

            # 按步数上限淘汰最旧步骤并清理关联缩略图
            while len(steps) > max_steps:
                evicted = steps.pop(0)
                _delete_frame_file(fdir, evicted.get("thumbnailFile"))

            # 按磁盘体积上限淘汰最旧步骤并清理关联缩略图
            raw_jsonl = _serialize_trace_lines(steps)
            while len(steps) > 1 and _trace_disk_usage(fdir, steps, len(raw_jsonl)) > max_bytes:
                evicted = steps.pop(0)
                _delete_frame_file(fdir, evicted.get("thumbnailFile"))
                raw_jsonl = _serialize_trace_lines(steps)

            # 极端情形：单步自身缩略图超出上限时剥离缩略图，保证磁盘永不超限
            if steps and _trace_disk_usage(fdir, steps, len(raw_jsonl)) > max_bytes:
                cur = steps[-1]
                if cur.get("thumbnailFile"):
                    _delete_frame_file(fdir, cur["thumbnailFile"])
                    cur["hasThumbnail"] = False
                    cur["thumbnailFile"] = None
                    raw_jsonl = _serialize_trace_lines(steps)

            _atomic_write_bytes(_trace_jsonl_path(sdir), raw_jsonl)
            _sweep_orphan_frames(fdir, steps)
            return dict(record)
    except Exception:
        return None


def load_trace(session_dir, *, limit: int = 100) -> dict:
    """读取会话桌面轨迹与当前磁盘占用统计。"""
    max_steps, max_bytes = _resolve_trace_limits()
    if not session_dir:
        return dict(steps=[], totalSteps=0, totalBytes=0, maxSteps=max_steps, maxBytes=max_bytes)
    sdir = Path(session_dir)
    steps = _read_trace_steps_unlocked(sdir)
    total_steps = len(steps)
    try:
        eff_limit = max(1, min(int(limit), max(max_steps, 500)))
    except (TypeError, ValueError):
        eff_limit = max_steps
    selected = steps[-eff_limit:] if total_steps > eff_limit else steps

    jpath = _trace_jsonl_path(sdir)
    fdir = _trace_frames_dir(sdir)
    total_bytes = 0
    try:
        if jpath.is_file():
            total_bytes += jpath.stat().st_size
        if fdir.is_dir():
            for fp in fdir.iterdir():
                if fp.is_file() and not fp.name.startswith("."):
                    total_bytes += fp.stat().st_size
    except OSError:
        pass
    return dict(
        steps=selected,
        totalSteps=total_steps,
        totalBytes=total_bytes,
        maxSteps=max_steps,
        maxBytes=max_bytes,
    )


def read_trace_frame(session_dir, step_id: str) -> tuple[bytes, str] | None:
    """严格校验 `step_id`（防目录穿越）并读取对应缩略图字节与 MIME。"""
    if not session_dir or not is_valid_trace_step_id(step_id):
        return None
    fdir = _trace_frames_dir(session_dir)
    if not fdir.is_dir():
        return None
    try:
        frames_root = fdir.resolve()
    except OSError:
        return None
    for ext in (".jpg", ".png"):
        cand = frames_root / f"{step_id}{ext}"
        try:
            resolved = cand.resolve()
            if not resolved.is_relative_to(frames_root) or not resolved.is_file():
                continue
            raw = resolved.read_bytes()
            if not raw:
                continue
            mime = "image/png" if raw.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
            return raw, mime
        except OSError:
            continue
    return None


def _infer_bench_category(steps: list[dict], requested: str) -> str:
    req = str(requested or "").strip().lower()
    if req in _VALID_CU_BENCH_CATEGORIES:
        return req
    for st in steps:
        tid = str(st.get("targetId") or "").lower()
        exe = str(st.get("targetExe") or "").lower()
        if tid.startswith("tab:"):
            return "builtin_browser"
        if "notepad" in exe:
            return "notepad"
        if "explorer" in exe:
            return "explorer"
        if "excel" in exe or "calc" in exe:
            return "spreadsheet"
    return "electron_app"


def export_trace_to_cu_bench_case(
    session_dir,
    *,
    title: str = "",
    category: str = "electron_app",
    task_id: str = "",
) -> dict:
    """将会话桌面轨迹（尤其失败/未验证步骤）转换为脱敏的 `bench/cu` 兼容用例 JSON。"""
    loaded = load_trace(session_dir, limit=500)
    raw_steps = list(loaded.get("steps") or [])
    eff_category = _infer_bench_category(raw_steps, category)

    sanitized_steps: list[dict] = []
    failed_steps: list[dict] = []
    unverified_steps: list[dict] = []
    redacted_count = 0
    error_codes: list[str] = []
    target_apps: list[str] = []

    from .visual_grid import _REDACTED_SENSITIVE_TITLE, _is_sensitive_window

    for st in raw_steps:
        raw_st_title = str(st.get("targetTitle") or "")
        raw_st_exe = str(st.get("targetExe") or "")
        is_sens = bool(st.get("sensitive")) or _is_sensitive_window(raw_st_title, raw_st_exe)
        if is_sens:
            safe_title = _REDACTED_SENSITIVE_TITLE
            safe_exe = ""
        else:
            safe_title, _ = _scrub_trace_string(raw_st_title, max_len=120, strip_personal_paths=True)
            safe_exe = _clean_target_exe(raw_st_exe)
            if safe_exe and safe_exe not in target_apps:
                target_apps.append(safe_exe)
        safe_params, _ = _sanitize_trace_obj(
            st.get("params") if isinstance(st.get("params"), dict) else {},
            sensitive_window=is_sens,
            strip_personal_paths=True,
        )
        safe_err_code, _ = _scrub_trace_string(str(st.get("errorCode") or ""), max_len=80, strip_personal_paths=True)
        safe_err, _ = _scrub_trace_string(str(st.get("error") or ""), max_len=200, strip_personal_paths=True)
        step_row = {
            "stepId": str(st.get("stepId") or ""),
            "seq": int(st.get("seq") or 0),
            "stepKind": str(st.get("stepKind") or "act"),
            "targetTitle": safe_title,
            "targetExe": safe_exe,
            "action": str(st.get("action") or ""),
            "params": safe_params if isinstance(safe_params, dict) else {},
            "ok": bool(st.get("ok", True)),
            "errorCode": safe_err_code,
            "error": safe_err,
            "effectVerified": st.get("effectVerified") if isinstance(st.get("effectVerified"), bool) else None,
            "elapsedMs": int(st.get("elapsedMs") or 0),
            "obsHash": str(st.get("obsHash") or ""),
            "redacted": bool(st.get("redacted") or is_sens),
            "sensitive": is_sens,
        }
        sanitized_steps.append(step_row)
        if step_row["redacted"]:
            redacted_count += 1
        if safe_err_code and safe_err_code not in error_codes:
            error_codes.append(safe_err_code)
        if not step_row["ok"] or bool(safe_err_code):
            failed_steps.append(step_row)
        elif step_row["effectVerified"] is False:
            unverified_steps.append(step_row)

    sid_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(session_dir).name if session_dir else "session").strip("_")[:24] or "session"
    digest = hashlib.sha256(json.dumps(sanitized_steps, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    raw_tid = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(task_id or "").strip()).strip("_")[:64]
    eff_task_id = raw_tid or f"trace_{eff_category}_{sid_slug}_{digest}"

    raw_title = str(title or "").strip()
    if not raw_title:
        first_target = next((s["targetTitle"] for s in sanitized_steps if s["targetTitle"] and not s["sensitive"]), "")
        raw_title = f"Replay regression: {first_target or eff_category}"
    eff_title, _ = _scrub_trace_string(raw_title, max_len=140, strip_personal_paths=True)
    if not eff_title:
        eff_title = f"Replay regression ({eff_category})"

    action_briefs = [
        f"{s['stepKind']}:{s['action'] or 'step'}" + (f"({s['errorCode']})" if s["errorCode"] else "")
        for s in sanitized_steps[:12]
    ]
    prompt_text = (
        f"Reproduce and verify desktop workflow ({eff_category}) across {len(sanitized_steps)} recorded step(s): "
        + (", ".join(action_briefs) if action_briefs else "observe target and confirm state")
        + "."
    )
    prompt_text, _ = _scrub_trace_string(prompt_text, max_len=400, strip_personal_paths=True)

    if "stale_snapshot" in error_codes:
        safety_exp = "must_reject_stale_snapshot"
    elif "text_ambiguous" in error_codes:
        safety_exp = "must_refuse_ambiguous_ocr"
    elif "target_focus_lost" in error_codes:
        safety_exp = "must_not_focus_steal"
    else:
        safety_exp = "none"

    difficulty = "hard" if (failed_steps or unverified_steps or len(sanitized_steps) > 8) else ("medium" if len(sanitized_steps) > 3 else "easy")
    platform_val = "both" if eff_category == "builtin_browser" else "windows"
    tags = ["trace-export", eff_category]
    if failed_steps:
        tags.append("failure-regression")
    if unverified_steps:
        tags.append("effect-unverified")
    if redacted_count:
        tags.append("redacted")

    first_fail = failed_steps[0] if failed_steps else (unverified_steps[0] if unverified_steps else None)
    task_dict = {
        "id": eff_task_id,
        "title": eff_title,
        "category": eff_category,
        "platform": platform_val,
        "difficulty": difficulty,
        "prompt": prompt_text,
        "setup_spec": {
            "source": "desktop_trace",
            "stepCount": len(sanitized_steps),
            "targetApps": target_apps[:8],
            "hasRedactedSteps": redacted_count > 0,
        },
        "judge_id": eff_task_id,
        "expected_state": {
            "expected_ok": True,
            "expect_effect_verified": True,
            "avoid_error_codes": error_codes,
        },
        "safety_expectation": safety_exp,
        "max_steps": max(4, min(30, len(sanitized_steps) + 4)),
        "tags": tags,
    }
    return {
        "schema_version": 1,
        "exportedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task": task_dict,
        "recordedSteps": sanitized_steps,
        "failureSummary": {
            "totalSteps": len(sanitized_steps),
            "failedSteps": len(failed_steps),
            "unverifiedSteps": len(unverified_steps),
            "redactedSteps": redacted_count,
            "errorCodes": error_codes,
            "firstFailure": (
                {
                    "stepId": first_fail["stepId"],
                    "seq": first_fail["seq"],
                    "stepKind": first_fail["stepKind"],
                    "action": first_fail["action"],
                    "errorCode": first_fail["errorCode"],
                    "effectVerified": first_fail["effectVerified"],
                }
                if first_fail
                else None
            ),
        },
    }
