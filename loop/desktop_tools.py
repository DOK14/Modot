#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot 桌面与内置浏览器 5 工具协议——把模型决策、双线权限、1A 沙箱、视觉留证、滚动剪枝与后台唤醒统一收口。

设计原则（面向 90% Windows 家庭版用户与开源研究场景）：
    1. 不设多余开关，不做保姆式黑名单：默认引导 UIA/AXTree 省 Token，但完全开放单窗抓图与坐标键鼠原语，
       让纯视觉模型（如视觉 LLaMA）和通用推理模型都能顺畅跑真实 Computer Use。
    2. 键鼠双线分流：
       - 自带独立键鼠的通道（内置浏览器 CDP / 未来隔离桌面后端）：直接干活，不额外向用户借鼠标；
       - 占用主桌面真实键鼠（SendInput）：由 Modot 自己向用户申请权限（支持单次或本会话持续允许），
         并保留物理动鼠标 / Esc 毫秒级刹车。
    3. 沙箱草稿 1A 边界：沿用现有 3 档权限 + 独立 `sandboxDraft` 开关；外部应用写测试目录正常放行并如实告知
       不可回滚，原位覆盖原项目文件前先弹一次人工确认。
    4. 历史滚动剪枝：发送模型请求前只保留最新 1 份 UIA 控件树与最近 2 张桌面单窗截图，省 60%~75% 累计 Token，
       且绝不修改落盘历史与证据留痕。
