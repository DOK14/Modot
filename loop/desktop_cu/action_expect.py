"""Shared postconditions for single actions and speculative checkpoints."""
from __future__ import annotations

import ctypes
import json
import re
import sys

from .. import desktop_backend as DB
from .visual_grid import _parse_win_hwnd

_SCREEN_TAG_STRIP_RE = re.compile(r"</?screen_data_[A-Za-z0-9_-]+(?:\s+[^>]*)?>", re.IGNORECASE)


def _strip_screen_guard_tags(text: str) -> str:
    return _SCREEN_TAG_STRIP_RE.sub("", str(text or ""))


def _normalize_expect_specs(expect) -> tuple[list[dict], str | None]:
    """将 desktop_act 的 expect 参数规范化为断言字典列表（支持 dict 或 list[dict]）。"""
    if expect is None:
        return [], None
    if isinstance(expect, dict):
        return ([dict(expect)] if expect else []), None
    if isinstance(expect, (list, tuple)):
        specs: list[dict] = []
        for item in expect:
            if not isinstance(item, dict):
                return [], "expect 列表中的每一项必须是对象字典"
            if item:
                specs.append(dict(item))
        return specs, None
    return [], "expect 必须是对象字典或对象字典列表"


def _expect_requirements(specs: list[dict]) -> dict[str, bool]:
    reqs = dict(text=False, window_closed=False, control_changed=False, screen_changed=False)
    for sp in specs:
        if any(k in sp for k in ("textAppears", "text_appears", "textDisappears", "text_disappears")):
            reqs["text"] = True
        if any(k in sp for k in ("windowClosed", "window_closed")):
            reqs["window_closed"] = True
        if any(k in sp for k in ("controlChanged", "control_changed")):
            reqs["control_changed"] = True
        if any(k in sp for k in ("screenChanged", "screen_changed", "pixelDiffMin", "pixel_diff_min")):
            reqs["screen_changed"] = True
    return reqs


def _collect_plain_corpus(obs: dict | None, res: dict | None = None) -> str:
    """从原始或已包裹的观测/动作结果提取纯文本语料，用于 textAppears/textDisappears 校验。"""
    chunks: list[str] = []

    def _add(val) -> None:
        if isinstance(val, str) and val:
            chunks.append(_strip_screen_guard_tags(val))

    for src in (obs, res):
        if not isinstance(src, dict):
            continue
        for key in ("title", "contentText", "pageText", "ocrText", "text", "stitchedText", "controlsCompact"):
            v = src.get(key)
            if isinstance(v, str):
                _add(v)
            elif isinstance(v, list):
                for item in v:
                    _add(item)
        for key in ("ocrLines",):
            seq = src.get(key)
            if isinstance(seq, list):
                for entry in seq:
                    if isinstance(entry, dict):
                        _add(entry.get("text"))
                    elif isinstance(entry, str):
                        _add(entry)
        for key in ("controls", "elements"):
            seq = src.get(key)
            if isinstance(seq, list):
                for entry in seq:
                    if isinstance(entry, dict):
                        _add(entry.get("name"))
                        _add(entry.get("value"))
                        _add(entry.get("text"))
                    elif isinstance(entry, str):
                        _add(entry)
    return "\n".join(chunks)


def _find_control_in_obs(obs: dict | None, *, element_id: str = "", aid: str = "", name: str = "") -> dict | None:
    if not isinstance(obs, dict):
        return None
    for key in ("controls", "elements"):
        seq = obs.get(key)
        if not isinstance(seq, list):
            continue
        for entry in seq:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get("elementId") or entry.get("id") or "")
            if element_id and eid == element_id:
                return entry
            if not element_id and aid and str(entry.get("aid") or "") == aid:
                return entry
            if not element_id and not aid and name and str(entry.get("name") or "") == name:
                return entry
    return None


