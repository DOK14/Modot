"""Offline icon benchmark. Run with python -B -m bench.cu.grounding.

No host screenshots, accessibility metadata, reference positions or model calls are
supplied to the detector. The scorer alone sees the original drawing coordinates.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import io
import json
import math

from PIL import Image, ImageDraw

from loop.desktop_cu.coarse_to_fine import refine_capture


@dataclass(frozen=True)
class IconCase:
    size: tuple[int, int]
    center: tuple[int, int]
    icon: int
    offset: tuple[int, int]
    dark: bool
    shape: str
    zoom: int

    def prompt(self):
        nx, ny = (round(1000 * (p + err) / axis) for p, err, axis in zip(self.center, self.offset, self.size))
        return dict(norm_x=nx, norm_y=ny, zoom_scale=self.zoom)

    def render(self):
        w, h = self.size
        bg, fg = ("#243044", "#bfd5f3") if self.dark else ("#f4f6f9", "#385078")
        image = Image.new("RGB", (w, h), bg)
        draw = ImageDraw.Draw(image)
        cx, cy = self.center
        r = self.icon // 2
        for index in range(-4, 5):
            x = cx + index * (self.icon + 12)
            box = x - r, cy - r, x + r - 1, cy + r - 1
            if self.shape == "ring":
                draw.ellipse(box, outline=fg, width=3)
            elif self.shape == "plus":
                draw.rectangle((x - 2, cy - r, x + 1, cy + r - 1), fill=fg)
                draw.rectangle((x - r, cy - 2, x + r - 1, cy + 1), fill=fg)
            else:
                draw.rounded_rectangle(box, radius=3, fill=fg)
                draw.rectangle((x - 3, cy - 3, x + 2, cy + 2), fill=bg)
        if self.shape != "ring":
            draw.line((0, cy + r + 8, w, cy + r + 8), fill=fg)
        return image


def cases():
    for w, h in ((2560, 1440), (3840, 2160)):
        for icon in (16, 24):
            for i, (x, y, ex, ey) in enumerate((
                (19, 22, 7, -4), (w - 22, h - 19, -8, -4),
                (w // 4 + 7, 53, -5, 4), (w // 2, h // 2, 0, 0),
                (w // 3 + 14, h // 4 + 1, 8, 3), (w * 3 // 4 - 4, 121, -7, 5),
            )):
                yield IconCase((w, h), (x, y), icon, (ex, ey), bool(i % 2),
                               ("square", "ring", "plus")[i % 3], 2 + i % 2)


class WindowFixture:
    """Two captures from the same full-resolution canvas, with optional Retina backing."""

    def __init__(self, image, backing=1):
        self.image = image
        self.backing = backing
        self.calls = []

    def observe(self, target_id, **kw):
        self.calls.append(dict(kw))
        w, h = self.image.size
        region = kw["capture"] == "region"
        crop = kw.get("crop_bounds")
        if region:
            x, y, width, height = crop
            frame = self.image.crop((x, y, x + width, y + height))
        else:
            frame = self.image.copy()
            width = w
        scale = float(kw.get("zoom_scale") or 1) * self.backing
        limit = kw.get("max_long_edge", 1568)
        if limit:
            scale = min(scale, limit / max(frame.size))
        dims = tuple(round(d * scale) for d in frame.size)
        frame = frame.resize(dims, Image.Resampling.LANCZOS)
        data = io.BytesIO()
        frame.save(data, format="PNG")
        raw = data.getvalue()
        source = dict(kind="desktop-capture", targetId=target_id, captureMode=kw["capture"], crop=crop)
        payload = dict(width=frame.width, height=frame.height, mime="image/png", format="PNG",
                       imageScale=frame.width / width, pointsPerPixel=width / frame.width, source=source,
                       bytes=len(raw), hash=hashlib.sha256(raw).hexdigest(),
                       data_url="data:image/png;base64," + base64.b64encode(raw).decode())
        return dict(ok=True, targetId=target_id, snapshotVersion=f"sv_fixture_{len(self.calls)}",
                    bounds=[-300, 25, w, h], windowWidth=w, windowHeight=h, image=payload, controls=[])


def evaluate(observe=None):
    """Use the real two-pass detector. Tests can supply a registered desktop tool."""
    rows = []
    for case in cases():
        window = WindowFixture(case.render())
        prompt = case.prompt()
        if observe:
            res = observe(window, prompt)
        else:
            zoom = prompt.pop("zoom_scale")
            res, _ = refine_capture(lambda options: window.observe("fixture", **options),
                                    dict(ocr="off", zoom_scale=zoom), guard=lambda res: res, **prompt)
        if not res.get("ok"):
            raise RuntimeError((case, res.get("errorCode")))
        result = res["grounding"]
        seed = [round(prompt[k] * axis / 1000) for k, axis in zip(("norm_x", "norm_y"), case.size)]
        rows.append(dict(size=case.size, icon=case.icon, shape=case.shape,
                         seed=math.dist(seed, case.center),
                         coarse=math.dist(result["coarseWindowXY"], case.center),
                         fine=math.dist(result["windowXY"], case.center)))
    return rows


def summarize(rows):
    return {stage: dict(total=len(rows), hits=sum(r[stage] <= 2 for r in rows),
                        maxError=round(max(r[stage] for r in rows), 3),
                        meanError=round(sum(r[stage] for r in rows) / len(rows), 3))
            for stage in ("seed", "coarse", "fine")}


if __name__ == "__main__":
    report = summarize(evaluate())
    print(json.dumps(report, indent=2))
    if report["fine"]["maxError"] > 2 or report["fine"]["hits"] <= report["coarse"]["hits"]:
        raise SystemExit(1)
