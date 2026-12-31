#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Computer Use 2.5 视觉坐标网格、局部 2x 放大裁剪、Skydive 像素差异裁切与敏感窗口标题脱敏。"""
from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
import math
import struct
import zlib
import hashlib
import os
from pathlib import Path
import re
import sys
from typing import Any

DEFAULT_MAX_IMAGE_EDGE = 1568
DEFAULT_IMAGE_FORMAT = "jpeg"
DEFAULT_IMAGE_QUALITY = 82

# 硬底线敏感窗口标题特征（密码管理、银行/支付/收银台、证券/券商、加密钱包、税务、SSH/VPN/安全弹窗、隐私窗口），
# 避免空查询暴露或 auto 档自动放行。
_SENSITIVE_WINDOW_HINTS = (
    # 密码管理 / 凭据 / 验证器 / 钥匙串
    "credential manager", "凭据管理器", "1password", "bitwarden",
    "keepass", "keepassxc", "lastpass", "dashlane", "enpass", "nordpass",
    "roboform", "proton pass", "keychain", "钥匙串", "authenticator", "身份验证器",
    "authy", "yubico", "yubikey", "密码管理", "密码库", "口令管理", "密码保险箱",
    "password vault", "hashicorp vault",
    # 系统安全 / UAC / SSH / VPN / 证书安全弹窗
    "windows 安全中心", "windows security", "user account control", "用户账户控制",
    "证书管理", "certmgr", "本地安全策略", "ssh-agent", "passphrase", "pinentry",
    "smart card", "智能卡", "安全密钥", "security key", "u盾", "网银助手", "安全控件",
    "openvpn", "wireguard", "cisco anyconnect", "forticlient", "globalprotect",
    "kleopatra", "pageant", "putty", "xshell", "securecrt", "mobaxterm", "termius",
    # 银行 / 支付 / 收银台 / 转账
    "网银", "网上银行", "手机银行", "个人银行", "企业银行", "银行",
    "工商银行", "建设银行", "农业银行", "中国银行", "招商银行", "交通银行",
    "邮储银行", "平安银行", "民生银行", "中信银行", "浦发银行", "兴业银行", "光大银行",
    "支付宝", "微信支付", "云闪付", "收银台", "付款", "支付确认", "确认支付",
    "转账", "汇款", "信用卡", "账单支付", "结算台", "订单支付",
    "online banking", "internet banking", "mobile banking", "netbanking",
    "bank of ", "chase bank", "citibank", "hsbc", "wells fargo", "barclays", "icbc",
    "alipay", "wechat pay", "paypal", "stripe", "checkout", "payment",
    "wire transfer", "ach transfer", "venmo", "cash app", "revolut",
    # 证券 / 券商 / 股票期货交易
    "证券", "券商", "炒股", "股票交易", "期货交易", "基金交易",
    "同花顺", "东方财富", "通达信", "大智慧", "富途", "富途牛牛", "老虎证券",
    "华泰证券", "中信证券", "国泰君安", "招商证券", "广发证券", "银河证券",
    "海通证券", "中金财富", "平安证券", "银证转账", "委托下单",
    "brokerage", "securities", "fidelity", "charles schwab", "schwab",
    "vanguard", "etrade", "e*trade", "interactive brokers", "ibkr",
    "robinhood", "td ameritrade", "thinkorswim", "webull", "moomoo", "futubull",
    "tiger trade", "trading terminal",
    # 加密钱包 / 交易所 / 私钥
    "metamask", "ledger live", "trezor", "phantom wallet", "coinbase",
    "binance", "okx", "bybit", "kraken", "bitget", "electrum", "exodus",
    "trust wallet", "rabby", "imtoken", "tokenpocket", "keplr", "solflare",
    "币安", "欧易", "火币", "加密钱包", "助记词", "冷钱包", "硬件钱包", "私钥",
    # 税务 / 财务报税
    "个人所得税", "自然人电子税务局", "电子税务局", "税务局", "报税",
    "纳税申报", "发票平台", "金税", "税控", "财务系统", "出纳",
    "turbotax", "h&r block", "taxact", "irs.gov", "tax filing", "tax return", "e-file",
    # 隐私 / 无痕浏览
    "inprivate", "incognito", "无痕浏览", "隐私浏览", "隐私窗口", "private browsing",
)