def _control_tree_fingerprint(obs: dict | None) -> str:
    if not isinstance(obs, dict):
        return ""
    if isinstance(obs.get("controls"), list):
        norm = [
            (
                str(c.get("elementId") or ""),
                str(c.get("role") or ""),
                str(c.get("name") or ""),
                str(c.get("value") or ""),
                c.get("enabled"),
                c.get("toggleState"),
                c.get("expandCollapseState"),
                c.get("isSelected"),
            )
            for c in obs["controls"]
            if isinstance(c, dict)
        ]
        return json.dumps(norm, ensure_ascii=False)
    if obs.get("controlsCompact"):
        return str(obs["controlsCompact"])
    return ""


def _evaluate_expect_assertions(
    expect_specs: list[dict],
    *,
    res: dict,
    backend,
    target_id: str,
    element_id: str = "",
    aid: str = "",
    name: str = "",
    pre_ctrl_obs: dict | None = None,
    post_obs_raw: dict | None = None,
    scan_observation=None,
    should_stop=None,
) -> tuple[bool, list[dict], list[str], dict | None]:
    """统一评估 `desktop_act(expect=...)` 全部 5 类后置断言，返回 `(passed, checks, failed_reasons, fetched_post_obs)`。"""
    reqs = _expect_requirements(expect_specs)
    fetched_obs = post_obs_raw

    def _ensure_post_obs(*, want_ocr: bool = False) -> dict | None:
        nonlocal fetched_obs
        if fetched_obs is not None:
            return fetched_obs
        if backend is None or not hasattr(backend, "observe") or getattr(type(backend), "observe", None) is DB.DesktopBackend.observe:
            return None
        eff_ocr = "always" if (want_ocr or reqs["text"]) else "auto"
        obs_kw = dict(
            capture="none",
            ocr=eff_ocr,
            max_nodes=120,
            fresh=True,
            should_stop=should_stop,
        )
        try:
            try:
                obs_try = backend.observe(target_id, **obs_kw)
            except TypeError:
                obs_kw.pop("fresh", None)
                obs_try = backend.observe(target_id, **obs_kw)
            if isinstance(obs_try, dict):
                fetched_obs = obs_try
                if scan_observation is not None:
                    scan_observation(obs_try)
                return fetched_obs
        except Exception:
            pass
        return None

    def _probe_window_closed() -> bool | None:
        if res.get("closed") is True or res.get("windowState") == "closed" or res.get("errorCode") == "window_closed":
            return True
        if isinstance(res.get("stateAfter"), dict) and res["stateAfter"].get("windowExists") is False:
            return True
        if backend is not None and hasattr(backend, "get_window_rect"):
            try:
                try:
                    rc = backend.get_window_rect(target_id, should_stop=should_stop)
                except TypeError:
                    rc = backend.get_window_rect(target_id)
                if isinstance(rc, dict):
                    if rc.get("errorCode") in {"window_closed", "unknown_target", "tab_not_found"}:
                        return True
                    if rc.get("ok") is True:
                        return False
            except Exception:
                pass
        if str(target_id or "").lower().startswith("win:") and isinstance(backend, DB.HostDesktopBackend) and sys.platform == "win32":
            hwnd_v = _parse_win_hwnd(target_id)
            if hwnd_v is not None:
                try:
                    import ctypes.wintypes as _wt
                    return not bool(ctypes.windll.user32.IsWindow(_wt.HWND(int(hwnd_v))))
                except Exception:
                    pass
        obs_c = _ensure_post_obs(want_ocr=False)
        if isinstance(obs_c, dict):
            if obs_c.get("errorCode") in {"window_closed", "unknown_target", "tab_not_found"} or obs_c.get("windowState") == "closed":
                return True
            if obs_c.get("ok") is True:
                return False
        return None

    checks: list[dict] = []
    failed_reasons: list[str] = []

    def _as_str_list(v) -> list[str]:
        if isinstance(v, str):
            return [v] if v else []
        if isinstance(v, (list, tuple)):
            return [str(x) for x in v if x is not None and str(x) != ""]
        return []

    corpus_cache: str | None = None

    def _get_corpus() -> str:
        nonlocal corpus_cache
        if corpus_cache is not None:
            return corpus_cache
        obs_t = _ensure_post_obs(want_ocr=True)
        corpus_cache = _collect_plain_corpus(obs_t if obs_t and obs_t.get("ok") else None, res)
        return corpus_cache

    for sp in expect_specs:
        case_ins = bool(sp.get("caseInsensitive") or sp.get("case_insensitive"))

        # 1. textAppears / text_appears
        for key in ("textAppears", "text_appears"):
            if key in sp:
                needles = _as_str_list(sp[key])
                corpus = _get_corpus()
                cmp_corpus = corpus.lower() if case_ins else corpus
                missing = [n for n in needles if (n.lower() if case_ins else n) not in cmp_corpus]
                ok_c = len(missing) == 0 and len(needles) > 0
                if not needles:
                    ok_c = True
                checks.append(dict(kind="textAppears", expected=needles, passed=ok_c, missing=missing))
                if not ok_c:
                    failed_reasons.append(f"text_not_appeared:{','.join(missing[:4])}")

        # 2. textDisappears / text_disappears
        for key in ("textDisappears", "text_disappears"):
            if key in sp:
                needles = _as_str_list(sp[key])
                corpus = _get_corpus()
                cmp_corpus = corpus.lower() if case_ins else corpus
                still = [n for n in needles if (n.lower() if case_ins else n) in cmp_corpus]
                observed = bool(fetched_obs and fetched_obs.get("ok") and not fetched_obs.get("ocrError"))
                ok_c = observed and not still
                checks.append(dict(kind="textDisappears", expected=needles, passed=ok_c, stillPresent=still))
                if not ok_c:
                    failed_reasons.append(f"text_still_present:{','.join(still[:4])}" if observed else "text_observation_unavailable")

        # 3. windowClosed / window_closed
        for key in ("windowClosed", "window_closed"):
            if key in sp:
                want_closed = bool(sp[key])
                is_closed = _probe_window_closed()
                ok_c = (is_closed == want_closed)
                checks.append(dict(kind="windowClosed", expected=want_closed, actual=is_closed, passed=ok_c))
                if not ok_c:
                    failed_reasons.append("window_not_closed" if want_closed else "window_unexpectedly_closed")

        # 4. controlChanged / control_changed
        for key in ("controlChanged", "control_changed"):
            if key in sp:
                spec_val = sp[key]
                if isinstance(spec_val, bool):
                    want_changed = spec_val
                    actual_changed: bool | None = None
                    if isinstance(res.get("stateChanged"), bool):
                        actual_changed = bool(res["stateChanged"])
                    if actual_changed is None or (want_changed and not actual_changed and pre_ctrl_obs is not None):
                        obs_post = _ensure_post_obs(want_ocr=False)
                        if pre_ctrl_obs is not None and obs_post and obs_post.get("ok"):
                            if element_id or aid or name:
                                c_pre = _find_control_in_obs(pre_ctrl_obs, element_id=element_id, aid=aid, name=name)
                                c_post = _find_control_in_obs(obs_post, element_id=element_id, aid=aid, name=name)
                                if c_pre is not None or c_post is not None:
                                    actual_changed = (c_pre != c_post)
                            else:
                                actual_changed = (_control_tree_fingerprint(pre_ctrl_obs) != _control_tree_fingerprint(obs_post))
                    ok_c = (actual_changed == want_changed)
                    checks.append(dict(kind="controlChanged", expected=want_changed, actual=actual_changed, passed=ok_c))
                    if not ok_c:
                        failed_reasons.append("control_unchanged" if want_changed else "control_unexpectedly_changed")
                elif isinstance(spec_val, dict):
                    want_el = str(spec_val.get("elementId") or spec_val.get("element_id") or element_id or "")
                    want_prop = str(spec_val.get("property") or "").strip()
                    has_want_val = "value" in spec_val
                    want_val = spec_val.get("value")

                    state_before = res.get("stateBefore") if isinstance(res.get("stateBefore"), dict) else {}
                    state_after = res.get("stateAfter") if isinstance(res.get("stateAfter"), dict) else {}
                    use_uia_states = bool(state_after and (not want_el or want_el == element_id))

                    obs_post = None
                    c_pre = None
                    c_post = None
                    if not use_uia_states or (want_prop and want_prop not in state_after):
                        obs_post = _ensure_post_obs(want_ocr=False)
                        if obs_post and obs_post.get("ok"):
                            c_post = _find_control_in_obs(obs_post, element_id=want_el, aid=aid, name=name)
                        if pre_ctrl_obs is not None and obs_post and obs_post.get("ok"):
                            c_pre = _find_control_in_obs(pre_ctrl_obs, element_id=want_el, aid=aid, name=name)

                    if want_prop:
                        before_v = state_before.get(want_prop) if (use_uia_states and want_prop in state_before) else (c_pre.get(want_prop) if isinstance(c_pre, dict) else None)
                        after_v = state_after.get(want_prop) if (use_uia_states and want_prop in state_after) else (c_post.get(want_prop) if isinstance(c_post, dict) else None)
                        if has_want_val:
                            available = (use_uia_states and want_prop in state_after) or want_prop in (c_post or {})
                            ok_c = bool(available and after_v == want_val)
                            reason_fail = f"control_property_mismatch:{want_prop}"
                        else:
                            ok_c = (after_v is not None and after_v != before_v)
                            reason_fail = f"control_property_unchanged:{want_prop}"
                        checks.append(dict(kind="controlChanged", elementId=want_el, property=want_prop, before=before_v, after=after_v, passed=ok_c))
                        if not ok_c:
                            failed_reasons.append(reason_fail)
                    elif has_want_val:
                        after_v = state_after.get("value") if (use_uia_states and "value" in state_after) else (c_post.get("value") if isinstance(c_post, dict) else None)
                        available = (use_uia_states and "value" in state_after) or "value" in (c_post or {})
                        ok_c = bool(available and after_v == want_val)
                        checks.append(dict(kind="controlChanged", elementId=want_el, expectedValue=want_val, actualValue=after_v, passed=ok_c))
                        if not ok_c:
                            failed_reasons.append("control_value_mismatch")
                    else:
                        if use_uia_states and isinstance(res.get("stateChanged"), bool):
                            changed_flag = bool(res["stateChanged"])
                        elif c_pre is not None or c_post is not None:
                            changed_flag = (c_pre != c_post)
                        elif not want_el and pre_ctrl_obs is not None and obs_post and obs_post.get("ok"):
                            changed_flag = (_control_tree_fingerprint(pre_ctrl_obs) != _control_tree_fingerprint(obs_post))
                        else:
                            changed_flag = False
                        ok_c = bool(changed_flag)
                        checks.append(dict(kind="controlChanged", elementId=want_el, actual=changed_flag, passed=ok_c))
                        if not ok_c:
                            failed_reasons.append(f"control_unchanged:{want_el or 'target'}")

        # 5. screenChanged / screen_changed
        for key in ("screenChanged", "screen_changed"):
            if key in sp:
                want_sc = bool(sp[key])
                diff_obs = res.get("diffObservation")
                actual_sc: bool | None = None
                if isinstance(diff_obs, dict) and "changed" in diff_obs:
                    actual_sc = bool(diff_obs["changed"])
                elif isinstance(res.get("screenChanged"), bool):
                    actual_sc = bool(res["screenChanged"])
                if actual_sc is None:
                    ok_c = False
                    checks.append(dict(kind="screenChanged", expected=want_sc, actual=None, passed=ok_c))
                    if not ok_c:
                        failed_reasons.append("screen_diff_unavailable")
                else:
                    ok_c = (actual_sc == want_sc)
                    checks.append(dict(kind="screenChanged", expected=want_sc, actual=actual_sc, passed=ok_c))
                    if not ok_c:
                        failed_reasons.append("screen_unchanged" if want_sc else "screen_unexpectedly_changed")

        for key in ("pixelDiffMin", "pixel_diff_min"):
            if key in sp:
                ratio = (res.get("diffObservation") or {}).get("pixelChangeRatio")
                floor = sp[key]
                ok_c = isinstance(ratio, (int, float)) and isinstance(floor, (int, float)) and 0 <= floor <= ratio <= 1
                checks.append(dict(kind="pixelDiffMin", expected=floor, actual=ratio, passed=ok_c))
                if not ok_c:
                    failed_reasons.append("screen_diff_unavailable" if ratio is None else "pixel_diff_below_minimum")

    return (len(failed_reasons) == 0), checks, failed_reasons, fetched_obs
