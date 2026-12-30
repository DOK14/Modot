"""Single-target speculative execution. Only the registered action may dispatch input."""
from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
import inspect
import re

from .. import permissions as PERM
from .. import workbench as W
from . import som_wgc as SOM
from .action_expect import _normalize_expect_specs
from .visual_grid import _is_sensitive_window, is_high_risk_control_label, is_im_or_messaging_app

MAX_STEPS = 12
SCHEMA = dict(
    type="array", minItems=1, maxItems=MAX_STEPS, items=dict(type="object"),
    description="action=run_plan 时传入同一目标的 1–12 个单步 desktop_act 参数对象。可附 checkpoint（同 expect，含 0–1 的 pixelDiffMin）。"
                "先逐项预审，高风险操作请单独申请审批。失败立即停止，failedStepIndex 从 0 计。",
)

# Call-local, never a caller-supplied tool argument. The action path checks the
# resolved target again immediately before authorization and before dispatch.
_in_plan = ContextVar("desktop_in_plan", default=False)


def active() -> bool:
    return _in_plan.get()


def sensitive_frame(frame):
    return isinstance(frame, dict) and bool(frame.get("sensitiveWindow") or _is_sensitive_window(
        str(frame.get("title") or frame.get("targetTitle") or ""),
        str(frame.get("exe") or frame.get("processExe") or ""), app_name=str(frame.get("appName") or "")))


def _refuse(reason, code="plan_requires_approval"):
    return dict(ok=False, errorCode=code, checkpointReason=reason)


def guard_action(sid, scope_target, *, sensitive, high_risk=False, host_input=False):
    if PERM.is_turn_injection_suspect():
        return _refuse("injection_suspect")
    if sensitive:
        return _refuse("sensitive_window")
    if high_risk:
        return _refuse("high_risk_control")
    if host_input:
        acknowledged = (PERM.has_session_grant(sid, dict(kind="desktop-host-input", target=scope_target))
                        or (PERM.effective_mode() == "full" and PERM.has_session_grant(sid, PERM._FULL_HOST_INPUT_ACK_SCOPE)))
        if not acknowledged:
            return _refuse("first_host_input")
    return None


def _valid_checkpoint(spec):
    check = False
    for key, val in spec.items():
        if key in {"caseInsensitive", "case_insensitive"}:
            if type(val) is not bool:
                return False
            continue
        check = True
        if key in {"screenChanged", "screen_changed", "windowClosed", "window_closed"}:
            if type(val) is not bool:
                return False
        elif key in {"pixelDiffMin", "pixel_diff_min"}:
            if type(val) not in {int, float} or not 0 <= val <= 1:
                return False
        elif key in {"textAppears", "text_appears", "textDisappears", "text_disappears"}:
            values = val if isinstance(val, list) else [val]
            if not values or any(not isinstance(v, str) or not v for v in values):
                return False
        elif key in {"controlChanged", "control_changed"}:
            if type(val) is bool:
                continue
            if not isinstance(val, dict) or not val or val.keys() - {"elementId", "element_id", "property", "value"}:
                return False
            if any(not isinstance(v, str) or not v for k, v in val.items() if k != "value"):
                return False
        else:
            return False
    return check


def _risky_key(step):
    key = str(step.get("key") or step.get("value") or "")
    keys = set(re.split(r"[+\s]+", key.lower()))
    if keys.intersection({"enter", "return", "delete", "del", "send"}):
        return True
    return bool(({"alt", "f4"} <= keys) or (
        keys.intersection({"ctrl", "control", "cmd", "command", "meta", "win"})
        and keys.intersection({"s", "w", "q", "delete"})
    ))


