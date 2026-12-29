#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Set-of-Mark (M6-1) 统一 m_<n> 元素图谱、标注渲染与黑屏检测 / WGC 单窗回退 (M6-2)。"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import io
import math
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import threading
import zlib
from typing import Any, Callable

IS_WINDOWS = sys.platform == "win32"

WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011

CAPTURE_PROTECTED_ERROR = "目标窗口开启了防截屏/受保护内容显示，无法采集画面"

_PATTERN_TO_ACTION = {
    "Invoke": "invoke", "SelectionItem": "select", "Value": "set_value",
    "Toggle": "toggle", "ExpandCollapse": "expand", "Scroll": "scroll", "CanvasCoordinates": "click",
}
_INTERACTIVE_PATTERNS = frozenset({"Invoke", "SelectionItem", "Value", "Toggle", "ExpandCollapse", "CanvasCoordinates"})
_INTERACTIVE_ROLES = frozenset({
    "Button", "Hyperlink", "Link", "Edit", "CheckBox", "RadioButton", "ComboBox",
    "MenuItem", "TabItem", "ListItem", "TreeItem", "DataItem", "Slider", "Spinner",
    "SplitButton", "Switch", "Input", "TextBox", "Canvas",
})
_ROOT_OR_NON_MARK_ROLES = frozenset({"Window", "Document", "TitleBar", "ScrollBar"})
_LAYOUT_CONTAINER_ROLES = frozenset({"Pane", "Group", "Custom", "Header", "ToolBar", "MenuBar"})

_UIA_PALETTE = ((230, 81, 0), (2, 119, 189), (46, 125, 50), (173, 20, 87), (106, 27, 154), (0, 131, 143))
_OCR_PALETTE = ((0, 151, 167), (216, 67, 21), (69, 90, 100), (158, 105, 0))
_OCR_COMPACT_RE = re.compile(r"^(?:\[贴边可能截断\]\s*)?(.*?)\s*@\s*(-?\d+),(-?\d+),(-?\d+),(-?\d+)\s*$")

_WGC_CAPTURE_HOOK: Callable[[int, float], dict] | None = None
_AFFINITY_HOOK: Callable[[int], dict] | None = None

_MARKS_LOCK = threading.Lock()
_SESSION_SNAPSHOT_MARKS: dict[str, dict[str, dict]] = {}
_MAX_MARK_SESSIONS = 64
_MAX_MARK_SNAPSHOTS_PER_SESSION = 24


# ─────────────────────────── 1. M6-1 统一 m_<n> 元素图谱 ───────────────────────────

def _clean_inline_text(raw: Any, limit: int = 120) -> str:
    s = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
    return (s[: max(1, limit - 1)].rstrip() + "…" if len(s) > limit else s).replace('"', "'")


def _extract_rect_xywh(obj: Any, *, window_origin: tuple[int, int] | None = None, prefer_rel: bool = True) -> list[int] | None:
    if not isinstance(obj, dict):
        return None
    if prefer_rel:
        rb = obj.get("relBounds")
        if isinstance(rb, (list, tuple)) and len(rb) == 4:
            return [int(rb[0]), int(rb[1]), int(rb[2]), int(rb[3])]
    raw = obj.get("rect") if obj.get("rect") is not None else obj.get("bounds")
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        bx, by, bw, bh = int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])
    elif isinstance(raw, dict):
        bx, by = int(raw.get("x") or 0), int(raw.get("y") or 0)
        bw, bh = int(raw.get("w") or raw.get("width") or 0), int(raw.get("h") or raw.get("height") or 0)
    else:
        return None
    if window_origin is not None:
        bx -= int(window_origin[0])
        by -= int(window_origin[1])
    return [bx, by, bw, bh]


def _clamp_rect_to_window(rect: list[int], window_size: tuple[int, int] | list[int] | None) -> list[int] | None:
    x, y, w, h = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    if w <= 0 or h <= 0:
        return None
    if isinstance(window_size, (list, tuple)) and len(window_size) >= 2:
        ww, wh = int(window_size[0] or 0), int(window_size[1] or 0)
        if ww > 0 and wh > 0:
            x0, y0, x1, y1 = max(0, x), max(0, y), min(ww, x + w), min(wh, y + h)
            return [x0, y0, x1 - x0, y1 - y0] if (x1 > x0 and y1 > y0) else None
    return [x, y, w, h]


def _box_overlap(a: list[int], b: list[int]) -> tuple[float, float, float]:
    """Return (iou, a_in_b, b_in_a) for [x, y, w, h] boxes."""
    ax0, ay0, aw, ah = a
    bx0, by0, bw, bh = b
    iw = max(0, min(ax0 + aw, bx0 + bw) - max(ax0, bx0))
    ih = max(0, min(ay0 + ah, by0 + bh) - max(ay0, by0))
    inter = iw * ih
    if inter <= 0:
        return 0.0, 0.0, 0.0
    area_a, area_b = max(1, aw * ah), max(1, bw * bh)
    union = max(1, area_a + area_b - inter)
    return float(inter) / float(union), float(inter) / float(area_a), float(inter) / float(area_b)


def _infer_uia_actions(role: str, patterns: list[str]) -> list[str]:
    actions: list[str] = []
    for p in patterns:
        verb = _PATTERN_TO_ACTION.get(str(p))
        if verb and verb not in actions:
            actions.append(verb)
    if actions:
        return actions
    r = str(role or "").strip()
    if r in {"Edit", "TextBox", "Input"}:
        return ["set_value"]
    if r in {"CheckBox", "Switch"}:
        return ["toggle"]
    if r == "ComboBox":
        return ["expand", "select"]
    if r in {"TabItem", "ListItem", "RadioButton", "TreeItem", "DataItem"}:
        return ["select", "invoke"]
    return ["click"] if r == "Canvas" else ["invoke"]


def _parse_ocr_entry(entry: Any) -> dict | None:
    if isinstance(entry, dict):
        text = str(entry.get("text") or "").strip()
        rect = _extract_rect_xywh(entry, window_origin=None, prefer_rel=False) if text else None
        if not text or not rect:
            return None
        out: dict[str, Any] = {"text": text, "rect": rect}
        if entry.get("id"):
            out["ocrId"] = str(entry["id"])
        c = entry.get("center")
        if isinstance(c, (list, tuple)) and len(c) == 2:
            out["center"] = [int(c[0]), int(c[1])]
        return out
    if isinstance(entry, str):
        m = _OCR_COMPACT_RE.match(entry.strip())
        if m and m.group(1).strip():
            return {"text": m.group(1).strip(), "rect": [int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))]}
    return None