# 常见敏感应用可执行文件名（小写，含或不含 .exe 均可匹配）
_SENSITIVE_EXE_STEMS = frozenset({
    # 密码管理 / 验证器 / 安全工具
    "1password", "bitwarden", "keepass", "keepassxc", "lastpass", "dashlane",
    "enpass", "nordpass", "roboform", "authy", "yubiauth", "credwiz", "consent",
    "kleopatra", "pinentry", "pinentry-qt", "pinentry-w32", "gpg", "gpg2",
    # SSH / VPN 客户端
    "putty", "pageant", "xshell", "securecrt", "mobaxterm", "finalshell", "termius",
    "openvpn-gui", "openvpn", "wireguard", "vpnui", "forticlient", "pangpa",
    # 金融 / 证券 / 支付 / 加密钱包 / 税务客户端
    "alipay", "hexin", "tdxw", "eastmoney", "futunn", "moomoo", "tws", "thinkorswim",
    "ledger live", "trezor suite", "electrum", "exodus", "etax", "its",
})

# 即时通讯与邮件应用特征（用于高风险发送/确认动作判定）
_IM_TITLE_HINTS = (
    "微信", "wechat", "weixin", "企业微信", "wecom", "wxwork",
    "钉钉", "dingtalk", "飞书", "lark", "feishu",
    "腾讯qq", "手机qq", "telegram", "slack", "discord",
    "whatsapp", "microsoft teams", "outlook", "foxmail", "thunderbird",
    "网易邮箱", "qq邮箱", "apple mail", "mail",
)
_IM_TITLE_WORD_RE = re.compile(r"(?:^|[\s\-_|/\\(\[\u3000])(?:qq|tim|teams|mail)(?:$|[\s\-_|/\\)\]\u3000])", re.IGNORECASE)
_IM_EXE_STEMS = frozenset({
    "wechat", "weixin", "wxwork", "wecom", "dingtalk", "feishu", "lark",
    "qq", "qqnt", "tim", "telegram", "slack", "discord", "whatsapp",
    "teams", "ms-teams", "outlook", "olk", "hxmail", "foxmail", "thunderbird",
    "mailmaster", "mail",
})