def _prepare(step, *, target_id, sid, backend, win_meta, snapshot, allowed):
    from .. import desktop_tools as DT

    if not isinstance(step, dict):
        return _refuse("invalid_step", "invalid_plan")
    if step.keys() - allowed or step.get("auto_restore"):
        return _refuse("unsupported_step_parameter", "invalid_plan")
    raw = step.pop("checkpoint", step.get("expect"))
    if raw is not None:
        specs, err = _normalize_expect_specs(raw)
        if err or not specs or not all(_valid_checkpoint(s) for s in specs):
            return _refuse("invalid_checkpoint", "invalid_plan")
        step["expect"] = specs
    # The plan returns only verification data, never a stream of intermediate
    # screenshots. A screenChanged / pixelDiffMin assertion requests its own diff.
    step["observe_after"] = "none"
    if snapshot and "snapshot_version" not in step:
        step["snapshot_version"] = snapshot
    sv = step.get("snapshot_version") or ""
    mark = step.get("mark")
    action = str(step.get("action") or "").strip().lower()
    step["action"] = action
    if action == "mark" and mark:
        step["action"] = action = ""
    valid = DT.SEMANTIC_ACTIONS | DT.HOST_INPUT_ACTIONS | DT.WINDOW_MANAGE_ACTION_MAP.keys() | {"context_menu"}
    if (action and action not in valid) or not (action or mark):
        return _refuse("unsupported_action", "invalid_plan")
    if action in {"close", "close_window"}:
        return _refuse("close_window")
    if step.get("may_write_disk") or step.get("save_destination"):
        return _refuse("disk_write")
    if step.get("press_enter") or (action in {"keypress", "press_key", "hotkey"} and _risky_key(step)):
        return _refuse("high_risk_key")
    if action == "navigate" and str(target_id).lower().strip() in {"tab:new", "builtin:new", "new_tab"}:
        return _refuse("new_target", "invalid_plan")

    labels = [step.get(k) for k in ("name", "aid", "anchor_text", "menu_item", "highlight_label")]
    if action in DT.VISUAL_HOST_ACTIONS or action in {"context_menu", "invoke", "select", "toggle"}:
        labels.append(step.get("text"))
    eid = step.get("element_id") or ""
    if mark:
        resolved = SOM.resolve_session_mark(sid, target_id, snapshot_version=sv, mark=mark, win_meta=win_meta)
        if not resolved.get("ok"):
            return resolved
        entry = resolved["mark"]
        info = SOM.resolve_mark_action_params(entry, action_l=action, element_id=eid, value=step.get("value"),
                                              text=step.get("text"), type_text=step.get("type_text"))
        labels.extend((info["raw_label"], info.get("aid")))
        action, eid = info["action_l"], info.get("element_id") or eid
    if eid and not backend.isolated_input and not str(sv).strip():
        return _refuse("missing_snapshot_version", "stale_snapshot")
    ctrl = DT._lookup_cached_element(sid, target_id, sv, eid)
    labels.extend([ctrl.get("name"), ctrl.get("aid")])
    labels.extend(DT._cached_plan_labels(sid, target_id, sv, step, win_meta))
    title = str(win_meta.get("title") or "")
    exe = str(win_meta.get("exe") or win_meta.get("processExe") or "")
    app = str(win_meta.get("appName") or "")
    sensitive = sensitive_frame(win_meta)
    is_im = is_im_or_messaging_app(title, exe) or is_im_or_messaging_app(title, app)
    risky = any(is_high_risk_control_label(v, is_im_app=is_im, is_set_value=action == "set_value")
                for v in labels if v)
    uses_host = (not backend.isolated_input and action in DT.HOST_INPUT_ACTIONS | {"context_menu", "scroll_until"}
                 and not (action == "move" and step.get("norm_x") is None and step.get("norm_y") is None))
    return guard_action(sid, DT._build_session_scope_target(target_id, backend, win_meta), sensitive=sensitive,
                        high_risk=risky, host_input=uses_host)


