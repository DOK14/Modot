"""M6-5. Local two-pass grounding for desktop_observe.

The coarse and fine images always come from separate, authorized backend reads.
Providers run locally on the unannotated images. They receive and return image
pixels, never screen coordinates. Only the caller maps them to window units.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import math
import threading
from typing import Any, Callable

from .som_wgc import build_unified_mark_map, extract_data_url_bytes
from .visual_grid import (
    CropGeometry, _extract_capture_scale_meta, resolve_normalized_xy, resolve_zoom_crop_bounds,
)


@dataclass(frozen=True)
class GroundingView:
    """Model input. image is RGB Pillow data. seed and marks are in this image's pixels."""

    stage: str
    image: Any
    seed: tuple[float, float] | None
    hint: str
    marks: tuple[dict, ...]
    geometry: CropGeometry
    region: tuple[float, float, float, float] | None  # Optional search box (left, top, right, bottom)


Provider = Callable[[GroundingView], tuple[float, float] | None]
_providers: dict[str, Provider] = {}
_registry_lock = threading.Lock()


def register_grounding_provider(name: str, fn: Provider | None) -> Provider | None:
    """Register a local detector; return the previous one. Pass None to unregister.

    fn(view) returns (x, y) in the current frame or None for no detection.
    The same detector handles stage='coarse' and stage='fine' for one request.
    """
    key = name.strip()
    if not key or (fn is not None and not callable(fn)):
        raise ValueError("Expected a named local grounding provider")
    with _registry_lock:
        previous = _providers.pop(key, None)
        if fn is not None:
            _providers[key] = fn
        return previous


def _edge_centers(view: GroundingView):
    """Extract compact icon outlines around the seed, including hollow glyphs."""
    from PIL import ImageChops, ImageFilter

    image = view.image
    sx = image.width / view.geometry.width
    sy = image.height / view.geometry.height
    px, py = view.seed
    # Search locally, even with a full-size Retina frame. Analyze a maximum
    # of 192x192 samples. Keep the exact two-axis ratios for remapping.
    box = view.region or (px - 56 * sx, py - 56 * sy, px + 56 * sx, py + 56 * sy)
    left, top = max(0, int(box[0])), max(0, int(box[1]))
    tile = image.crop((left, top, min(image.width, math.ceil(box[2])), min(image.height, math.ceil(box[3]))))
    original = tile.size
    tile.thumbnail((192, 192))
    dx, dy = original[0] / tile.width, original[1] / tile.height
    if view.stage == "coarse":
        # At 2-5 pixels per glyph a gradient filter would merge neighboring icons.
        # Find components by contrast against the local median toolbar color.
        from PIL import Image, ImageStat
        background = Image.new("RGB", tile.size, tuple(ImageStat.Stat(tile).median))
        red, green, blue = ImageChops.difference(tile, background).split()
    else:
        # A local max-min filter gives strong boundaries in both light and dark themes.
        high = tile.filter(ImageFilter.MaxFilter(3))
        low = tile.filter(ImageFilter.MinFilter(3))
        red, green, blue = ImageChops.difference(high, low).split()
    contrast = ImageChops.lighter(red, ImageChops.lighter(green, blue))
    if contrast.getextrema()[1] < 20:
        return
    threshold = max(20, contrast.getextrema()[1] * 0.3) if view.stage == "coarse" else 20
    mask = bytearray(contrast.point(lambda p: 1 if p >= threshold else 0).tobytes())
    w, h = tile.size
    for i, value in enumerate(mask):
        if not value:
            continue
        x0 = x1 = i % w
        y0 = y1 = i // w
        stack = [i]
        mask[i] = 0
        while stack:
            pos = stack.pop()
            x, y = pos % w, pos // w
            x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x), max(y1, y)
            for j in (pos - w, pos + w, pos - 1 if x else -1, pos + 1 if x + 1 < w else -1):
                if 0 <= j < len(mask) and mask[j]:
                    mask[j] = 0
                    stack.append(j)
        bw = (x1 - x0 + 1) * dx / sx
        bh = (y1 - y0 + 1) * dy / sy
        if min(bw, bh) < 4 or max(bw, bh) > 72 or not 0.25 <= bw / bh <= 4:
            continue
        yield left + (x0 + x1 + 1) * dx / 2, top + (y0 + y1 + 1) * dy / 2


