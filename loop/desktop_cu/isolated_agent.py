#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone loopback JSON-RPC desktop agent for Modot isolated desktop backend (M6-7).

Stdlib `ThreadingHTTPServer` bound strictly to `127.0.0.1` (or configured loopback host),
constant-time `hmac.compare_digest` 256-bit Bearer token auth, atomic `<bridge_file>`
descriptor, and pluggable drivers (`win_hidden_desktop`, `x11_xvfb`, `host_delegate`,
`virtual_canvas`). Zero top-level platform-only imports; importable on Windows/macOS/Linux.
"""
from __future__ import annotations

import argparse, base64, hashlib, hmac, io, json, os, re, secrets, shutil, signal, struct, subprocess, sys, threading, time, urllib.parse, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_REQUEST_BYTES = 4 * 1024 * 1024
DEFAULT_RESOLUTION = "1280x800"
_SENSITIVE_HINTS = (
    "1password", "bitwarden", "keepass", "lastpass", "dashlane", "keychain",
    "credential manager", "凭据管理器", "密码管理", "密码库", "网银", "支付宝",
    "微信支付", "收银台", "银行", "paypal", "stripe", "metamask", "incognito", "inprivate",
)
_SENSITIVE_EXE_STEMS = frozenset({
    "1password", "bitwarden", "keepass", "keepassxc", "lastpass", "dashlane",
    "alipay", "putty", "pageant", "openvpn", "wireguard", "electrum", "exodus",
})


def parse_resolution(raw: str | None) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{3,4})\s*[x×]\s*(\d{3,4})", str(raw or DEFAULT_RESOLUTION).strip().lower())
    return (max(320, min(3840, int(m.group(1)))), max(240, min(2160, int(m.group(2))))) if m else (1280, 800)


def _is_loopback_host(host: str) -> bool:
    return str(host or "").strip().lower().strip("[]") in {"127.0.0.1", "localhost", "::1"}


def _title_or_exe_sensitive(title: str = "", exe: str = "", app_name: str = "") -> bool:
    for raw_exe in (exe, app_name):
        name = str(raw_exe or "").strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
        name = name[:-4] if name.endswith((".exe", ".app")) else name
        if name in _SENSITIVE_EXE_STEMS:
            return True
    blob = f"{title or ''} {exe or ''} {app_name or ''}".lower()
    return any(h in blob for h in _SENSITIVE_HINTS)


def _encode_solid_png(width: int, height: int, rgb: tuple[int, int, int] = (24, 30, 42)) -> bytes:
    """Pure-stdlib PNG fallback when Pillow is unavailable."""
    w, h = max(1, int(width)), max(1, int(height))
    raw = (bytes([0]) + bytes([rgb[0] & 255, rgb[1] & 255, rgb[2] & 255]) * w) * h

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")


def _encode_pil_image(img: Any, *, fmt: str = "jpeg", quality: int = 82) -> tuple[bytes, str, str]:
    target = "jpeg" if str(fmt or "jpeg").strip().lower() == "jpg" else str(fmt or "jpeg").strip().lower()
    q, buf = max(30, min(95, int(quality))), io.BytesIO()
    if target == "jpeg":
        img.convert("RGB").save(buf, format="JPEG", quality=q, optimize=True)
        return buf.getvalue(), "image/jpeg", "JPEG"
    if target == "webp":
        try:
            img.convert("RGB").save(buf, format="WEBP", quality=q)
            return buf.getvalue(), "image/webp", "WEBP"
        except Exception:
            buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue(), "image/png", "PNG"


def _crop_and_scale_pil(
    img: Any, *, crop_bounds: list[int] | tuple[int, ...] | None = None,
    zoom_scale: float | None = None, max_long_edge: int | None = None,
) -> tuple[Any, list[int], float]:
    from PIL import Image

    w, h = img.size
    cx, cy, cw, is_crop = 0, 0, w, False
    if isinstance(crop_bounds, (list, tuple)) and len(crop_bounds) == 4:
        rx, ry, rw, rh = (int(v) for v in crop_bounds)
        x0, y0 = max(0, min(w - 1, rx)), max(0, min(h - 1, ry))
        x1, y1 = max(x0 + 1, min(w, rx + max(1, rw))), max(y0 + 1, min(h, ry + max(1, rh)))
        img, cx, cy, cw, is_crop = img.crop((x0, y0, x1, y1)), x0, y0, x1 - x0, True
    eff_zoom = float(zoom_scale) if (zoom_scale is not None and float(zoom_scale) > 1.05) else 1.0
    tw, th = img.size
    if eff_zoom > 1.05:
        z = min(4.0, eff_zoom)
        tw, th = max(1, int(round(tw * z))), max(1, int(round(th * z)))
    cap = 1568 if max_long_edge is None else max(0, int(max_long_edge))
    if cap > 0 and max(tw, th) > cap:
        ratio = float(cap) / float(max(tw, th))
        tw, th = max(1, int(round(tw * ratio))), max(1, int(round(th * ratio)))
    if (tw, th) != img.size:
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", getattr(Image, "BICUBIC", 1))
        img = img.resize((tw, th), resample)
    return img, [cx, cy], float(img.size[0]) / max(1.0, float(cw if is_crop else w))


def _encode_frame_bytes(pil_img: Any | None, fallback_wh: tuple[int, int], *, fmt: str = "jpeg", max_width: int = 960) -> tuple[bytes, str, int, int]:
    if pil_img is None:
        fw, fh = min(fallback_wh[0], max(320, int(max_width or 960))), min(fallback_wh[1], 600)
        return _encode_solid_png(fw, fh), "image/png", fw, fh
    scaled, _, _ = _crop_and_scale_pil(pil_img, max_long_edge=max(320, int(max_width or 960)))
    raw, mime, _ = _encode_pil_image(scaled, fmt=fmt)
    return raw, mime, scaled.size[0], scaled.size[1]


def _build_image_payload(
    img: Any | None, *, fallback_size: tuple[int, int], window_bounds: list[int],
    crop_bounds: list[int] | None = None, zoom_scale: float | None = None,
    max_long_edge: int | None = None, image_format: str | None = None,
    target_id: str = "", capture_mode: str = "window",
) -> dict[str, Any]:
    ww, wh = int(window_bounds[2]), int(window_bounds[3])
    if img is None:
        raw, mime, fmt = _encode_solid_png(*fallback_size), "image/png", "PNG"
        iw, ih, crop_origin, scale = fallback_size[0], fallback_size[1], [0, 0], float(fallback_size[0]) / max(1.0, float(ww))
    else:
        proc, crop_origin, scale = _crop_and_scale_pil(img, crop_bounds=crop_bounds, zoom_scale=zoom_scale, max_long_edge=max_long_edge)
        iw, ih = proc.size
        raw, mime, fmt = _encode_pil_image(proc, fmt=image_format or "jpeg")
    return {
        "ok": True, "width": iw, "height": ih, "imageWidth": iw, "imageHeight": ih,
        "windowWidth": ww, "windowHeight": wh, "imageScale": round(scale, 6),
        "pointsPerPixel": round(1.0 / max(1e-6, scale), 6), "cropOrigin": crop_origin,
        "windowBounds": {"x": window_bounds[0], "y": window_bounds[1], "w": ww, "h": wh},
        "bytes": len(raw), "hash": hashlib.sha256(raw).hexdigest(), "mime": mime, "format": fmt,
        "data_url": f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
        "source": {"kind": "desktop-capture", "targetId": target_id, "captureMode": capture_mode},
    }


def _target_row(
    wid: str, title: str, *, exe: str = "", app: str = "", pid: int | None = None,
    state: str = "visible", bounds: tuple[int, int, int, int] = (0, 0, 1280, 800),
    sensitive: bool | None = None, **extra: Any,
) -> dict[str, Any]:
    bx, by, bw, bh = (int(v) for v in bounds)
    is_sens = _title_or_exe_sensitive(title, exe, app) if sensitive is None else bool(sensitive)
    return {
        "windowId": wid, "title": title, "exe": exe, "processExe": exe, "appName": app,
        "pid": int(pid or os.getpid()), "state": state, "bounds": {"x": bx, "y": by, "w": bw, "h": bh},
        "windowWidth": bw, "windowHeight": bh, "sensitive": is_sens, **extra,
    }


# ─────────────────────────── Base Driver Protocol ───────────────────────────

class _AgentDriver:
    provider_id: str = "base"

    def __init__(self, *, width: int = 1280, height: int = 800, launch_command: str = "") -> None:
        self.width, self.height, self.launch_command = int(width), int(height), str(launch_command or "").strip()
        self.resolution = f"{self.width}x{self.height}"
        self.started_at = self.updated_at = time.time()
        self.last_action_label, self._lock = "隔离桌面已就绪", threading.RLock()

    def start(self) -> dict[str, Any]: return {"ok": True, "provider": self.provider_id}
    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]: return []
    def observe(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]: return {"ok": False, "errorCode": "not_implemented", "error": "observe not implemented"}
    def act(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]: return {"ok": False, "errorCode": "not_implemented", "error": "act not implemented"}
    def manage(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]: return {"ok": False, "errorCode": "not_implemented", "error": "manage not implemented"}
    def close(self) -> None: return None

    def health(self) -> dict[str, Any]:
        return {"ok": True, "ready": True, "provider": self.provider_id, "resolution": self.resolution, "width": self.width, "height": self.height,
                "pid": os.getpid(), "startedAt": self.started_at, "updatedAt": self.updated_at, "lastActionLabel": self.last_action_label}

    def capture_frame(self, window_id: str | None = None, *, fmt: str = "jpeg", max_width: int = 960) -> tuple[bytes, str, dict[str, Any]]:
        raw, mime, fw, fh = _encode_frame_bytes(None, (self.width, self.height), fmt=fmt, max_width=max_width)
        return raw, mime, {"windowId": window_id or "main", "title": "Isolated Desktop", "exe": "", "appName": "Isolated Desktop",
                           "width": fw, "height": fh, "resolution": self.resolution, "sensitive": False, "lastActionLabel": self.last_action_label, "updatedAt": self.updated_at}


# ─────────────────────────── 1. Virtual Canvas Driver ───────────────────────────

def _ctrl(eid: str, aid: str, name: str, role: str, patterns: list[str], rect: list[int], val: str = "") -> dict[str, Any]:
    return {"elementId": eid, "aid": aid, "name": name, "role": role, "controlType": role, "patterns": patterns, "relBounds": rect, "value": val, "enabled": True, "checked": False, "clickCount": 0}


def _default_canvas_controls() -> list[dict[str, Any]]:
    return [
        _ctrl("el_title_input", "input_title", "Document Title", "Edit", ["Value"], [40, 88, 440, 42]),
        _ctrl("el_notes_input", "input_notes", "Notes", "Edit", ["Value"], [40, 150, 560, 110], "Ready in isolated desktop"),
        _ctrl("el_preview_btn", "btn_preview", "Preview", "Button", ["Invoke"], [40, 286, 132, 42]),
        _ctrl("el_details_btn", "btn_details", "Details", "Button", ["Invoke"], [192, 286, 132, 42]),
        _ctrl("el_options_btn", "btn_options", "Options", "Button", ["Invoke"], [344, 286, 132, 42]),
        _ctrl("el_help_btn", "btn_help", "Help", "Button", ["Invoke"], [496, 286, 132, 42]),
        _ctrl("el_toggle_focus", "chk_focus_assist", "Focus Assist", "CheckBox", ["Toggle"], [40, 354, 210, 38], "off"),
        _ctrl("el_send_btn", "btn_send", "Send", "Button", ["Invoke"], [40, 424, 132, 42]),
        _ctrl("el_delete_btn", "btn_delete", "Delete", "Button", ["Invoke"], [192, 424, 132, 42]),
        _ctrl("el_pay_btn", "btn_pay", "Pay Now", "Button", ["Invoke"], [344, 424, 132, 42]),
    ]


class VirtualCanvasDriver(_AgentDriver):
    """Zero-GUI interactive PIL framebuffer & synthetic desktop window canvas."""

    provider_id = "virtual_canvas"

    def __init__(self, *, width: int = 1280, height: int = 800, launch_command: str = "") -> None:
        super().__init__(width=width, height=height, launch_command=launch_command)
        self._windows: dict[str, dict[str, Any]] = {"main": self._new_window("main")}
        self._active_window_id = "main"

    def _new_window(self, wid: str) -> dict[str, Any]:
        return {
            "windowId": wid, "title": "Modot Isolated Workspace", "exe": "isolated_canvas.exe",
            "appName": "Isolated Workspace", "pid": os.getpid(),
            "bounds": [0, 0, self.width, self.height], "normalBounds": [0, 0, self.width, self.height],
            "state": "visible", "sensitive": False, "controls": _default_canvas_controls(),
            "ocrLines": [], "pageText": "Isolated Workspace Ready", "focusedElementId": "el_notes_input",
            "scrollY": 0, "cursor": [120, 120], "statusBanner": "Isolated session ready (0 host input)", "eventSeq": 0,
        }

    def _get_win(self, window_id: str | None) -> dict[str, Any] | None:
        wid = str(window_id or "").strip() or self._active_window_id
        if wid in self._windows:
            return self._windows[wid]
        return next(iter(self._windows.values())) if (self._windows and wid in {"main", "desktop"}) else None

    def _is_win_sensitive(self, win: dict[str, Any]) -> bool:
        return bool(win.get("sensitive")) or _title_or_exe_sensitive(str(win.get("title") or ""), str(win.get("exe") or ""), str(win.get("appName") or ""))

    def _sync_controls(self, win: dict[str, Any]) -> list[dict[str, Any]]:
        bx, by = int(win["bounds"][0]), int(win["bounds"][1])
        return [{**c, "relBounds": [int(v) for v in (c.get("relBounds") or c.get("bounds") or [0, 0, 100, 32])[:4]],
                 "bounds": [bx + int((c.get("relBounds") or [0, 0, 100, 32])[0]), by + int((c.get("relBounds") or [0, 0, 100, 32])[1]),
                            int((c.get("relBounds") or [0, 0, 100, 32])[2]), int((c.get("relBounds") or [0, 0, 100, 32])[3])]}
                for c in (win.get("controls") or [])]

    def _build_ocr_lines(self, win: dict[str, Any]) -> list[dict[str, Any]]:
        explicit = win.get("ocrLines")
        if isinstance(explicit, list) and explicit:
            return [dict(x) if isinstance(x, dict) else {"text": str(x), "bounds": [20, 60, 300, 24]} for x in explicit]
        lines = [
            {"id": "ocr_title", "text": str(win.get("title") or ""), "bounds": [20, 12, 420, 28]},
            {"id": "ocr_status", "text": str(win.get("statusBanner") or ""), "bounds": [40, 500, 620, 28]},
        ]
        if win.get("pageText"):
            lines.append({"id": "ocr_page", "text": str(win["pageText"]), "bounds": [40, 540, 720, 36]})
        for idx, c in enumerate(win.get("controls") or []):
            rb = c.get("relBounds") or [0, 0, 100, 32]
            lbl, val = str(c.get("name") or ""), str(c.get("value") or "")
            txt = f"{lbl}: {val}" if (c.get("role") == "Edit" and val) else lbl
            if txt:
                lines.append({"id": f"ocr_c_{idx}", "text": txt, "bounds": [int(rb[0]), int(rb[1]), int(rb[2]), int(rb[3])],
                              "center": [int(rb[0] + rb[2] // 2), int(rb[1] + rb[3] // 2)]})
        return lines

    def _render_window_pil(self, win: dict[str, Any]) -> Any | None:
        try:
            from PIL import Image, ImageDraw
        except Exception:
            return None
        w, h, seq = max(320, int(win["bounds"][2])), max(240, int(win["bounds"][3])), int(win.get("eventSeq") or 0)
        im = Image.new("RGB", (w, h), (48, 22, 28) if self._is_win_sensitive(win) else (22, 27, 36))
        d = ImageDraw.Draw(im)
        d.rectangle([0, 0, w - 1, 46], fill=(33, 41, 54))
        d.line([(0, 46), (w - 1, 46)], fill=(64, 78, 99), width=2)
        d.text((18, 15), f"{win.get('title', 'Workspace')}  [#{seq} scroll:{win.get('scrollY', 0)}]", fill=(235, 240, 248))
        ax = 12 + ((seq * 29) % max(40, w - 60))
        d.rectangle([ax, 42, min(w - 4, ax + 36), 46], fill=(56, 189, 248))
        foc = str(win.get("focusedElementId") or "")
        for c in win.get("controls") or []:
            x0, y0, cw, ch = (int(v) for v in (c.get("relBounds") or [0, 0, 100, 32])[:4])
            x1, y1, role, clicks = min(w - 2, x0 + cw), min(h - 2, y0 + ch), str(c.get("role") or "Button"), int(c.get("clickCount") or 0)
            if role == "Edit":
                d.rectangle([x0, y0, x1, y1], fill=(15, 23, 42), outline=(56, 189, 248) if c.get("elementId") == foc else (90, 106, 130), width=2)
                d.text((x0 + 8, y0 + 10), f"{c.get('name', '')}: {c.get('value', '')}"[:64], fill=(226, 232, 240))
            elif role == "CheckBox":
                chk = bool(c.get("checked")) or str(c.get("value") or "").lower() in {"on", "true", "1"}
                d.rectangle([x0, y0 + 6, x0 + 24, y0 + 30], fill=(34, 197, 94) if chk else (51, 65, 85), outline=(148, 163, 184), width=2)
                d.text((x0 + 34, y0 + 10), f"{c.get('name', '')} [{'ON' if chk else 'OFF'}]", fill=(226, 232, 240))
            else:
                risky = str(c.get("name") or "").lower() in {"delete", "pay now", "send"}
                fill = ((153, 27, 27) if clicks % 2 else (120, 42, 48)) if risky else ((37, 99, 235) if clicks % 2 else (45, 58, 78))
                d.rectangle([x0, y0, x1, y1], fill=fill, outline=(148, 163, 184), width=2)
                d.text((x0 + 12, y0 + 12), f"{c.get('name', '')}{f' ({clicks})' if clicks else ''}"[:28], fill=(248, 250, 252))
        py = min(h - 90, 492)
        d.rectangle([32, py, w - 32, min(h - 16, py + 74)], fill=(28, 36, 48), outline=(71, 85, 105), width=1)
        d.text((44, py + 10), f"Status: {str(win.get('statusBanner') or '')[:96]}", fill=(125, 211, 252))
        d.text((44, py + 34), f"Text: {str(win.get('pageText') or '')[:96]}", fill=(203, 213, 225))
        cx, cy = (max(6, min(w - 6, int(v))) for v in (win.get("cursor") or [120, 120])[:2])
        d.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], outline=(250, 204, 21), width=2)
        return im

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]:
        q = str(query or "").strip().lower()
        with self._lock:
            return [
                _target_row(wid, str(win.get("title") or ""), exe=str(win.get("exe") or ""), app=str(win.get("appName") or ""),
                            pid=int(win.get("pid") or os.getpid()), state=str(win.get("state") or "visible"),
                            bounds=tuple(win["bounds"]), sensitive=self._is_win_sensitive(win), active=(wid == self._active_window_id))
                for wid, win in self._windows.items()
                if (include_minimized or win.get("state") != "minimized")
                and (not q or q in f"{win.get('title', '')} {win.get('appName', '')} {wid}".lower())
            ]

    def observe(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            win = self._get_win(window_id)
            if win is None:
                return {"ok": False, "errorCode": "window_not_found", "error": f"隔离窗口不存在：{window_id}"}
            if win.get("state") == "minimized":
                return {"ok": False, "errorCode": "window_minimized", "title": win.get("title") or "", "windowState": "minimized", "error": "目标隔离窗口处于最小化状态"}
            self._active_window_id = win["windowId"]
            controls, ocr_lines = self._sync_controls(win)[:max(1, int(params.get("max_nodes") or 160))], self._build_ocr_lines(win)
            bx, by, bw, bh = win["bounds"]
            bdict, cap_mode = {"x": bx, "y": by, "w": bw, "h": bh}, str(params.get("capture") or "none").strip().lower()
            res: dict[str, Any] = {
                **_target_row(win["windowId"], str(win.get("title") or ""), exe=str(win.get("exe") or ""), app=str(win.get("appName") or ""),
                              pid=int(win.get("pid") or os.getpid()), state=str(win.get("state") or "visible"),
                              bounds=(bx, by, bw, bh), sensitive=self._is_win_sensitive(win)),
                "ok": True, "windowState": str(win.get("state") or "visible"), "windowBounds": bdict,
                "controlCount": len(controls), "controls": controls, "ocrLines": ocr_lines,
                "ocrText": "\n".join(str(x.get("text") or "") for x in ocr_lines if x.get("text")),
                "pageText": str(win.get("pageText") or ""), "scrollY": int(win.get("scrollY") or 0), "captureMode": cap_mode,
            }
            if cap_mode in {"window", "region"}:
                res["image"] = _build_image_payload(
                    self._render_window_pil(win), fallback_size=(bw, bh), window_bounds=win["bounds"],
                    crop_bounds=params.get("crop_bounds") if cap_mode == "region" else None, zoom_scale=params.get("zoom_scale"),
                    max_long_edge=params.get("max_long_edge"), image_format=params.get("image_format"), target_id=str(params.get("targetId") or ""), capture_mode=cap_mode,
                )
            return res

    def _find_ctrl(self, win: dict[str, Any], *, eid: str = "", aid: str = "", name: str = "", x: int | None = None, y: int | None = None) -> dict[str, Any] | None:
        ctrls = win.get("controls") or []
        if eid: return next((c for c in ctrls if str(c.get("elementId") or "") == eid), None)
        if aid: return next((c for c in ctrls if str(c.get("aid") or "") == aid), None)
        if name:
            nl = name.lower()
            return next((c for c in ctrls if str(c.get("name") or "").strip().lower() == nl), None) or next((c for c in ctrls if nl in str(c.get("name") or "").strip().lower()), None)
        if x is not None and y is not None:
            ix, iy = int(x), int(y)
            return next((c for c in ctrls if (rb := c.get("relBounds") or [0, 0, 0, 0]) and rb[0] <= ix <= rb[0] + rb[2] and rb[1] <= iy <= rb[1] + rb[3]), None)
        return None

    def _apply_step(self, win: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
        act = str(step.get("action") or step.get("type") or "").strip().lower()
        eid, aid, name = str(step.get("element_id") or step.get("elementId") or "").strip(), str(step.get("aid") or "").strip(), str(step.get("name") or "").strip()
        x, y, text = step.get("x"), step.get("y"), str(step.get("text") or step.get("type_text") or "")
        value, key = str(step.get("value") if step.get("value") is not None else ""), str(step.get("key") or step.get("keys") or "")
        if act == "wait_ms":
            ms = max(0, min(500, int(step.get("ms") or 50))); time.sleep(ms / 1000.0)
            return {"ok": True, "action": "wait_ms", "ms": ms}
        if act == "verify_input_text":
            c = self._find_ctrl(win, eid=eid or str(win.get("focusedElementId") or ""))
            actual = str(c.get("value") or "") if c else ""
            return {"ok": True, "action": "verify_input_text", "valueMatched": str(step.get("expected") or "") in actual, "actualLength": len(actual)}
        ctrl = self._find_ctrl(win, eid=eid, aid=aid, name=name, x=x, y=y)
        if x is not None and y is not None:
            win["cursor"] = [int(x), int(y)]
        def _bump(banner: str) -> None:
            win["statusBanner"], win["eventSeq"] = banner, int(win.get("eventSeq") or 0) + 1
        if act in {"click", "click_at", "double_click", "right_click", "invoke", "select", "expand", "collapse"}:
            if ctrl is not None:
                ctrl["clickCount"] = int(ctrl.get("clickCount") or 0) + (2 if act == "double_click" else 1)
                rb = ctrl.get("relBounds") or [40, 40, 80, 32]
                win["cursor"] = [int(rb[0] + rb[2] // 2), int(rb[1] + rb[3] // 2)]
                if ctrl.get("role") == "Edit": win["focusedElementId"] = ctrl["elementId"]
                elif ctrl.get("role") == "CheckBox": ctrl["checked"], ctrl["value"] = not bool(ctrl.get("checked")), "on" if not bool(ctrl.get("checked")) else "off"
                elif act == "select": ctrl["selected"] = True
                lbl = f"{act} {ctrl.get('name') or ctrl.get('elementId')}"
            else:
                lbl = f"{act} ({x},{y})" if (x is not None and y is not None) else act
            _bump(f"Activated {lbl}")
            return {"ok": True, "action": act, "label": lbl, "elementId": ctrl.get("elementId") if ctrl else eid}
        if act == "toggle":
            if ctrl is None: return {"ok": False, "errorCode": "element_not_found", "error": "未找到可切换控件"}
            ctrl["checked"] = not bool(ctrl.get("checked")); ctrl["value"] = "on" if ctrl["checked"] else "off"
            _bump(f"Toggled {ctrl.get('name')} -> {ctrl['value']}")
            return {"ok": True, "action": "toggle", "elementId": ctrl["elementId"], "value": ctrl["value"], "checked": ctrl["checked"], "label": f"切换「{ctrl.get('name')}」"}
        if act == "set_value":
            ctrl = ctrl or self._find_ctrl(win, eid=str(win.get("focusedElementId") or ""))
            if ctrl is None: return {"ok": False, "errorCode": "element_not_found", "error": "未找到可设值控件"}
            ctrl["value"], win["focusedElementId"] = (value if value != "" else text), ctrl["elementId"]
            _bump(f"Set {ctrl.get('name')} = {ctrl['value'][:40]}")
            return {"ok": True, "action": "set_value", "elementId": ctrl["elementId"], "valueMatched": True, "label": f"输入「{ctrl.get('name')}」"}
        if act in {"type_text", "paste_text"}:
            tc = ctrl or self._find_ctrl(win, eid=str(win.get("focusedElementId") or ""))
            if tc is not None and tc.get("role") == "Edit":
                tc["value"] = text if step.get("select_all") else (str(tc.get("value") or "") + text)
                win["focusedElementId"] = tc["elementId"]
            _bump(f"Typed {len(text)} chars")
            return {"ok": True, "action": act, "valueMatched": True, "label": f"输入文字（{len(text)}字）"}
        if act in {"keypress", "press_key", "hotkey"}:
            kl, tc = (key or value).strip().lower(), self._find_ctrl(win, eid=str(win.get("focusedElementId") or ""))
            if kl == "backspace" and tc is not None and tc.get("role") == "Edit": tc["value"] = str(tc.get("value") or "")[:-1]
            _bump(f"Keypress {kl or 'key'}")
            return {"ok": True, "action": "keypress", "key": kl, "label": f"按键 {kl}"}
        if act in {"scroll", "scroll_at", "scroll_read", "scroll_until"}:
            direction = str(step.get("direction") or value or "down").strip().lower()
            dv = int(step.get("delta") or (180 if direction in {"down", "page_down"} else -180))
            win["scrollY"] = max(0, int(win.get("scrollY") or 0) + dv * max(1, int(step.get("pages") or 1)))
            _bump(f"Scrolled {direction} y={win['scrollY']}")
            return {"ok": True, "action": act, "scrollY": win["scrollY"], "stitchedText": str(win.get("pageText") or ""), "label": f"滚动 {direction}"}
        if act == "drag":
            frm, to = step.get("from") or [step.get("from_x", 0), step.get("from_y", 0)], step.get("to") or [step.get("to_x", 0), step.get("to_y", 0)]
            win["cursor"], win["lastDrag"] = [int(to[0]), int(to[1])], {"from": [int(frm[0]), int(frm[1])], "to": [int(to[0]), int(to[1])]}
            _bump(f"Dragged {frm} -> {to}")
            return {"ok": True, "action": "drag", "from": frm, "to": to, "label": "拖拽操作"}
        if act in {"click_text", "double_click_text", "right_click_text"}:
            qt = str(step.get("text") or step.get("anchor_text") or name).strip()
            if (mc := self._find_ctrl(win, name=qt)) is not None:
                return self._apply_step(win, {"action": "click", "element_id": mc["elementId"]})
            for ln in self._build_ocr_lines(win):
                if qt.lower() in str(ln.get("text") or "").lower():
                    cxy = ln.get("center") or [ln["bounds"][0] + 10, ln["bounds"][1] + 10]
                    win["cursor"] = [int(cxy[0]), int(cxy[1])]; _bump(f"{act} '{qt}'")
                    return {"ok": True, "action": act, "matchedText": ln["text"], "label": f"点击文字「{qt[:20]}」"}
            return {"ok": False, "errorCode": "text_not_found", "error": f"未在隔离窗口找到文字：{qt}"}
        if act == "move":
            _bump(f"Moved ({x},{y})"); return {"ok": True, "action": "move", "label": "移动光标"}
        return {"ok": False, "errorCode": "unsupported_action", "error": f"不支持的隔离画布动作：{act}"}

    def act(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            win = self._get_win(window_id)
            if win is None:
                return {"ok": False, "errorCode": "window_not_found", "error": f"隔离窗口不存在：{window_id}"}
            self._active_window_id = win["windowId"]
            steps = params.get("input_steps")
            seq = [s for s in steps if isinstance(s, dict)] if (isinstance(steps, list) and steps) else [params]
            last_res: dict[str, Any] = {"ok": True}
            val_matched: bool | None = None
            for st in seq:
                last_res = self._apply_step(win, st)
                if "valueMatched" in last_res:
                    val_matched = bool(last_res["valueMatched"])
                if not last_res.get("ok"):
                    return last_res
            self.updated_at = time.time()
            self.last_action_label = str(params.get("highlight_label") or last_res.get("label") or params.get("action") or "隔离操作")[:100]
            bx, by, bw, bh = win["bounds"]
            out = {
                **last_res, "ok": True, "windowId": win["windowId"], "title": str(win.get("title") or ""),
                "exe": str(win.get("exe") or ""), "appName": str(win.get("appName") or ""),
                "windowBounds": {"x": bx, "y": by, "w": bw, "h": bh},
                "sensitive": self._is_win_sensitive(win), "lastActionLabel": self.last_action_label,
            }
            if val_matched is not None:
                out["valueMatched"] = val_matched
            return out

    def manage(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "").strip().lower()
        with self._lock:
            if action == "configure_scene":
                scene = params.get("scene") if isinstance(params.get("scene"), dict) else params
                wid = str(scene.get("windowId") or window_id or "main").strip() or "main"
                win = self._windows.get(wid) or self._new_window(wid)
                for k in ("title", "exe", "appName", "state", "pageText", "statusBanner", "focusedElementId"):
                    if k in scene: win[k] = str(scene[k])
                if "sensitive" in scene: win["sensitive"] = bool(scene["sensitive"])
                if isinstance(scene.get("controls"), list): win["controls"] = [dict(c) for c in scene["controls"] if isinstance(c, dict)]
                if isinstance(scene.get("ocrLines"), list): win["ocrLines"] = [dict(x) if isinstance(x, dict) else {"text": str(x), "bounds": [20, 60, 400, 28]} for x in scene["ocrLines"]]
                if isinstance(scene.get("bounds"), list) and len(scene["bounds"]) == 4: win["bounds"] = [int(v) for v in scene["bounds"]]
                win["eventSeq"] = int(win.get("eventSeq") or 0) + 1
                self._windows[wid], self._active_window_id, self.updated_at = win, wid, time.time()
                return {"ok": True, "action": "configure_scene", "windowId": wid, "sensitive": self._is_win_sensitive(win)}
            win = self._get_win(window_id)
            if win is None: return {"ok": False, "errorCode": "window_not_found", "error": f"隔离窗口不存在：{window_id}"}
            bx, by, bw, bh = win["bounds"]
            if action == "move": win["bounds"], win["state"] = [int(params["x"]) if params.get("x") is not None else bx, int(params["y"]) if params.get("y") is not None else by, bw, bh], "visible"
            elif action == "resize": win["bounds"] = win["normalBounds"] = [bx, by, max(200, int(params["width"]) if params.get("width") is not None else bw), max(150, int(params["height"]) if params.get("height") is not None else bh)]; win["state"] = "visible"
            elif action == "maximize": win["normalBounds"], win["bounds"], win["state"] = list(win["bounds"]), [0, 0, self.width, self.height], "maximized"
            elif action == "minimize": win["state"] = "minimized"
            elif action == "restore": win["bounds"], win["state"] = list(win.get("normalBounds") or [0, 0, self.width, self.height]), "visible"
            elif action == "close":
                self._windows.pop(win["windowId"], None)
                if self._active_window_id == win["windowId"]: self._active_window_id = next(iter(self._windows), "")
                self.updated_at, self.last_action_label = time.time(), f"关闭窗口「{win.get('title')}」"
                return {"ok": True, "action": "close", "windowId": win["windowId"], "closed": True, "windowClosed": True}
            else: return {"ok": False, "errorCode": "unsupported_window_management", "error": f"不支持的窗口管理操作：{action}"}
            win["eventSeq"], self.updated_at, self.last_action_label = int(win.get("eventSeq") or 0) + 1, time.time(), f"窗口管理（{action}）"
            rx, ry, rw, rh = win["bounds"]
            return {"ok": True, "action": action, "windowId": win["windowId"], "windowState": win["state"], "rect": [rx, ry, rw, rh], "bounds": {"x": rx, "y": ry, "w": rw, "h": rh}, "windowWidth": rw, "windowHeight": rh}

    def capture_frame(self, window_id: str | None = None, *, fmt: str = "jpeg", max_width: int = 960) -> tuple[bytes, str, dict[str, Any]]:
        with self._lock:
            win = self._get_win(window_id)
            if win is None:
                return super().capture_frame(window_id, fmt=fmt, max_width=max_width)
            bw, bh = int(win["bounds"][2]), int(win["bounds"][3])
            raw, mime, fw, fh = _encode_frame_bytes(self._render_window_pil(win), (bw, bh), fmt=fmt, max_width=max_width)
            return raw, mime, {
                "windowId": win["windowId"], "title": str(win.get("title") or ""), "exe": str(win.get("exe") or ""),
                "appName": str(win.get("appName") or ""), "width": fw, "height": fh, "windowWidth": bw, "windowHeight": bh,
                "resolution": f"{bw}x{bh}", "sensitive": self._is_win_sensitive(win),
                "lastActionLabel": self.last_action_label, "updatedAt": self.updated_at,
            }


# ─────────────────────────── 2. Native Windows Hidden Desktop Driver ───────────────────────────

def _load_win32_desktop_apis():
    import ctypes
    import ctypes.wintypes as wt

    u32, k32, gdi32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("gdi32", use_last_error=True)
    u32.CreateDesktopW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    u32.CreateDesktopW.restype = wt.HANDLE
    u32.OpenDesktopW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.BOOL, wt.DWORD]
    u32.OpenDesktopW.restype = wt.HANDLE
    u32.SetThreadDesktop.argtypes = [wt.HANDLE]
    u32.SetThreadDesktop.restype = wt.BOOL
    u32.CloseDesktop.argtypes = [wt.HANDLE]
    u32.CloseDesktop.restype = wt.BOOL
    return ctypes, wt, u32, k32, gdi32


def probe_win_hidden_desktop() -> dict[str, Any]:
    """Safely probe whether native Win32 CreateDesktopW / CloseDesktop works on this host."""
    if sys.platform != "win32":
        return {"available": False, "reason": "仅 Windows 平台支持原生 Win32 隐藏桌面（CreateDesktopW）", "setupHint": "macOS/Linux 请选用本地 VM 或虚拟画布。"}
    try:
        ctypes, _wt, u32, _k32, _g = _load_win32_desktop_apis()
        hdesk = u32.CreateDesktopW(f"ModotIsoProbe_{secrets.token_hex(4)}", None, None, 0, 0x10000000, None)
        if not hdesk:
            err = ctypes.get_last_error()
            return {"available": False, "errorCode": f"win32_error_{err}", "reason": f"CreateDesktopW 受限（错误码 {err}）", "setupHint": "请以常规桌面会话运行，或切换至「虚拟画布」。"}
        u32.CloseDesktop(hdesk)
        return {"available": True, "reason": "原生 Win32 隐藏桌面（CreateDesktopW）可用，不抢占主桌面鼠标键盘与焦点", "setupHint": ""}
    except Exception as exc:
        return {"available": False, "reason": f"Win32 隐藏桌面探测失败：{exc}", "setupHint": "可切换至「本地 VM / 子会话」或「虚拟画布」。"}


class WinHiddenDesktopDriver(_AgentDriver):
    """Native Windows CreateDesktopW / OpenDesktopW / SetThreadDesktop / STARTUPINFOW.lpDesktop driver."""

    provider_id = "win_hidden_desktop"

    def __init__(self, *, width: int = 1280, height: int = 800, launch_command: str = "") -> None:
        super().__init__(width=width, height=height, launch_command=launch_command)
        self._desktop_name = f"ModotIso_{secrets.token_hex(5)}"
        self._hdesk: int | None = None
        self._child_pids: list[int] = []
        self._u32 = self._k32 = self._gdi32 = None

    def start(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"ok": False, "errorCode": "unsupported_platform", "error": "仅 Windows 支持 win_hidden_desktop"}
        try:
            ctypes, _wt, self._u32, self._k32, self._gdi32 = _load_win32_desktop_apis()
            hdesk = self._u32.CreateDesktopW(self._desktop_name, None, None, 0, 0x10000000, None)
            if not hdesk:
                return {"ok": False, "errorCode": "hidden_desktop_restricted", "error": f"CreateDesktopW 失败（错误码 {ctypes.get_last_error()}）"}
            self._hdesk = int(hdesk)
            if self.launch_command:
                self._launch_on_hidden_desktop(self.launch_command)
            self.last_action_label = f"Windows 隐藏桌面 {self._desktop_name} 已就绪"
            return {"ok": True, "provider": self.provider_id, "desktopName": self._desktop_name}
        except Exception as exc:
            return {"ok": False, "errorCode": "hidden_desktop_init_failed", "error": str(exc)}

    def _launch_on_hidden_desktop(self, command: str) -> dict[str, Any]:
        if sys.platform != "win32" or not self._hdesk or not command.strip():
            return {"ok": False, "error": "hidden_desktop_not_ready"}
        import ctypes, ctypes.wintypes as wt
        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                        ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                        ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                        ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE)]
        class PROC_INFO(ctypes.Structure):
            _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]
        si, pi = STARTUPINFOW(cb=ctypes.sizeof(STARTUPINFOW), lpDesktop=f"WinSta0\\{self._desktop_name}"), PROC_INFO()
        if not self._k32.CreateProcessW(None, ctypes.create_unicode_buffer(command), None, None, False, 0, None, None, ctypes.byref(si), ctypes.byref(pi)):
            err = ctypes.get_last_error()
            return {"ok": False, "errorCode": f"launch_failed_{err}", "error": f"CreateProcessW 失败（错误码 {err}）"}
        self._child_pids.append(int(pi.dwProcessId))
        self._k32.CloseHandle(pi.hThread); self._k32.CloseHandle(pi.hProcess)
        return {"ok": True, "pid": int(pi.dwProcessId)}

    def _run_on_desktop_thread(self, fn):
        box: list[Any] = [None, None]
        def _worker():
            try:
                import ctypes.wintypes as wt
                if self._hdesk and self._u32 is not None:
                    self._u32.SetThreadDesktop(wt.HANDLE(self._hdesk))
                box[0] = fn()
            except Exception as exc:
                box[1] = exc
        t = threading.Thread(target=_worker, daemon=True); t.start(); t.join(timeout=6.0)
        if box[1] is not None:
            raise box[1]
        return box[0]

    def _enum_desktop_windows(self) -> list[dict[str, Any]]:
        if sys.platform != "win32" or not self._hdesk or self._u32 is None:
            return []
        import ctypes, ctypes.wintypes as wt
        windows: list[dict[str, Any]] = []
        def _cb(hwnd, _lp):
            if not self._u32.IsWindowVisible(hwnd):
                return True
            rect = wt.RECT(); self._u32.GetWindowRect(hwnd, ctypes.byref(rect))
            bw, bh = int(rect.right - rect.left), int(rect.bottom - rect.top)
            if bw < 20 or bh < 20:
                return True
            n, title, pid_v, exe = int(self._u32.GetWindowTextLengthW(hwnd) or 0), "", wt.DWORD(0), ""
            if n > 0:
                buf = ctypes.create_unicode_buffer(min(n + 2, 512)); self._u32.GetWindowTextW(hwnd, buf, len(buf)); title = buf.value or ""
            self._u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_v))
            if pid_v.value and (hp := self._k32.OpenProcess(0x1000, False, pid_v)):
                try:
                    eb, el = ctypes.create_unicode_buffer(512), wt.DWORD(512)
                    if self._k32.QueryFullProcessImageNameW(hp, 0, eb, ctypes.byref(el)):
                        exe = eb.value or ""
                finally:
                    self._k32.CloseHandle(hp)
            windows.append(_target_row(f"hwnd_{int(hwnd):x}", title or f"Window 0x{int(hwnd):x}", exe=exe, app=Path(exe).name if exe else "",
                                       pid=int(pid_v.value), state="minimized" if self._u32.IsIconic(hwnd) else "visible", bounds=(int(rect.left), int(rect.top), bw, bh), hwnd=int(hwnd)))
            return True
        self._u32.EnumDesktopWindows(wt.HANDLE(self._hdesk), ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_cb), 0)
        return windows

    def _capture_hwnd_pil(self, hwnd: int) -> Any | None:
        if sys.platform != "win32" or not hwnd or self._u32 is None:
            return None
        try:
            import ctypes, ctypes.wintypes as wt
            from PIL import Image
            def _cap():
                rect = wt.RECT()
                if not self._u32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect)):
                    return None
                w, h = int(rect.right - rect.left), int(rect.bottom - rect.top)
                hdc_w = self._u32.GetWindowDC(wt.HWND(hwnd)) if (w > 0 and h > 0) else 0
                if not hdc_w:
                    return None
                hdc_m, hbmp = self._gdi32.CreateCompatibleDC(hdc_w), self._gdi32.CreateCompatibleBitmap(hdc_w, w, h)
                old = self._gdi32.SelectObject(hdc_m, hbmp)
                try:
                    self._u32.PrintWindow(wt.HWND(hwnd), hdc_m, 2)
                    class BIH(ctypes.Structure):
                        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                                    ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]
                    bmi = BIH(biSize=ctypes.sizeof(BIH), biWidth=w, biHeight=-h, biPlanes=1, biBitCount=32)
                    buf = ctypes.create_string_buffer(w * h * 4)
                    self._gdi32.GetDIBits(hdc_m, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
                    return Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1).convert("RGB")
                finally:
                    self._gdi32.SelectObject(hdc_m, old); self._gdi32.DeleteObject(hbmp); self._gdi32.DeleteDC(hdc_m); self._u32.ReleaseDC(wt.HWND(hwnd), hdc_w)
            return self._run_on_desktop_thread(_cap)
        except Exception:
            return None

    def _render_status_frame(self, title: str, subtitle: str) -> Any | None:
        try:
            from PIL import Image, ImageDraw
            im = Image.new("RGB", (self.width, self.height), (20, 26, 36)); d = ImageDraw.Draw(im)
            d.rectangle([0, 0, self.width - 1, 48], fill=(30, 41, 59))
            d.text((20, 16), f"Windows Hidden Desktop: {self._desktop_name}", fill=(241, 245, 249))
            d.text((40, 100), title[:90], fill=(125, 211, 252)); d.text((40, 140), subtitle[:110], fill=(203, 213, 225))
            return im
        except Exception: return None

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]:
        q, wins = str(query or "").strip().lower(), self._enum_desktop_windows()
        if not wins: wins = [_target_row("desktop", f"Windows 隐藏桌面 ({self._desktop_name})", app="Windows Hidden Desktop", bounds=(0, 0, self.width, self.height), sensitive=False)]
        return [w for w in wins if (include_minimized or w.get("state") != "minimized") and (not q or q in f"{w.get('title', '')} {w.get('appName', '')}".lower())]

    def observe(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        targets = self.list_targets()
        t = next((x for x in targets if x["windowId"] == window_id), targets[0] if targets else None)
        if t is None: return {"ok": False, "errorCode": "window_not_found", "error": "隐藏桌面中无可用窗口"}
        b, cap = t["bounds"], str(params.get("capture") or "none").strip().lower()
        res = {**t, "ok": True, "windowState": t.get("state", "visible"), "windowBounds": b, "controlCount": 0, "controls": [], "ocrLines": [], "ocrText": ""}
        if cap in {"window", "region"}:
            pil = self._capture_hwnd_pil(int(t["hwnd"])) if t.get("hwnd") else self._render_status_frame(t["title"], f"Desktop ready · children={len(self._child_pids)}")
            res["image"] = _build_image_payload(pil, fallback_size=(b["w"], b["h"]), window_bounds=[b["x"], b["y"], b["w"], b["h"]],
                                                crop_bounds=params.get("crop_bounds") if cap == "region" else None, zoom_scale=params.get("zoom_scale"),
                                                max_long_edge=params.get("max_long_edge"), image_format=params.get("image_format"), target_id=str(params.get("targetId") or ""), capture_mode=cap)
        return res

    def act(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        action, targets = str(params.get("action") or "").strip().lower(), self.list_targets()
        t = next((x for x in targets if x["windowId"] == window_id), targets[0] if targets else None)
        if t is None: return {"ok": False, "errorCode": "window_not_found", "error": "隐藏桌面中无可用窗口"}
        if t.get("hwnd") and self._u32 is not None:
            import ctypes.wintypes as wt
            hwnd, lp = wt.HWND(int(t["hwnd"])), ((int(params.get("y") or 10) & 0xFFFF) << 16) | (int(params.get("x") or 10) & 0xFFFF)
            if action in {"click", "click_at", "invoke"}: self._u32.PostMessageW(hwnd, 0x0201, 1, lp); self._u32.PostMessageW(hwnd, 0x0202, 0, lp)
            elif action in {"type_text", "paste_text", "set_value"}:
                for ch in str(params.get("text") or params.get("type_text") or params.get("value") or ""): self._u32.PostMessageW(hwnd, 0x0102, ord(ch), 0)
        self.updated_at, self.last_action_label = time.time(), str(params.get("highlight_label") or f"隐藏桌面 {action or '操作'}")[:100]
        return {"ok": True, "windowId": t["windowId"], "title": t["title"], "sensitive": bool(t.get("sensitive")), "lastActionLabel": self.last_action_label}

    def manage(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "").strip().lower()
        if action == "launch" and params.get("command"): return self._launch_on_hidden_desktop(str(params["command"]))
        targets = self.list_targets()
        t = next((x for x in targets if x["windowId"] == window_id), targets[0] if targets else None)
        if t and t.get("hwnd") and self._u32 is not None:
            import ctypes.wintypes as wt
            hwnd = wt.HWND(int(t["hwnd"]))
            if action in {"minimize", "maximize", "restore"}: self._u32.ShowWindow(hwnd, {"minimize": 6, "maximize": 3, "restore": 9}[action])
            elif action == "close": self._u32.PostMessageW(hwnd, 0x0010, 0, 0)
            elif action in {"move", "resize"}:
                b = t["bounds"]; self._u32.MoveWindow(hwnd, int(params.get("x") or b["x"]), int(params.get("y") or b["y"]), int(params.get("width") or b["w"]), int(params.get("height") or b["h"]), True)
        self.updated_at = time.time()
        return {"ok": True, "action": action, "windowId": (t or {}).get("windowId") or window_id, "windowState": "visible"}

    def capture_frame(self, window_id: str | None = None, *, fmt: str = "jpeg", max_width: int = 960) -> tuple[bytes, str, dict[str, Any]]:
        targets = self.list_targets()
        t = next((x for x in targets if window_id and x["windowId"] == window_id), targets[0] if targets else None)
        pil = self._capture_hwnd_pil(int(t["hwnd"])) if (t and t.get("hwnd")) else None
        if pil is None:
            pil = self._render_status_frame((t or {}).get("title") or "Windows 隐藏桌面", f"Active windows: {len([x for x in targets if x.get('hwnd')])} · 0 host input")
        raw, mime, fw, fh = _encode_frame_bytes(pil, (self.width, self.height), fmt=fmt, max_width=max_width)
        return raw, mime, {
            "windowId": (t or {}).get("windowId") or "desktop", "title": (t or {}).get("title") or f"Windows 隐藏桌面 ({self._desktop_name})",
            "exe": (t or {}).get("exe") or "", "appName": (t or {}).get("appName") or "Windows Hidden Desktop",
            "width": fw, "height": fh, "resolution": self.resolution, "sensitive": bool((t or {}).get("sensitive")),
            "lastActionLabel": self.last_action_label, "updatedAt": self.updated_at,
        }

    def close(self) -> None:
        if sys.platform != "win32": return
        import ctypes.wintypes as wt
        for pid in list(self._child_pids):
            try:
                if self._k32 and (hp := self._k32.OpenProcess(0x0001, False, wt.DWORD(pid))):
                    self._k32.TerminateProcess(hp, 0); self._k32.CloseHandle(hp)
            except Exception: pass
        self._child_pids.clear()
        if self._hdesk and self._u32:
            try: self._u32.CloseDesktop(wt.HANDLE(self._hdesk))
            except Exception: pass
            self._hdesk = None


# ─────────────────────────── 3. X11 / Xvfb & 4. Host Delegate Drivers ───────────────────────────

class X11XvfbDriver(_AgentDriver):
    """Linux / WSL2 Xvfb isolated X11 display driver using xdotool & ImageMagick/PIL."""

    provider_id = "x11_xvfb"

    def __init__(self, *, width: int = 1280, height: int = 800, launch_command: str = "") -> None:
        super().__init__(width=width, height=height, launch_command=launch_command)
        self._display, self._xvfb_proc, self._app_proc = "", None, None

    def _x_env(self) -> dict[str, str]:
        return dict(os.environ, DISPLAY=self._display)

    def start(self) -> dict[str, Any]:
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            return {"ok": False, "errorCode": "xvfb_not_found", "error": "当前环境未找到 Xvfb（请安装 xvfb 与 xdotool）"}
        self._display = next((f":{n}" for n in range(95, 195) if not Path(f"/tmp/.X{n}-lock").exists()), ":99")
        self._xvfb_proc = subprocess.Popen([xvfb, self._display, "-screen", "0", f"{self.width}x{self.height}x24", "-nolisten", "tcp"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.35)
        if self._xvfb_proc.poll() is not None:
            return {"ok": False, "errorCode": "xvfb_start_failed", "error": "Xvfb 启动失败"}
        if self.launch_command:
            try:
                self._app_proc = subprocess.Popen(self.launch_command, shell=True, env=self._x_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        return {"ok": True, "provider": self.provider_id, "display": self._display}

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]:
        q, out, xdt = str(query or "").strip().lower(), [], shutil.which("xdotool")
        if xdt and self._display:
            try:
                cp = subprocess.run([xdt, "search", "--onlyvisible", "--name", ""], env=self._x_env(), capture_output=True, text=True, timeout=3.0)
                for wid in (ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip()):
                    t = (subprocess.run([xdt, "getwindowname", wid], env=self._x_env(), capture_output=True, text=True, timeout=2.0).stdout or "").strip() or f"X11 Window {wid}"
                    if not q or q in t.lower():
                        out.append(_target_row(f"x11_{wid}", t, app="X11", bounds=(0, 0, self.width, self.height)))
            except Exception:
                pass
        return out or [_target_row("display", f"Xvfb Display {self._display}", exe="Xvfb", app="Xvfb", pid=self._xvfb_proc.pid if self._xvfb_proc else os.getpid(), bounds=(0, 0, self.width, self.height), sensitive=False)]

    def _grab_x11_pil(self) -> Any | None:
        imp = shutil.which("import")
        if imp and self._display:
            try:
                from PIL import Image
                cp = subprocess.run([imp, "-window", "root", "png:-"], env=self._x_env(), capture_output=True, timeout=4.0)
                if cp.returncode == 0 and cp.stdout:
                    return Image.open(io.BytesIO(cp.stdout)).convert("RGB")
            except Exception:
                pass
        return None

    def observe(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        targets = self.list_targets()
        t = next((x for x in targets if x["windowId"] == window_id), targets[0])
        b, cap = t["bounds"], str(params.get("capture") or "none").lower()
        res = {**t, "ok": True, "windowState": "visible", "windowBounds": b, "controls": [], "controlCount": 0, "ocrLines": [], "ocrText": ""}
        if cap in {"window", "region"}:
            res["image"] = _build_image_payload(self._grab_x11_pil(), fallback_size=(b["w"], b["h"]), window_bounds=[b["x"], b["y"], b["w"], b["h"]],
                                                crop_bounds=params.get("crop_bounds") if cap == "region" else None, zoom_scale=params.get("zoom_scale"),
                                                max_long_edge=params.get("max_long_edge"), image_format=params.get("image_format"), target_id=str(params.get("targetId") or ""), capture_mode=cap)
        return res

    def act(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        xdt, action = shutil.which("xdotool"), str(params.get("action") or "").strip().lower()
        if xdt and self._display:
            if action in {"click", "click_at"} and params.get("x") is not None and params.get("y") is not None:
                subprocess.run([xdt, "mousemove", str(int(params["x"])), str(int(params["y"])), "click", "1"], env=self._x_env(), timeout=3.0)
            elif action in {"type_text", "paste_text"} and params.get("text"):
                subprocess.run([xdt, "type", "--delay", "5", str(params["text"])], env=self._x_env(), timeout=5.0)
            elif action in {"keypress", "press_key", "hotkey"} and params.get("key"):
                subprocess.run([xdt, "key", str(params["key"])], env=self._x_env(), timeout=3.0)
        self.updated_at, self.last_action_label = time.time(), f"Xvfb {action or '操作'}"
        return {"ok": True, "windowId": window_id, "lastActionLabel": self.last_action_label}

    def manage(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.updated_at = time.time()
        return {"ok": True, "action": str(params.get("action") or ""), "windowId": window_id, "windowState": "visible"}

    def capture_frame(self, window_id: str | None = None, *, fmt: str = "jpeg", max_width: int = 960) -> tuple[bytes, str, dict[str, Any]]:
        raw, mime, fw, fh = _encode_frame_bytes(self._grab_x11_pil(), (self.width, self.height), fmt=fmt, max_width=max_width)
        return raw, mime, {"windowId": window_id or "display", "title": f"Xvfb {self._display}", "exe": "Xvfb", "appName": "Xvfb",
                           "width": fw, "height": fh, "resolution": self.resolution, "sensitive": False, "lastActionLabel": self.last_action_label, "updatedAt": self.updated_at}

    def close(self) -> None:
        for proc in (self._app_proc, self._xvfb_proc):
            if proc is not None and proc.poll() is None:
                try: proc.terminate(); proc.wait(timeout=1.0)
                except Exception:
                    try: proc.kill()
                    except Exception: pass


class HostDelegateDriver(_AgentDriver):
    """Runs inside a Windows Sandbox / RDP sub-session / macOS VM guest and delegates to host helper."""

    provider_id = "host_delegate"

    def __init__(self, *, width: int = 1280, height: int = 800, launch_command: str = "") -> None:
        super().__init__(width=width, height=height, launch_command=launch_command)
        self._delegate: Any = None

    def _ensure_delegate(self) -> Any:
        if self._delegate is None:
            from loop import desktop_backend as DB
            self._delegate = DB.host_backend()
        return self._delegate

    @staticmethod
    def _to_delegate_tid(wid: str) -> str:
        return ("win:" + wid[4:]) if wid.startswith("win_") else (("mac:" + wid[4:]) if wid.startswith("mac_") else wid)

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]:
        try:
            items = self._ensure_delegate().list_targets(query=query, include_minimized=include_minimized)
        except Exception:
            return []
        return [{**it, "windowId": str(it.get("targetId") or "").replace(":", "_"), "delegateTargetId": str(it.get("targetId") or ""),
                 "sensitive": _title_or_exe_sensitive(str(it.get("title") or ""), str(it.get("processExe") or ""), str(it.get("appName") or ""))}
                for it in (items or []) if isinstance(it, dict)]

    def observe(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        res = self._ensure_delegate().observe(self._to_delegate_tid(window_id), **params)
        if isinstance(res, dict):
            res["windowId"], res["sensitive"] = window_id, _title_or_exe_sensitive(str(res.get("title") or ""), str(res.get("processExe") or res.get("exe") or ""))
        return res

    def act(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        res = self._ensure_delegate().act(self._to_delegate_tid(window_id), **params)
        self.updated_at, self.last_action_label = time.time(), str(params.get("highlight_label") or params.get("action") or "子会话操作")[:100]
        if isinstance(res, dict):
            res["windowId"], res["lastActionLabel"] = window_id, self.last_action_label
        return res

    def manage(self, window_id: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._ensure_delegate().manage_window(self._to_delegate_tid(window_id), str(params.get("action") or ""),
                                                     x=params.get("x"), y=params.get("y"), width=params.get("width"), height=params.get("height"))

    def capture_frame(self, window_id: str | None = None, *, fmt: str = "jpeg", max_width: int = 960) -> tuple[bytes, str, dict[str, Any]]:
        targets = self.list_targets()
        wid, delegate = window_id or (targets[0]["windowId"] if targets else ""), self._ensure_delegate()
        if wid and hasattr(delegate, "capture_monitor_frame"):
            fm = delegate.capture_monitor_frame(self._to_delegate_tid(wid), max_width=max_width)
            if isinstance(fm, dict) and fm.get("ok") and (fm.get("dataUrl") or fm.get("data_url")):
                hdr, b64 = str(fm.get("dataUrl") or fm.get("data_url")).split(";base64,", 1)
                title = str(fm.get("title") or "")
                return base64.b64decode(b64), (hdr[5:] if hdr.startswith("data:") else "image/jpeg"), {
                    "windowId": wid, "title": title, "exe": "", "appName": "", "width": int(fm.get("width") or 0),
                    "height": int(fm.get("height") or 0), "resolution": self.resolution,
                    "sensitive": _title_or_exe_sensitive(title), "lastActionLabel": self.last_action_label, "updatedAt": self.updated_at,
                }
        return super().capture_frame(window_id, fmt=fmt, max_width=max_width)


def build_driver(provider: str, *, width: int = 1280, height: int = 800, launch_command: str = "") -> _AgentDriver:
    p = str(provider or "virtual_canvas").strip().lower()
    cls = {"win_hidden_desktop": WinHiddenDesktopDriver, "x11_xvfb": X11XvfbDriver, "wsl_xvfb": X11XvfbDriver, "host_delegate": HostDelegateDriver}.get(p, VirtualCanvasDriver)
    return cls(width=width, height=height, launch_command=launch_command)


# ─────────────────────────── Loopback HTTP JSON-RPC Server ───────────────────────────

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes, ctypes.wintypes as wt
            k32 = ctypes.windll.kernel32
            if not (h := k32.OpenProcess(0x1000, False, wt.DWORD(pid))):
                return False
            try:
                code = wt.DWORD(0)
                return (int(code.value) == 259) if k32.GetExitCodeProcess(h, ctypes.byref(code)) else True
            finally:
                k32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    tmp.write_bytes(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    if sys.platform != "win32":
        try: os.chmod(tmp, 0o600)
        except OSError: pass
    os.replace(tmp, path)


class IsolatedAgentServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], *, driver: _AgentDriver, token: str) -> None:
        self.driver, self.auth_token, self.shutdown_event = driver, str(token), threading.Event()
        super().__init__(server_address, _IsolatedAgentHandler)


class _IsolatedAgentHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, format: str, *args: Any) -> None: return None

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        for k, v in (("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store"), ("Content-Length", str(len(body)))):
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected, header = getattr(self.server, "auth_token", ""), str(self.headers.get("Authorization") or "")
        if not header.startswith("Bearer ") or not expected or not hmac.compare_digest(header[7:].strip().encode("utf-8"), expected.encode("utf-8")):
            self._send_json(401, {"ok": False, "code": "unauthorized", "error": "Invalid or missing Bearer token"})
            return False
        return True

    def _read_json_body(self) -> tuple[dict[str, Any] | None, bool]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "code": "invalid_content_length", "error": "Invalid Content-Length"}); return None, False
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._send_json(413, {"ok": False, "code": "payload_too_large", "error": "Request body too large"}); return None, False
        try:
            data = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8") or "{}")
            return (data if isinstance(data, dict) else {}), True
        except Exception:
            self._send_json(400, {"ok": False, "code": "invalid_json", "error": "Malformed JSON body"}); return None, False

    def do_GET(self) -> None:
        if not self._check_auth(): return
        parsed = urllib.parse.urlsplit(self.path)
        path, qs, driver = parsed.path.rstrip("/") or "/", urllib.parse.parse_qs(parsed.query), self.server.driver  # type: ignore[attr-defined]
        if path == "/health":
            self._send_json(200, driver.health()); return
        if path == "/targets":
            inc_min = (qs.get("include_minimized") or ["1"])[0] not in {"0", "false", "False"}
            self._send_json(200, {"ok": True, "targets": driver.list_targets(query=(qs.get("query") or [""])[0], include_minimized=inc_min)}); return
        if path == "/frame":
            wid, fmt = (qs.get("windowId") or [""])[0] or None, (qs.get("fmt") or ["jpeg"])[0]
            try: max_w = int((qs.get("maxWidth") or ["960"])[0])
            except ValueError: max_w = 960
            raw, mime, meta = driver.capture_frame(wid, fmt=fmt, max_width=max_w)
            if (qs.get("meta") or [""])[0] in {"1", "true", "json"}:
                self._send_json(200, {"ok": True, "mime": mime, "imageBase64": base64.b64encode(raw).decode("ascii"), **meta}); return
            self.send_response(200)
            for k, v in (("Content-Type", mime), ("Cache-Control", "no-store"), ("Content-Length", str(len(raw))),
                         ("X-Modot-Window-Id", str(meta.get("windowId") or "")), ("X-Modot-Resolution", str(meta.get("resolution") or "")),
                         ("X-Modot-Sensitive", "1" if meta.get("sensitive") else "0")):
                self.send_header(k, v)
            self.end_headers(); self.wfile.write(raw); return
        self._send_json(404, {"ok": False, "code": "not_found", "error": f"Unknown endpoint: {path}"})

    def do_POST(self) -> None:
        if not self._check_auth(): return
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        body, ok = self._read_json_body()
        if not ok or body is None: return
        driver, wid = self.server.driver, str(body.get("windowId") or "")  # type: ignore[attr-defined]
        if path == "/observe": self._send_json(200, driver.observe(wid, body))
        elif path == "/act": self._send_json(200, driver.act(wid, body))
        elif path == "/manage": self._send_json(200, driver.manage(wid, body))
        elif path == "/shutdown":
            self._send_json(200, {"ok": True, "shuttingDown": True})
            srv: IsolatedAgentServer = self.server  # type: ignore[assignment]
            srv.shutdown_event.set(); threading.Thread(target=srv.shutdown, daemon=True).start()
        else:
            self._send_json(404, {"ok": False, "code": "not_found", "error": f"Unknown endpoint: {path}"})


def run_agent_server(
    *, provider: str = "virtual_canvas", host: str = "127.0.0.1", port: int = 0,
    resolution: str = DEFAULT_RESOLUTION, launch_command: str = "", bridge_file: str = "", token: str = "", owner_pid: int = 0,
) -> int:
    if not _is_loopback_host(host) and os.environ.get("HARNESS_ISOLATED_ALLOW_REMOTE") != "1":
        sys.stderr.write("Refusing to bind isolated agent to non-loopback address.\n"); return 2
    w, h = parse_resolution(resolution)
    auth_token = str(token or os.environ.get("MODOT_ISOLATED_TOKEN") or "").strip() or secrets.token_hex(32)
    driver = build_driver(provider, width=w, height=h, launch_command=launch_command)
    start_res, bridge_path = driver.start(), (Path(bridge_file) if bridge_file else None)
    if not start_res.get("ok"):
        if bridge_path is not None:
            _atomic_write_json(bridge_path, {"ok": False, "error": start_res.get("error") or "driver_start_failed", "errorCode": start_res.get("errorCode") or "driver_start_failed", "provider": provider, "pid": os.getpid()})
        sys.stderr.write(json.dumps(start_res, ensure_ascii=False) + "\n"); return 1
    server = IsolatedAgentServer((host, int(port)), driver=driver, token=auth_token)
    bhost, bport = server.server_address[:2]
    if bridge_path is not None:
        _atomic_write_json(bridge_path, {
            "ok": True, "host": bhost, "port": int(bport), "url": f"http://{bhost}:{int(bport)}",
            "token": auth_token, "pid": os.getpid(), "provider": driver.provider_id,
            "resolution": driver.resolution, "width": driver.width, "height": driver.height, "startedAt": driver.started_at,
        })
    if owner_pid > 0:
        def _watch() -> None:
            while not server.shutdown_event.is_set():
                if not _pid_alive(owner_pid):
                    server.shutdown_event.set()
                    try: server.shutdown()
                    except Exception: pass
                    return
                server.shutdown_event.wait(1.0)
        threading.Thread(target=_watch, daemon=True).start()
    for sname in ("SIGINT", "SIGTERM"):
        if (sig := getattr(signal, sname, None)) is not None:
            try: signal.signal(sig, lambda _s, _f: (server.shutdown_event.set(), threading.Thread(target=server.shutdown, daemon=True).start()))
            except Exception: pass
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        for fn in (server.server_close, driver.close):
            try: fn()
            except Exception: pass
        if bridge_path is not None:
            try: bridge_path.unlink(missing_ok=True)
            except OSError: pass
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Modot isolated desktop loopback JSON-RPC agent")
    p.add_argument("--provider", default="virtual_canvas", choices=["virtual_canvas", "win_hidden_desktop", "x11_xvfb", "wsl_xvfb", "host_delegate"])
    for flag, kw in (("--host", {"default": "127.0.0.1"}), ("--port", {"type": int, "default": 0}), ("--resolution", {"default": DEFAULT_RESOLUTION}),
                     ("--launch-command", {"default": ""}), ("--bridge-file", {"default": ""}), ("--token", {"default": ""}), ("--owner-pid", {"type": int, "default": 0})):
        p.add_argument(flag, **kw)
    a = p.parse_args(argv)
    return run_agent_server(provider=a.provider, host=a.host, port=a.port, resolution=a.resolution,
                            launch_command=a.launch_command, bridge_file=a.bridge_file, token=a.token, owner_pid=a.owner_pid)


if __name__ == "__main__":
    raise SystemExit(main())