# 外部窗口高风险语义控件文本特征（中文子串 + 英文词边界，避免误伤 Display/Ascending/Postpone 等普通标签）
_HIGH_RISK_CONTROL_ZH = (
    "发送", "发消息", "删除", "清空", "移除", "销毁",
    "支付", "付款", "转账", "汇款", "下单", "购买",
    "提交", "确认", "批准", "同意", "发布", "发表",
    "覆盖", "注销", "卸载", "授权", "解锁",
)
_HIGH_RISK_CONTROL_EN_RE = re.compile(
    r"\b(?:"
    r"send|resend|delete|remove|erase|purge|clear\s+all|"
    r"pay|payment|transfer|checkout|check\s*out|purchase|buy|place\s+order|wire|"
    r"submit|confirm|approve|publish|post|overwrite|uninstall|authorize|authorise|unlock|"
    r"destroy|wipe|revoke"
    r")\b",
    re.IGNORECASE,
)
_IM_EXTRA_CONTROL_ZH = ("回复", "转发", "撤回", "群发", "发红包")
_IM_EXTRA_CONTROL_EN_RE = re.compile(r"\b(?:reply|forward|recall)\b", re.IGNORECASE)
_SENSITIVE_INPUT_FIELD_ZH = ("密码", "口令", "支付密码", "交易密码", "验证码", "银行卡", "卡号", "转账金额", "支付金额", "私钥", "助记词")
_SENSITIVE_INPUT_FIELD_EN_RE = re.compile(
    r"\b(?:password|passphrase|passwd|pin|cvv|cvc|otp|card\s*number|account\s*number|private\s*key|seed\s*phrase)\b",
    re.IGNORECASE,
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
        header = raw.split(";base64,", 1)[0].lower()
        buf = io.BytesIO()
        if "image/jpeg" in header or "image/jpg" in header:
            merged.save(buf, format="JPEG", quality=DEFAULT_IMAGE_QUALITY, optimize=True)
            out_mime = "image/jpeg"
        elif "image/webp" in header:
            try:
                merged.save(buf, format="WEBP", quality=DEFAULT_IMAGE_QUALITY)
                out_mime = "image/webp"
            except Exception:
                buf = io.BytesIO()
                merged.save(buf, format="PNG", optimize=True)
                out_mime = "image/png"
        else:
            merged.save(buf, format="PNG", optimize=True)
            out_mime = "image/png"
        out_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:{out_mime};base64," + out_b64
    except Exception:
        return raw


def resolve_max_image_edge(max_long_edge: int | None = None) -> int:
    """解析截图长边像素上限：显式参数优先，其次环境变量 `HARNESS_DESKTOP_MAX_IMAGE_EDGE`，默认 1568；0 表示禁用缩放。"""
    if max_long_edge is not None:
        try:
            return max(0, int(max_long_edge))
        except (TypeError, ValueError):
            return DEFAULT_MAX_IMAGE_EDGE
    raw = str(os.environ.get("HARNESS_DESKTOP_MAX_IMAGE_EDGE") or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_MAX_IMAGE_EDGE


def resolve_image_format(image_format: str | None = None) -> str:
    """解析规范化截图编码格式：显式参数优先，其次 `HARNESS_DESKTOP_IMAGE_FORMAT`，默认 `jpeg`（支持 jpeg/webp/png）。"""
    raw = str(image_format if image_format is not None else os.environ.get("HARNESS_DESKTOP_IMAGE_FORMAT") or "").strip().lower()
    if raw == "jpg":
        raw = "jpeg"
    if raw in {"jpeg", "webp", "png"}:
        return raw
    return DEFAULT_IMAGE_FORMAT


def normalize_screenshot_bytes(
    raw_png: bytes,
    *,
    window_width: int = 0,
    window_height: int = 0,
    orig_width: int = 0,
    orig_height: int = 0,
    max_long_edge: int | None = None,
    image_format: str | None = None,
    quality: int = DEFAULT_IMAGE_QUALITY,
    zoom_scale: float | None = None,
    is_region: bool = False,
) -> dict:
    """将原始无损 PNG 截图规范化为长边有界（默认 <= 1568）的 JPEG/WebP/PNG，并精确计算坐标换算系数。

    - 保持精确宽高比；`max_long_edge=0` 禁用下采样；
    - Pillow 或目标编码器不可用时优雅回退为无损 PNG；
    - 返回 `imageWidth/imageHeight/windowWidth/windowHeight/imageScale/pointsPerPixel/mime/format/bytes/hash/data_url`。
    """
    cap_edge = resolve_max_image_edge(max_long_edge)
    target_fmt = resolve_image_format(image_format)
    eff_quality = max(20, min(95, int(quality or DEFAULT_IMAGE_QUALITY)))
    eff_zoom = float(zoom_scale) if (zoom_scale is not None and float(zoom_scale) > 1.05) else 1.0

    src_w = max(0, int(orig_width or 0))
    src_h = max(0, int(orig_height or 0))
    out_bytes = raw_png
    out_w = src_w
    out_h = src_h
    out_mime = "image/png"
    out_fmt = "PNG"
    out_ext = "png"

    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(raw_png)) as opened:
            im = opened.copy()
        src_w, src_h = im.size
        tgt_w, tgt_h = src_w, src_h
        if eff_zoom > 1.05:
            z = min(3.0, eff_zoom)
            tgt_w = max(1, int(round(src_w * z)))
            tgt_h = max(1, int(round(src_h * z)))
        long_edge = max(tgt_w, tgt_h)
        if cap_edge > 0 and long_edge > cap_edge:
            ratio = float(cap_edge) / float(long_edge)
            tgt_w = max(1, int(round(tgt_w * ratio)))
            tgt_h = max(1, int(round(tgt_h * ratio)))

        if (tgt_w, tgt_h) != (src_w, src_h):
            resampling = getattr(Image, "Resampling", Image)
            filt = resampling.LANCZOS if (tgt_w < src_w or tgt_h < src_h) else resampling.BICUBIC
            im = im.resize((tgt_w, tgt_h), filt)
        out_w, out_h = im.size

        encoded = False
        if target_fmt == "jpeg":
            try:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="JPEG", quality=eff_quality, optimize=True)
                out_bytes = buf.getvalue()
                out_mime, out_fmt, out_ext = "image/jpeg", "JPEG", "jpg"
                encoded = True
            except Exception:
                encoded = False
        elif target_fmt == "webp":
            try:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="WEBP", quality=eff_quality)
                out_bytes = buf.getvalue()
                out_mime, out_fmt, out_ext = "image/webp", "WEBP", "webp"
                encoded = True
            except Exception:
                encoded = False
        if not encoded:
            buf = io.BytesIO()
            im.save(buf, format="PNG", optimize=True)
            out_bytes = buf.getvalue()
            out_mime, out_fmt, out_ext = "image/png", "PNG", "png"
    except Exception:
        out_bytes = raw_png
        out_w = src_w if src_w > 0 else max(0, int(window_width or 0))
        out_h = src_h if src_h > 0 else max(0, int(window_height or 0))
        out_mime, out_fmt, out_ext = "image/png", "PNG", "png"

    win_w = int(window_width) if int(window_width or 0) > 0 else (src_w or out_w)
    win_h = int(window_height) if int(window_height or 0) > 0 else (src_h or out_h)
    scale_ref_w = (src_w if (is_region and src_w > 0) else win_w) or out_w or 1
    image_scale = float(out_w) / float(scale_ref_w) if out_w > 0 else 1.0
    points_per_pixel = float(scale_ref_w) / float(out_w) if out_w > 0 else 1.0
    applied_scale = float(out_w) / float(src_w) if (src_w > 0 and out_w > 0) else image_scale
    digest = hashlib.sha256(out_bytes).hexdigest()
    return dict(
        imageWidth=int(out_w),
        imageHeight=int(out_h),
        windowWidth=int(win_w),
        windowHeight=int(win_h),
        origWidth=int(src_w or out_w),
        origHeight=int(src_h or out_h),
        imageScale=float(image_scale),
        pointsPerPixel=float(points_per_pixel),
        appliedScale=float(applied_scale),
        mime=out_mime,
        format=out_fmt,
        ext=out_ext,
        bytes=len(out_bytes),
        origPngBytes=len(raw_png),
        hash=digest,
        data_url=f"data:{out_mime};base64," + base64.b64encode(out_bytes).decode("ascii"),
    )