def build_unified_mark_map(
    controls: list[dict] | None,
    ocr_lines: list[Any] | None,
    *,
    max_marks: int = 80,
    window_origin: tuple[int, int] | None = None,
    window_size: tuple[int, int] | list[int] | None = None,
) -> list[dict]:
    """融合交互式 UIA 控件与非重叠 OCR 文本区域，生成确定性排序的 `m_1`..`m_N` 元素图谱。"""
    cap = max(1, int(max_marks or 80))
    win_area = (int(window_size[0] or 0) * int(window_size[1] or 0)) if (isinstance(window_size, (list, tuple)) and len(window_size) >= 2) else 0

    uia_cands: list[dict] = []
    seen_uia: set[tuple] = set()
    for raw in controls or []:
        if not isinstance(raw, dict) or raw.get("enabled") is False or raw.get("offscreen") is True:
            continue
        role = str(raw.get("role") or raw.get("controlType") or "Control").strip() or "Control"
        if role in _ROOT_OR_NON_MARK_ROLES:
            continue
        patterns = [str(p) for p in (raw.get("patterns") or []) if p]
        if not (any(p in _INTERACTIVE_PATTERNS for p in patterns) or role in _INTERACTIVE_ROLES):
            continue
        rect_raw = _extract_rect_xywh(raw, window_origin=window_origin, prefer_rel=True)
        rect = _clamp_rect_to_window(rect_raw, window_size) if rect_raw else None
        if not rect:
            continue
        if role in _LAYOUT_CONTAINER_ROLES and win_area > 0 and (rect[2] * rect[3]) >= int(win_area * 0.85):
            if "Invoke" not in patterns and "Value" not in patterns:
                continue
        eid = str(raw.get("elementId") or raw.get("id") or "").strip()
        name = str(raw.get("name") or "").strip()
        val = str(raw.get("value") or "").strip()
        key = (eid, role, name, tuple(rect))
        if key in seen_uia:
            continue
        seen_uia.add(key)
        rx, ry, rw, rh = rect
        item: dict[str, Any] = {
            "source": "uia", "elementId": eid, "name": name, "text": name or val,
            "role": role, "rect": rect, "center": [rx + rw // 2, ry + rh // 2],
            "actions": _infer_uia_actions(role, patterns),
        }
        if isinstance(raw.get("runtimeId"), (list, tuple)) and raw["runtimeId"]:
            item["runtimeId"] = [int(v) for v in raw["runtimeId"]]
        if raw.get("aid"):
            item["aid"] = str(raw["aid"])
        if val:
            item["value"] = val[:240]
        if raw.get("sourceHwnd"):
            item["sourceHwnd"] = int(raw["sourceHwnd"])
        uia_cands.append(item)

    uia_cands.sort(key=lambda m: (m["rect"][1] // 8, m["rect"][0], m["rect"][1], m["name"], m.get("elementId", "")))

    ocr_cands: list[dict] = []
    for raw_ln in ocr_lines or []:
        parsed = _parse_ocr_entry(raw_ln)
        rect = _clamp_rect_to_window(parsed["rect"], window_size) if parsed else None
        if not parsed or not rect:
            continue
        area_o = max(1, rect[2] * rect[3])
        if any(
            iou >= 0.5 or o_in_u >= 0.75 or (u_in_o >= 0.85 and area_o <= max(1, u["rect"][2] * u["rect"][3]) * 2.2)
            for u in uia_cands
            for iou, o_in_u, u_in_o in (_box_overlap(rect, u["rect"]),)
        ):
            continue
        norm_txt = parsed["text"].lower()
        if any(_box_overlap(rect, p["rect"])[0] >= 0.75 and p["text"].lower() == norm_txt for p in ocr_cands):
            continue
        ox, oy, ow, oh = rect
        c_raw = parsed.get("center")
        center = (
            [int(c_raw[0]), int(c_raw[1])]
            if (isinstance(c_raw, list) and len(c_raw) == 2 and ox <= c_raw[0] <= ox + ow and oy <= c_raw[1] <= oy + oh)
            else [ox + ow // 2, oy + oh // 2]
        )
        row_o: dict[str, Any] = {
            "source": "ocr", "name": parsed["text"], "text": parsed["text"], "role": "OcrText",
            "rect": rect, "center": center, "actions": ["click", "double_click", "right_click", "type_text"],
        }
        if parsed.get("ocrId"):
            row_o["ocrId"] = parsed["ocrId"]
        ocr_cands.append(row_o)

    ocr_cands.sort(key=lambda m: (m["rect"][1] // 8, m["rect"][0], m["rect"][1], m["text"]))
    selected = (uia_cands[:cap] + ocr_cands[: max(0, cap - len(uia_cands))]) if (len(uia_cands) + len(ocr_cands) > cap) else (uia_cands + ocr_cands)
    selected.sort(key=lambda m: (m["rect"][1] // 8, m["rect"][0], m["rect"][1], 0 if m["source"] == "uia" else 1, m["name"], m.get("elementId", "")))

    return [dict(item, markId=f"m_{idx}", index=idx) for idx, item in enumerate(selected, start=1)]


def format_marks_compact(marks: list[dict] | None) -> str:
    """格式化紧凑标记行：`[m_1] uia Button "Save" 820,640,64,28 invoke` / `[m_2] ocr "Submit" 400,300,80,24`。"""
    lines: list[str] = []
    for m in marks or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("markId") or "").strip()
        src = str(m.get("source") or "uia").strip().lower()
        rect = m.get("rect")
        coord = f"{int(rect[0])},{int(rect[1])},{int(rect[2])},{int(rect[3])}" if isinstance(rect, (list, tuple)) and len(rect) == 4 else ""
        if src == "ocr":
            txt = _clean_inline_text(m.get("text") or m.get("name") or "")
            parts = [f"[{mid}]", "ocr", f'"{txt}"'] + ([coord] if coord else [])
        else:
            role = str(m.get("role") or "Control").strip() or "Control"
            name = _clean_inline_text(m.get("name") or m.get("text") or "")
            acts = [str(a) for a in (m.get("actions") or []) if a]
            parts = [f"[{mid}]", "uia", role] + ([f'"{name}"'] if name else []) + ([coord] if coord else []) + ([",".join(acts)] if acts else [])
        lines.append(" ".join(parts))
    return "\n".join(lines)


# ─────────────────────────── 2. M6-1 Set-of-Mark 视觉叠加 ───────────────────────────

def _normalize_pil_format(fmt: str | None, fallback: str = "PNG") -> tuple[str, str]:
    raw = str(fmt or "").strip().lower()
    if raw in {"jpg", "jpeg", "image/jpeg", "image/jpg"}:
        return "JPEG", "image/jpeg"
    if raw in {"webp", "image/webp"}:
        return "WEBP", "image/webp"
    if raw in {"png", "image/png"}:
        return "PNG", "image/png"
    fb = str(fallback or "PNG").strip().upper()
    return ("JPEG", "image/jpeg") if fb == "JPEG" else (("WEBP", "image/webp") if fb == "WEBP" else ("PNG", "image/png"))


def overlay_set_of_mark(
    image_bytes: bytes,
    marks: list[dict] | None,
    *,
    window_size: tuple[int, int] | list[int] | None = None,
    image_scale: float | None = None,
    fmt: str | None = None,
    quality: int = 82,
) -> bytes:
    """在截图上叠加半透明编号边界框与清晰角标 (`1`, `2`, ...)，按 `window_size` / `image_scale` 精确缩放，保留格式。"""
    if not image_bytes:
        return b""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return image_bytes
    try:
        with Image.open(io.BytesIO(image_bytes)) as src:
            orig_fmt = (src.format or "PNG").upper()
            base = src.convert("RGBA")
        img_w, img_h = base.size
        target_fmt, _ = _normalize_pil_format(fmt, fallback=orig_fmt)
        eff_q = max(20, min(95, int(quality or 82)))
        if img_w < 8 or img_h < 8 or not marks:
            if fmt is None:
                return image_bytes
            buf0 = io.BytesIO()
            kw0: dict[str, Any] = {"format": target_fmt}
            if target_fmt in {"JPEG", "WEBP"}:
                kw0["quality"] = eff_q
            if target_fmt in {"JPEG", "PNG"}:
                kw0["optimize"] = True
            base.convert("RGB").save(buf0, **kw0)
            return buf0.getvalue()

        sx = sy = 1.0
        if isinstance(window_size, (list, tuple)) and len(window_size) >= 2 and int(window_size[0] or 0) > 0 and int(window_size[1] or 0) > 0:
            sx, sy = float(img_w) / float(window_size[0]), float(img_h) / float(window_size[1])
        elif image_scale is not None and float(image_scale) > 0:
            sx = sy = float(image_scale)

        overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        placed_badges: list[tuple[int, int, int, int]] = []

        for idx_fb, mark in enumerate(marks, start=1):
            if not isinstance(mark, dict):
                continue
            rect = mark.get("rect")
            if not isinstance(rect, (list, tuple)) or len(rect) != 4:
                continue
            rx, ry, rw, rh = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
            if rw <= 0 or rh <= 0:
                continue
            x0 = max(0, min(img_w - 2, int(round(rx * sx))))
            y0 = max(0, min(img_h - 2, int(round(ry * sy))))
            x1 = max(x0 + 1, min(img_w - 1, int(round((rx + rw) * sx))))
            y1 = max(y0 + 1, min(img_h - 1, int(round((ry + rh) * sy))))

            num = int(mark.get("index") or 0)
            if num <= 0:
                m_num = re.search(r"(\d+)$", str(mark.get("markId") or ""))
                num = int(m_num.group(1)) if m_num else idx_fb
            label = str(num)
            pal = _OCR_PALETTE if str(mark.get("source") or "").lower() == "ocr" else _UIA_PALETTE
            r, g, b = pal[(num - 1) % len(pal)]
            draw.rectangle([x0, y0, x1, y1], fill=(r, g, b, 24), outline=(r, g, b, 225), width=2)

            try:
                tb = draw.textbbox((0, 0), label)
                tw, th = max(6, tb[2] - tb[0]), max(10, tb[3] - tb[1])
            except Exception:
                tw, th = 6 * len(label), 11
            bw_b, bh_b = tw + 8, th + 4
            bx0 = min(max(0, x0), max(0, img_w - bw_b - 1))
            by0 = min(max(0, (y0 - bh_b) if (y0 >= bh_b) else y0), max(0, img_h - bh_b - 1))
            for _ in range(4):
                if not any(not (bx0 + bw_b <= px0 or bx0 >= px1 or by0 + bh_b <= py0 or by0 >= py1) for px0, py0, px1, py1 in placed_badges):
                    break
                if bx0 + 2 * bw_b < img_w:
                    bx0 += bw_b + 2
                elif by0 + 2 * bh_b < img_h:
                    by0 += bh_b + 2
                else:
                    break
            bx1, by1 = min(img_w - 1, bx0 + bw_b), min(img_h - 1, by0 + bh_b)
            placed_badges.append((bx0, by0, bx1, by1))
            draw.rectangle([bx0, by0, bx1, by1], fill=(r, g, b, 238), outline=(14, 18, 24, 240), width=1)
            draw.text((bx0 + 4, by0 + 2), label, fill=(255, 255, 255, 255))

        merged = Image.alpha_composite(base, overlay).convert("RGB")
        buf = io.BytesIO()
        if target_fmt == "JPEG":
            merged.save(buf, format="JPEG", quality=eff_q, optimize=True)
        elif target_fmt == "WEBP":
            try:
                merged.save(buf, format="WEBP", quality=eff_q)
            except Exception:
                buf = io.BytesIO()
                merged.save(buf, format="PNG", optimize=True)
        else:
            merged.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        return image_bytes


def extract_data_url_bytes(data_url: Any) -> bytes | None:
    raw = str(data_url or "")
    if not raw.startswith("data:image/") or ";base64," not in raw:
        return None
    try:
        return base64.b64decode(raw.split(";base64,", 1)[1])
    except Exception:
        return None


def overlay_set_of_mark_data_url(
    data_url: str,
    marks: list[dict] | None,
    *,
    window_size: tuple[int, int] | list[int] | None = None,
    image_scale: float | None = None,
    fmt: str | None = None,
) -> tuple[str, bytes | None, str]:
    raw = str(data_url or "")
    if not raw.startswith("data:image/") or ";base64," not in raw:
        return raw, None, ""
    header, b64 = raw.split(";base64,", 1)
    orig_mime = header[5:].strip().lower() if header.startswith("data:") else "image/png"
    target_fmt, out_mime = _normalize_pil_format(fmt or orig_mime, fallback="PNG")
    try:
        img_bytes = base64.b64decode(b64)
    except Exception:
        return raw, None, orig_mime
    out_bytes = overlay_set_of_mark(img_bytes, marks, window_size=window_size, image_scale=image_scale, fmt=target_fmt)
    if not out_bytes:
        return raw, None, orig_mime
    if out_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        out_mime = "image/png"
    elif out_bytes[:3] == b"\xff\xd8\xff":
        out_mime = "image/jpeg"
    elif out_bytes[:4] == b"RIFF" and out_bytes[8:12] == b"WEBP":
        out_mime = "image/webp"
    return f"data:{out_mime};base64," + base64.b64encode(out_bytes).decode("ascii"), out_bytes, out_mime


def apply_som_to_observe_result(res: dict, marks: list[dict], *, window_size: tuple[int, int] | list[int] | None = None) -> dict:
    img = res.get("image") if isinstance(res.get("image"), dict) else None
    if img and img.get("data_url") and not img.get("setOfMark"):
        img_scale = img.get("imageScale") if img.get("imageScale") is not None else res.get("imageScale")
        new_url, out_bytes, out_mime = overlay_set_of_mark_data_url(
            str(img["data_url"]), marks, window_size=window_size, image_scale=img_scale,
            fmt=img.get("format") or res.get("format") or img.get("mime"),
        )
        if out_bytes is not None:
            img["data_url"] = new_url
            img["bytes"] = len(out_bytes)
            img["hash"] = hashlib.sha256(out_bytes).hexdigest()
            img["setOfMark"] = True
            if out_mime:
                img["mime"] = out_mime
                img["format"] = out_mime.split("/", 1)[-1].upper()
    res["setOfMark"] = True
    res["markCount"] = len(marks)
    res["marksCompact"] = format_marks_compact(marks)
    return res


# ─────────────────────────── 3. M6-1 严格快照绑定与 Mark 解析（继承 M1-1） ───────────────────────────

def clear_session_marks(session_id: str | None = None) -> None:
    with _MARKS_LOCK:
        if session_id is None:
            _SESSION_SNAPSHOT_MARKS.clear()
        else:
            _SESSION_SNAPSHOT_MARKS.pop(str(session_id), None)


def store_session_snapshot_marks(
    session_id: str, target_id: str, snapshot_version: str, marks: list[dict], *, win_meta: dict | None = None,
) -> None:
    sv = str(snapshot_version or "").strip()
    if not sv:
        return
    wm = win_meta if isinstance(win_meta, dict) else {}
    entry = {
        "targetId": str(target_id or ""), "hwnd": wm.get("hwnd"), "pid": wm.get("pid"),
        "windowCreatedAt": wm.get("windowCreatedAt"),
        "marks": {str(m["markId"]): dict(m) for m in (marks or []) if isinstance(m, dict) and m.get("markId")},
    }
    with _MARKS_LOCK:
        if len(_SESSION_SNAPSHOT_MARKS) >= _MAX_MARK_SESSIONS and session_id not in _SESSION_SNAPSHOT_MARKS:
            _SESSION_SNAPSHOT_MARKS.pop(next(iter(_SESSION_SNAPSHOT_MARKS)), None)
        s_map = _SESSION_SNAPSHOT_MARKS.setdefault(session_id, {})
        s_map[sv] = entry
        while len(s_map) > _MAX_MARK_SNAPSHOTS_PER_SESSION:
            s_map.pop(next(iter(s_map)), None)


def _stale_err(msg: str) -> dict:
    return {"ok": False, "errorCode": "stale_snapshot", "reason": "stale_snapshot", "staleSnapshot": True, "inputOccupied": False, "error": msg}


def _unknown_mark_err(mark: str, sv: str) -> dict:
    return {"ok": False, "errorCode": "unknown_mark", "reason": "unknown_mark", "inputOccupied": False, "error": f"快照 {sv} 中不存在标记 {mark}，请重新观测。"}


def resolve_helper_snapshot_mark(snapshots: dict, *, snapshot_version: str, hwnd: int, mark: str) -> dict:
    sv, mk = str(snapshot_version or "").strip(), str(mark or "").strip()
    if not sv:
        return _stale_err("使用 mark 操作必须传入 snapshot_version，拒绝回落到最新快照；请先重新观测。")
    snap = (snapshots or {}).get(sv)
    if not isinstance(snap, dict):
        return _stale_err(f"快照版本 {sv} 已失效或已从缓存淘汰（或助手已重启），请先重新调用 desktop_observe。")
    if int(snap.get("hwnd") or 0) != int(hwnd):
        return _stale_err(f"快照版本 {sv} 与当前目标窗口不匹配，请先重新调用 desktop_observe。")
    mark_entry = (snap.get("marks") or {}).get(mk)
    return {"ok": True, "mark": dict(mark_entry)} if isinstance(mark_entry, dict) else _unknown_mark_err(mk, sv)


def resolve_session_mark(
    session_id: str, target_id: str, *, snapshot_version: str, mark: str, win_meta: dict | None = None,
) -> dict:
    sv, mk = str(snapshot_version or "").strip(), str(mark or "").strip()
    if not sv:
        return _stale_err("使用 mark 操作必须传入 snapshot_version，拒绝回落到最新快照；请先重新调用 desktop_observe(set_of_mark=true)。")
    with _MARKS_LOCK:
        raw_snap = (_SESSION_SNAPSHOT_MARKS.get(session_id) or {}).get(sv)
        snap = dict(raw_snap) if isinstance(raw_snap, dict) else None
    if not isinstance(snap, dict):
        return _stale_err(f"快照版本 {sv} 已失效或已从缓存淘汰，请先重新调用 desktop_observe(set_of_mark=true)。")
    if str(snap.get("targetId") or "") != str(target_id or ""):
        return _stale_err(f"快照版本 {sv} 与当前目标窗口不匹配，请先重新观测。")
    wm = win_meta if isinstance(win_meta, dict) else {}
    for id_key in ("hwnd", "pid", "windowCreatedAt"):
        old_v, new_v = snap.get(id_key), wm.get(id_key)
        if old_v is not None and new_v is not None and str(old_v) != str(new_v):
            return _stale_err(f"目标窗口身份已变化（{id_key} 不一致），旧快照 {sv} 已作废，请先重新观测。")
    mark_entry = (snap.get("marks") or {}).get(mk)
    return {"ok": True, "mark": dict(mark_entry)} if isinstance(mark_entry, dict) else _unknown_mark_err(mk, sv)


def attach_observe_som(
    session_id: str, target_id: str, res: dict, *, win_meta: dict | None = None, raw_controls: list[dict] | None = None,
) -> list[dict]:
    bounds = res.get("bounds") or res.get("windowBounds")
    origin: tuple[int, int] | None = None
    win_w, win_h = int(res.get("windowWidth") or 0), int(res.get("windowHeight") or 0)
    if isinstance(bounds, dict):
        if "x" in bounds or "y" in bounds:
            origin = (int(bounds.get("x") or 0), int(bounds.get("y") or 0))
        win_w = win_w or int(bounds.get("w") or bounds.get("width") or 0)
        win_h = win_h or int(bounds.get("h") or bounds.get("height") or 0)
    elif isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
        origin = (int(bounds[0] or 0), int(bounds[1] or 0))
        win_w, win_h = win_w or int(bounds[2] or 0), win_h or int(bounds[3] or 0)
    win_size = (win_w, win_h) if (win_w > 0 and win_h > 0) else None
    ctrls = raw_controls if raw_controls is not None else (res.get("controls") if isinstance(res.get("controls"), list) else (res.get("elements") or []))
    ocr_lines = res.get("ocrLines") if isinstance(res.get("ocrLines"), list) else []
    marks = build_unified_mark_map(ctrls, ocr_lines, window_origin=origin, window_size=win_size)
    snap_ver = str(res.get("snapshotVersion") or "").strip()
    if snap_ver:
        store_session_snapshot_marks(session_id, target_id, snap_ver, marks, win_meta=win_meta)
    apply_som_to_observe_result(res, marks, window_size=win_size)
    return marks


def resolve_mark_action_params(
    mark_entry: dict, *, action_l: str, element_id: str, value: str, text: str, type_text: str,
) -> dict:
    src = str(mark_entry.get("source") or "uia").lower()
    raw_label = str(mark_entry.get("name") or mark_entry.get("text") or "").strip()
    if src == "uia":
        acts = [str(a) for a in (mark_entry.get("actions") or []) if a]
        eff_val, eff_act = value, action_l
        if eff_act in {"", "click", "click_at"}:
            if (value or text or type_text) and "set_value" in acts:
                eff_act, eff_val = "set_value", (value or text or type_text)
            else:
                eff_act = next((p for p in ("invoke", "select", "toggle", "expand", "set_value", "scroll") if p in acts), "invoke")
        elif eff_act == "set_value" and not eff_val:
            eff_val = text or type_text
        return {
            "source": "uia", "action_l": eff_act, "element_id": str(mark_entry.get("elementId") or element_id or "").strip(),
            "value": eff_val, "raw_label": raw_label, "aid": str(mark_entry.get("aid") or ""),
        }
    cx, cy = int((mark_entry.get("center") or [0, 0])[0]), int((mark_entry.get("center") or [0, 0])[1])
    eff_act = "click_at" if action_l in {"", "invoke", "select", "toggle", "set_value", "type_text", "paste_text"} else action_l
    eff_type = (type_text or value or text) if action_l in {"set_value", "type_text", "paste_text"} else type_text
    return {
        "source": "ocr", "action_l": eff_act, "x": cx, "y": cy, "type_text": eff_type,
        "coord_space": "window", "relative_to_window": True, "raw_label": raw_label,
    }


# ─────────────────────────── 4. M6-2 黑屏/纯色检测与 WGC 单窗回退 ───────────────────────────

def set_wgc_capture_hook(hook: Callable[[int, float], dict] | None) -> Callable[[int, float], dict] | None:
    global _WGC_CAPTURE_HOOK
    prev, _WGC_CAPTURE_HOOK = _WGC_CAPTURE_HOOK, hook
    return prev


def set_display_affinity_hook(hook: Callable[[int], dict] | None) -> Callable[[int], dict] | None:
    global _AFFINITY_HOOK
    prev, _AFFINITY_HOOK = _AFFINITY_HOOK, hook
    return prev


def _inspect_png_stdlib(image_bytes: bytes) -> dict:
    if len(image_bytes) < 24 or image_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return {"blank": True, "kind": "black", "meanLuma": 0.0, "maxLuma": 0.0, "stdDev": 0.0, "uniqueSampledColors": 0}
    pos, width, height, color_type, idat = 8, 0, 0, 0, bytearray()
    while pos + 8 <= len(image_bytes):
        ln = struct.unpack(">I", image_bytes[pos:pos + 4])[0]
        tag, chunk = image_bytes[pos + 4:pos + 8], image_bytes[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if tag == b"IHDR" and len(chunk) >= 13:
            width, height, _bd, color_type = struct.unpack(">IIBB", chunk[:10])
        elif tag == b"IDAT":
            idat.extend(chunk)
        elif tag == b"IEND":
            break
    if width <= 0 or height <= 0 or not idat:
        return {"blank": True, "kind": "black", "meanLuma": 0.0, "maxLuma": 0.0, "stdDev": 0.0, "uniqueSampledColors": 0}
    bpp = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type, 3)
    try:
        raw = zlib.decompress(bytes(idat))
    except Exception:
        return {"blank": False, "kind": "ok", "meanLuma": 128.0, "maxLuma": 255.0, "stdDev": 50.0, "uniqueSampledColors": 9}
    row_bytes = width * bpp
    stride, sy, sx = 1 + row_bytes, max(1, height // 64), max(1, width // 64)
    lumas: list[float] = []
    colors: set[tuple[int, ...]] = set()
    prev = bytearray(row_bytes)
    for y in range(height):
        off = y * stride
        if off + stride > len(raw):
            break
        flt = raw[off]
        cur = bytearray(raw[off + 1:off + stride])
        if flt == 1:
            for i in range(bpp, row_bytes):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif flt == 2:
            for i in range(row_bytes):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif flt == 3:
            for i in range(row_bytes):
                a = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(row_bytes):
                a = cur[i - bpp] if i >= bpp else 0
                b_v = prev[i]
                c_v = prev[i - bpp] if i >= bpp else 0
                p_v = a + b_v - c_v
                pa, pb, pc = abs(p_v - a), abs(p_v - b_v), abs(p_v - c_v)
                pr = a if (pa <= pb and pa <= pc) else (b_v if pb <= pc else c_v)
                cur[i] = (cur[i] + pr) & 0xFF
        prev = cur
        if (y % sy) != 0:
            continue
        for x in range(0, width, sx):
            p = x * bpp
            if bpp >= 3:
                r, g, b = cur[p], cur[p + 1], cur[p + 2]
                lumas.append(0.299 * r + 0.587 * g + 0.114 * b)
                if len(colors) <= 8:
                    colors.add((r, g, b))
            else:
                lumas.append(float(cur[p]))
                if len(colors) <= 8:
                    colors.add((cur[p],))
    if not lumas:
        return {"blank": False, "kind": "ok", "meanLuma": 128.0, "maxLuma": 255.0, "stdDev": 50.0, "uniqueSampledColors": 9}
    mean_l = sum(lumas) / len(lumas)
    max_l = max(lumas)
    std_l = math.sqrt(max(0.0, sum((v - mean_l) ** 2 for v in lumas) / len(lumas)))
    uniq = len(colors)
    kind, is_blank = ("black", True) if max_l <= 3.0 else (("uniform", True) if (std_l < 0.8 and uniq <= 2) else ("ok", False))
    return {"blank": is_blank, "kind": kind, "meanLuma": round(mean_l, 3), "maxLuma": round(max_l, 3), "stdDev": round(std_l, 4), "uniqueSampledColors": uniq}


def inspect_frame_blankness(image_bytes: bytes | Any) -> dict:
    """快速亮度与方差检测：识别纯黑帧 (`max_luma <= 3`) 与纯白/纯色空帧 (`std_dev < 0.8` 且 `unique_sampled_colors <= 2`)。"""
    if image_bytes is None or (isinstance(image_bytes, (bytes, bytearray)) and not image_bytes):
        return {"blank": True, "kind": "black", "meanLuma": 0.0, "maxLuma": 0.0, "stdDev": 0.0, "uniqueSampledColors": 0}
    try:
        from PIL import Image, ImageStat
    except Exception:
        return _inspect_png_stdlib(bytes(image_bytes)) if isinstance(image_bytes, (bytes, bytearray)) else {
            "blank": False, "kind": "ok", "meanLuma": 128.0, "maxLuma": 255.0, "stdDev": 50.0, "uniqueSampledColors": 9,
        }
    try:
        if isinstance(image_bytes, Image.Image):
            rgb = image_bytes.convert("RGB")
        else:
            with Image.open(io.BytesIO(image_bytes)) as opened:
                rgb = opened.convert("RGB")
        stat = ImageStat.Stat(rgb.convert("L"))
        min_l, max_l = stat.extrema[0]
        mean_l, std_l = float(stat.mean[0]), float(stat.stddev[0])
        if max_l <= 3:
            return {
                "blank": True, "kind": "black", "meanLuma": round(mean_l, 3),
                "maxLuma": round(float(max_l), 3), "minLuma": round(float(min_l), 3),
                "stdDev": round(std_l, 4), "uniqueSampledColors": 1 if min_l == max_l else 2,
            }
        uniq = 9
        if std_l < 0.8:
            cols = rgb.getcolors(maxcolors=8)
            uniq = len(cols) if cols is not None else 9
        is_uniform = bool(std_l < 0.8 and uniq <= 2)
        return {
            "blank": is_uniform, "kind": "uniform" if is_uniform else "ok",
            "meanLuma": round(mean_l, 3), "maxLuma": round(float(max_l), 3),
            "minLuma": round(float(min_l), 3), "stdDev": round(std_l, 4), "uniqueSampledColors": int(uniq),
        }
    except Exception:
        return _inspect_png_stdlib(bytes(image_bytes)) if isinstance(image_bytes, (bytes, bytearray)) else {
            "blank": False, "kind": "ok", "meanLuma": 128.0, "maxLuma": 255.0, "stdDev": 50.0, "uniqueSampledColors": 9,
        }


def get_window_display_affinity(hwnd: int, *, user32=None) -> dict:
    """查询目标窗口的 `GetWindowDisplayAffinity`（识别 `WDA_MONITOR` / `WDA_EXCLUDEFROMCAPTURE`）。"""
    if _AFFINITY_HOOK is not None:
        try:
            res = _AFFINITY_HOOK(int(hwnd))
            if isinstance(res, dict):
                return dict(res)
        except Exception:
            pass
    if not IS_WINDOWS or not hwnd or int(hwnd) <= 0:
        return {"ok": False, "affinity": 0, "protected": False, "mode": "none"}
    try:
        u32 = user32 if user32 is not None else ctypes.windll.user32
        fn = getattr(u32, "GetWindowDisplayAffinity", None)
        if fn is None:
            return {"ok": False, "affinity": 0, "protected": False, "mode": "none"}
        aff = wt.DWORD(0)
        ok = bool(fn(wt.HWND(int(hwnd)), ctypes.byref(aff)))
        val = int(aff.value) if ok else 0
        mode = {WDA_EXCLUDEFROMCAPTURE: "exclude_from_capture", WDA_MONITOR: "monitor", WDA_NONE: "none"}.get(val, "other")
        return {"ok": ok, "affinity": val, "protected": bool(ok and val != WDA_NONE), "mode": mode}
    except Exception:
        return {"ok": False, "affinity": 0, "protected": False, "mode": "none"}


_WGC_PS_SCRIPT = r"""
param([long]$HwndValue, [string]$OutPath, [int]$TimeoutMs = 2800)
$ErrorActionPreference = 'Stop'
$code = @"
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
using Windows.Graphics.Capture;
using Windows.Graphics.DirectX;
using Windows.Graphics.DirectX.Direct3D11;
using Windows.Graphics.Imaging;
using Windows.Storage.Streams;
public static class ModotWgcSingleWindow {
    [ComImport, Guid("3628E81B-3CAC-4C60-B7F4-23CE0E0C3356"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IGraphicsCaptureItemInterop { int CreateForWindow(IntPtr window, ref Guid iid, out IntPtr result); }
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint fl, IntPtr lv, uint lc, uint sdk, out IntPtr dev, out int f, out IntPtr ctx);
    [DllImport("d3d11.dll")] static extern int CreateDirect3D11DeviceFromDXGIDevice(IntPtr dxgi, out IntPtr gdev);
    [DllImport("combase.dll", PreserveSig = true)] static extern int RoGetActivationFactory([MarshalAs(UnmanagedType.HString)] string cid, ref Guid iid, out IntPtr fac);
    public static string CaptureWindowPng(long hwndLong, string outPath, int timeoutMs) {
        if (!GraphicsCaptureSession.IsSupported()) return "UNSUPPORTED";
        Guid ii = new Guid("3628E81B-3CAC-4C60-B7F4-23CE0E0C3356"), itIid = new Guid("79C3F95B-31F7-4EC2-A464-632EF5D30760");
        IntPtr facPtr, itemPtr;
        int hr = RoGetActivationFactory("Windows.Graphics.Capture.GraphicsCaptureItem", ref ii, out facPtr);
        if (hr != 0 || facPtr == IntPtr.Zero) return "FACTORY_ERR";
        var interop = (IGraphicsCaptureItemInterop)Marshal.GetObjectForIUnknown(facPtr); Marshal.Release(facPtr);
        hr = interop.CreateForWindow(new IntPtr(hwndLong), ref itIid, out itemPtr);
        if (hr != 0 || itemPtr == IntPtr.Zero) return ((uint)hr == 0x80070005) ? "PROTECTED" : "ITEM_ERR";
        var item = (GraphicsCaptureItem)Marshal.GetObjectForIUnknown(itemPtr); Marshal.Release(itemPtr);
        if (item.Size.Width <= 0 || item.Size.Height <= 0) return "EMPTY_SIZE";
        IntPtr d3dDev, d3dCtx, dxgiPtr, winrtDev; int fl;
        if (D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20, IntPtr.Zero, 0, 7, out d3dDev, out fl, out d3dCtx) != 0) return "D3D_ERR";
        Guid dxgiIid = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
        hr = Marshal.QueryInterface(d3dDev, ref dxgiIid, out dxgiPtr);
        if (hr != 0) { Marshal.Release(d3dCtx); Marshal.Release(d3dDev); return "DXGI_ERR"; }
        hr = CreateDirect3D11DeviceFromDXGIDevice(dxgiPtr, out winrtDev);
        Marshal.Release(dxgiPtr); Marshal.Release(d3dCtx); Marshal.Release(d3dDev);
        if (hr != 0) return "WINRT_DEV_ERR";
        var device = (IDirect3DDevice)Marshal.GetObjectForIUnknown(winrtDev); Marshal.Release(winrtDev);
        var tcs = new TaskCompletionSource<byte[]>();
        using (var pool = Direct3D11CaptureFramePool.CreateFreeThreaded(device, DirectXPixelFormat.B8G8R8A8UIntNormalized, 1, item.Size))
        using (var session = pool.CreateCaptureSession(item)) {
            pool.FrameArrived += (s, a) => {
                try {
                    using (var f = s.TryGetNextFrame()) {
                        if (f == null) return;
                        using (var sb = SoftwareBitmap.CreateCopyFromSurfaceAsync(f.Surface).AsTask().GetAwaiter().GetResult())
                        using (var ras = new InMemoryRandomAccessStream()) {
                            var enc = BitmapEncoder.CreateAsync(BitmapEncoder.PngEncoderId, ras).AsTask().GetAwaiter().GetResult();
                            enc.SetSoftwareBitmap(sb); enc.FlushAsync().AsTask().GetAwaiter().GetResult(); ras.Seek(0);
                            var bytes = new byte[ras.Size]; var r = new DataReader(ras.GetInputStreamAt(0));
                            r.LoadAsync((uint)ras.Size).AsTask().GetAwaiter().GetResult(); r.ReadBytes(bytes); tcs.TrySetResult(bytes);
                        }
                    }
                } catch (Exception ex) { tcs.TrySetException(ex); }
            };
            session.StartCapture();
            if (!tcs.Task.Wait(Math.Max(400, timeoutMs))) return "TIMEOUT";
            File.WriteAllBytes(outPath, tcs.Task.Result); return "OK";
        }
    }
}
"@
$w = Join-Path $env:SystemRoot 'System32\WinMetadata'
$rt = [System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeMarshal].Assembly.Location
Add-Type -TypeDefinition $code -ReferencedAssemblies @((Join-Path $w 'Windows.Graphics.winmd'),(Join-Path $w 'Windows.Storage.winmd'),(Join-Path $w 'Windows.Foundation.winmd'),$rt) -Language CSharp
Write-Output ([ModotWgcSingleWindow]::CaptureWindowPng($HwndValue, $OutPath, $TimeoutMs))
"""


def _protected_err(method: str, *, blank: dict | None = None, affinity: dict | None = None, err: str = "") -> dict:
    out: dict[str, Any] = {
        "ok": False, "captureProtected": True, "protected": True, "captureMethod": method,
        "errorCode": "capture_protected", "error": err or CAPTURE_PROTECTED_ERROR,
    }
    if blank is not None:
        out["blankCheck"] = blank
    if affinity is not None:
        out["displayAffinity"] = affinity
    return out


def _run_winrt_wgc_single_window(hwnd: int, *, timeout_sec: float = 3.5) -> dict:
    """在严格超时内通过 WinRT `CreateForWindow` 仅捕获单窗（绝不抓整屏）。"""
    if not IS_WINDOWS:
        return {"ok": False, "captureMethod": "wgc", "errorCode": "wgc_unsupported_os", "error": "仅支持 Windows"}
    t_sec = max(0.5, min(10.0, float(timeout_sec or 3.5)))
    tmp_dir = Path(tempfile.mkdtemp(prefix="modot-wgc-"))
    ps_file, out_file = tmp_dir / "wgc_single.ps1", tmp_dir / "frame.png"
    try:
        ps_file.write_text(_WGC_PS_SCRIPT, encoding="utf-8")
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ps_file), "-HwndValue", str(int(hwnd)), "-OutPath", str(out_file),
             "-TimeoutMs", str(max(400, int((t_sec - 0.5) * 1000)))],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=t_sec, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout = (proc.stdout or "").strip()
        if "PROTECTED" in stdout:
            return _protected_err("wgc")
        if proc.returncode == 0 and "OK" in stdout and out_file.is_file():
            data = out_file.read_bytes()
            if data:
                return {"ok": True, "pngBytes": data, "captureMethod": "wgc"}
        return {"ok": False, "captureMethod": "wgc", "errorCode": "wgc_unavailable", "error": stdout or (proc.stderr or "").strip()[:200] or "WGC 未返回有效帧"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "captureMethod": "wgc", "errorCode": "wgc_timeout", "error": "WGC 单窗捕获超时"}
    except Exception as exc:
        return {"ok": False, "captureMethod": "wgc", "errorCode": "wgc_unavailable", "error": str(exc)[:200]}
    finally:
        for p in (out_file, ps_file):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


def capture_window_wgc_fallback(
    hwnd: int,
    *,
    timeout_sec: float = 3.5,
    backend: Callable[[int, float], dict] | None = None,
    affinity_fn: Callable[[int], dict] | None = None,
) -> dict:
    """单窗 `Windows.Graphics.Capture` 回退采集（绝不抓全屏），支持防截屏探测与可插拔测试钩子。"""
    if not hwnd or int(hwnd) <= 0:
        return {"ok": False, "captureMethod": "wgc", "errorCode": "invalid_hwnd", "error": "无效窗口句柄"}
    aff = (affinity_fn or get_window_display_affinity)(int(hwnd))
    if isinstance(aff, dict) and aff.get("protected"):
        return _protected_err("wgc", affinity=aff)
    fn = backend if callable(backend) else _WGC_CAPTURE_HOOK
    if fn is not None:
        try:
            raw = fn(int(hwnd), float(timeout_sec))
        except Exception as exc:
            raw = {"ok": False, "errorCode": "wgc_error", "error": str(exc)[:200]}
        res = dict(raw) if isinstance(raw, dict) else {"ok": False, "errorCode": "wgc_invalid_result"}
    else:
        res = _run_winrt_wgc_single_window(int(hwnd), timeout_sec=timeout_sec)

    res["captureMethod"] = "wgc"
    if res.get("protected") or res.get("captureProtected") or res.get("errorCode") == "capture_protected":
        return _protected_err("wgc", err=str(res.get("error") or ""))
    if res.get("ok") and isinstance(res.get("pngBytes"), (bytes, bytearray)) and res["pngBytes"]:
        png_bytes = bytes(res["pngBytes"])
        blank = inspect_frame_blankness(png_bytes)
        if blank["kind"] == "black":
            return _protected_err("wgc", blank=blank)
        res["pngBytes"] = png_bytes
        res["blankCheck"] = blank
        return res
    res.setdefault("ok", False)
    res.setdefault("errorCode", "wgc_unavailable")
    return res


def _crop_bgra(bgra: bytes, w: int, h: int, crop_bounds: list[int] | tuple[int, int, int, int]) -> tuple[bytes, int, int, int, int]:
    cx, cy, cw, ch = [int(v) for v in crop_bounds[:4]]
    x0, y0 = max(0, min(w - 1, cx)), max(0, min(h - 1, cy))
    x1, y1 = max(x0 + 1, min(w, x0 + max(1, cw))), max(y0 + 1, min(h, y0 + max(1, ch)))
    out_w, out_h = x1 - x0, y1 - y0
    cropped = bytearray(out_w * out_h * 4)
    src_s, dst_s = w * 4, out_w * 4
    for row_i in range(out_h):
        s_off, d_off = (y0 + row_i) * src_s + x0 * 4, row_i * dst_s
        cropped[d_off:d_off + dst_s] = bgra[s_off:s_off + dst_s]
    return bytes(cropped), x0, y0, out_w, out_h


def _crop_png_bytes(png_bytes: bytes, crop_bounds: list[int] | tuple[int, int, int, int]) -> tuple[bytes, int, int, int, int]:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(png_bytes)) as src:
            w, h = src.size
            cx, cy, cw, ch = [int(v) for v in crop_bounds[:4]]
            x0, y0 = max(0, min(w - 1, cx)), max(0, min(h - 1, cy))
            x1, y1 = max(x0 + 1, min(w, x0 + max(1, cw))), max(y0 + 1, min(h, y0 + max(1, ch)))
            buf = io.BytesIO()
            src.crop((x0, y0, x1, y1)).save(buf, format="PNG", optimize=True)
            return buf.getvalue(), x0, y0, x1 - x0, y1 - y0
    except Exception:
        return png_bytes, 0, 0, 0, 0


def _inspect_bgra_fast(bgra: bytes, w: int, h: int, encode_png: Callable[[bytes, int, int], bytes]) -> dict:
    try:
        from PIL import Image
        return inspect_frame_blankness(Image.frombuffer("RGB", (w, h), bgra, "raw", "BGRX", 0, 1))
    except Exception:
        return inspect_frame_blankness(encode_png(bgra, w, h))


def verify_or_fallback_bgra(
    hwnd: int,
    bgra: bytes,
    w: int,
    h: int,
    *,
    crop_bounds: list[int] | tuple[int, int, int, int] | None = None,
    encode_png: Callable[[bytes, int, int], bytes],
    encode_output_png: bool = True,
    timeout_sec: float = 3.5,
    wgc_fn: Callable[..., dict] | None = None,
    affinity_fn: Callable[[int], dict] | None = None,
) -> dict:
    """PrintWindow 后置检测与 WGC 自动回退统一入口（供 `uia_observe.py` 与 `desktop_coop.py` 共用）。"""
    blank = _inspect_bgra_fast(bgra, w, h, encode_png)
    is_region = isinstance(crop_bounds, (list, tuple)) and len(crop_bounds) == 4
    if not blank["blank"]:
        crop_x, crop_y, out_w, out_h, final_bgra = 0, 0, w, h, bgra
        if is_region:
            final_bgra, crop_x, crop_y, out_w, out_h = _crop_bgra(bgra, w, h, crop_bounds)
        return {
            "ok": True, "pngBytes": (encode_png(final_bgra, out_w, out_h) if encode_output_png else b""),
            "bgra": final_bgra, "origWidth": out_w, "origHeight": out_h,
            "cropOrigin": [crop_x, crop_y], "captureMethod": "print_window", "blankCheck": blank,
        }

    aff = (affinity_fn or get_window_display_affinity)(int(hwnd))
    if isinstance(aff, dict) and aff.get("protected"):
        return _protected_err("print_window", blank=blank, affinity=aff)

    wgc = (wgc_fn if callable(wgc_fn) else capture_window_wgc_fallback)(int(hwnd), timeout_sec=timeout_sec)
    if isinstance(wgc, dict) and (wgc.get("protected") or wgc.get("captureProtected") or wgc.get("errorCode") == "capture_protected"):
        return _protected_err("wgc_fallback", blank=wgc.get("blankCheck") or blank, err=str(wgc.get("error") or ""))
    if isinstance(wgc, dict) and wgc.get("ok") and wgc.get("pngBytes"):
        wgc_png = bytes(wgc["pngBytes"])
        wgc_blank = wgc.get("blankCheck") if isinstance(wgc.get("blankCheck"), dict) else inspect_frame_blankness(wgc_png)
        if wgc_blank.get("kind") == "black":
            return _protected_err("wgc_fallback", blank=wgc_blank)
        crop_x, crop_y, out_w, out_h = 0, 0, w, h
        if is_region:
            wgc_png, crop_x, crop_y, rw_c, rh_c = _crop_png_bytes(wgc_png, crop_bounds)
            if rw_c > 0 and rh_c > 0:
                out_w, out_h = rw_c, rh_c
        else:
            try:
                from PIL import Image
                with Image.open(io.BytesIO(wgc_png)) as im_w:
                    out_w, out_h = im_w.size
            except Exception:
                pass
        out_ok: dict[str, Any] = {
            "ok": True, "pngBytes": wgc_png, "origWidth": out_w, "origHeight": out_h,
            "cropOrigin": [crop_x, crop_y], "captureMethod": "wgc_fallback",
            "blankCheck": wgc_blank, "fallbackFrom": blank["kind"],
        }
        if wgc_blank.get("blank"):
            out_ok["blankWarning"] = wgc_blank.get("kind")
        return out_ok

    if blank["kind"] == "black":
        out_p = _protected_err("print_window", blank=blank)
        out_p["wgcError"] = wgc.get("errorCode") if isinstance(wgc, dict) else "wgc_unavailable"
        return out_p
    crop_x, crop_y, out_w, out_h, final_bgra = 0, 0, w, h, bgra
    if is_region:
        final_bgra, crop_x, crop_y, out_w, out_h = _crop_bgra(bgra, w, h, crop_bounds)
    return {
        "ok": True, "pngBytes": (encode_png(final_bgra, out_w, out_h) if encode_output_png else b""),
        "bgra": final_bgra, "origWidth": out_w, "origHeight": out_h, "cropOrigin": [crop_x, crop_y],
        "captureMethod": "print_window", "blankWarning": blank["kind"], "blankCheck": blank,
    }
