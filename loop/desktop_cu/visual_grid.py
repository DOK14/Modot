#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Computer Use 2.5 视觉坐标网格、局部 2x 放大裁剪、Skydive 像素差异裁切与敏感窗口标题脱敏。"""
from __future__ import annotations

import base64
import re
from typing import Any

# 硬底线敏感窗口标题/进程特征（凭据管理器、密码库、私钥/钱包、隐私窗口），避免空查询暴露或 auto 档自动放行
_SENSITIVE_WINDOW_HINTS = (
    "credential manager", "凭据管理器", "1password", "bitwarden",
    "keepass", "lastpass", "windows 安全中心", "user account control",
    "keychain", "authenticator", "密码管理", "密码库", "metamask",
    "ledger live", "trezor", "inprivate", "incognito", "无痕浏览", "隐私浏览",
)

_REDACTED_SENSITIVE_TITLE = "[已隐藏敏感窗口标题]"
_EMAIL_IN_TITLE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def overlay_coordinate_grid(
    data_url: str,
    *,
    step: int = 100,
    norm_bounds: tuple[float, float, float, float] | list[float] | None = None,
) -> str:
    """在截图原图或局部放大图上叠加 0–1000 归一化半透明坐标网格与刻度，供视觉模型直接读出 `(norm_x, norm_y)` 精准点击自绘界面。

    当传入 `norm_bounds=(nx0, ny0, nx1, ny1)`（如局部 zoom 或 diff 裁剪图）时，刻度严格显示原整窗的真实 0–1000 坐标，
    模型可直接把从局部放大图读出的 `(norm_x, norm_y)` 传入 `desktop_act` 实现亚像素级精准定位。
    """
    raw = str(data_url or "")
    if not raw.startswith("data:image/") or ";base64," not in raw:
        return raw
    try:
        import base64
        import io
        from PIL import Image, ImageDraw
    except Exception:
        return raw
    try:
        _, b64 = raw.split(";base64,", 1)
        img_bytes = base64.b64decode(b64)
        with Image.open(io.BytesIO(img_bytes)) as src:
            base = src.convert("RGBA")
        w, h = base.size
        if w < 40 or h < 40:
            return raw
        if norm_bounds is not None and len(norm_bounds) == 4:
            nx0, ny0, nx1, ny1 = [float(v) for v in norm_bounds]
            nx0 = max(0.0, min(999.0, nx0))
            ny0 = max(0.0, min(999.0, ny0))
            nx1 = max(nx0 + 1.0, min(1000.0, nx1))
            ny1 = max(ny0 + 1.0, min(1000.0, ny1))
        else:
            nx0, ny0, nx1, ny1 = 0.0, 0.0, 1000.0, 1000.0

        span_x = nx1 - nx0
        span_y = ny1 - ny0
        min_span = min(span_x, span_y)
        if norm_bounds is not None and step == 100:
            if min_span <= 160:
                step_i = 20
            elif min_span <= 380:
                step_i = 50
            else:
                step_i = 100
        else:
            step_i = max(10, min(500, int(step)))

        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        line_col = (255, 196, 0, 96)
        halo_col = (12, 14, 18, 200)
        text_col = (255, 232, 128, 240)

        start_vx = (int(nx0 // step_i) + 1) * step_i
        for vx in range(start_vx, int(nx1), step_i):
            gx = int(round(w * (vx - nx0) / span_x))
            if gx <= 2 or gx >= w - 2:
                continue
            draw.line([(gx, 0), (gx, h)], fill=line_col, width=1)
            lbl = str(vx)
            draw.rectangle([max(0, gx - 12), 2, min(w - 1, gx + 14), 14], fill=halo_col)
            draw.text((max(1, gx - 10), 3), lbl, fill=text_col)

        start_vy = (int(ny0 // step_i) + 1) * step_i
        for vy in range(start_vy, int(ny1), step_i):
            gy = int(round(h * (vy - ny0) / span_y))
            if gy <= 2 or gy >= h - 2:
                continue
            draw.line([(0, gy), (w, gy)], fill=line_col, width=1)
            lbl = str(vy)
            draw.rectangle([2, max(0, gy - 6), 28, min(h - 1, gy + 6)], fill=halo_col)
            draw.text((4, max(1, gy - 5)), lbl, fill=text_col)

        merged = Image.alpha_composite(base, overlay).convert("RGB")
        buf = io.BytesIO()
        merged.save(buf, format="PNG", optimize=True)
        out_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return "data:image/png;base64," + out_b64
    except Exception:
        return raw


def _extract_wh(obj: Any) -> tuple[int, int]:
    """统一兼容 list/tuple `[x, y, w, h]` 与 dict `{"w"/"width", "h"/"height"}` 尺寸读取（同时覆盖内置浏览器与宿主机窗口）。"""
    if isinstance(obj, dict):
        w = int(obj.get("width") or obj.get("w") or 0)
        h = int(obj.get("height") or obj.get("h") or 0)
        if w > 0 and h > 0:
            return w, h
    elif isinstance(obj, (list, tuple)) and len(obj) >= 4:
        w, h = int(obj[2] or 0), int(obj[3] or 0)
        if w > 0 and h > 0:
            return w, h
    return 0, 0


def resolve_normalized_xy(norm_x: Any, norm_y: Any, width: int, height: int) -> tuple[int, int] | None:
    """将 0–1000 归一化坐标转换为目标窗口内相对像素坐标 (x, y)。"""
    if norm_x is None or norm_y is None or width <= 0 or height <= 0:
        return None
    try:
        nx = max(0.0, min(1000.0, float(norm_x)))
        ny = max(0.0, min(1000.0, float(norm_y)))
    except (TypeError, ValueError):
        return None
    px = max(0, min(width - 1, int(round(width * nx / 1000.0))))
    py = max(0, min(height - 1, int(round(height * ny / 1000.0))))
    return px, py


def resolve_zoom_crop_bounds(
    zoom_norm: Any,
    width: int,
    height: int,
    *,
    default_radius: float = 140.0,
) -> tuple[list[int], tuple[float, float, float, float]] | None:
    """把 `zoom_norm=[norm_x, norm_y]`（可选第 3 项半径 `radius`，默认 140/1000）换算为贴边防裁切的像素裁剪框与真实整窗归一化区间。"""
    if zoom_norm is None or width <= 0 or height <= 0:
        return None
    try:
        if isinstance(zoom_norm, dict):
            nx = float(zoom_norm.get("norm_x"))
            ny = float(zoom_norm.get("norm_y"))
            rad = float(zoom_norm.get("radius") or default_radius)
        elif isinstance(zoom_norm, (list, tuple)) and len(zoom_norm) >= 2:
            nx = float(zoom_norm[0])
            ny = float(zoom_norm[1])
            rad = float(zoom_norm[2]) if len(zoom_norm) >= 3 and zoom_norm[2] is not None else float(default_radius)
        else:
            return None
    except (TypeError, ValueError):
        return None

    nx = max(0.0, min(1000.0, nx))
    ny = max(0.0, min(1000.0, ny))
    rad = max(40.0, min(450.0, rad))
    span = min(1000.0, rad * 2.0)

    nx0 = max(0.0, min(1000.0 - span, nx - rad))
    ny0 = max(0.0, min(1000.0 - span, ny - rad))
    nx1 = min(1000.0, nx0 + span)
    ny1 = min(1000.0, ny0 + span)

    px0 = max(0, min(width - 1, int(round(width * nx0 / 1000.0))))
    py0 = max(0, min(height - 1, int(round(height * ny0 / 1000.0))))
    px1 = max(px0 + 1, min(width, int(round(width * nx1 / 1000.0))))
    py1 = max(py0 + 1, min(height, int(round(height * ny1 / 1000.0))))
    pw = max(1, px1 - px0)
    ph = max(1, py1 - py0)
    exact_nb = (
        px0 * 1000.0 / float(width),
        py0 * 1000.0 / float(height),
        (px0 + pw) * 1000.0 / float(width),
        (py0 + ph) * 1000.0 / float(height),
    )
    return [px0, py0, pw, ph], exact_nb


def compute_diff_crop(
    before_data_url: str,
    after_data_url: str,
    *,
    pad: int = 28,
    min_ratio: float = 0.0004,
    pixel_threshold: int = 14,
    coordinate_grid: bool = True,
) -> dict:
    """Skydive 风格前后帧像素差分裁剪：无变化时不传图（0 视觉 Token），有变化时仅回传变化 ROI 局部图并叠加整窗 0–1000 网格。"""
    b_raw = str(before_data_url or "")
    a_raw = str(after_data_url or "")
    if not (b_raw.startswith("data:image/") and ";base64," in b_raw and a_raw.startswith("data:image/") and ";base64," in a_raw):
        return dict(ok=False, changed=False, reason="missing_frame_data")
    try:
        import base64
        import io
        from PIL import Image, ImageChops
    except Exception as exc:
        return dict(ok=False, changed=False, reason=f"pil_unavailable:{exc}")
    try:
        b_bytes = base64.b64decode(b_raw.split(";base64,", 1)[1])
        a_bytes = base64.b64decode(a_raw.split(";base64,", 1)[1])
        with Image.open(io.BytesIO(b_bytes)) as b_src, Image.open(io.BytesIO(a_bytes)) as a_src:
            after_im = a_src.convert("RGB")
            before_im = b_src.convert("RGB")
        w, h = after_im.size
        if w <= 0 or h <= 0:
            return dict(ok=False, changed=False, reason="empty_image")
        if before_im.size != after_im.size:
            before_im = before_im.resize((w, h), Image.Resampling.BILINEAR)
        diff_gray = ImageChops.difference(before_im, after_im).convert("L")
        thr = max(1, min(250, int(pixel_threshold)))
        mask = diff_gray.point(lambda p: 255 if p >= thr else 0)
        hist = mask.histogram()
        changed_px = int(hist[255]) if len(hist) > 255 else 0
        total_px = max(1, w * h)
        ratio = float(changed_px) / float(total_px)
        bbox = mask.getbbox()
        if bbox is None or ratio < float(min_ratio):
            return dict(
                ok=True,
                changed=False,
                pixelChangeRatio=round(ratio, 6),
                diffBounds=None,
                diffNormBounds=None,
                savedAreaPercent=100.0,
                data_url=None,
            )

        bx0, by0, bx1, by1 = bbox
        p = max(0, int(pad))
        x0 = max(0, bx0 - p)
        y0 = max(0, by0 - p)
        x1 = min(w, bx1 + p)
        y1 = min(h, by1 + p)

        # 保持最小可读上下文框（140x90），避免单光标闪烁截得过小看不清周围控件
        min_w = min(w, 140)
        min_h = min(h, 90)
        if (x1 - x0) < min_w:
            cx = (x0 + x1) // 2
            x0 = max(0, min(w - min_w, cx - min_w // 2))
            x1 = min(w, x0 + min_w)
        if (y1 - y0) < min_h:
            cy = (y0 + y1) // 2
            y0 = max(0, min(h - min_h, cy - min_h // 2))
            y1 = min(h, y0 + min_h)

        cw, ch = max(1, x1 - x0), max(1, y1 - y0)
        cropped = after_im.crop((x0, y0, x1, y1))
        buf = io.BytesIO()
        cropped.save(buf, format="PNG", optimize=True)
        out_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        nb = (
            x0 * 1000.0 / float(w),
            y0 * 1000.0 / float(h),
            x1 * 1000.0 / float(w),
            y1 * 1000.0 / float(h),
        )
        if coordinate_grid:
            out_url = overlay_coordinate_grid(out_url, norm_bounds=nb)
        saved_pct = round(max(0.0, (1.0 - float(cw * ch) / float(total_px)) * 100.0), 1)
        return dict(
            ok=True,
            changed=True,
            pixelChangeRatio=round(ratio, 6),
            diffBounds=[x0, y0, cw, ch],
            diffNormBounds=[int(round(v)) for v in nb],
            width=cw,
            height=ch,
            fullWidth=w,
            fullHeight=h,
            savedAreaPercent=saved_pct,
            data_url=out_url,
        )
    except Exception as exc:
        return dict(ok=False, changed=False, reason=f"diff_error:{exc}")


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
            clean_title = _EMAIL_IN_TITLE_RE.sub("[邮箱已脱敏]", title)
            if clean_title != title:
                item["title"] = clean_title
                item["emailRedacted"] = True
                title = clean_title
            if len(title) > 60:
                item["title"] = title[:57].rstrip() + "..."
                item["titleTrimmed"] = True
            trimmed = True
        out.append(item)
    return out, trimmed