def remap_image_xy_to_window(
    x: Any,
    y: Any,
    *,
    image_scale: float | None = None,
    points_per_pixel: float | None = None,
    image_width: int = 0,
    image_height: int = 0,
    window_width: int = 0,
    window_height: int = 0,
) -> tuple[int, int]:
    """将模型在规范化截图空间读出的像素坐标 `(x, y)` 精确映射回真实窗口坐标并安全钳制。"""
    fx: float | None = None
    fy: float | None = None
    ppp = float(points_per_pixel) if (points_per_pixel is not None and float(points_per_pixel) > 0) else None
    isc = float(image_scale) if (image_scale is not None and float(image_scale) > 0) else None
    ref_factor = ppp if ppp is not None else ((1.0 / isc) if isc is not None else None)

    iw = int(image_width or 0)
    ih = int(image_height or 0)
    ww = int(window_width or 0)
    wh = int(window_height or 0)
    if iw > 0 and ww > 0:
        cand_x = float(ww) / float(iw)
        if ref_factor is None or abs(cand_x - ref_factor) <= max(0.02, 0.02 * ref_factor):
            fx = cand_x
            fy = (float(wh) / float(ih)) if (ih > 0 and wh > 0) else cand_x
    if fx is None:
        fx = ref_factor if ref_factor is not None else 1.0
    if fy is None:
        fy = fx

    if abs(fx - 1.0) < 1e-6 and abs(fy - 1.0) < 1e-6:
        return int(round(float(x))), int(round(float(y)))

    rx = int(round(float(x) * fx))
    ry = int(round(float(y) * fy))
    if ww > 0:
        rx = max(0, min(ww - 1, rx))
    if wh > 0:
        ry = max(0, min(wh - 1, ry))
    return rx, ry


@dataclass(frozen=True)
class CropGeometry:
    """One window-relative crop, measured in window units and returned image pixels."""

    x: int
    y: int
    width: int
    height: int
    image_width: int
    image_height: int

    @classmethod
    def from_capture(cls, image: dict, window_size: tuple[int, int] | None, fallback=None):
        source = image.get("source") or {}
        crop = source.get("crop", fallback)
        if not window_size or not isinstance(crop, (tuple, list)) or len(crop) != 4:
            return None
        win_w, win_h = window_size
        if min(win_w, win_h) <= 0:
            return None
        x, y, width, height = (int(v) for v in crop)
        iw = int(image.get("imageWidth") or image.get("width") or 0)
        ih = int(image.get("imageHeight") or image.get("height") or 0)
        if min(iw, ih, width, height) <= 0 or x >= win_w or y >= win_h:
            return None
        x, y = max(0, x), max(0, y)
        return cls(x, y, min(width, win_w - x), min(height, win_h - y), iw, ih)

    def to_window(self, x: float, y: float) -> tuple[int, int]:
        px, py = remap_image_xy_to_window(x, y, image_width=self.image_width,
                                         image_height=self.image_height, window_width=self.width,
                                         window_height=self.height)
        return self.x + px, self.y + py

    def norm_bounds(self, window_size: tuple[int, int]) -> tuple[float, float, float, float]:
        sx, sy = 1000 / window_size[0], 1000 / window_size[1]
        return self.x * sx, self.y * sy, (self.x + self.width) * sx, (self.y + self.height) * sy

    def visible_marks(self, marks: list[dict]) -> list[dict]:
        local = []
        for mark in marks:
            x, y, width, height = mark["rect"]
            x, y = x - self.x, y - self.y
            if x < self.width and y < self.height and x + width > 0 and y + height > 0:
                local.append({**mark, "rect": [x, y, width, height]})
        return local