def _default_detector(view: GroundingView) -> tuple[float, float] | None:
    def distance(point):
        if view.seed is None:
            return 0.0
        return math.hypot((point[0] - view.seed[0]) * view.geometry.width / view.image.width,
                          (point[1] - view.seed[1]) * view.geometry.height / view.image.height)

    hint = view.hint.casefold()
    if hint:
        matches = [m for m in view.marks if hint in m["text"].casefold()]
        if matches:
            best = min(matches, key=lambda m: (m["text"].casefold() != hint, distance(m["center"])))
            return best["center"]
        if view.seed is None:
            return None
    if view.seed is None:
        return None
    # Prefer accessible controls near the request, then fall back to image edges.
    centers = [m["center"] for m in view.marks if view.region or distance(m["center"]) <= 14]
    if centers:
        return min(centers, key=distance)
    center = min(_edge_centers(view), key=distance, default=None)
    if center is None or (not view.region and distance(center) > 28):
        return None
    return center


register_grounding_provider("default", _default_detector)


def _image_marks(res: dict, size: tuple[int, int], geometry: CropGeometry) -> tuple[dict, ...]:
    origin = None
    bounds = res.get("bounds") or res.get("windowBounds")
    if str(res.get("targetId", "")).startswith("win:"):
        if isinstance(bounds, dict):
            origin = (int(bounds.get("x") or 0), int(bounds.get("y") or 0))
        elif isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            origin = (int(bounds[0]), int(bounds[1]))
    controls, lines = res.get("controls") or res.get("elements") or [], res.get("ocrLines") or []
    marks = build_unified_mark_map(controls, lines, max_marks=len(controls) + len(lines) + 1,
                                   window_origin=origin, window_size=size)
    visible = []
    for m in marks:
        x, y = _to_image(geometry, m["center"])
        if 0 <= x < geometry.image_width and 0 <= y < geometry.image_height:
            visible.append(dict(center=(x, y), text=m.get("text", ""), source=m["source"]))
    return tuple(visible)


def _to_image(geometry: CropGeometry, point) -> tuple[float, float]:
    return ((point[0] - geometry.x) * geometry.image_width / geometry.width,
            (point[1] - geometry.y) * geometry.image_height / geometry.height)


def _seed(norm_x, norm_y, region_norm, size):
    if region_norm is not None:
        if not isinstance(region_norm, (list, tuple)) or len(region_norm) != 4:
            raise ValueError
        x, y, w, h = map(float, region_norm)
        if not (0 <= x < x + w <= 1000 and 0 <= y < y + h <= 1000):
            raise ValueError
        norm_x, norm_y = x + w / 2, y + h / 2
    if norm_x is None and norm_y is None:
        return None
    if not (0 <= float(norm_x) <= 1000 and 0 <= float(norm_y) <= 1000):
        raise ValueError
    return resolve_normalized_xy(norm_x, norm_y, *size)


class GroundingError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _read_frame(res: dict, coarse: bool):
    from PIL import Image
    image = res.get("image") or {}
    raw = extract_data_url_bytes(image.get("data_url"))
    if not res.get("ok") or not raw:
        code = res.get("captureErrorCode") or res.get("errorCode") or "grounding_capture_failed"
        raise GroundingError(code, "未取得目标窗口截图。")
    try:
        with Image.open(io.BytesIO(raw)) as source:
            frame = source.convert("RGB")
    except OSError:
        raise GroundingError("grounding_image_unavailable", "无法解码定位截图。") from None
    # CDP backends may ignore max_long_edge. Keep the coarse pass small here as well.
    if coarse:
        frame.thumbnail((512, 512))
    return frame


def _predict(provider, stage, image, seed, hint, marks, geometry, region_norm, size):
    region = None
    if region_norm:
        x, y, w, h = map(float, region_norm)
        left, top = _to_image(geometry, (x * size[0] / 1000, y * size[1] / 1000))
        right, bottom = _to_image(geometry, ((x + w) * size[0] / 1000, (y + h) * size[1] / 1000))
        region = (left, top, right, bottom)
        marks = tuple(m for m in marks if left <= m["center"][0] < right and top <= m["center"][1] < bottom)
    view = GroundingView(stage, image, _to_image(geometry, seed) if seed else None, hint, marks, geometry, region)
    try:
        hit = provider(view)
        if hit is None:
            return None
        x, y = hit
        if region and not (left <= x < right and top <= y < bottom):
            return None
        if 0 <= x < geometry.image_width and 0 <= y < geometry.image_height:
            return float(x), float(y)
    except Exception:
        raise GroundingError("grounding_provider_failed", "本地定位器未能完成定位。") from None
    raise GroundingError("grounding_out_of_bounds", "定位结果超出截图范围。")


def _size(res: dict, capture: str) -> tuple[int, int]:
    meta = _extract_capture_scale_meta(res, capture_mode=capture)
    w, h = meta.get("windowWidth", 0), meta.get("windowHeight", 0)
    if min(w, h) <= 0:
        raise GroundingError("grounding_capture_failed", "未取得目标窗口尺寸。")
    return w, h