"""
from __future__ import annotations

import base64
from copy import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

from . import desktop_backend as DB
from . import desktop_coop as COOP
from . import desktop_cursor as CURSOR
from . import permissions as PERM
from . import projects as PROJ
from . import workbench as W
from .filelock import FileLock, atomic_json, read_text
from .tools import Tool, current_call, current_stop


RAW_INPUT_ACTIONS = frozenset({
    "move", "click", "click_at", "double_click", "right_click",
    "drag", "scroll_at", "type_text", "keypress", "wait_ms",
})
VISUAL_HOST_ACTIONS = frozenset({
    "click_text", "double_click_text", "right_click_text", "scroll_read",
})
HOST_INPUT_ACTIONS = RAW_INPUT_ACTIONS | VISUAL_HOST_ACTIONS
SEMANTIC_ACTIONS = frozenset({
    "invoke", "select", "set_value", "toggle", "expand", "collapse", "scroll", "navigate",
})
DESKTOP_TOOL_NAMES = frozenset({
    "desktop_list_targets", "desktop_open_page", "desktop_observe", "desktop_act",
    "desktop_wait", "desktop_request_input",
})

# 硬底线敏感窗口标题/进程特征（凭据管理器、密码库、私钥/钱包、隐私窗口），避免空查询暴露或 auto 档自动放行
_SENSITIVE_WINDOW_HINTS = (
    "credential manager", "凭据管理器", "1password", "bitwarden",
    "keepass", "lastpass", "windows 安全中心", "user account control",
    "keychain", "authenticator", "密码管理", "密码库", "metamask",
    "ledger live", "trezor", "inprivate", "incognito", "无痕浏览", "隐私浏览",
)

_REDACTED_SENSITIVE_TITLE = "[已隐藏敏感窗口标题]"


def _is_sensitive_window(title: str, app_name: str = "") -> bool:
    blob = f"{title or ''} {app_name or ''}".lower()
    return any(hint in blob for hint in _SENSITIVE_WINDOW_HINTS)


def _trim_empty_query_targets(targets: list[dict], query: str = "") -> tuple[list[dict], bool]:
    """当 `desktop_list_targets(query="")` 无关键字枚举时，收敛后台/最小化宿主机窗口的隐私暴露面。

    - 始终保留前景窗口、显式 `query` 匹配结果与内置浏览器标签页的完整信息；
    - 空查询时，移除后台/最小化宿主机窗口的本机完整路径 `processExe` 与 `pid`（保留 `appName` 与 `targetId`），
      并对命中的敏感窗口脱敏标题，对超长后台标题做截断，避免一次性把用户本机全盘隐私送进云端上下文。
    """
    has_query = bool(str(query or "").strip())
    out: list[dict] = []
    trimmed = False
    for raw in targets or []:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        title = str(item.get("title") or "")
        app_name = str(item.get("appName") or "")
        is_sensitive = _is_sensitive_window(title, app_name)
        if is_sensitive:
            item["sensitiveWindow"] = True
        if has_query or item.get("backend") not in {"host_desktop", "mac_host_desktop"}:
            out.append(item)
            continue
        if is_sensitive:
            item["title"] = _REDACTED_SENSITIVE_TITLE
            item["sensitiveRedacted"] = True
            item.pop("processExe", None)
            item.pop("pid", None)
            item.pop("ambiguityGroup", None)
            trimmed = True
        elif item.get("state") in {"visible_background", "minimized"}:
            item.pop("processExe", None)
            item.pop("pid", None)
            if len(title) > 60:
                item["title"] = title[:57].rstrip() + "..."
                item["titleTrimmed"] = True
            trimmed = True
        out.append(item)
    return out, trimmed


def _path_inside_project(session_id: str, dest_path: str, fallback_root: Path | None = None) -> bool:
    """判断外部保存目标路径是否落在当前会话关联的真实项目目录内。"""
    if not dest_path or not dest_path.strip():
        return True  # 未显式指明目标路径时保守视作可能原位保存
    try:
        dest = Path(dest_path).expanduser().resolve()
    except OSError:
        return True
    roots: list[str] = []
    try:
        scope = PROJ.scope(session_id)
        for res in scope.get("resources") or []:
            if res.get("kind") == "code" and res.get("path"):
                roots.append(str(res["path"]))
    except Exception:
        pass
    try:
        thread = W.registry()["threads"].get(session_id) or {}
        wr = thread.get("workResource")
        if isinstance(wr, dict) and wr.get("path"):
            roots.append(str(wr["path"]))
        for res in (thread.get("resourceSnapshot") or {}).get("resources") or []:
            if isinstance(res, dict) and res.get("kind") == "code" and res.get("path"):
                roots.append(str(res["path"]))
    except Exception:
        pass
    if fallback_root is not None:
        roots.append(str(fallback_root))
    for raw_root in roots:
        try:
            root = Path(raw_root).resolve()
            if dest == root or dest.is_relative_to(root):
                return True
        except OSError:
            continue
    return False


def _enforce_sandbox_1a(session_id: str, target_id: str, save_destination: str | None, tool_name: str,
                        fallback_root: Path | None = None) -> str | None:
    """落实已拍板的沙箱草稿 1A 规则：返回需附带给模型和用户的磁盘边界提示，或在原位覆写时请求人工确认。"""
    prof = PERM.profile(session_id)
    if not prof.get("sandboxDraft"):
        return None
    if save_destination and not _path_inside_project(session_id, save_destination, fallback_root=fallback_root):
        return (
            f"外部应用将写入独立测试路径「{save_destination}」（不覆盖原项目文件；"
            "注意：外部进程不受沙箱草稿保护，该写入不可由 Modot 回滚）。"
        )
    # 开启沙箱草稿但准备在外部窗口原位保存/覆盖项目原件 -> 必须人工二选一确认，绝不静默穿透沙箱
    PERM.authorize(
        dict(
            kind="desktop-inplace-save",
            tool=tool_name,
            target=target_id,
            destination=save_destination or "(原窗口当前文件)",
            note="已开启「沙箱草稿」，但外部桌面应用无法写入 Modot 草稿层；继续执行将直接改写真实磁盘原件且不可回滚。建议改为另存到独立测试目录，或明确确认直改原件。",
        ),
        human_only=True,
    )
    return "用户已明确知晓并确认由外部应用直写原件（外部保存不可由沙箱草稿回滚）。"


def _maybe_transcribe_for_text_model(session, result: dict, stop_fn) -> None:
    """当主模型不支持直接看图且用户配置了视觉副核心时，补充文字视觉转述并保留原图 SHA-256 证据。"""
    image = result.get("image")
    if not isinstance(image, dict) or not image.get("data_url"):
        return
    if session is None:
        return
    ec = getattr(session, "executor_core", None)
    if not getattr(ec, "vision_available", False):
        return
    # 若当前主模型本身支持看图，原图直接进入 model_message，无需额外调视觉副核心
    provider = getattr(session, "provider", None)
    if provider is not None and getattr(provider, "supports_vision", True):
        return
    try:
        from . import context_inspection, task_core_models
        from .provider import Msg

        child = task_core_models.provider_for_child(session.dir.name, role="vision")
        prompt = (
            "你是 Modot 视觉副核心，帮无视觉主模型读取窗口截图。"
            "请简明列出画面中的关键界面状态、报错提示、弹窗文字，以及无法从 UIA 读到的图标或画布元素的大致相对坐标。"
        )
        msgs = [
            Msg("system", prompt),
            Msg("user", [
                {"type": "text", "text": f"目标：{result.get('title') or result.get('targetId')}（尺寸 {image.get('width')}x{image.get('height')}）"},
                {"type": "image_url", "image_url": {"url": image["data_url"]}},
            ]),
        ]
        with context_inspection.request_owner(session, "vision"):
            reply = child.chat(msgs, [], should_stop=stop_fn)
        if reply and getattr(reply, "text", None):
            result["visionSummary"] = reply.text.strip()[:2000]
            result["visionTranscribedBy"] = getattr(child, "model", "vision")
    except Exception:
        # 视觉副核心不可用时不阻断主流程，原图证据依然保留
        pass


# ─────────────────────────── 历史滚动剪枝（投影级，不改原档） ───────────────────────────

def prune_request_messages(messages: list, *, keep_uia: int = 1, keep_images: int = 2, origins: dict | None = None) -> list:
    """发送给模型前对历史桌面观测做无损滚动剪枝，控制累计 Token（不修改会话落盘历史与证据）。

    规则：
        - 只保留最近 `keep_uia` 份 `desktop_observe` 工具结果里的完整 `controls` 列表，
          更早的 `desktop_observe` 折叠为 ~60 token 的精简事实摘要（保留 targetId/snapshotVersion/controlCount）。
        - 只保留最近 `keep_images` 张来源为 `desktop-capture` 的桌面截图消息，
          更早的桌面截图从发包视图剔除（绝不触碰用户上传图片、项目 `read_image` 图片）。
    """
    if not messages:
        return messages

    observe_indices: list[tuple[int, dict]] = []
    desktop_img_indices: list[int] = []

    for idx, msg in enumerate(messages):
        if getattr(msg, "role", "") == "tool" and isinstance(getattr(msg, "content", None), str):
            raw = msg.content
            if '"desktopObserve"' in raw and '"controls"' in raw:
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("desktopObserve") and isinstance(parsed.get("controls"), list):
                    observe_indices.append((idx, parsed))
        marker = getattr(msg, "image_action", None)
        if isinstance(marker, dict):
            src = marker.get("source")
            if isinstance(src, dict) and src.get("kind") == "desktop-capture":
                desktop_img_indices.append(idx)

    fold_obs = {idx: data for idx, data in observe_indices[:-max(0, keep_uia)]} if keep_uia > 0 else dict(observe_indices)
    drop_imgs = set(desktop_img_indices[:-max(0, keep_images)]) if keep_images > 0 else set(desktop_img_indices)

    if not fold_obs and not drop_imgs:
        return messages

    projected = []
    for idx, msg in enumerate(messages):
        if idx in drop_imgs:
            continue
        if idx in fold_obs:
            data = fold_obs[idx]
            stub = dict(
                ok=bool(data.get("ok", True)),
                desktopObserve=True,
                pruned=True,
                targetId=data.get("targetId"),
                snapshotVersion=data.get("snapshotVersion"),
                title=data.get("title"),
                url=data.get("url"),
                windowState=data.get("windowState"),
                controlCount=data.get("controlCount", len(data.get("controls") or [])),
                **({"ocrLineCount": data.get("ocrLineCount", len(data.get("ocrLines") or []))} if data.get("ocrLines") else {}),
                **({"pageTextPruned": True, "pageTextLength": data.get("pageTextLength") or len(str(data.get("pageText") or ""))} if data.get("pageText") else {}),
                **({"contentTextPruned": True, "contentTextLength": data.get("contentTextLength") or len(str(data.get("contentText") or ""))} if data.get("contentText") else {}),
                summary=f"历史观测（{data.get('snapshotVersion')}，{data.get('controlCount', 0)} 个控件）及旧正文/OCR 已自动折叠以节省上下文；最新状态请看最近一次观测。",
            )
            if "_harnessEvidence" in data:
                stub["_harnessEvidence"] = data["_harnessEvidence"]
            cloned = copy(msg)
            cloned.content = json.dumps(stub, ensure_ascii=False)
            if origins is not None:
                origins[id(cloned)] = origins.get(id(msg), msg)
            projected.append(cloned)
        else:
            projected.append(msg)
    return projected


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
    from . import operations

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
    from . import paths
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
            from . import operations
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
    from . import paths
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


def event_meta(tool_name: str, args: dict | None, result: dict | None) -> dict | None:
    """为前端聊天时间线与悬浮 Dock 提取轻量、脱敏的桌面操作结构化元数据（不含 base64 截图本体）。"""
    if not isinstance(tool_name, str) or not tool_name.startswith("desktop_"):
        return None
    a = args if isinstance(args, dict) else {}
    r = result if isinstance(result, dict) else {}
    meta: dict = dict(tool=tool_name)
    target_id = r.get("targetId") or a.get("target_id")
    if isinstance(target_id, str) and target_id:
        meta["targetId"] = target_id
    for key in (
        "title", "app", "url", "windowState", "executionBackend", "isolatedInput",
        "inputOccupied", "focusStolenByApp", "reclaimedByUser", "status",
        "errorCode", "operationId", "until", "mode", "reason", "resumeHint",
        "highlightLabel", "diskBoundaryNotice", "sensitiveWindowWarning",
        "visionTranscribedBy", "snapshotVersion", "elevatedReady", "background",
        "loadFailed", "documentFound", "builtinBrowserStatus", "builtinBrowserError",
        "focusVisual",
    ):
        val = r.get(key)
        if val is not None and val != "":
            meta[key] = val
    if "background" not in meta and r.get("background") is False:
        meta["background"] = False
    if tool_name == "desktop_list_targets":
        targets = r.get("targets") if isinstance(r.get("targets"), list) else []
        meta["targetCount"] = int(r.get("targetCount") or len(targets))
        if isinstance(r.get("backends"), list):
            meta["backends"] = r["backends"][:8]
        # 仅在模型按明确关键词检索特定目标（query 非空）且命中多个同名窗口时才暴露消歧候选；
        # 空 query 的全局只读盘点由模型自行筛选，避免因本机常驻多开窗口（如双 Modot/浏览器）误弹交互选择卡。
        query = str(a.get("query") or "").strip() if isinstance(a, dict) else ""
        ambiguous = [t for t in targets if isinstance(t, dict) and t.get("ambiguityGroup")] if query else []
        if len(ambiguous) > 1:
            meta["ambiguousTargets"] = [
                {
                    "targetId": t.get("targetId"),
                    "title": t.get("title"),
                    "app": t.get("appName") or t.get("app"),
                    "pid": t.get("pid"),
                    "url": t.get("url"),
                    "backend": t.get("backend"),
                    "isolatedInput": bool(t.get("isolatedInput")),
                    "unsaved": bool(t.get("hasUnsavedHint") or t.get("unsaved")),
                    "windowState": t.get("state") or t.get("windowState"),
                    "elevated": bool(t.get("elevated")),
                    "ambiguityGroup": t.get("ambiguityGroup"),
                }
                for t in ambiguous[:12]
            ]
    elif tool_name == "desktop_observe":
        meta["captureMode"] = str(r.get("captureMode") or a.get("capture") or "none")
        meta["controlCount"] = int(r.get("controlCount") or len(r.get("controls") or []))
        img = r.get("image")
        if isinstance(img, dict) and (img.get("data_url") or img.get("width")):
            meta["imageSent"] = True
            if img.get("width"):
                meta["imageWidth"] = int(img["width"])
            if img.get("height"):
                meta["imageHeight"] = int(img["height"])
        else:
            meta["imageSent"] = False
    elif tool_name == "desktop_open_page":
        if a.get("url") and not meta.get("url"):
            meta["url"] = str(a["url"])[:300]
    elif tool_name == "desktop_act":
        # 回读结论与模型给出的动作说明分开，聊天卡不需要拿到输入框原文。
        if isinstance(r.get("valueMatched"), bool):
            meta["valueMatched"] = r["valueMatched"]
        if a.get("action"):
            meta["action"] = str(a["action"])
        elif isinstance(a.get("input_steps"), list) and a["input_steps"]:
            meta["action"] = f"input_steps({len(a['input_steps'])})"
        if a.get("highlight_label") and not meta.get("highlightLabel"):
            meta["highlightLabel"] = str(a["highlight_label"])[:160]
        if a.get("may_write_disk"):
            meta["mayWriteDisk"] = True
        if a.get("save_destination"):
            meta["saveDestination"] = str(a["save_destination"])[:240]
    elif tool_name in {"desktop_wait", "desktop_request_input"}:
        if a.get("watch_path") and not meta.get("watchPath"):
            meta["watchPath"] = str(a["watch_path"])[:240]
        elif r.get("watchPath"):
            meta["watchPath"] = str(r["watchPath"])[:240]
        if a.get("reason") and not meta.get("reason"):
            meta["reason"] = str(a["reason"])[:240]
        if a.get("resume_hint") and not meta.get("resumeHint"):
            meta["resumeHint"] = str(a["resume_hint"])[:240]
        facts = r.get("observedFacts")
        if isinstance(facts, dict) and facts:
            compact = {
                k: facts[k]
                for k in ("resumedBy", "note", "fileExists", "path", "sizeBytes", "windowClosed", "controlChanged")
                if k in facts and facts[k] is not None
            }
            if compact:
                meta["observedFacts"] = compact
    return meta


def route(method: str, parts: list[str], query: dict | None = None, body: dict | None = None, *, server=None):
    """挂载到 `/api/v2/desktop/...` 的 HTTP 路由（支持前端一键交回控制权、手动停止与查询等待态）。"""
    q = query if isinstance(query, dict) else {}
    b = body if isinstance(body, dict) else {}
    if parts == ["resume"] and method == "POST":
        sid = b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            raise W.Problem("invalid_arguments", "缺少 conversationId")
        return 200, resume_wait(sid.strip(), b.get("operationId"), str(b.get("note") or ""), server=server)
    if parts == ["stop"] and method == "POST":
        sid = b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            raise W.Problem("invalid_arguments", "缺少 conversationId")
        return 200, stop_wait(sid.strip(), b.get("operationId"), str(b.get("note") or ""))
    if parts == ["waits"] and method == "GET":
        q_sid = (q.get("conversationId") or [""])[0] if isinstance(q.get("conversationId"), list) else q.get("conversationId")
        sid = q_sid or b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            return 200, dict(ok=True, waits=[], focus=None)
        from . import paths
        sdir = paths.data_root() / "runs" / sid.strip()
        wdir = _wait_dir(sdir)
        rows = []
        if wdir.is_dir():
            for p in sorted(wdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                try:
                    rows.append(json.loads(read_text(p)))
                except (OSError, ValueError):
                    pass
        focus_state = _merge_coop_focus(sdir, _load_focus(sdir))
        # 超过 45 秒未更新的焦点态自动视为已过期（轮次结束或停止时会通过 clear_focus 立即清空）
        if focus_state and focus_state.get("active") and (time.time() - float(focus_state.get("updatedAt") or 0)) > 45.0:
            focus_state = dict(focus_state, active=False, stage="cleared", overlayVisibility="cleared")
        return 200, dict(ok=True, waits=rows, focus=focus_state)
    if parts == ["preview"] and method == "GET":
        q_sid = (q.get("conversationId") or [""])[0] if isinstance(q.get("conversationId"), list) else q.get("conversationId")
        sid = q_sid or b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            return 404, dict(ok=False, error="缺少 conversationId")
        from . import paths
        sdir = paths.data_root() / "runs" / sid.strip()
        loaded = _read_focus_preview(sdir)
        if loaded is None:
            return 404, dict(ok=False, error="当前没有可用的桌面局部预览画面")
        raw, mime = loaded
        return 200, dict(
            ok=True,
            mime=mime,
            version=hashlib.sha1(raw).hexdigest()[:12],
            dataUrl=f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
        )
    if parts == ["permissions"] and method == "GET":
        if sys.platform == "darwin":
            return 200, DB.mac_host_backend().permissions()
        return 200, dict(
            ok=True,
            platform=sys.platform,
            permissions=dict(accessibility=True, screenRecording=True),
            capabilities=dict(
                canListWindows=True,
                canObserveControls=True,
                canBackgroundControl=True,
                canCaptureAndOcr=True,
                canLiveMonitor=True,
            ),
        )
    if parts == ["request-permission"] and method == "POST":
        if sys.platform == "darwin":
            return 200, DB.mac_host_backend().request_permission(
                str(b.get("kind") or "accessibility"),
                open_settings=bool(b.get("openSettings", False)),
            )
        return 200, dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持弹窗请求系统隐私权限")
    if parts == ["open-permission-settings"] and method == "POST":
        if sys.platform == "darwin":
            return 200, DB.mac_host_backend().open_permission_settings(str(b.get("kind") or "accessibility"))
        return 200, dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持跳转系统隐私设置")
    if parts == ["monitor-frame"] and method == "GET":
        q_sid = (q.get("conversationId") or [""])[0] if isinstance(q.get("conversationId"), list) else q.get("conversationId")
        q_live = (q.get("live") or ["1"])[0] if isinstance(q.get("live"), list) else q.get("live")
        sid = q_sid or b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            return 404, dict(ok=False, error="缺少 conversationId")
        from . import paths
        sdir = paths.data_root() / "runs" / sid.strip()
        focus_state = _merge_coop_focus(sdir, _load_focus(sdir)) or {}
        target_id = str(focus_state.get("targetId") or "")
        live = str(q_live or "1") not in {"0", "false", "False"}
        if live and target_id.startswith(("win:", "mac:")) and focus_state.get("active") and focus_state.get("stage") != "cleared":
            now = time.monotonic()
            cached = None
            stale_cached = None
            cache_ttl = 0.45 if target_id.startswith("mac:") else 0.14
            with _MONITOR_FRAME_LOCK:
                entry = _MONITOR_FRAME_CACHE.get(target_id)
                if entry:
                    stale_cached = entry[1]
                    if (now - entry[0]) < cache_ttl:
                        cached = entry[1]
            if cached is None:
                monitor_backend = DB.resolve_backend(target_id) or DB.host_backend()
                frame = monitor_backend.capture_monitor_frame(target_id, max_width=784) if hasattr(monitor_backend, "capture_monitor_frame") else dict(ok=False)
                if frame.get("ok"):
                    with _MONITOR_FRAME_LOCK:
                        _MONITOR_FRAME_CACHE[target_id] = (now, frame)
                        if len(_MONITOR_FRAME_CACHE) > 8:
                            _MONITOR_FRAME_CACHE.pop(next(iter(_MONITOR_FRAME_CACHE)), None)
                    cached = frame
                elif (frame.get("busy") or frame.get("errorCode") == "capture_blank_frame") and stale_cached and stale_cached.get("ok"):
                    cached = stale_cached
            if cached and cached.get("ok"):
                live_focus = dict(focus_state)
                if cached.get("windowBounds"):
                    live_focus["targetBounds"] = cached["windowBounds"]
                if cached.get("windowState"):
                    live_focus["windowState"] = cached["windowState"]
                    if cached["windowState"] == "visible_background":
                        live_focus["overlayVisibility"] = "occluded"
                    elif cached["windowState"] == "visible":
                        live_focus["overlayVisibility"] = "visible"
                    elif cached["windowState"] == "minimized":
                        live_focus["overlayVisibility"] = "minimized"
                if cached.get("title"):
                    live_focus["title"] = str(cached["title"])[:140]
                # 将最新实时帧低频落盘为回退预览，保证 hasPreview / previewVersion 与抽屉预览同步可用。
                if cached.get("dataUrl"):
                    should_persist = not bool(focus_state.get("hasPreview"))
                    with _MONITOR_FRAME_LOCK:
                        last_saved = _MONITOR_PREVIEW_SAVE_TS.get(sid.strip(), 0.0)
                        if should_persist or (now - last_saved) >= 2.0:
                            _MONITOR_PREVIEW_SAVE_TS[sid.strip()] = now
                            should_persist = True
                    if should_persist:
                        written = _write_focus_preview_bytes(sdir, str(cached["dataUrl"]))
                        if written is not None:
                            ver, mime = written
                            live_focus["hasPreview"] = True
                            live_focus["previewVersion"] = ver
                            live_focus["previewMime"] = mime
                            try:
                                stored = _load_focus(sdir)
                                if stored and stored.get("targetId") == target_id:
                                    stored["hasPreview"] = True
                                    stored["previewVersion"] = ver
                                    stored["previewMime"] = mime
                                    atomic_json(_focus_dir(sdir) / "latest.json", stored)
                            except Exception:
                                pass
                return 200, dict(
                    cached,
                    live=True,
                    focus=live_focus,
                )
        loaded = _read_focus_preview(sdir)
        if loaded is not None:
            raw, mime = loaded
            return 200, dict(
                ok=True,
                live=False,
                mime=mime,
                version=hashlib.sha1(raw).hexdigest()[:12],
                dataUrl=f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
                focus=focus_state,
            )
        return 200, dict(ok=False, error="当前没有可用的实时画面", focus=focus_state)
    raise W.Problem("not_found", "没有此桌面接口", 404)


# ─────────────────────────── 安装 5 个最小桌面工具 ───────────────────────────

def install(session, root: Path, registry, stop_fn=lambda: False) -> list[str]:
    """向当前会话的 `Registry` 注册 5 个桌面/内置浏览器工具，返回已注册工具名列表。"""
    sid = session.dir.name

    def _call_stop():
        tls_stop = current_stop()
        return bool((tls_stop and tls_stop()) or (stop_fn and stop_fn()))

    # 1. desktop_list_targets
    def desktop_list_targets(query: str = "", include_browser_tabs: bool = True, include_minimized: bool = True):
        PERM.authorize(
            dict(kind="desktop-read", tool="desktop_list_targets", query=str(query or "")[:120]),
            session_scope=dict(kind="desktop-read", target="targets", label="查看桌面窗口与内置浏览器标签"),
        )
        targets = []
        backend_caps = []
        builtin_status = "unavailable"
        builtin_error = ""
        for backend in DB.all_backends():
            if not backend.available():
                if backend.name == "builtin_browser_cdp" and include_browser_tabs:
                    builtin_status = "bridge_unavailable"
                    builtin_error = "Modot 内置浏览器桥接尚未就绪（桌面端可能未运行）"
                continue
            if backend.name == "builtin_browser_cdp" and not include_browser_tabs:
                continue
            cap_row = dict(name=backend.name, isolatedInput=backend.isolated_input)
            if hasattr(backend, "list_targets_with_status"):
                items, st = backend.list_targets_with_status(query=query, include_minimized=include_minimized)
                cap_row["status"] = st.get("status", "ready")
                if st.get("error"):
                    cap_row["error"] = st["error"]
                if st.get("permissions"):
                    cap_row["permissions"] = st["permissions"]
                if st.get("capabilities"):
                    cap_row["capabilities"] = st["capabilities"]
                if backend.name == "builtin_browser_cdp":
                    builtin_status = str(st.get("status") or "ready")
                    builtin_error = str(st.get("error") or "")
            else:
                try:
                    items = backend.list_targets(query=query, include_minimized=include_minimized)
                except TypeError:
                    items = backend.list_targets(query=query)
            backend_caps.append(cap_row)
            targets.extend(items)
        targets, privacy_trimmed = _trim_empty_query_targets(targets, query=query)
        # 跨后端（如两个同名内置浏览器标签或桌面窗口）统一补齐 ambiguityGroup，便于模型与前端消歧（跳过脱敏占位标题）
        title_counts: dict[str, int] = {}
        for item in targets:
            if isinstance(item, dict) and not item.get("sensitiveRedacted"):
                key = str(item.get("title") or "").strip().lower()
                if key:
                    title_counts[key] = title_counts.get(key, 0) + 1
        for item in targets:
            if isinstance(item, dict) and not item.get("sensitiveRedacted"):
                key = str(item.get("title") or "").strip().lower()
                if key and title_counts.get(key, 0) > 1 and not item.get("ambiguityGroup"):
                    item["ambiguityGroup"] = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        res = dict(
            ok=True,
            backends=backend_caps,
            builtinBrowserStatus=builtin_status,
            canOpenBuiltinPage=builtin_status in {"ready", "empty"},
            targetCount=len(targets),
            targets=targets,
        )
        if privacy_trimmed:
            res["privacyTrimmed"] = True
            res["queryHint"] = "空查询已自动隐藏后台窗口的本机路径与敏感标题；如需定位特定应用或查看完整标题，请传入 query（如 query='微信'）。"
        if builtin_error:
            res["builtinBrowserError"] = builtin_error
        return res

    # 1b. desktop_open_page（支持内置浏览器从 0 标签直接创建首页并挂载到当前会话右侧栏）
    def desktop_open_page(url: str, highlight_label: str = ""):
        target_url = str(url or "").strip()
        if not target_url:
            return dict(ok=False, errorCode="invalid_url", error="请提供有效的 HTTP 或 HTTPS 网址。")
        PERM.authorize(
            dict(
                kind="desktop-act",
                tool="desktop_open_page",
                target="builtin_browser",
                action="open_page",
                isolatedInput=True,
                label=highlight_label or f"在内置浏览器打开 {target_url[:120]}",
                url=target_url[:240],
            ),
            session_scope=dict(
                kind="desktop-act",
                target="builtin_browser",
                label="本会话允许在 Modot 内置浏览器打开与导航网页（独立沙箱存储，不抢主桌面键鼠）",
            ),
        )
        backend = DB.browser_backend()
        if not backend.available():
            return dict(
                ok=False,
                errorCode="browser_bridge_unavailable",
                isolatedInput=True,
                inputOccupied=False,
                error="Modot 内置浏览器桥接未就绪，无法打开新标签页。",
            )
        res = backend.open_page(target_url, conversation_id=sid, should_stop=_call_stop)
        if highlight_label:
            res["highlightLabel"] = highlight_label
        if res.get("ok") and res.get("targetId"):
            res["focusVisual"] = _update_focus(
                session.dir,
                backend,
                res["targetId"],
                stage="observing",
                label=highlight_label or "已打开网页",
                title=res.get("title") or target_url,
            )
        return res

    # 2. desktop_observe
    def desktop_observe(target_id: str, capture: str = "none", crop_bounds=None,
                        element_id: str | None = None, max_nodes: int = 160,
                        text_offset: int = 0, max_text_chars: int = 6000,
                        ocr: str = "auto", zoom_scale: float | None = None):
        backend = DB.resolve_backend(target_id)
        if backend is None:
            return dict(ok=False, errorCode="unknown_target", error=f"无法识别目标标识：{target_id}，请先调用 desktop_list_targets。")
        if capture not in {"none", "region", "window"}:
            return dict(ok=False, errorCode="invalid_capture", error="capture 仅支持 none、region 或 window（禁止整屏截屏）。")
        PERM.authorize(
            dict(kind="desktop-read", tool="desktop_observe", target=target_id, capture=capture),
            session_scope=dict(kind="desktop-read", target=target_id, label=f"观测目标 {target_id}"),
        )
        res = backend.observe(
            target_id,
            capture=capture,
            crop_bounds=crop_bounds,
            element_id=element_id,
            max_nodes=max_nodes,
            text_offset=text_offset,
            max_text_chars=max_text_chars,
            ocr=ocr,
            zoom_scale=zoom_scale,
            should_stop=_call_stop,
        )
        if res.get("ok"):
            res["desktopObserve"] = True
            if _is_sensitive_window(res.get("title", "")):
                res["sensitiveWindowWarning"] = "检测到疑似系统安全或密码管理窗口，请注意隐私边界。"
            _maybe_transcribe_for_text_model(session, res, _call_stop)
            img = res.get("image") if isinstance(res.get("image"), dict) else None
            # 局部裁剪截图不覆盖已有的整窗背景预览，避免小窗/卡片只剩狭窄残片
            existing_focus = _load_focus(session.dir) or {}
            keep_existing_full = (
                capture == "region"
                and existing_focus.get("targetId") == target_id
                and existing_focus.get("hasPreview")
            )
            res["focusVisual"] = _update_focus(
                session.dir,
                backend,
                target_id,
                stage="observing",
                label="正在查看",
                title=res.get("title") or target_id,
                target_bounds=res.get("bounds"),
                viewport=res.get("viewport"),
                window_state=str(res.get("windowState") or ""),
                image_data_url=(None if keep_existing_full else (img.get("data_url") if img else None)),
                skip_backend_call=(backend.name in {"host_desktop", "mac_host_desktop"}),
            )
        elif res.get("errorCode") == "window_minimized":
            res["focusVisual"] = _update_focus(
                session.dir,
                backend,
                target_id,
                stage="observing",
                label="窗口已最小化",
                title=res.get("title") or target_id,
                window_state="minimized",
            )
        return res

    # 3. desktop_act
    def desktop_act(target_id: str, action: str = "", snapshot_version: str = "",
                    element_id: str = "", aid: str = "", name: str = "", value: str = "",
                    x: int | None = None, y: int | None = None,
                    from_xy=None, to_xy=None, text: str = "", type_text: str = "",
                    press_enter: bool = False, select_all: bool = False,
                    key: str = "", delta: int | None = None,
                    input_steps=None, relative_to_window: bool = True,
                    anchor_text: str = "", region_bounds=None, occurrence: int | None = None,
                    exact: bool = False, pages: int | None = None, direction: str = "",
                    restore_cursor: bool | None = None,
                    may_write_disk: bool = False, save_destination: str = "",
                    highlight_label: str = ""):
        # 兼容兜底：若模型误对 tab:new / builtin:new 调用 navigate，自动无缝转交 desktop_open_page
        if str(target_id or "").strip().lower() in {"tab:new", "builtin:new", "new_tab"} and str(action or "").strip().lower() == "navigate" and value:
            return desktop_open_page(url=value, highlight_label=highlight_label)
        backend = DB.resolve_backend(target_id)
        if backend is None:
            return dict(ok=False, errorCode="unknown_target", error=f"无法识别目标标识：{target_id}")

        action_l = str(action or "").strip().lower()
        steps = list(input_steps) if isinstance(input_steps, list) and input_steps else None
        if steps is None and action_l in RAW_INPUT_ACTIONS:
            step: dict = {"action": action_l}
            if x is not None:
                step["x"] = int(x)
            if y is not None:
                step["y"] = int(y)
            if isinstance(from_xy, list) and len(from_xy) == 2:
                step["from"] = [int(from_xy[0]), int(from_xy[1])]
            if isinstance(to_xy, list) and len(to_xy) == 2:
                step["to"] = [int(to_xy[0]), int(to_xy[1])]
            if text:
                step["text"] = str(text)
            if key:
                step["key"] = str(key)
            if delta is not None:
                step["delta"] = int(delta)
            steps = [step]

        is_visual_host_action = action_l in VISUAL_HOST_ACTIONS
        uses_host_input = (not backend.isolated_input) and (bool(steps) or is_visual_host_action)

        # 沙箱草稿 1A 规则核验（在外部窗口写盘前生效）
        disk_notice = None
        if may_write_disk:
            disk_notice = _enforce_sandbox_1a(sid, target_id, save_destination or None, "desktop_act", fallback_root=root)

        # 双线权限分流：
        # - 独立键鼠通道（内置浏览器 CDP / 隔离后端）-> 走常规 desktop-act，绝不弹出“借鼠标”确认；
        # - 占用主桌面真实键鼠（SendInput）-> 由 Modot 显式申请 desktop-host-input 权限（支持本会话持续允许，适配视觉 LLaMA 连续多步）。
        if uses_host_input:
            PERM.authorize(
                dict(
                    kind="desktop-host-input",
                    tool="desktop_act",
                    target=target_id,
                    label=highlight_label or f"接管主桌面键鼠执行 {len(steps or [])} 步动作",
                    stepCount=len(steps or []),
                ),
                session_scope=dict(
                    kind="desktop-host-input",
                    target=target_id,
                    label=f"本会话允许对 {target_id} 使用真实鼠标键盘（移动鼠标或按 Esc 随时立即收回）",
                ),
            )
        else:
            PERM.authorize(
                dict(
                    kind="desktop-act",
                    tool="desktop_act",
                    target=target_id,
                    action=action_l or "input_steps",
                    isolatedInput=bool(backend.isolated_input),
                    label=highlight_label or action_l,
                    mayWriteDisk=bool(may_write_disk),
                    destination=save_destination or "",
                ),
                session_scope=dict(
                    kind="desktop-act",
                    target=target_id,
                    label=f"本会话允许对 {target_id} 执行非侵入控件/内置浏览器操作",
                ),
            )

        # 执行前显示「准备操作」模拟焦点（内置浏览器 cdpAct 内部会同步绘制页内焦点，免发多余往返）
        is_builtin_cdp = backend.name == "builtin_browser_cdp"
        prep_ptr = None
        if steps:
            first_step = steps[0] if isinstance(steps[0], dict) else {}
            if isinstance(first_step.get("from"), list) and len(first_step["from"]) == 2:
                prep_ptr = [int(first_step["from"][0]), int(first_step["from"][1])]
            elif first_step.get("x") is not None and first_step.get("y") is not None:
                prep_ptr = [int(first_step["x"]), int(first_step["y"])]
        if (element_id or prep_ptr or is_visual_host_action) and not is_builtin_cdp:
            prev_focus = _load_focus(session.dir) or {}
            same_prev = prev_focus.get("targetId") == target_id
            prep_label = _format_desktop_action_label(
                action_l,
                highlight_label=highlight_label,
                target_label=(name or text or anchor_text or ""),
                preparing=True,
            )
            _update_focus(
                session.dir,
                backend,
                target_id,
                stage="preparing",
                label=prep_label,
                title=(prev_focus.get("title") if same_prev else None) or target_id,
                element_id=element_id,
                pointer_xy=prep_ptr,
                window_state=(str(prev_focus.get("windowState") or "") if same_prev else ""),
                overlay_visibility=(str(prev_focus.get("overlayVisibility") or "") if same_prev else ""),
                relative_to_window=bool(relative_to_window) if prep_ptr is not None else False,
                skip_backend_call=(backend.name in {"host_desktop", "mac_host_desktop"}),
            )

        coop_status_file = _coop_status_path(session.dir) if uses_host_input else None
        try:
            res = backend.act(
                target_id,
                action=action_l,
                snapshot_version=snapshot_version,
                element_id=element_id,
                aid=aid,
                name=name,
                value=value,
                text=text,
                type_text=type_text,
                press_enter=press_enter,
                select_all=select_all,
                delta=delta,
                input_steps=steps,
                relative_to_window=relative_to_window,
                anchor_text=anchor_text,
                region_bounds=region_bounds,
                occurrence=occurrence,
                exact=exact,
                pages=pages,
                direction=direction,
                restore_cursor=(True if (restore_cursor is None and uses_host_input) else bool(restore_cursor)),
                status_path=(str(coop_status_file) if coop_status_file is not None else ""),
                highlight_label=highlight_label,
                should_stop=_call_stop,
            )
        finally:
            if coop_status_file is not None:
                # 保留短暂的「已归还键鼠」确认态（由 expiresAt 自动过期）；若异常退出仍停留在进行态则立刻清理
                cur_coop = COOP.read_coop_status(coop_status_file)
                if cur_coop and cur_coop.get("stage") != "released":
                    COOP.write_coop_status(coop_status_file, None)
        if disk_notice:
            res["diskBoundaryNotice"] = disk_notice
        res.setdefault("executionBackend", backend.name)
        res.setdefault("isolatedInput", bool(backend.isolated_input))
        if highlight_label:
            res["highlightLabel"] = highlight_label
        if res.get("reclaimedByUser") or res.get("errorCode") in {"target_focus_lost", "target_not_focused", "window_closed", "window_minimized"}:
            clear_focus(session.dir)
        elif res.get("ok"):
            done_stage = str(res.get("focusStage") or ("verified" if res.get("valueMatched") is True else "acted"))
            has_abs_bounds = bool(res.get("elementBounds")) or bool(res.get("pointerXY"))
            done_win_state = str(res.get("windowState") or "")
            done_overlay_vis = str(res.get("overlayVisibility") or "")
            done_delivery = str(res.get("deliveryMode") or "")
            done_subject = str(res.get("controlName") or name or res.get("matchedText") or text or anchor_text or "")
            bg_label = _format_desktop_action_label(
                action_l,
                highlight_label=highlight_label,
                target_label=done_subject,
                delivery_mode=done_delivery,
                focus_stolen=bool(res.get("focusStolenByApp")),
            )
            cached_preview_url = None
            cur_focus = _load_focus(session.dir) or {}
            if not (cur_focus.get("targetId") == target_id and cur_focus.get("hasPreview")):
                with _MONITOR_FRAME_LOCK:
                    c_entry = _MONITOR_FRAME_CACHE.get(target_id)
                if c_entry and (time.monotonic() - c_entry[0]) < 8.0 and c_entry[1].get("ok") and c_entry[1].get("dataUrl"):
                    cached_preview_url = str(c_entry[1]["dataUrl"])
            res["focusVisual"] = _update_focus(
                session.dir,
                backend,
                target_id,
                stage=done_stage,
                label=bg_label,
                title=res.get("title") or target_id,
                element_id=element_id,
                element_bounds=res.get("elementBounds"),
                pointer_xy=res.get("pointerXY") or prep_ptr,
                target_bounds=res.get("windowBounds"),
                viewport=res.get("viewport"),
                window_state=done_win_state,
                delivery_mode=done_delivery,
                relative_to_window=(False if has_abs_bounds else bool(relative_to_window)),
                overlay_visibility=done_overlay_vis,
                image_data_url=cached_preview_url,
                pulse=True,
                skip_backend_call=(is_builtin_cdp or backend.name in {"host_desktop", "mac_host_desktop"}),
            )
        return res

    # 4. desktop_wait
    def desktop_wait(target_id: str, until: str, watch_path: str = "", element_id: str = "",
                     timeout_ms: int = 30000, await_result: bool = False,
                     _tool_name: str = "desktop_wait", _reason: str = "", _resume_hint: str = ""):
        if until not in {"file_ready", "dialog_closed", "control_changed", "user_resumed"}:
            return dict(ok=False, errorCode="invalid_until", error="until 仅支持 file_ready / dialog_closed / control_changed / user_resumed")
        timeout_ms = max(500, min(int(timeout_ms or 30000), 300000))
        op_id = "dw_" + uuid.uuid4().hex[:16]
        call_ctx = current_call() or {}
        task_id = (getattr(session, "task_input", None) or {}).get("id")
        record = dict(
            id=op_id,
            toolName=_tool_name,
            targetId=target_id,
            until=until,
            watchPath=watch_path or "",
            elementId=element_id or "",
            reason=str(_reason or "")[:300],
            resumeHint=str(_resume_hint or "")[:300],
            awaitResult=bool(await_result),
            taskId=task_id,
            source=dict(actionId=call_ctx.get("actionId"), runId=call_ctx.get("runId")),
            state="running",
            createdAt=time.time(),
            deadline=time.time() + timeout_ms / 1000.0,
        )
        _save_wait(session.dir, record)

        if await_result:
            _spawn_wait_monitor(session.dir, record)
            return dict(
                ok=True,
                background=True,
                status="waiting",
                operationId=op_id,
                targetId=target_id,
                until=until,
                watchPath=watch_path or "",
                summary=f"已在后台挂起等待（{until}），条件满足或用户点击交回后宿主将单次唤醒本轮。",
            )

        # 同步短等待（每 100ms 响应停止钩子）
        deadline = time.time() + min(timeout_ms, 15000) / 1000.0
        while time.time() < deadline:
            if _call_stop():
                record["state"] = "stopped"
                _save_wait(session.dir, record)
                return dict(ok=False, status="stopped", operationId=op_id, error="收到停止请求，已中止等待；已启动的外部操作状态请按实际窗口核对。")
            cur = _load_wait(session.dir, op_id) or record
            done, res = _check_wait_condition(cur)
            if done:
                cur["state"] = "completed"
                cur["result"] = res
                _save_wait(session.dir, cur)
                return res
            _save_wait(session.dir, cur)
            time.sleep(0.15)
        record["state"] = "timeout"
        _save_wait(session.dir, record)
        return dict(ok=False, status="timeout", operationId=op_id, until=until, error="等待超时，请先观测最新状态。")

    # 5. desktop_request_input
    def desktop_request_input(target_id: str, reason: str, mode: str = "human_step",
                              resume_hint: str = "", timeout_ms: int = 180000):
        """用于两类明确交接：
        - `human_step`: 暂停请用户亲自完成当前一步，通过 `desktop_wait(until="user_resumed", await_result=True)` 挂起等待一键交回；
        - `elevated_uac`: 目标是管理员权限窗口时，征得用户同意后通过 Windows 原生 UAC 临时拉起高权限执行助手。
        """
        if mode == "elevated_uac":
            if sys.platform == "darwin":
                perms = DB.mac_host_backend().permissions()
                return dict(
                    ok=False,
                    mode="elevated_uac",
                    errorCode="macos_privacy_permissions_required",
                    targetId=target_id,
                    permissions=perms.get("permissions") or {},
                    error="macOS 不使用 Windows UAC 提权；请在「系统设置 → 隐私与安全性」中为 Modot 勾选「辅助功能」与「屏幕录制」权限（若刚重新构建 Modot.app，需取消勾选后重新勾选）。",
                )
            PERM.authorize(
                dict(
                    kind="desktop-elevated-uac",
                    tool="desktop_request_input",
                    target=target_id,
                    reason=str(reason or "")[:300],
                    note="将调用 Windows 原生 UAC 临时拉起高权限桌面操作助手，仅作用于本轮任务，结束即退出。",
                ),
                human_only=True,
            )
            res = DB.host_backend().enable_elevated(should_stop=_call_stop)
            return dict(
                ok=bool(res.get("ok")),
                mode="elevated_uac",
                targetId=target_id,
                elevatedReady=bool(res.get("ok") and res.get("elevated")),
                **{k: v for k, v in res.items() if k not in {"ok"}},
            )
        if mode == "human_step":
            # 请用户接手前立即清除旧模拟焦点；若目标为内置浏览器标签页，则把右侧浏览器面板精准切回该原标签页
            clear_focus(session.dir)
            if isinstance(target_id, str) and target_id.startswith("tab:"):
                try:
                    DB.browser_backend().focus(target_id, dict(clear=True, reveal=True, conversationId=sid))
                except Exception:
                    pass
            hint = str(resume_hint or "完成当前步骤后点击「我操作完了，继续」即可自动续跑。")[:300]
            wait_res = desktop_wait(
                target_id=target_id,
                until="user_resumed",
                timeout_ms=timeout_ms,
                await_result=True,
                _tool_name="desktop_request_input",
                _reason=reason,
                _resume_hint=hint,
            )
            return dict(
                wait_res,
                status="user_taking_over",
                mode="human_step",
                reason=str(reason or "")[:300],
                resumeHint=hint,
                inputOccupied=False,
            )
        return dict(ok=False, errorCode="invalid_mode", error="mode 仅支持 human_step 或 elevated_uac（直接键鼠操控请调用 desktop_act）。")

    tools = [
        Tool(
            "desktop_list_targets",
            "需要查找或核对桌面窗口、Modot 内置浏览器标签页以及可用执行通道时调用。优先传 query 按应用名或窗口标题精准筛选；空查询时自动隐藏后台窗口的本机路径与敏感标题以降低隐私暴露。",
            dict(
                type="object",
                properties=dict(
                    query=dict(type="string", description="可选：按窗口标题、应用名或网址关键字筛选"),
                    include_browser_tabs=dict(type="boolean", description="是否包含 Modot 内置浏览器标签页，默认 true"),
                    include_minimized=dict(type="boolean", description="是否包含最小化窗口，默认 true"),
                ),
                additionalProperties=False,
            ),
            desktop_list_targets,
            zone="offflow",
            kind="read",
            readonly=True,
        ),
        Tool(
            "desktop_open_page",
            "在 Modot 内置浏览器里从 0 标签直接打开一个新网页并挂载到当前会话右侧栏（独立沙箱会话，不继承外部 Chrome 登录，不抢主桌面键鼠）。"
            "返回新建标签的 targetId（tab:...）、最终网址、标题与真实加载状态（站点不可达时返回 ok=false 与 loadFailed=true）。",
            dict(
                type="object",
                properties=dict(
                    url=dict(type="string", minLength=1, description="要打开的 HTTP 或 HTTPS 网址"),
                    highlight_label=dict(type="string", description="可选：展示给用户的简短步骤说明"),
                ),
                required=["url"],
                additionalProperties=False,
            ),
            desktop_open_page,
            zone="consumed",
            danger=False,
            kind="write",
            readonly=False,
        ),
        Tool(
            "desktop_observe",
            "观测目标窗口或内置浏览器标签页的去重控件树（UIA/DOM）、可读正文（pageText/contentText）与状态；"
            "默认 capture=none 省上下文，遇到自绘画布、微信/QQ 聊天窗口或小字界面时可传 capture=region/window 获取单窗/局部放大画面并自动附带 Windows 本地 OCR 逐行文字与像素框（ocrLines/ocrText，绝不截整屏）。"
            "画面中未点开的压缩包、文档、表情包、直播/链接卡片会被结构化标出在 unexpandedItems（opened=false），未点开前不得声称已读完内部内容。",
            dict(
                type="object",
                properties=dict(
                    target_id=dict(type="string", minLength=1, description="来自 desktop_list_targets 的 targetId（win:... / mac:... 或 tab:...）"),
                    capture=dict(type="string", enum=["none", "region", "window"], description="截图范围：none 仅控件树，region 局部裁剪（小区域自动放大），window 单窗画面"),
                    crop_bounds=dict(type="array", items=dict(type="integer"), minItems=4, maxItems=4, description="可选：capture=region 时窗口内相对裁剪区域 [x, y, w, h]"),
                    element_id=dict(type="string", description="可选：capture=region 时自动围绕该控件裁剪"),
                    max_nodes=dict(type="integer", minimum=10, maximum=400, description="最多返回的控件节点数，默认 160"),
                    text_offset=dict(type="integer", minimum=0, description="可选：正文分页续读起始字符偏移量（当 contentTextHasMore/pageTextHasMore 为 true 时传返回的 NextOffset 继续读后文）"),
                    max_text_chars=dict(type="integer", minimum=200, maximum=20000, description="可选：本次最多返回的正文字符数，默认 6000"),
                    ocr=dict(type="string", enum=["auto", "always", "off"], description="可选：本地 OCR 模式。auto 在自绘窗口或局部截图时自动识别并返回 ocrLines/ocrText；always 强制识别；off 关闭"),
                    zoom_scale=dict(type="number", minimum=1.0, maximum=3.0, description="可选：局部小字放大倍数（1.0-3.0）；capture=region 且区域较小时默认自动 2 倍放大"),
                ),
                required=["target_id"],
                additionalProperties=False,
            ),
            desktop_observe,
            zone="offflow",
            kind="read",
            readonly=True,
        ),
        Tool(
            "desktop_act",
            "对目标窗口或内置浏览器执行动作。支持语义操作（invoke/select/set_value/toggle/expand/collapse/scroll/navigate）、"
            "自绘软件按当前实时画面文字点击（click_text/double_click_text/right_click_text，点前实时 OCR 核对位置防列表滚动错点；"
            "若要在自绘软件如 QQ/微信 的搜索框或输入框中先点击再输入，务必在同一调用里传 click_text + type_text / press_enter 原子完成，切勿拆成两次调用以免中途焦点自动归还；"
            "点会话行时优先用画面 OCR 已识别的清晰短词或「N条新消息」，切勿按估算行高盲点坐标）、"
            "长聊天/长列表自动按页滚动并去重拼接（scroll_read），以及坐标与键鼠原语（move/click_at/double_click/right_click/drag/type_text/keypress/scroll_at 或多步 input_steps）。"
            "传 snapshot_version 时若窗口尺寸变化会自动作废旧点击；传 anchor_text 可在坐标点击前实时核对目标文字。外部写盘须传 may_write_disk=true 及 save_destination。",
            dict(
                type="object",
                properties=dict(
                    target_id=dict(type="string", minLength=1),
                    action=dict(type="string", description="单步动作名：invoke/select/set_value/toggle/expand/collapse/scroll/navigate/click_text/double_click_text/right_click_text/scroll_read/move/click_at/double_click/right_click/drag/scroll_at/type_text/keypress/wait_ms"),
                    snapshot_version=dict(type="string", description="上次 desktop_observe 的 snapshotVersion；传入后窗口尺寸变化将自动作废旧坐标点击"),
                    element_id=dict(type="string"),
                    aid=dict(type="string"),
                    name=dict(type="string"),
                    value=dict(type="string"),
                    x=dict(type="integer"),
                    y=dict(type="integer"),
                    from_xy=dict(type="array", items=dict(type="integer"), minItems=2, maxItems=2),
                    to_xy=dict(type="array", items=dict(type="integer"), minItems=2, maxItems=2),
                    text=dict(type="string", description="type_text 要输入的文字，或 click_text/double_click_text/right_click_text 要在当前实时画面中定位并点击的文字"),
                    type_text=dict(type="string", description="可选：配合 click_text 使用，在同一次前台借用内点中目标（如搜索框）后立即输入的文字，避免分两步导致焦点已被归还"),
                    press_enter=dict(type="boolean", description="可选：配合 click_text + type_text 使用，输入完成后是否立即按回车"),
                    select_all=dict(type="boolean", description="可选：配合 click_text + type_text 使用，输入前是否先 Ctrl+A 清空原内容"),
                    anchor_text=dict(type="string", description="可选：坐标点击前用实时 OCR 核对当前画面上必须存在的文字，防止列表滚动点错行"),
                    region_bounds=dict(type="array", items=dict(type="integer"), minItems=4, maxItems=4, description="可选：限定 click_text 查找区域或 scroll_read 滚动读取区域 [x, y, w, h]（相对窗口左上角；scroll_read 也可直接传 element_id + snapshot_version 自动定位容器）"),
                    occurrence=dict(type="integer", minimum=0, description="可选：当画面出现多处相同文字时，指定点击第几处（从 0 开始）"),
                    exact=dict(type="boolean", description="可选：click_text 是否要求精确匹配整行/整词，默认 false"),
                    pages=dict(type="integer", minimum=1, maximum=6, description="可选：scroll_read 最多滚动翻页次数（1-6，默认 3），自动去重重叠行并检测边界"),
                    direction=dict(type="string", enum=["up", "down"], description="可选：scroll_read 翻页方向，up 向上翻看更早聊天记录，down 向下翻列表"),
                    restore_cursor=dict(type="boolean", description="可选：点击或滚轮读取完成后自动将鼠标还原回原位（click_text/scroll_read 默认 true）"),
                    key=dict(type="string"),
                    delta=dict(type="integer"),
                    input_steps=dict(type="array", items=dict(type="object"), description="可选：批量坐标与键鼠原语序列（适合视觉模型与画布/游戏连招测试）"),
                    relative_to_window=dict(type="boolean", description="坐标是否相对于目标窗口左上角，默认 true"),
                    may_write_disk=dict(type="boolean", description="该动作是否会导致外部应用保存或覆写磁盘文件"),
                    save_destination=dict(type="string", description="预期保存路径；用于核对沙箱草稿 1A 边界"),
                    highlight_label=dict(type="string", description="展示给用户的简短步骤说明"),
                ),
                required=["target_id"],
                additionalProperties=False,
            ),
            desktop_act,
            zone="consumed",
            danger=False,
            kind="write",
            readonly=False,
        ),
        Tool(
            "desktop_wait",
            "等待桌面耗时导出落盘（file_ready）、弹窗关闭（dialog_closed）、控件变化（control_changed）或用户操作交回（user_resumed）。耗时等待传 await_result=true 交由宿主挂起并单次唤醒。",
            dict(
                type="object",
                properties=dict(
                    target_id=dict(type="string", minLength=1),
                    until=dict(type="string", enum=["file_ready", "dialog_closed", "control_changed", "user_resumed"]),
                    watch_path=dict(type="string"),
                    element_id=dict(type="string"),
                    timeout_ms=dict(type="integer", minimum=500, maximum=300000),
                    await_result=dict(type="boolean"),
                ),
                required=["target_id", "until"],
                additionalProperties=False,
            ),
            desktop_wait,
            zone="offflow",
            kind="meta",
            readonly=False,
        ),
        Tool(
            "desktop_request_input",
            "请用户亲自操作时调用一次 human_step，宿主会暂停这一步并在交还后返回结果，无需另调 desktop_wait。原目标仍在时先重新观察，若已关闭，根据原任务决定重新打开或询问用户。管理员窗口可用 elevated_uac 请求 Windows 原生提权。",
            dict(
                type="object",
                properties=dict(
                    target_id=dict(type="string", minLength=1),
                    reason=dict(type="string", minLength=1),
                    mode=dict(type="string", enum=["human_step", "elevated_uac"]),
                    resume_hint=dict(type="string"),
                    timeout_ms=dict(type="integer", minimum=5000, maximum=600000),
                ),
                required=["target_id", "reason"],
                additionalProperties=False,
            ),
            desktop_request_input,
            zone="consumed",
            danger=False,
            kind="exec",
            readonly=False,
        ),
    ]
    for t in tools:
        registry.add(t)
    return [t.name for t in tools]