def clear_capture_geometry_on_resize(meta: dict, size: dict) -> None:
    if any(meta.get(k) and size.get(k) and meta[k] != size[k] for k in ("windowWidth", "windowHeight")):
        for key in ("imageScale", "pointsPerPixel", "imageWidth", "imageHeight", "captureGeometries", "lastImageSnapshot"):
            meta.pop(key, None)


def update_capture_geometry(meta: dict, res: dict, scale: dict, is_region: bool) -> None:
    clear_capture_geometry_on_resize(meta, scale)
    size = {k: scale[k] for k in ("windowWidth", "windowHeight") if k in scale}
    meta.update(size)
    if not is_region and ("imageScale" in scale or "pointsPerPixel" in scale):
        meta.update({k: scale[k] for k in ("imageScale", "pointsPerPixel", "imageWidth", "imageHeight") if k in scale})
    image = res.get("image")
    if not isinstance(image, dict):
        return
    ww, wh = meta.get("windowWidth", 0), meta.get("windowHeight", 0)
    geometry = CropGeometry.from_capture(image, (ww, wh), fallback=None if is_region else [0, 0, ww, wh])
    version = str(res.get("snapshotVersion") or "")
    frames = dict(meta.get("captureGeometries") or {})
    frames.pop(version, None)
    if geometry:
        frames[version] = geometry
    while len(frames) > 24:  # Match the native helper's snapshot retention.
        frames.pop(next(iter(frames)))
    meta.update(lastImageSnapshot=version, captureGeometries=frames)


def remap_capture_pixel(meta: dict, px, py, coord_space: str, snapshot_version: str = "") -> tuple[int, int]:
    coord_space = str(coord_space or "auto").strip().lower()
    if coord_space == "window":
        return int(px), int(py)
    if coord_space == "image" or snapshot_version:
        frames = meta.get("captureGeometries") or {}
        geometry = frames.get(snapshot_version or meta.get("lastImageSnapshot"))
        if geometry:
            return geometry.to_window(px, py)
    return remap_image_xy_to_window(
        px, py, image_scale=meta.get("imageScale"), points_per_pixel=meta.get("pointsPerPixel"),
        image_width=meta.get("imageWidth"), image_height=meta.get("imageHeight"),
        window_width=meta.get("windowWidth"), window_height=meta.get("windowHeight"),
    )


def remap_bounds_to_window(
    bounds: list[int] | tuple[int, int, int, int],
    *,
    frame_width: int,
    frame_height: int,
    window_width: int,
    window_height: int,
) -> list[int]:
    """将下采样帧（如 1280px 差分帧）里的 `[x, y, w, h]` 精确映射回真实窗口坐标系。"""
    bx, by, bw, bh = [int(v) for v in bounds[:4]]
    fw = int(frame_width or 0)
    fh = int(frame_height or 0)
    ww = int(window_width or 0)
    wh = int(window_height or 0)
    if fw <= 0 or fh <= 0 or ww <= 0 or wh <= 0 or (fw == ww and fh == wh):
        return [bx, by, bw, bh]
    sx = float(ww) / float(fw)
    sy = float(wh) / float(fh)
    wx0 = max(0, min(ww - 1, int(round(bx * sx))))
    wy0 = max(0, min(wh - 1, int(round(by * sy))))
    wx1 = max(wx0 + 1, min(ww, int(round((bx + bw) * sx))))
    wy1 = max(wy0 + 1, min(wh, int(round((by + bh) * sy))))
    return [wx0, wy0, wx1 - wx0, wy1 - wy0]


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
    window_size: tuple[int, int] | list[int] | None = None,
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
        frame_bounds = [x0, y0, cw, ch]
        out_bounds = list(frame_bounds)
        win_w, win_h = w, h
        if isinstance(window_size, (list, tuple)) and len(window_size) >= 2:
            cand_w, cand_h = int(window_size[0] or 0), int(window_size[1] or 0)
            if cand_w > 0 and cand_h > 0:
                win_w, win_h = cand_w, cand_h
                if win_w != w or win_h != h:
                    out_bounds = remap_bounds_to_window(
                        frame_bounds,
                        frame_width=w,
                        frame_height=h,
                        window_width=win_w,
                        window_height=win_h,
                    )
        out = dict(
            ok=True,
            changed=True,
            pixelChangeRatio=round(ratio, 6),
            diffBounds=out_bounds,
            diffNormBounds=[int(round(v)) for v in nb],
            width=cw,
            height=ch,
            fullWidth=w,
            fullHeight=h,
            windowWidth=win_w,
            windowHeight=win_h,
            savedAreaPercent=saved_pct,
            data_url=out_url,
        )
        if out_bounds != frame_bounds:
            out["frameDiffBounds"] = frame_bounds
            out["frameWidth"] = w
            out["frameHeight"] = h
            out["diffScale"] = round(float(w) / float(win_w), 6)
        return out
    except Exception as exc:
        return dict(ok=False, changed=False, reason=f"diff_error:{exc}")