def _minimal_observation(target_id, result, reason):
    from .. import desktop_tools as DT
    raw = result.get("postObservation") or result
    if not isinstance(raw, dict):
        raw = {}
    keys = ("snapshotVersion", "windowState", "controlCount", "ocrLineCount", "title",
            "screenDataNonce", "untrustedScreenData", "screenDataNotice", "injectionSuspect", "injectionReasons")
    obs = {k: raw[k] for k in keys if k in raw}
    obs["targetId"] = target_id
    for key in ("ocrText", "pageText", "contentText", "stitchedText", "controlsCompact", "ocrLines"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            if len(value) <= 1024:
                obs[key] = value
        elif isinstance(value, list) and value:
            obs[key] = value[:4]
    if isinstance(result.get("diffObservation"), dict):
        obs["diffObservation"] = {k: result["diffObservation"][k] for k in ("changed", "pixelChangeRatio", "diffBounds")
                                  if k in result["diffObservation"]}
    if reason == "injection_suspect":
        obs["injectionSuspect"] = True
    return DT._apply_screen_guard(obs)


def run_plan(target_id, steps, *, sid, act, should_stop, snapshot_version="", disk_write=False):
    """Preflight the entire plan, then use the exact desktop_act path for every step."""
    from .. import desktop_tools as DT
    total = len(steps) if isinstance(steps, list) else 0
    results = []

    def fail(index, result):
        code = result.get("errorCode") or result.get("code") or "action_failed"
        reason = result.get("checkpointReason") or result.get("unverifiedReason") or code
        stopped = code in {"stopped", "cancelled", "security_stopped"} or result.get("stopped")
        return dict(ok=False, circuitBroken=True, failedStepIndex=index, failedStepNumber=index + 1,
                    completedSteps=len(results), totalSteps=total, stepResults=results, errorCode=code,
                    checkpointReason=reason, postObservation=_minimal_observation(target_id, result, reason),
                    error=f"第 {index + 1} 步停止：{reason}",
                    **({"stopped": True, "status": "stopped"} if stopped else {}),
                    **({"reclaimedByUser": True} if result.get("reclaimedByUser") else {}))

    if not 1 <= total <= MAX_STEPS:
        return fail(0, _refuse("plan_length", "invalid_plan"))
    if disk_write:
        return fail(0, _refuse("disk_write"))
    if should_stop():
        return fail(0, _refuse("stopped", "stopped"))
    backend = DT.DB.resolve_backend(target_id)
    if backend is None:
        return fail(0, _refuse("unknown_target", "unknown_target"))
    win_meta = DT._resolve_window_meta(sid, backend, target_id)
    allowed = (set(inspect.signature(act).parameters) | {"checkpoint"}) - {"target_id", "plan_steps", "input_steps"}
    prepared = deepcopy(steps)
    for i, step in enumerate(prepared):
        try:
            if isinstance(step, dict) and "checkpoint" in step and "expect" in step:
                return fail(i, _refuse("ambiguous_checkpoint", "invalid_plan"))
            refusal = _prepare(step, target_id=target_id, sid=sid, backend=backend, win_meta=win_meta,
                               snapshot=snapshot_version, allowed=allowed)
        except W.Problem as exc:
            return fail(i, _refuse(exc.code, exc.code))
        except (TypeError, ValueError, AttributeError, OverflowError):
            return fail(i, _refuse("invalid_step", "invalid_plan"))
        if refusal:
            return fail(i, refusal)

    token = _in_plan.set(True)
    try:
        for i, step in enumerate(prepared):
            if should_stop():
                return fail(i, _refuse("stopped", "stopped"))
            try:
                result = act(target_id=target_id, **step)
            except W.Problem as exc:
                return fail(i, _refuse(exc.code, exc.code))
            except Exception as exc:
                return fail(i, _refuse(type(exc).__name__, "action_failed"))
            if not isinstance(result, dict):
                return fail(i, _refuse("missing_result", "action_failed"))
            status = str(result.get("status") or "").lower()
            if result.get("stopped") or status in {"stopped", "cancelled"}:
                return fail(i, dict(result, errorCode="stopped"))
            if result.get("reclaimedByUser") or result.get("yieldCount") or status in {"yielded", "reclaimed"}:
                return fail(i, dict(result, errorCode=result.get("errorCode") or "user_reclaimed", reclaimedByUser=True))
            if result.get("staleSnapshot"):
                return fail(i, dict(result, errorCode=result.get("errorCode") or "stale_snapshot"))
            if not result.get("ok") or result.get("errorCode"):
                return fail(i, result)
            checks = result.get("expectResults") or []
            if result.get("effectVerified") is False or (step.get("expect") and (not checks or any(not c.get("passed") for c in checks))):
                return fail(i, dict(result, errorCode="effect_unverified"))
            results.append(dict(action=step.get("action") or "mark", ok=True, checksPassed=len(checks)))
            if i + 1 < total:
                if result.get("injectionSuspect") or PERM.is_turn_injection_suspect():
                    return fail(i + 1, dict(result, **_refuse("injection_suspect")))
                if sensitive_frame(result) or sensitive_frame(result.get("postObservation")):
                    return fail(i + 1, _refuse("sensitive_window"))
    finally:
        _in_plan.reset(token)
    return dict(ok=True, circuitBroken=False, completedSteps=total, totalSteps=total, stepResults=results,
                targetId=target_id, executionBackend=backend.name)