def refine_capture(observe, options: dict, *, norm_x=None, norm_y=None, region_norm=None,
                   target_hint="", grounding_provider="default", guard) -> tuple[dict, list]:
    """Call the normal checked capture route twice. Return only the fine image."""
    name = str(grounding_provider).strip()
    with _registry_lock:
        provider = _providers.get(name)
    if provider is None:
        return dict(ok=False, errorCode="unknown_grounding_provider", error="未注册该本地定位器。"), []
    hint = str(target_hint or "").strip()
    reasons = []
    stop = options.get("should_stop") or (lambda: False)
    try:
        try:
            _seed(norm_x, norm_y, region_norm, (1, 1))
            if region_norm is None and norm_x is None and not hint:
                raise ValueError
            zoom = float(options.get("zoom_scale") or 3)
            if not 2 <= zoom <= 3:
                raise ValueError
        except (TypeError, ValueError):
            raise GroundingError("invalid_grounding_request", "请提供 0–1000 的坐标对、区域 [x,y,w,h] 或目标文字，放大倍数为 2–3。")
        if stop():
            raise GroundingError("cancelled", "已取消定位。")
        coarse = observe({**options, "capture": "window", "crop_bounds": None, "zoom_scale": 1.0,
                          "max_long_edge": 512, "image_format": "png",
                          "ocr": options["ocr"] if hint or options["ocr"] == "always" else "off"})
        reasons = guard(coarse).get("injectionReasons") or []
        image = _read_frame(coarse, True)
        size = _size(coarse, "window")
        geometry = CropGeometry(0, 0, *size, *image.size)
        seed = _seed(norm_x, norm_y, region_norm, size)
        hit = _predict(provider, "coarse", image, seed, hint, _image_marks(coarse, size, geometry),
                       geometry, region_norm, size)
        anchor = geometry.to_window(*hit) if hit else seed
        if anchor is None:
            raise GroundingError("grounding_not_found", "未能根据目标文字确定粗略位置。")
        if region_norm and hit is None:
            x, y, w, h = map(float, region_norm)
            x0, y0 = resolve_normalized_xy(x, y, *size)
            crop = [x0, y0, max(1, round((x + w) * size[0] / 1000) - x0),
                    max(1, round((y + h) * size[1] / 1000) - y0)]
        else:
            center = [1000 * coord / span for coord, span in zip(anchor, size)]
            crop, _ = resolve_zoom_crop_bounds([*center, 40], *size)
        if stop():
            raise GroundingError("cancelled", "已取消定位。")
        fine = observe({**options, "capture": "region", "crop_bounds": crop, "zoom_scale": zoom,
                        "image_format": options.get("image_format") or "png", "fresh": True})
        reasons = list(dict.fromkeys(reasons + (guard(fine).get("injectionReasons") or [])))
        local = _read_frame(fine, False)
        if (_size(fine, "region") != size or any(
                coarse.get(k) and fine.get(k) and coarse[k] != fine[k]
                for k in ("pid", "targetId", "windowCreatedAt"))):
            raise GroundingError("stale_snapshot", "两次观测之间目标窗口发生变化，请重新观测。")
        if stop():
            raise GroundingError("cancelled", "已取消定位。")
        img = fine["image"]
        source = img.setdefault("source", {})
        if source.get("captureMode", "region") != "region" or source.get("crop", crop) != crop:
            raise GroundingError("grounding_crop_mismatch", "实际截图范围与请求不符。")
        source.update(captureMode="region", crop=crop)
        geometry = CropGeometry(*crop, *local.size)
        prediction = _predict(provider, "fine", local, anchor, hint, _image_marks(fine, size, geometry),
                              geometry, region_norm, size)
        if prediction is None:
            raise GroundingError("grounding_not_found", "局部截图没有可定位的控件或图标。")
        x, y = geometry.to_window(*prediction)
        meta = dict(imageWidth=local.width, imageHeight=local.height, windowWidth=size[0], windowHeight=size[1],
                    imageScale=local.width / geometry.width, pointsPerPixel=geometry.width / local.width)
        img.update(meta)
        fine.update(meta, captureMode="region", grounding=dict(
            provider=name, coarseImageSize=list(image.size), coarseWindowXY=list(anchor),
            cropBounds=crop, zoomScale=zoom, imageXY=list(prediction), windowXY=[x, y], coordSpace="window",
            usage="使用本次 snapshotVersion，传 desktop_act(x,y,coord_space='window')。",
        ))
        return fine, reasons
    except GroundingError as exc:
        return dict(ok=False, errorCode=exc.code, error=str(exc)), reasons
    except ImportError:
        return dict(ok=False, errorCode="grounding_image_unavailable", error="无法解码定位截图。"), reasons