def _exe_stem(exe: str) -> str:
    raw = str(exe or "").strip().replace("\\", "/")
    if not raw:
        return ""
    name = raw.rsplit("/", 1)[-1].lower()
    if name.endswith(".exe") or name.endswith(".app"):
        name = name[:-4]
    return name.strip()


def is_sensitive_app_or_title(title: str = "", exe: str = "") -> bool:
    """判定目标窗口标题或进程可执行名是否属于敏感场景（银行/支付/证券/加密钱包/密码管理/税务/SSH/VPN/安全弹窗/隐私窗口）。"""
    stem = _exe_stem(exe)
    if stem and stem in _SENSITIVE_EXE_STEMS:
        return True
    blob = f"{title or ''} {exe or ''}".lower()
    if not blob.strip():
        return False
    return any(hint in blob for hint in _SENSITIVE_WINDOW_HINTS)


def _is_sensitive_window(title: str, exe: str = "", *, app_name: str = "") -> bool:
    """向后兼容的敏感窗口判定入口（兼容位置参数 `exe`/`app_name` 及关键字参数）。"""
    if is_sensitive_app_or_title(title, exe):
        return True
    if app_name and app_name != exe:
        return is_sensitive_app_or_title(title, app_name)
    return False


def is_im_or_messaging_app(title: str = "", exe: str = "") -> bool:
    """判定目标窗口是否属于即时通讯或邮件客户端（微信/企业微信/钉钉/飞书/QQ/Telegram/Slack/Discord/WhatsApp/Teams/Outlook/Mail）。"""
    stem = _exe_stem(exe)
    if stem and stem in _IM_EXE_STEMS:
        return True
    t = str(title or "").strip()
    if not t:
        return False
    low = t.lower()
    for hint in _IM_TITLE_HINTS:
        if hint == "mail":
            continue
        if hint in low:
            return True
    return bool(_IM_TITLE_WORD_RE.search(t))


def is_high_risk_control_label(text: str = "", *, is_im_app: bool = False, is_set_value: bool = False) -> bool:
    """判定外部窗口控件名称/文本是否属于高风险操作（发送/删除/支付/提交/确认/发布/授权等）。"""
    s = str(text or "").strip()
    if not s:
        return False
    if any(kw in s for kw in _HIGH_RISK_CONTROL_ZH):
        return True
    if _HIGH_RISK_CONTROL_EN_RE.search(s):
        return True
    if is_im_app:
        if any(kw in s for kw in _IM_EXTRA_CONTROL_ZH):
            return True
        if _IM_EXTRA_CONTROL_EN_RE.search(s):
            return True
    if is_set_value:
        if any(kw in s for kw in _SENSITIVE_INPUT_FIELD_ZH):
            return True
        if _SENSITIVE_INPUT_FIELD_EN_RE.search(s):
            return True
    return False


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
        process_exe = str(item.get("processExe") or "")
        is_sensitive = _is_sensitive_window(title, process_exe or app_name, app_name=app_name)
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


def _parse_win_hwnd(target_id: str) -> int | None:
    raw = str(target_id or "").strip()
    if not raw.lower().startswith("win:"):
        return None
    tail = raw.split(":", 1)[1].strip()
    try:
        val = int(tail, 16)
        return val if val > 0 else None
    except ValueError:
        return None


def _normalize_window_meta_entry(raw: dict | None, target_id: str) -> dict:
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    if raw.get("title"):
        out["title"] = str(raw["title"])
    exe = raw.get("processExe") or raw.get("exe") or ""
    if exe:
        out["exe"] = str(exe)
    app_name = raw.get("appName") or (Path(str(exe)).name if exe else "")
    if app_name:
        out["appName"] = str(app_name)
    if raw.get("pid") is not None and str(raw.get("pid")).strip() != "":
        out["pid"] = raw["pid"]
    hwnd_val = raw.get("hwnd")
    if hwnd_val is None:
        hwnd_val = _parse_win_hwnd(target_id)
    if hwnd_val is not None:
        out["hwnd"] = hwnd_val
    ct = raw.get("windowCreatedAt")
    if ct is None:
        ct = raw.get("createTime")
    if ct is None:
        ct = raw.get("processCreateTime")
    if ct is not None and str(ct).strip() != "":
        out["windowCreatedAt"] = ct
    win_w = int(raw.get("windowWidth") or 0)
    win_h = int(raw.get("windowHeight") or 0)
    if win_w <= 0 or win_h <= 0:
        for cand in (raw.get("windowBounds"), raw.get("bounds"), raw.get("rect"), raw.get("viewport")):
            cw, ch = _extract_wh(cand)
            if cw > 0 and ch > 0:
                win_w = win_w or cw
                win_h = win_h or ch
                break
    if win_w > 0:
        out["windowWidth"] = win_w
    if win_h > 0:
        out["windowHeight"] = win_h
    return out


def _extract_capture_scale_meta(res: dict | None, *, capture_mode: str = "") -> dict:
    """从 Windows/Mac 观测结果提取统一截图缩放元数据（兼容 image 嵌套与顶层字段，不丢弃 Mac pointsPerPixel）。"""
    if not isinstance(res, dict):
        return {}
    img = res.get("image") if isinstance(res.get("image"), dict) else None
    win_w = int(res.get("windowWidth") or 0)
    win_h = int(res.get("windowHeight") or 0)
    if (win_w <= 0 or win_h <= 0) and img is not None:
        win_w = win_w or int(img.get("windowWidth") or 0)
        win_h = win_h or int(img.get("windowHeight") or 0)
    if win_w <= 0 or win_h <= 0:
        for cand in (res.get("windowBounds"), res.get("bounds"), res.get("viewport"), res.get("rect")):
            cw, ch = _extract_wh(cand)
            if cw > 0 and ch > 0:
                win_w = win_w or cw
                win_h = win_h or ch
                break

    img_w = int((img.get("imageWidth") or img.get("width") or 0) if img is not None else (res.get("imageWidth") or 0))
    img_h = int((img.get("imageHeight") or img.get("height") or 0) if img is not None else (res.get("imageHeight") or 0))
    raw_scale = res.get("imageScale")
    if raw_scale is None and img is not None:
        raw_scale = img.get("imageScale")
    raw_ppp = res.get("pointsPerPixel")
    if raw_ppp is None and img is not None:
        raw_ppp = img.get("pointsPerPixel")

    img_scale: float | None = None
    pts_per_px: float | None = None
    try:
        if raw_scale is not None and float(raw_scale) > 0:
            img_scale = float(raw_scale)
    except (TypeError, ValueError):
        img_scale = None
    try:
        if raw_ppp is not None and float(raw_ppp) > 0:
            pts_per_px = float(raw_ppp)
    except (TypeError, ValueError):
        pts_per_px = None

    if img_scale is None and pts_per_px is not None:
        img_scale = 1.0 / pts_per_px
    elif pts_per_px is None and img_scale is not None:
        pts_per_px = 1.0 / img_scale
    elif img_scale is None and pts_per_px is None and img_w > 0 and win_w > 0 and capture_mode != "region":
        img_scale = float(img_w) / float(win_w)
        pts_per_px = float(win_w) / float(img_w)

    out: dict = {}
    if win_w > 0:
        out["windowWidth"] = win_w
    if win_h > 0:
        out["windowHeight"] = win_h
    if img_w > 0:
        out["imageWidth"] = img_w
    if img_h > 0:
        out["imageHeight"] = img_h
    if img_scale is not None:
        out["imageScale"] = img_scale
    if pts_per_px is not None:
        out["pointsPerPixel"] = pts_per_px
    if img is not None:
        if img.get("mime"):
            out["mime"] = str(img["mime"])
        if img.get("format"):
            out["format"] = str(img["format"])
    return out


def _probe_win32_window_identity(hwnd: int) -> dict:
    """Windows 轻量进程内窗口身份探测（<0.1ms，不走 UIA 遍历、不写快照）：返回 title/pid/exe/appName/hwnd/windowCreatedAt。"""
    if sys.platform != "win32" or not hwnd or int(hwnd) <= 0:
        return {}
    try:
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        h = wt.HWND(int(hwnd))
        if not u32.IsWindow(h):
            return {}
        title = ""
        n = int(u32.GetWindowTextLengthW(h) or 0)
        if n > 0:
            buf = ctypes.create_unicode_buffer(min(n + 2, 1024))
            u32.GetWindowTextW(h, buf, len(buf))
            title = buf.value or ""
        pid_v = wt.DWORD(0)
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid_v))
        pid = int(pid_v.value or 0)
        exe = ""
        created_at: int | None = None
        if pid > 0:
            k32.OpenProcess.restype = wt.HANDLE
            hproc = k32.OpenProcess(0x1000, False, wt.DWORD(pid))
            if hproc:
                try:
                    exe_len = wt.DWORD(1024)
                    exe_buf = ctypes.create_unicode_buffer(1024)
                    if k32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(exe_len)):
                        exe = exe_buf.value or ""
                    ft_c, ft_e, ft_k, ft_u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
                    if k32.GetProcessTimes(hproc, ctypes.byref(ft_c), ctypes.byref(ft_e), ctypes.byref(ft_k), ctypes.byref(ft_u)):
                        ct_val = (int(ft_c.dwHighDateTime) << 32) | int(ft_c.dwLowDateTime)
                        if ct_val > 0:
                            created_at = ct_val
                finally:
                    k32.CloseHandle(hproc)
        app_name = Path(exe).name if exe else ""
        out: dict = {"hwnd": int(hwnd)}
        if title:
            out["title"] = title
        if pid > 0:
            out["pid"] = pid
        if exe:
            out["exe"] = exe
            out["processExe"] = exe
        if app_name:
            out["appName"] = app_name
        if created_at is not None:
            out["windowCreatedAt"] = created_at
        return out
    except Exception:
        return {}


def build_capture_payload(
    orig_png: bytes,
    *,
    w_rect: list[int],
    out_w: int,
    out_h: int,
    crop_x: int,
    crop_y: int,
    is_region: bool,
    capture_method: str,
    zoom_scale: float | None,
    max_long_edge: int | None,
    image_format: str | None,
    include_raw_png: bool,
    normalize_fn,
    frame_hash_fn,
    upscale_fn,
) -> dict:
    """规范化截图并构建 `_capture_single_window_png` 统一回执。"""
    w, h = int(w_rect[2]), int(w_rect[3])
    frame_hash = frame_hash_fn(orig_png)
    norm = normalize_fn(
        orig_png, window_width=w, window_height=h, orig_width=out_w, orig_height=out_h,
        max_long_edge=max_long_edge, image_format=image_format, zoom_scale=zoom_scale, is_region=is_region,
    )
    if (
        zoom_scale is not None and float(zoom_scale) > 1.05
        and norm["imageWidth"] == out_w and norm["imageHeight"] == out_h and norm["mime"] == "image/png"
    ):
        up_png, up_scale, up_w, up_h = upscale_fn(orig_png, float(zoom_scale))
        if up_w > 0 and up_h > 0 and up_w != out_w:
            ref_w = float(out_w if is_region else w)
            norm.update(
                imageWidth=up_w, imageHeight=up_h, appliedScale=float(up_scale),
                imageScale=float(up_w) / ref_w, pointsPerPixel=ref_w / float(up_w),
                bytes=len(up_png), hash=hashlib.sha256(up_png).hexdigest(),
                data_url="data:image/png;base64," + base64.b64encode(up_png).decode("ascii"),
            )
    payload = dict(
        ok=True, width=norm["imageWidth"], height=norm["imageHeight"],
        imageWidth=norm["imageWidth"], imageHeight=norm["imageHeight"],
        windowWidth=w, windowHeight=h, origWidth=out_w, origHeight=out_h,
        imageScale=norm["imageScale"], pointsPerPixel=norm["pointsPerPixel"],
        appliedScale=round(norm["appliedScale"], 4), cropOrigin=[crop_x, crop_y],
        windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w, h=h), frameHash=frame_hash,
        bytes=norm["bytes"], origPngBytes=len(orig_png), hash=norm["hash"],
        mime=norm["mime"], format=norm["format"], ext=norm["ext"],
        captureMethod=capture_method, data_url=norm["data_url"],
    )
    if include_raw_png:
        payload["_orig_png"] = orig_png
    return payload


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
