#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Windows 原生本地 OCR（Windows.Media.Ocr）、文字坐标定位与长列表翻页去重拼接。

设计目标：
    1. 零第三方依赖：直接复用 Windows 10/11 内置 WinRT `Windows.Media.Ocr`，
       以懒启动常驻子进程（标准输入/输出 JSON 行协议 + 内存流解码，不落临时文件）
       将单次 OCR 延迟压到 ~30-70ms。
    2. 面向自绘界面（微信/Qt/Electron/游戏）：自动清洗中文 OCR 字符间多余空格、
       保留词级与行级边界框，支持小字局部放大识别与「按当前画面上的文字精确点击」。
    3. 面向长聊天/长列表：提供确定性的重叠行对齐与去重拼接，支持向上翻旧消息与向下翻列表。
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from difflib import SequenceMatcher
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time


IS_WINDOWS = sys.platform == "win32"

_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

_FULLWIDTH_MAP = str.maketrans({
    "（": "(", "）": ")", "【": "[", "】": "]", "｛": "{", "｝": "}",
    "，": ",", "。": ".", "：": ":", "；": ";", "！": "!", "？": "?",
    "“": '"', "”": '"', "‘": "'", "’": "'", "　": " ", "－": "-", "—": "-",
})

_CJK_RANGE = r"\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f\uff00-\uffef"
_RE_CJK_GAP = re.compile(rf"(?<=[{_CJK_RANGE}])\s+(?=[{_CJK_RANGE}])")
_RE_CJK_LEFT_PUNCT = re.compile(rf"(?<=[{_CJK_RANGE}])\s+(?=[()\[\]{{}}·/+\-])")
_RE_CJK_RIGHT_PUNCT = re.compile(rf"(?<=[()\[\]{{}}·/+\-])\s+(?=[{_CJK_RANGE}])")
_RE_MULTI_SPACE = re.compile(r"\s+")


def clean_display_text(text: str) -> str:
    """整理 Windows 中文 OCR 输出的多余字间空格，保留英文单词间自然空格。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = s.replace("\u3000", " ")
    # 多次折叠，处理连续多个单汉字被空格隔开的情况
    prev = None
    while prev != s:
        prev = s
        s = _RE_CJK_GAP.sub("", s)
    s = _RE_CJK_LEFT_PUNCT.sub("", s)
    s = _RE_CJK_RIGHT_PUNCT.sub("", s)
    # 合并括号内侧空格，如 "( 20 )" -> "(20)"
    s = re.sub(r"\(\s+", "(", s)
    s = re.sub(r"\s+\)", ")", s)
    s = re.sub(r"（\s+", "（", s)
    s = re.sub(r"\s+）", "）", s)
    return _RE_MULTI_SPACE.sub(" ", s).strip()


def normalize_match_key(text: str) -> str:
    """生成大小写、全半角与空白无关的文字匹配键，用于精确按字定位与翻页去重。"""
    s = clean_display_text(text).translate(_FULLWIDTH_MAP).lower()
    return _RE_MULTI_SPACE.sub("", s)


def upscale_png(png_bytes: bytes, scale: float) -> tuple[bytes, float, int, int]:
    """使用 Pillow Lanczos 放大并轻度增强局部小字对比度与锐度，返回 (png_bytes, applied_scale, width, height)。"""
    try:
        from PIL import Image, ImageEnhance
    except ImportError:
        return png_bytes, 1.0, 0, 0
    try:
        with Image.open(BytesIO(png_bytes)) as img:
            w, h = img.size
            eff = max(1.0, min(3.0, float(scale or 1.0)))
            # 小字窄列（如 QQ/微信左侧列表）允许更高像素上限，保证 12px 灰字清晰不粘连
            max_cap = 4096.0 if eff >= 2.2 else 3840.0
            if max(w, h) * eff > max_cap:
                eff = max(1.0, max_cap / max(1, max(w, h)))
            if eff <= 1.05:
                return png_bytes, 1.0, w, h
            nw = max(1, int(round(w * eff)))
            nh = max(1, int(round(h * eff)))
            resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
            if eff >= 2.2:
                resized = ImageEnhance.Contrast(resized).enhance(1.18)
                resized = ImageEnhance.Sharpness(resized).enhance(1.42)
            elif eff >= 1.35:
                resized = ImageEnhance.Sharpness(resized).enhance(1.35)
            out = BytesIO()
            resized.save(out, format="PNG")
            return out.getvalue(), nw / max(1, w), nw, nh
    except Exception:
        return png_bytes, 1.0, 0, 0


def pad_png_for_ocr(png_bytes: bytes, pad_px: int = 12) -> tuple[bytes, int]:
    """在图片四周按边缘底色补一圈留白，防止贴边文字（如微信右侧气泡）被 WinRT OCR 切字或拆词，同时不破坏深色模式二值化阈值。"""
    p = max(0, min(32, int(pad_px or 0)))
    if not png_bytes or p <= 0:
        return png_bytes, 0
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return png_bytes, 0
    try:
        with Image.open(BytesIO(png_bytes)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            samples: list[tuple[int, int, int]] = []
            if w > 0 and h > 0:
                step_x = max(1, w // 12)
                step_y = max(1, h // 12)
                for x in range(0, w, step_x):
                    samples.append(rgb.getpixel((x, 0)))
                    samples.append(rgb.getpixel((x, h - 1)))
                for y in range(0, h, step_y):
                    samples.append(rgb.getpixel((0, y)))
                    samples.append(rgb.getpixel((w - 1, y)))
            if samples:
                rs = sorted(c[0] for c in samples)
                gs = sorted(c[1] for c in samples)
                bs = sorted(c[2] for c in samples)
                mid = len(samples) // 2
                fill = (rs[mid], gs[mid], bs[mid])
            else:
                fill = (255, 255, 255)
            padded = ImageOps.expand(rgb, border=p, fill=fill)
            out = BytesIO()
            padded.save(out, format="PNG")
            return out.getvalue(), p
    except Exception:
        return png_bytes, 0


def png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    """从 PNG IHDR 头零开销读取原始像素宽高 (width, height)。"""
    if not png_bytes or len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return 0, 0
    try:
        w = int.from_bytes(png_bytes[16:20], "big")
        h = int.from_bytes(png_bytes[20:24], "big")
        return w, h
    except Exception:
        return 0, 0


def compute_pixel_change_ratio(
    png_a: bytes,
    png_b: bytes,
    *,
    threshold: int = 12,
    max_dim: int = 320,
) -> float:
    """计算两帧画面的像素变化占比（0.0~1.0，耗时 <2ms），用于核验点击与后台滚轮是否真正生效。"""
    if not png_a or not png_b:
        return 0.0
    if png_a == png_b:
        return 0.0
    try:
        from PIL import Image, ImageChops
        with Image.open(BytesIO(png_a)) as ia, Image.open(BytesIO(png_b)) as ib:
            wa, ha = ia.size
            wb, hb = ib.size
            if wa <= 0 or ha <= 0 or wb <= 0 or hb <= 0:
                return 0.0
            if abs(wa - wb) > 4 or abs(ha - hb) > 4:
                return 1.0
            scale = min(1.0, float(max_dim) / max(wa, ha))
            tw = max(16, int(round(wa * scale)))
            th = max(16, int(round(ha * scale)))
            ga = ia.convert("L").resize((tw, th), Image.Resampling.BILINEAR)
            gb = ib.convert("L").resize((tw, th), Image.Resampling.BILINEAR)
            diff = ImageChops.difference(ga, gb)
            hist = diff.histogram()
            total = tw * th
            changed = sum(hist[min(255, max(1, int(threshold))):])
            return float(changed) / max(1, total)
    except Exception:
        return 0.0 if png_a == png_b else 1.0


def format_ocr_lines_text(lines: list[dict]) -> str:
    """将 OCR 行拼接为可读文本，对贴近窗口/裁剪边缘可能被切掉的半句显式标注 `[贴边可能截断]`。"""
    out = []
    for ln in lines or []:
        txt = str(ln.get("text") or "").strip()
        if not txt:
            continue
        if ln.get("clipped"):
            out.append(f"[贴边可能截断] {txt}")
        else:
            out.append(txt)
    return "\n".join(out)


def compute_frame_hash(png_bytes: bytes) -> str:
    """计算 16x16 均值灰度感知指纹（64 位十六进制），用于快速检测画面是否真的发生变化。"""
    if not png_bytes:
        return ""
    try:
        from PIL import Image
        with Image.open(BytesIO(png_bytes)) as img:
            gray = img.convert("L").resize((16, 16), Image.Resampling.BILINEAR)
            pixels = list(gray.getdata())
        avg = sum(pixels) / max(1, len(pixels))
        bits = 0
        for p in pixels:
            bits = (bits << 1) | (1 if p >= avg else 0)
        return f"{bits:064x}"
    except Exception:
        return hashlib.sha256(png_bytes).hexdigest()


def frame_hash_distance(a: str, b: str) -> int:
    """计算两帧 256-bit 感知哈希的汉明距离；非法格式返回 256。"""
    if not a or not b:
        return 256
    if a == b:
        return 0
    if len(a) != 64 or len(b) != 64:
        return 256
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return 256


_PS_OCR_WORKER_SCRIPT = r'''
$OutputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::InputEncoding = $OutputEncoding; [Console]::OutputEncoding = $OutputEncoding
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]; $null = [Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]; $null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]; $null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]; $null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
$asT = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; $asU = $asT.MakeGenericMethod([uint32])
function AwaitOp($op, $t) { $asT.MakeGenericMethod($t).Invoke($null, @($op)).GetAwaiter().GetResult() }
function Try-Eng([string]$tag) { if (-not $tag) { return $null }; try { $l = [Windows.Globalization.Language]::new($tag); if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($l)) { return [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($l) } } catch {}; $null }
function To-Lines($res) {
  $o = New-Object System.Collections.ArrayList; if ($null -eq $res) { return ,@() }
  foreach ($ln in $res.Lines) { $x0 = 999999.0; $y0 = 999999.0; $x1 = 0.0; $y1 = 0.0; $ws = New-Object System.Collections.ArrayList; foreach ($w in $ln.Words) { $r = $w.BoundingRect; $x0 = [Math]::Min($x0, $r.X); $y0 = [Math]::Min($y0, $r.Y); $x1 = [Math]::Max($x1, $r.X + $r.Width); $y1 = [Math]::Max($y1, $r.Y + $r.Height); $null = $ws.Add(@{ text = $w.Text; bounds = @([int][Math]::Round($r.X), [int][Math]::Round($r.Y), [int][Math]::Round($r.Width), [int][Math]::Round($r.Height)) }) }; if ($x1 -gt $x0 -and $y1 -gt $y0) { $null = $o.Add(@{ text = $ln.Text; bounds = @([int][Math]::Round($x0), [int][Math]::Round($y0), [int][Math]::Round($x1 - $x0), [int][Math]::Round($y1 - $y0)); words = @($ws.ToArray()) }) } }
  return ,$o.ToArray()
}
$av = @(); try { $av = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { [string]$_.LanguageTag }) } catch {}
$zhE = $null; $zhT = ""; foreach ($t in (@($av | Where-Object { $_ -imatch '^zh-Hans' }) + @($av | Where-Object { $_ -imatch '^zh(-|$)' }) + @("zh-Hans-CN", "zh-Hans"))) { if ($e = Try-Eng $t) { $zhE = $e; $zhT = [string]$e.RecognizerLanguage.LanguageTag; break } }
$enE = $null; $enT = ""; foreach ($t in (@($av | Where-Object { $_ -imatch '^en-US$' }) + @($av | Where-Object { $_ -imatch '^en(-|$)' }) + @("en-US"))) { if ($e = Try-Eng $t) { $enE = $e; $enT = [string]$e.RecognizerLanguage.LanguageTag; break } }
$fbE = $null; $fbT = ""; if (-not $zhE -and -not $enE) { try { $fbE = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() } catch {}; if ($fbE) { $fbT = [string]$fbE.RecognizerLanguage.LanguageTag } }
$ls = @(); if ($zhE) { $ls += $zhT }; if ($enE) { $ls += $enT }; if ($fbE -and $ls.Count -eq 0) { $ls += $fbT }
if ($ls.Count -eq 0) { [Console]::Out.WriteLine('{"ready":false,"error":"no_ocr_language"}'); [Console]::Out.Flush(); exit 0 }
[Console]::Out.WriteLine((@{ ready = $true; lang = $ls[0]; langs = @($ls); bilingual = ($null -ne $zhE -and $null -ne $enE) } | ConvertTo-Json -Compress)); [Console]::Out.Flush()
while ($null -ne ($line = [Console]::In.ReadLine())) {
  $tr = $line.Trim(); if (-not $tr) { continue }
  try {
    $req = $tr | ConvertFrom-Json; if ($req.cmd -eq "quit") { break }
    $mode = if ($req.PSObject.Properties['mode'] -and $req.mode) { ([string]$req.mode).Trim().ToLowerInvariant() } else { "auto" }
    $sw = [System.Diagnostics.Stopwatch]::StartNew(); $st = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new(); $wr = [Windows.Storage.Streams.DataWriter]::new($st); $wr.WriteBytes([Convert]::FromBase64String([string]$req.pngBase64)); $null = $asU.Invoke($null, @($wr.StoreAsync())).GetAwaiter().GetResult(); $null = $wr.DetachStream(); $wr.Dispose(); $st.Seek(0)
    $bmp = AwaitOp ((AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($st)) ([Windows.Graphics.Imaging.BitmapDecoder])).GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    try {
      if (($mode -eq "auto" -or $mode -eq "bilingual") -and $zhE -and $enE) { $zl = To-Lines (AwaitOp ($zhE.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])); $el = To-Lines (AwaitOp ($enE.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])); $sw.Stop(); $p = @{ ok = $true; lang = "$zhT+$enT"; langs = @($zhT, $enT); ms = [int]$sw.ElapsedMilliseconds; engineResults = @{ zh = @{ lang = $zhT; lines = $(if ($null -eq $zl) { @() } else { @($zl) }) }; en = @{ lang = $enT; lines = $(if ($null -eq $el) { @() } else { @($el) }) } } } | ConvertTo-Json -Compress -Depth 10 }
      else { $ce = if ($mode -eq "en" -and $enE) { $enE } elseif ($zhE) { $zhE } elseif ($enE) { $enE } else { $fbE }; $ct = [string]$ce.RecognizerLanguage.LanguageTag; $ol = To-Lines (AwaitOp ($ce.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])); $sw.Stop(); $p = @{ ok = $true; lang = $ct; langs = @($ct); ms = [int]$sw.ElapsedMilliseconds; lines = $(if ($null -eq $ol) { @() } else { @($ol) }) } | ConvertTo-Json -Compress -Depth 8 }
    } finally { $bmp.Dispose(); $st.Dispose() }
    [Console]::Out.WriteLine($p); [Console]::Out.Flush()
  } catch { [Console]::Out.WriteLine((@{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress)); [Console]::Out.Flush() }
}
'''

OCR_POLICY_DEGRADED_NOTICE = "系统策略限制了 PowerShell OCR，已自动降级为 UIA 控件文字识别模式。"
DEFAULT_OCR_READ_TIMEOUT_SEC = 8.0
DEFAULT_OCR_STARTUP_TIMEOUT_SEC = 10.0
_DEGRADED_CACHE_TTL_SEC = 300.0

_RE_CJK_IDEO = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")
_RE_ASCII_ALNUM = re.compile(r"[A-Za-z0-9]")
_RE_SYNTH_TOKEN = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]|[^\s\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]+")
_RE_POLICY_BLOCK = re.compile(
    r"(?:PSSecurityException|ExecutionPolicy|execution\s+policy|running\s+scripts\s+is\s+disabled|"
    r"ConstrainedLanguage|constrained\s+language|AppLocker|Software\s+Restriction|Device\s+Guard|WDAC|"
    r"AccessDenied|Access\s+is\s+denied|UnauthorizedAccess|blocked\s+by\s+group\s+policy|"
    r"FileNotFoundError|WinError\s*(?:2|5|1260|4551)|"
    r"禁止运行脚本|无法加载文件|拒绝访问|被组策略阻止|策略限制)",
    re.IGNORECASE,
)


def is_powershell_policy_block(
    error_text: str = "",
    *,
    returncode: int | None = None,
    exc: BaseException | None = None,
) -> bool:
    """判断 PowerShell OCR 子进程启动失败是否由组策略 / AppLocker / 执行策略 / 权限拦截引起。"""
    if isinstance(exc, (PermissionError, FileNotFoundError)):
        return True
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in {2, 5, 1260, 4551}:
        return True
    combined = f"{error_text or ''} {exc or ''}".strip()
    if combined and _RE_POLICY_BLOCK.search(combined):
        return True
    if returncode is not None and returncode in {5, 1260, 4551, -1073741790}:
        return True
    return False


def _coerce_line_list(raw) -> list[dict]:
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _valid_bounds(b) -> list[int] | None:
    if not isinstance(b, (list, tuple)) or len(b) != 4:
        return None
    x, y, w, h = int(round(float(b[0]))), int(round(float(b[1]))), int(round(float(b[2]))), int(round(float(b[3])))
    if w <= 0 or h <= 0:
        return None
    return [x, y, w, h]


def _synth_words_from_line(text: str, bounds: list[int], engine: str) -> list[dict]:
    """当输入行未携带词框时按字符宽度比例拆分中英文词框，供双引擎空间对齐复用。"""
    s = str(text or "").strip()
    matches = list(_RE_SYNTH_TOKEN.finditer(s)) if s else []
    if not s or not matches:
        return ([{"text": s, "bounds": list(bounds), "_eng": engine}] if s else [])
    bx, by, bw, bh = bounds
    pos, cur_w, spans = 0, 0.0, []
    for m in matches:
        cur_w += 0.7 * (m.start() - pos)
        tok = m.group(0)
        tw = sum(2.0 if _RE_CJK_IDEO.match(ch) else 1.0 for ch in tok)
        spans.append((tok, cur_w, cur_w + tw)); cur_w += tw; pos = m.end()
    tot = max(1.0, cur_w)
    return [{"text": tok, "bounds": [bx + int(round(bw * (a / tot))), by, max(1, int(round(bw * (b / tot))) - int(round(bw * (a / tot)))), bh], "_eng": engine} for tok, a, b in spans]


def _normalize_engine_lines(raw_res, default_tag: str, engine_role: str) -> tuple[str, list[dict], bool]:
    """规范化单个引擎结果，返回 `(lang_tag, normalized_lines, is_valid)`。"""
    if isinstance(raw_res, list):
        lang_tag, raw_lines = default_tag, _coerce_line_list(raw_res)
    elif isinstance(raw_res, dict) and raw_res.get("ok") is not False:
        lang_tag, raw_lines = str(raw_res.get("lang") or default_tag), _coerce_line_list(raw_res.get("lines"))
    else:
        return "", [], False
    norm_lines: list[dict] = []
    for item in raw_lines:
        bounds = _valid_bounds(item.get("bounds"))
        words = [{"text": wt, "bounds": wb, "_eng": engine_role} for w in _coerce_line_list(item.get("words")) if (wt := str(w.get("text") or "").strip()) and (wb := _valid_bounds(w.get("bounds")))]
        if bounds is None and words:
            x1, y1 = min(w["bounds"][0] for w in words), min(w["bounds"][1] for w in words)
            x2, y2 = max(w["bounds"][0] + w["bounds"][2] for w in words), max(w["bounds"][1] + w["bounds"][3] for w in words)
            bounds = [x1, y1, max(1, x2 - x1), max(1, y2 - y1)]
        if bounds is None:
            continue
        raw_text = str(item.get("text") or "").strip()
        if not words and raw_text:
            words = _synth_words_from_line(raw_text, bounds, engine_role)
        if words:
            norm_lines.append({"text": raw_text, "bounds": bounds, "words": words})
    return lang_tag, norm_lines, True


def _lines_spatially_aligned(a: list[int], b: list[int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    min_h = max(1, min(ah, bh))
    cy_diff = abs((ay + ah * 0.5) - (by + bh * 0.5))
    if (iy / min_h) < 0.45 and cy_diff > (0.45 * min_h):
        return False
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    if ix > 0:
        return True
    h_gap = max(0, max(ax, bx) - min(ax + aw, bx + bw))
    return h_gap <= max(28, int(round(min_h * 2.2)))


def _word_x_overlap(a: list[int], b: list[int]) -> tuple[bool, float, float]:
    ax, _, aw, _ = a
    bx, _, bw, _ = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    if ix <= 0:
        return False, 0.0, 0.0
    contain = ix / max(1, min(aw, bw))
    iou = ix / max(1, max(ax + aw, bx + bw) - min(ax, bx))
    return (contain >= 0.40 or iou >= 0.28 or (ix >= 4 and contain >= 0.30)), contain, iou


def _ascii_group_score(words: list[dict], *, is_en: bool) -> float:
    toks = [str(w.get("text") or "").strip() for w in words if str(w.get("text") or "").strip()]
    joined = " ".join(toks)
    if not joined:
        return -1.0
    alnum = len(_RE_ASCII_ALNUM.findall(joined))
    fw_punct = sum(1 for ch in joined if ch in "，。：；！？（）【】、")
    single_frags = sum(1 for t in toks if len(t) == 1 and t.isalnum()) if len(toks) > 1 else 0
    frag_penalty = (0.08 * max(0, len(toks) - 1) + 0.18 * single_frags) if alnum > 0 else 0.0
    garble_penalty = 0.35 if re.search(r"[A-Za-z][0-9]+[A-Za-z]", joined) else 0.0
    score = (1.0 if alnum > 0 else 0.1) + min(0.5, alnum * 0.05) - fw_punct * 0.25 - frag_penalty - garble_penalty
    if is_en:
        score += 0.35 if alnum > 0 else 0.05
    return score


def _is_clean_en_identifier(text: str) -> bool:
    s = str(text or "").strip()
    if len(s) < 3 or _RE_CJK_IDEO.search(s):
        return False
    good = sum(1 for ch in s if ch.isascii() and (ch.isalnum() or ch in "._-/:"))
    return (good / len(s)) >= 0.75 and bool(_RE_ASCII_ALNUM.search(s))


def _bipartite_components(n_left: int, n_right: int, connected: Callable[[int, int], bool]) -> list[tuple[list[int], list[int]]]:
    """求二分图全部连通分量，返回 `(left_indices, right_indices)` 列表。"""
    adj_l: list[list[int]] = [[] for _ in range(n_left)]
    adj_r: list[list[int]] = [[] for _ in range(n_right)]
    for i in range(n_left):
        for j in range(n_right):
            if connected(i, j):
                adj_l[i].append(j)
                adj_r[j].append(i)
    vis_l, vis_r = [False] * n_left, [False] * n_right
    comps: list[tuple[list[int], list[int]]] = []
    for side, total in ((0, n_left), (1, n_right)):
        for start in range(total):
            if (vis_l if side == 0 else vis_r)[start]:
                continue
            ls, rs, q = [], [], [(side, start)]
            (vis_l if side == 0 else vis_r)[start] = True
            while q:
                s, idx = q.pop(0)
                if s == 0:
                    ls.append(idx)
                    for nb in adj_l[idx]:
                        if not vis_r[nb]:
                            vis_r[nb] = True; q.append((1, nb))
                else:
                    rs.append(idx)
                    for nb in adj_r[idx]:
                        if not vis_l[nb]:
                            vis_l[nb] = True; q.append((0, nb))
            comps.append((ls, rs))
    return comps


def _merge_line_word_groups(zh_words: list[dict], en_words: list[dict]) -> list[dict]:
    """对同一视觉行内的中文引擎词框与英文引擎词框执行确定性水平重叠聚类与择优融合。"""
    if not zh_words:
        return [dict(w) for w in en_words]
    if not en_words:
        return [dict(w) for w in zh_words]

    selected: list[dict] = []
    for z_idxs, e_idxs in _bipartite_components(
        len(zh_words), len(en_words),
        lambda zi, ei: _word_x_overlap(zh_words[zi]["bounds"], en_words[ei]["bounds"])[0],
    ):
        zg = sorted((zh_words[i] for i in z_idxs), key=lambda w: (w["bounds"][0], w["bounds"][1]))
        eg = sorted((en_words[i] for i in e_idxs), key=lambda w: (w["bounds"][0], w["bounds"][1]))
        if not eg:
            selected.extend(zg); continue
        if not zg:
            selected.extend(eg); continue
        z_cjk = [w for w in zg if _RE_CJK_IDEO.search(w["text"])]
        z_non = [w for w in zg if not _RE_CJK_IDEO.search(w["text"])]
        if (
            len(eg) == 1 and _is_clean_en_identifier(eg[0]["text"])
            and len(z_cjk) == 1 and len(z_cjk[0]["text"].strip()) == 1 and z_non
            and (z_cjk[0]["bounds"][2] / max(1, eg[0]["bounds"][2])) < 0.35
        ):
            z_cjk, z_non = [], zg
        if not z_cjk:
            z_comp = "".join(w["text"] for w in zg)
            e_comp = "".join(w["text"] for w in eg)
            if z_comp == e_comp and len(zg) != len(eg):
                selected.extend(zg if len(zg) < len(eg) else eg)
            else:
                selected.extend(eg if _ascii_group_score(eg, is_en=True) >= _ascii_group_score(zg, is_en=False) else zg)
        elif not z_non:
            selected.extend(z_cjk)
        else:
            e_clean = [ew for ew in eg if not any(_word_x_overlap(zw["bounds"], ew["bounds"])[0] for zw in z_cjk)]
            kept_non: list[dict] = []
            for zw in z_non:
                ov_e = [ew for ew in e_clean if _word_x_overlap(zw["bounds"], ew["bounds"])[0]]
                if not ov_e:
                    kept_non.append(zw)
                elif _ascii_group_score([zw], is_en=False) > _ascii_group_score(ov_e, is_en=True):
                    kept_non.append(zw)
                    e_clean = [ew for ew in e_clean if ew not in ov_e]
            selected.extend(z_cjk + kept_non + e_clean)

    selected.sort(key=lambda w: (w["bounds"][0], w["bounds"][1]))
    deduped: list[dict] = []
    for w in selected:
        if deduped and _word_x_overlap(deduped[-1]["bounds"], w["bounds"])[1] >= 0.80:
            p_cjk, c_cjk = bool(_RE_CJK_IDEO.search(deduped[-1]["text"])), bool(_RE_CJK_IDEO.search(w["text"]))
            if (c_cjk and not p_cjk) or (not p_cjk and not c_cjk and w.get("_eng") == "en" and deduped[-1].get("_eng") != "en"):
                deduped[-1] = w
            continue
        deduped.append(w)
    return deduped


def _compose_line_from_words(words: list[dict]) -> dict | None:
    parts: list[str] = []
    clean_words: list[dict] = []
    for w in words or []:
        wt, wb = str(w.get("text") or "").strip(), _valid_bounds(w.get("bounds"))
        if not wt or wb is None:
            continue
        if clean_words:
            pb, pt = clean_words[-1]["bounds"], clean_words[-1]["text"]
            if (wb[0] - (pb[0] + pb[2])) <= 2 and (wt[0] in ".,:;!?)]}" or pt[-1] in "([{/" ):
                parts[-1] = parts[-1] + wt
            else:
                parts.append(wt)
        else:
            parts.append(wt)
        clean_words.append({"text": wt, "bounds": wb})
    text = clean_display_text(" ".join(parts)) if clean_words else ""
    if not text:
        return None
    x1 = min(w["bounds"][0] for w in clean_words)
    y1 = min(w["bounds"][1] for w in clean_words)
    x2 = max(w["bounds"][0] + w["bounds"][2] for w in clean_words)
    y2 = max(w["bounds"][1] + w["bounds"][3] for w in clean_words)
    bw, bh = max(1, x2 - x1), max(1, y2 - y1)
    return {"text": text, "bounds": [x1, y1, bw, bh], "center": [x1 + bw // 2, y1 + bh // 2], "words": clean_words}


def merge_bilingual_ocr_results(zh_result, en_result) -> dict:
    """确定性中英双引擎 OCR 空间合并：保留中文引擎的高置信 CJK 词框与英文引擎的干净 ASCII/标识符/文件名词框。"""
    zh_tag, zh_lines, zh_valid = _normalize_engine_lines(zh_result, "zh-Hans", "zh")
    en_tag, en_lines, en_valid = _normalize_engine_lines(en_result, "en-US", "en")
    engines_used = [t for t in (zh_tag if zh_valid else "", en_tag if en_valid else "") if t]
    engines_used = list(dict.fromkeys(engines_used))
    if not zh_valid and not en_valid:
        return dict(ok=False, lang="", ocrEnginesUsed=[], lines=[])

    if not en_valid or not zh_valid:
        src = zh_lines if zh_valid else en_lines
        out = [ln for ln in (_compose_line_from_words(item["words"]) for item in src) if ln is not None]
    else:
        out = []
        for z_idxs, e_idxs in _bipartite_components(
            len(zh_lines), len(en_lines),
            lambda zi, ei: _lines_spatially_aligned(zh_lines[zi]["bounds"], en_lines[ei]["bounds"]),
        ):
            z_ws = [w for zi in z_idxs for w in zh_lines[zi]["words"]]
            e_ws = [w for ei in e_idxs for w in en_lines[ei]["words"]]
            ln = _compose_line_from_words(_merge_line_word_groups(z_ws, e_ws))
            if ln is not None:
                out.append(ln)

    out.sort(key=lambda ln: (ln["bounds"][1] // 8, ln["bounds"][0]))
    for idx, ln in enumerate(out):
        ln["id"] = f"ocr_{idx}"
    lang_joined = "+".join(engines_used) if len(engines_used) > 1 else (engines_used[0] if engines_used else "")
    return dict(ok=True, lang=lang_joined, ocrEnginesUsed=engines_used, lines=out)


def _recognize_via_tesseract(png_bytes: bytes, tesseract_exe: str, *, timeout_sec: float = DEFAULT_OCR_READ_TIMEOUT_SEC) -> dict:
    """PowerShell 被策略拦截时的可选 Tesseract CLI TSV 备用通道（带严格超时，零临时文件）。"""
    t0, last_err = time.monotonic(), ""
    for lang_arg in ("chi_sim+eng", "eng"):
        try:
            proc = subprocess.run(
                [tesseract_exe, "stdin", "stdout", "--psm", "6", "-l", lang_arg, "tsv"],
                input=png_bytes, capture_output=True, timeout=max(0.5, float(timeout_sec)), creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return dict(ok=False, errorCode="ocr_read_timeout", ocrTimeout=True, error="tesseract_timeout", lines=[])
        except Exception as exc:
            return dict(ok=False, error=str(exc), lines=[])
        if proc.returncode != 0:
            last_err = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit_{proc.returncode}"
            continue
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        for row in proc.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
            cols = row.split("\t")
            if len(cols) < 12 or cols[0].strip() != "5" or not cols[11].strip():
                continue
            try:
                bx, by, bw, bh = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
            except ValueError:
                continue
            if bw > 0 and bh > 0:
                grouped.setdefault((cols[2], cols[3], cols[4]), []).append({"text": cols[11].strip(), "bounds": [bx, by, bw, bh]})
        lines_out = [ln for ws in grouped.values() if (ln := _compose_line_from_words(sorted(ws, key=lambda w: w["bounds"][0]))) is not None]
        return dict(ok=True, lang=f"tesseract:{lang_arg}", ocrEnginesUsed=[f"tesseract:{lang_arg}"], ms=int((time.monotonic() - t0) * 1000), lines=lines_out)
    return dict(ok=False, error=last_err or "tesseract_failed", lines=[])


class WindowsOcrWorker:
    """常驻预热 Windows.Media.Ocr 子进程：双语合并、单次读超时隔离重启、策略拦截多级降级与缓存。"""

    DEFAULT_READ_TIMEOUT_SEC = DEFAULT_OCR_READ_TIMEOUT_SEC
    DEFAULT_STARTUP_TIMEOUT_SEC = DEFAULT_OCR_STARTUP_TIMEOUT_SEC

    def __init__(
        self,
        *,
        read_timeout_sec: float = DEFAULT_OCR_READ_TIMEOUT_SEC,
        startup_timeout_sec: float = DEFAULT_OCR_STARTUP_TIMEOUT_SEC,
        fallback_ocr_fn: Callable[[bytes], dict] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stdout_queue: queue.Queue[str | None] | None = None
        self._stderr_lines: list[str] = []
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._lang, self._langs, self._disabled_reason, self._active_channel = "", [], "", ""
        self._temp_script: Path | None = None
        self._read_timeout_sec = max(0.02, float(read_timeout_sec))
        self._startup_timeout_sec = max(0.05, float(startup_timeout_sec))
        self._fallback_ocr_fn = fallback_ocr_fn
        self._restart_count = 0
        self._degraded = self._policy_blocked = False
        self._fallback_channel, self._ocr_notice, self._degraded_cached_at = "", "", 0.0

    @property
    def restart_count(self) -> int:
        return self._restart_count

    def status(self) -> dict:
        with self._lock:
            return dict(
                active=(self._proc is not None and self._proc.poll() is None),
                lang=self._lang, langs=list(self._langs), channel=self._active_channel,
                restartCount=self._restart_count, ocrDegraded=self._degraded,
                ocrPolicyBlocked=self._policy_blocked, ocrFallbackChannel=self._fallback_channel,
                ocrNotice=self._ocr_notice, disabledReason=self._disabled_reason,
            )

    def reset_degraded_state(self) -> None:
        with self._lock:
            self._degraded = self._policy_blocked = False
            self._fallback_channel = self._ocr_notice = self._disabled_reason = ""
            self._degraded_cached_at = 0.0

    def _worker_script_path(self) -> Path:
        bundled = Path(__file__).resolve().with_name("desktop_ocr_worker.ps1")
        if bundled.is_file():
            return bundled
        if self._temp_script and self._temp_script.is_file():
            return self._temp_script
        tmp = Path(tempfile.gettempdir()) / f"modot-ocr-worker-{os.getpid()}.ps1"
        tmp.write_text(_PS_OCR_WORKER_SCRIPT, encoding="utf-8")
        self._temp_script = tmp
        return tmp

    def _ps_launch_candidates(self, script_path: Path) -> list[tuple[str, list[str]]]:
        sp = str(script_path)
        cands = [
            ("powershell_bypass", ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", sp]),
            ("powershell_default", ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-File", sp]),
        ]
        pwsh_exe = shutil.which("pwsh")
        if pwsh_exe:
            cands.append(("pwsh", [pwsh_exe, "-NoProfile", "-NonInteractive", "-File", sp]))
        return cands

    @staticmethod
    def _pump_stdout(stream, out_q: queue.Queue) -> None:
        try:
            while (line := stream.readline()):
                out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    @staticmethod
    def _pump_stderr(stream, buf: list[str]) -> None:
        try:
            while (line := stream.readline()):
                if len(buf) < 40:
                    buf.append(line.rstrip("\r\n"))
        except Exception:
            pass

    @staticmethod
    def _read_queue_line(out_q: queue.Queue, timeout_sec: float, should_stop: Callable[[], bool] | None = None) -> tuple[str, str | None]:
        deadline = time.monotonic() + max(0.01, float(timeout_sec))
        while True:
            if should_stop is not None:
                try:
                    if should_stop():
                        return "cancelled", None
                except Exception:
                    pass
            rem = deadline - time.monotonic()
            if rem <= 0:
                return "timeout", None
            try:
                item = out_q.get(timeout=min(0.05 if should_stop is not None else 0.1, rem))
            except queue.Empty:
                continue
            return ("eof", None) if item is None else ("ok", item)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen | None, *, force: bool = False) -> None:
        if proc is None:
            return
        if not force:
            try:
                if proc.poll() is None and proc.stdin:
                    proc.stdin.write('{"cmd":"quit"}\n'); proc.stdin.flush(); proc.wait(timeout=0.35)
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.kill(); proc.wait(timeout=1.0)
        except Exception:
            pass
        for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _close_locked(self, *, force: bool = False) -> None:
        proc = self._proc
        pumps = (self._reader_thread, self._stderr_thread)
        self._proc = self._stdout_queue = self._reader_thread = self._stderr_thread = None
        self._stderr_lines = []
        self._terminate_proc(proc, force=force)
        for thread in pumps:
            if thread:
                thread.join(timeout=0.2)

    @staticmethod
    def _write_request(stream, line: str, result: queue.Queue) -> None:
        # A worker can announce readiness, then stop draining stdin before the first OCR request.
        try:
            stream.write(line)
            stream.flush()
            result.put("written")
        except Exception:
            result.put(None)

    def _spawn_candidate_locked(self, channel: str, cmd: list[str], *, should_stop: Callable[[], bool] | None = None) -> tuple[bool, bool, str]:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=_CREATE_NO_WINDOW)
        except Exception as exc:
            return False, is_powershell_policy_block(str(exc), exc=exc), str(exc)
        out_q: queue.Queue[str | None] = queue.Queue()
        err_buf: list[str] = []
        r_thr = threading.Thread(target=self._pump_stdout, args=(proc.stdout, out_q), daemon=True); r_thr.start()
        e_thr = threading.Thread(target=self._pump_stderr, args=(proc.stderr, err_buf), daemon=True) if proc.stderr is not None else None
        if e_thr is not None:
            e_thr.start()
        status, ready_line = self._read_queue_line(out_q, self._startup_timeout_sec, should_stop=should_stop)
        if status == "ok" and ready_line:
            try: info = json.loads(ready_line)
            except Exception: info = None
            if isinstance(info, dict) and info.get("ready"):
                self._proc, self._stdout_queue, self._stderr_lines, self._reader_thread, self._stderr_thread = proc, out_q, err_buf, r_thr, e_thr
                self._lang = str(info.get("lang") or "")
                raw_langs = info.get("langs")
                self._langs = [str(x) for x in raw_langs if x] if isinstance(raw_langs, list) else ([self._lang] if self._lang else [])
                self._active_channel, self._disabled_reason, self._fallback_channel, self._ocr_notice = channel, "", "", ""
                self._degraded = self._policy_blocked = False
                return True, False, ""
            if isinstance(info, dict) and info.get("error"):
                err_code = str(info.get("error")); self._terminate_proc(proc, force=True)
                return False, is_powershell_policy_block(err_code), err_code
        if status in {"cancelled", "timeout"}:
            self._terminate_proc(proc, force=True)
            return False, False, ("cancelled" if status == "cancelled" else "ocr_startup_timeout")
        rc = proc.poll()
        if rc is None:
            try: rc = proc.wait(timeout=0.35)
            except Exception: self._terminate_proc(proc, force=True); rc = proc.poll()
        if e_thr is not None:
            e_thr.join(timeout=0.2)
        err_text = " | ".join(p for p in (ready_line.strip() if ready_line else "", " ".join(err_buf)) if p)
        blocked = is_powershell_policy_block(err_text, returncode=rc) or (rc not in (None, 0) and "no_ocr_language" not in err_text)
        self._terminate_proc(proc, force=True)
        return False, blocked, (err_text or f"ocr_worker_exit_{rc}")

    def _start_locked(self, *, should_stop: Callable[[], bool] | None = None) -> bool:
        if not IS_WINDOWS:
            self._disabled_reason = "unsupported_os"; return False
        if self._proc is not None and self._proc.poll() is None and self._stdout_queue is not None:
            return True
        if self._degraded and (time.monotonic() - self._degraded_cached_at) < _DEGRADED_CACHE_TTL_SEC:
            return False
        self._close_locked(force=True)
        saw_policy_block, last_reason = False, "ocr_unavailable"
        for channel, cmd in self._ps_launch_candidates(self._worker_script_path()):
            ok, blocked, reason = self._spawn_candidate_locked(channel, cmd, should_stop=should_stop)
            if ok: return True
            if reason in {"cancelled", "no_ocr_language"}:
                self._disabled_reason = reason; return False
            saw_policy_block, last_reason = (saw_policy_block or blocked), (reason or last_reason)
        self._disabled_reason = last_reason
        if saw_policy_block:
            self._policy_blocked = self._degraded = True
            self._fallback_channel, self._ocr_notice, self._degraded_cached_at = "uia_only", OCR_POLICY_DEGRADED_NOTICE, time.monotonic()
        return False

    def _try_secondary_ocr(self, work_png: bytes, *, timeout_sec: float) -> tuple[dict | None, str]:
        if callable(self._fallback_ocr_fn):
            try:
                res = self._fallback_ocr_fn(work_png)
                if isinstance(res, dict) and res.get("ok"): return res, "custom_fallback"
            except Exception: pass
        tess = shutil.which("tesseract")
        if tess and (res := _recognize_via_tesseract(work_png, tess, timeout_sec=timeout_sec)).get("ok"):
            return res, "tesseract"
        return None, ""

    def close(self) -> None:
        with self._lock:
            self._close_locked(force=False)
            if self._temp_script:
                try: self._temp_script.unlink(missing_ok=True)
                except OSError: pass
                self._temp_script = None

    @staticmethod
    def _scale_raw_lines(raw_lines, *, ox: int, oy: int, inv: float, applied_pad: int, orig_w: int, orig_h: int, max_lines: int) -> list[dict]:
        scaled: list[dict] = []
        for item in _coerce_line_list(raw_lines)[:max_lines]:
            b = item.get("bounds")
            if not isinstance(b, (list, tuple)) or len(b) != 4: continue
            lx, ly = ox + int(round(max(0.0, float(b[0]) * inv - applied_pad))), oy + int(round(max(0.0, float(b[1]) * inv - applied_pad)))
            lw, lh = max(1, int(round(float(b[2]) * inv))), max(1, int(round(float(b[3]) * inv)))
            if orig_w > 0: lw = min(lw, max(1, orig_w - (lx - ox)))
            if orig_h > 0: lh = min(lh, max(1, orig_h - (ly - oy)))
            words_out = [
                {"text": str(w.get("text") or ""), "bounds": [ox + int(round(max(0.0, float(wb[0]) * inv - applied_pad))), oy + int(round(max(0.0, float(wb[1]) * inv - applied_pad))), max(1, int(round(float(wb[2]) * inv))), max(1, int(round(float(wb[3]) * inv)))]}
                for w in _coerce_line_list(item.get("words")) if isinstance((wb := w.get("bounds")), (list, tuple)) and len(wb) == 4
            ]
            if (cleaned := clean_display_text(item.get("text") or "")):
                scaled.append({"text": cleaned, "bounds": [lx, ly, lw, lh], "center": [lx + lw // 2, ly + lh // 2], "words": words_out})
        return scaled

    @staticmethod
    def _tag_and_sort_lines(lines: list[dict], *, ox: int, oy: int, orig_w: int, orig_h: int) -> list[dict]:
        out: list[dict] = []
        for ln in lines:
            lx, ly, lw, lh = ln["bounds"]
            rx, ry = lx - ox, ly - oy
            edges = ([e for cond, e in ((ry <= 3, "top"), (ry + lh >= orig_h - 3, "bottom"), (rx <= 2, "left"), (rx + lw >= orig_w - 2, "right")) if cond] if orig_w > 0 and orig_h > 0 else [])
            entry = {"id": "", "text": ln["text"], "bounds": [lx, ly, lw, lh], "center": [lx + lw // 2, ly + lh // 2], "words": ln.get("words") or []}
            if edges: entry["clipped"], entry["clippedEdges"] = True, edges
            out.append(entry)
        out.sort(key=lambda ln: (ln["bounds"][1] // 8, ln["bounds"][0]))
        for idx, ln in enumerate(out): ln["id"] = f"ocr_{idx}"
        return out

    def _restart_err(self, code: str, msg: str, **extra) -> dict:
        self._close_locked(force=True); self._restart_count += 1
        return dict(ok=False, ocrRestarted=True, ocrRestartCount=self._restart_count, errorCode=code, error=msg, lines=[], **extra)

    def recognize_png(self, png_bytes: bytes, *, offset_xy: tuple[int, int] = (0, 0), scale: float = 1.0, max_lines: int = 260, mode: str = "auto", read_timeout_sec: float | None = None, should_stop: Callable[[], bool] | None = None) -> dict:
        """对 PNG 字节执行本地 OCR（支持双语合并、单次读超时隔离重启、策略拦截优雅降级）。"""
        if not png_bytes:
            return dict(ok=False, error="empty_image", lines=[])
        orig_w, orig_h = png_dimensions(png_bytes)
        work_png, applied_pad = pad_png_for_ocr(png_bytes, pad_px=16)
        applied_scale = 1.0
        if scale and scale > 1.05:
            work_png, applied_scale, _, _ = upscale_png(work_png, scale)
        req_obj: dict = {"pngBase64": base64.b64encode(work_png).decode("ascii")}
        if (eff_mode := str(mode or "auto").strip().lower()) and eff_mode != "auto":
            req_obj["mode"] = eff_mode
        req_line = json.dumps(req_obj, separators=(",", ":")) + "\n"
        ox, oy = int(offset_xy[0]), int(offset_xy[1])
        timeout = self._read_timeout_sec if read_timeout_sec is None else max(0.02, float(read_timeout_sec))

        data: dict | None = None
        used_secondary = ""
        with self._lock:
            for attempt in range(2):
                if not self._start_locked(should_stop=should_stop):
                    if self._disabled_reason == "cancelled" or (should_stop and should_stop()):
                        return dict(ok=False, errorCode="cancelled", ocrCancelled=True, error="OCR startup cancelled by stop signal.", ocrEnginesUsed=[], lines=[])
                    sec_res, sec_chan = self._try_secondary_ocr(work_png, timeout_sec=timeout)
                    if sec_res is not None:
                        data, used_secondary, self._fallback_channel = sec_res, sec_chan, sec_chan; break
                    if self._policy_blocked or self._degraded:
                        return dict(ok=False, errorCode=("ocr_policy_blocked" if self._policy_blocked else "ocr_unavailable"), error=self._disabled_reason or "ocr_policy_blocked", ocrDegraded=True, ocrPolicyBlocked=self._policy_blocked, ocrFallbackChannel=self._fallback_channel or "uia_only", ocrNotice=self._ocr_notice or OCR_POLICY_DEGRADED_NOTICE, ocrEnginesUsed=[], lines=[])
                    return dict(ok=False, errorCode="ocr_unavailable", error=self._disabled_reason or "ocr_unavailable", ocrEnginesUsed=[], lines=[])
                proc, out_q = self._proc, self._stdout_queue
                assert proc is not None and proc.stdin is not None and out_q is not None
                written = queue.Queue()
                writer = threading.Thread(target=self._write_request, args=(proc.stdin, req_line, written), daemon=True)
                writer.start()
                write_status, _ = self._read_queue_line(written, timeout, should_stop=should_stop)
                if write_status != "ok":
                    self._close_locked(force=True)
                writer.join(timeout=0.2)
                if write_status == "timeout":
                    return self._restart_err("ocr_write_timeout", f"OCR worker write timed out after {timeout:.2f}s.", ocrTimeout=True)
                if write_status == "cancelled":
                    return self._restart_err("cancelled", "OCR write cancelled by stop signal.", ocrCancelled=True)
                if write_status != "ok":
                    err = self._restart_err("ocr_worker_io_failed", "OCR worker stdin write failed; restarted OCR worker only.")
                    if attempt == 1: return err
                    continue
                status, raw_resp = self._read_queue_line(out_q, timeout, should_stop=should_stop)
                if status == "timeout":
                    return self._restart_err("ocr_read_timeout", f"OCR worker read timed out after {timeout:.2f}s; restarted OCR worker only.", ocrTimeout=True)
                if status == "cancelled":
                    return self._restart_err("cancelled", "OCR read cancelled by stop signal.", ocrCancelled=True)
                if status != "ok" or not raw_resp:
                    err = self._restart_err("ocr_worker_eof", "OCR worker stdout closed unexpectedly; restarted OCR worker only.")
                    if attempt == 1: return err
                    continue
                try:
                    data = json.loads(raw_resp); break
                except Exception:
                    err = self._restart_err("ocr_worker_invalid_json", "OCR worker returned malformed JSON; restarted OCR worker only.")
                    if attempt == 1: return err

        if not isinstance(data, dict) or not data.get("ok"):
            return dict(ok=False, error=str((data or {}).get("error") or "ocr_failed"), ocrEnginesUsed=[], lines=[])
        scale_kw = dict(ox=ox, oy=oy, inv=(1.0 / max(0.25, float(applied_scale))), applied_pad=applied_pad, orig_w=orig_w, orig_h=orig_h, max_lines=max_lines)
        eng_res = data.get("engineResults")
        if isinstance(eng_res, dict) and (eng_res.get("zh") or eng_res.get("en")):
            zh_raw, en_raw = eng_res.get("zh"), eng_res.get("en")
            zh_s = dict(lang=str(zh_raw.get("lang") or "zh-Hans"), lines=self._scale_raw_lines(zh_raw.get("lines") or [], **scale_kw)) if isinstance(zh_raw, dict) else None
            en_s = dict(lang=str(en_raw.get("lang") or "en-US"), lines=self._scale_raw_lines(en_raw.get("lines") or [], **scale_kw)) if isinstance(en_raw, dict) else None
            merged = merge_bilingual_ocr_results(zh_s, en_s)
            out_lines = self._tag_and_sort_lines(merged.get("lines") or [], ox=ox, oy=oy, orig_w=orig_w, orig_h=orig_h)
            lang_out, engines_used = str(merged.get("lang") or data.get("lang") or self._lang), list(merged.get("ocrEnginesUsed") or [])
        else:
            out_lines = self._tag_and_sort_lines(self._scale_raw_lines(data.get("lines") or [], **scale_kw), ox=ox, oy=oy, orig_w=orig_w, orig_h=orig_h)
            lang_out = str(data.get("lang") or self._lang)
            raw_langs = data.get("ocrEnginesUsed") or data.get("langs")
            engines_used = [str(x) for x in raw_langs if x] if isinstance(raw_langs, list) and raw_langs else ([lang_out] if lang_out else [])
        result = dict(ok=True, lang=lang_out, ocrEnginesUsed=engines_used, elapsedMs=int(data.get("ms") or 0), appliedScale=round(applied_scale, 2), lines=out_lines)
        if used_secondary:
            result.update(ocrDegraded=True, ocrPolicyBlocked=self._policy_blocked, ocrFallbackChannel=used_secondary, ocrNotice=self._ocr_notice or OCR_POLICY_DEGRADED_NOTICE)
        return result


def _rect_intersects(a: list[int], b: list[int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)


def _find_word_span_bounds(words: list[dict], query_key: str) -> tuple[list[int], str] | None:
    """在单行 OCR 词框中定位目标子串对应的精确像素框，避免点击整行中心落偏。"""
    if not words or not query_key:
        return None
    keys = [normalize_match_key(w.get("text") or "") for w in words]
    n = len(words)
    for start in range(n):
        acc = ""
        for end in range(start, n):
            acc += keys[end]
            if not acc:
                continue
            if acc == query_key:
                xs = [words[i]["bounds"][0] for i in range(start, end + 1)]
                ys = [words[i]["bounds"][1] for i in range(start, end + 1)]
                x2s = [words[i]["bounds"][0] + words[i]["bounds"][2] for i in range(start, end + 1)]
                y2s = [words[i]["bounds"][1] + words[i]["bounds"][3] for i in range(start, end + 1)]
                bx, by = min(xs), min(ys)
                bw, bh = max(1, max(x2s) - bx), max(1, max(y2s) - by)
                matched = clean_display_text(" ".join(words[i]["text"] for i in range(start, end + 1)))
                return [bx, by, bw, bh], matched
            if len(acc) > len(query_key):
                # 也支持目标词被 OCR 拼在一个英文/中文块里的精确子串
                if query_key in acc and start == end:
                    return list(words[start]["bounds"]), clean_display_text(words[start]["text"])
                break
    return None


def match_ocr_targets(
    lines: list[dict],
    query: str,
    *,
    region_bounds: list[int] | None = None,
    exact: bool = False,
) -> list[dict]:
    """在当前画面 OCR 行中按文字精准匹配候选点击目标，按匹配度降序、视觉顺序升序返回。"""
    q_key = normalize_match_key(query)
    if not q_key:
        return []
    candidates: list[dict] = []
    for ln in lines or []:
        bounds = ln.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        if region_bounds and len(region_bounds) == 4 and not _rect_intersects(bounds, region_bounds):
            continue
        text = str(ln.get("text") or "")
        l_key = normalize_match_key(text)
        if not l_key:
            continue

        score = 0.0
        hit_bounds = list(bounds)
        matched_text = text
        if l_key == q_key:
            score = 100.0
        else:
            span = _find_word_span_bounds(ln.get("words") or [], q_key)
            if span is not None:
                hit_bounds, matched_text = span
                score = 92.0 if not exact else (92.0 if normalize_match_key(matched_text) == q_key else 0.0)
            elif not exact and q_key in l_key:
                # 整行包含目标文字但未拆到词级：按占比打分，前缀匹配优先
                ratio = len(q_key) / max(1, len(l_key))
                score = (82.0 if l_key.startswith(q_key) else 72.0) + ratio * 8.0
            elif not exact and len(q_key) >= 4:
                # 轻度容忍 OCR 1 字误识（整行比对或长行内的同长滑动窗口比对，避免误点无关短词）
                sim = SequenceMatcher(None, q_key, l_key).ratio()
                if sim < 0.82 and len(q_key) >= 5 and len(l_key) > len(q_key):
                    q_len = len(q_key)
                    best_win = 0.0
                    for start_i in range(0, len(l_key) - q_len + 1):
                        win_sim = SequenceMatcher(None, q_key, l_key[start_i:start_i + q_len]).ratio()
                        if win_sim > best_win:
                            best_win = win_sim
                    if best_win > sim:
                        sim = best_win
                if sim >= 0.82:
                    score = 60.0 + sim * 10.0

        if score <= 0:
            continue
        cx = hit_bounds[0] + hit_bounds[2] // 2
        cy = hit_bounds[1] + hit_bounds[3] // 2
        candidates.append({
            "id": ln.get("id", ""),
            "text": text,
            "matchedText": matched_text,
            "bounds": hit_bounds,
            "center": [cx, cy],
            "score": round(score, 2),
        })

    candidates.sort(key=lambda item: (-item["score"], item["bounds"][1], item["bounds"][0]))
    return candidates


def suggest_ocr_candidates(
    lines: list[dict],
    query: str,
    *,
    region_bounds: list[int] | None = None,
    limit: int = 6,
) -> list[dict]:
    """当精确/子串未命中（例如 OCR 把「云巅」认成「云 A」）时，按字符重合与前缀相似度返回最相近的可见候选。"""
    q_key = normalize_match_key(query)
    if not q_key:
        return []
    q_chars = set(q_key)
    scored: list[dict] = []
    for ln in lines or []:
        bounds = ln.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        if region_bounds and len(region_bounds) == 4 and not _rect_intersects(bounds, region_bounds):
            continue
        text = str(ln.get("text") or "")
        l_key = normalize_match_key(text)
        if not l_key:
            continue
        overlap = len(q_chars & set(l_key))
        sim = SequenceMatcher(None, q_key, l_key).ratio()
        prefix_bonus = 0.25 if (l_key[0] == q_key[0]) else 0.0
        overlap_ratio = overlap / max(1, len(q_chars))
        score = max(sim, overlap_ratio * 0.85) + prefix_bonus
        if overlap == 0 and sim < 0.3:
            continue
        cx = bounds[0] + bounds[2] // 2
        cy = bounds[1] + bounds[3] // 2
        scored.append({
            "text": text,
            "bounds": list(bounds),
            "center": [cx, cy],
            "similarity": round(min(1.0, score), 2),
        })
    scored.sort(key=lambda item: (-item["similarity"], item["bounds"][1], item["bounds"][0]))
    return scored[:max(1, int(limit))]


def _lines_similar(a_key: str, b_key: str) -> bool:
    if a_key == b_key:
        return True
    if not a_key or not b_key:
        return False
    min_len = min(len(a_key), len(b_key))
    if min_len >= 4 and (a_key in b_key or b_key in a_key):
        if min_len / max(len(a_key), len(b_key)) >= 0.85:
            return True
    if min_len >= 4:
        threshold = 0.75 if min_len == 4 else 0.84
        return SequenceMatcher(None, a_key, b_key).ratio() >= threshold
    return False


def _find_overlap(existing_keys: list[str], incoming_keys: list[str], *, prepend: bool) -> int:
    """查找前后两页之间的最大连续重叠行数。

    - prepend=True（向上翻旧聊天）：新页的底部（后缀）应与已有文本的顶部（前缀）重合。
    - prepend=False（向下翻列表）：新页的顶部（前缀）应与已有文本的底部（后缀）重合。
    """
    max_k = min(len(existing_keys), len(incoming_keys))
    for k in range(max_k, 0, -1):
        if prepend:
            a_slice = incoming_keys[len(incoming_keys) - k:]
            b_slice = existing_keys[:k]
        else:
            a_slice = existing_keys[len(existing_keys) - k:]
            b_slice = incoming_keys[:k]
        matches = sum(1 for x, y in zip(a_slice, b_slice) if _lines_similar(x, y))
        if matches == k or (k >= 3 and matches >= k - 1 and matches / k >= 0.8):
            return k
    return 0


def stitch_scroll_pages(pages: list[list[str]], *, direction: str = "up") -> dict:
    """将按页滚动采集到的多页文本行去重拼接成按阅读顺序排列的完整正文。

    参数:
        pages: 每页自上而下的文字行列表（第 0 页为起始画面，后续为每次滚动后的画面）。
        direction: `"up"`（向上翻看更早聊天记录）或 `"down"`（向下翻看后续列表/正文）。
    返回:
        包含去重后 `lines`、`stitchedText`、每页新增/重叠统计与是否触底/到顶标记的字典。
    """
    prepend = str(direction or "up").lower() == "up"
    merged_lines: list[str] = []
    merged_keys: list[str] = []
    page_summaries: list[dict] = []
    duplicate_pages = 0

    for idx, raw_page in enumerate(pages):
        cleaned = [clean_display_text(t) for t in (raw_page or []) if clean_display_text(t)]
        keys = [normalize_match_key(t) for t in cleaned]
        if idx == 0:
            merged_lines = list(cleaned)
            merged_keys = list(keys)
            page_summaries.append({
                "page": idx,
                "lineCount": len(cleaned),
                "newLines": len(cleaned),
                "overlapLines": 0,
                "duplicatePage": False,
            })
            continue

        if not cleaned:
            duplicate_pages += 1
            page_summaries.append({
                "page": idx,
                "lineCount": 0,
                "newLines": 0,
                "overlapLines": 0,
                "duplicatePage": True,
            })
            continue

        overlap = _find_overlap(merged_keys, keys, prepend=prepend)
        if prepend:
            new_slice = cleaned[:len(cleaned) - overlap]
            new_keys = keys[:len(keys) - overlap]
            # 若完全没有边缘重合，再检查是不是整页都已出现过（滚动未动或已到顶）
            if overlap == 0:
                existing_set = set(merged_keys)
                unseen = [(t, k) for t, k in zip(cleaned, keys) if k not in existing_set]
                if not unseen:
                    new_slice, new_keys = [], []
                    overlap = len(cleaned)
                else:
                    new_slice = [t for t, _ in unseen]
                    new_keys = [k for _, k in unseen]
            merged_lines = new_slice + merged_lines
            merged_keys = new_keys + merged_keys
        else:
            new_slice = cleaned[overlap:]
            new_keys = keys[overlap:]
            if overlap == 0:
                existing_set = set(merged_keys)
                unseen = [(t, k) for t, k in zip(cleaned, keys) if k not in existing_set]
                if not unseen:
                    new_slice, new_keys = [], []
                    overlap = len(cleaned)
                else:
                    new_slice = [t for t, _ in unseen]
                    new_keys = [k for _, k in unseen]
            merged_lines.extend(new_slice)
            merged_keys.extend(new_keys)

        is_dup = len(new_slice) == 0
        if is_dup:
            duplicate_pages += 1
        page_summaries.append({
            "page": idx,
            "lineCount": len(cleaned),
            "newLines": len(new_slice),
            "overlapLines": overlap,
            "duplicatePage": is_dup,
        })

    return {
        "direction": "up" if prepend else "down",
        "pagesProcessed": len(pages),
        "totalUniqueLines": len(merged_lines),
        "duplicatePages": duplicate_pages,
        "lines": merged_lines,
        "stitchedText": "\n".join(merged_lines),
        "pageSummaries": page_summaries,
    }


_OPEN_BR = r"[\[\(\{【〔（「『《﹝]"
_CLOSE_BR = r"[\]\)\}】〕）」』》﹞]"
_RE_UNEXPANDED_FILE_EXT = re.compile(
    r"(?:^|[\s/\\()\[\]「」【】〔〕（）])([^\s/\\<>:\"|?*]{1,64}\.(?:zip|rar|7z|tar|gz|tgz|pdf|docx?|xlsx?|pptx?|csv|apk|exe|msi|dmg|iso|mp4|mov|mkv|mp3|wav|flac))(?=$|[\s)\]」】〕）,;:，。！？])",
    re.I,
)
_RE_UNEXPANDED_FILE_TAG = re.compile(rf"({_OPEN_BR}\s*文件\s*{_CLOSE_BR}|文件已过期|文件未下载|点击下载文件)")
_RE_UNEXPANDED_MEDIA = re.compile(
    rf"({_OPEN_BR}\s*(?:图片|动画表情|表情|视频|短视频|语音|音乐|位置|名片|转账|红包)\s*{_CLOSE_BR}|动画表情|视频号|语音消息|点击播放)"
)
_RE_UNEXPANDED_CARD = re.compile(
    rf"({_OPEN_BR}\s*(?:直播|链接|QQ\s*小程序|小程序|聊天记录|合并转发|笔记|文档|群公告|接龙)\s*{_CLOSE_BR}|QQ\s*小程序|直播中|点击进入直播|合并转发的聊天记录)",
    re.I,
)
_RE_UNEXPANDED_RECALLED = re.compile(r"(撤回了一条消息)")
_RE_BRACKETED_TAG = re.compile(
    rf"{_OPEN_BR}\s*(?:文件|图片|动画表情|表情|视频|短视频|语音|音乐|位置|名片|转账|红包|直播|链接|QQ\s*小程序|小程序|聊天记录|合并转发|笔记|文档|群公告|接龙)\s*{_CLOSE_BR}",
    re.I,
)
_RE_URL_PREFIX = re.compile(r"https?://", re.I)
_SKIP_UIA_ROLES_FOR_UNEXPANDED = frozenset({"Window", "Document", "TitleBar", "MenuBar", "StatusBar", "ScrollBar", "ToolBar"})
_ACTION_BUTTON_UIA_ROLES = frozenset({"Button", "MenuItem", "TabItem"})


def ocr_scroll_moved(
    prev_lines: list[dict],
    cur_lines: list[dict],
    *,
    min_y_shift: int = 14,
) -> bool | None:
    """结合 OCR 文本内容增量与文本行纵向位移判断画面是否发生真实滚动（防 GIF 动图/光标闪烁误判）。

    返回值：
        - `True`：文本行出现真实增删或显著纵向平移（确已滚动）；
        - `False`：两帧可读文本行内容与纵向位置基本一致（仅动图/红点局部抖动，未真实滚动）；
        - `None`：两帧可读有效文字行不足（如纯图画布），调用方应回退到像素/哈希判据。
    """
    def _extract_meaningful(lines: list[dict]) -> list[tuple[str, int]]:
        rows: list[tuple[str, int]] = []
        for ln in lines or []:
            if not isinstance(ln, dict):
                continue
            key = normalize_match_key(str(ln.get("text") or ""))
            # 过滤头像/未读红点产生的单字噪音（如 "0" / "e"）
            if len(key) < 2:
                continue
            b = ln.get("bounds")
            y = int(b[1]) if isinstance(b, (list, tuple)) and len(b) == 4 else 0
            rows.append((key, y))
        return rows

    p_rows = _extract_meaningful(prev_lines)
    c_rows = _extract_meaningful(cur_lines)
    if len(p_rows) < 2 or len(c_rows) < 2:
        return None

    p_keys = [k for k, _ in p_rows]
    c_keys = [k for k, _ in c_rows]

    def _has_similar(target: str, pool: list[str]) -> bool:
        return any(_lines_similar(target, cand) for cand in pool)

    added = sum(1 for k in c_keys if not _has_similar(k, p_keys))
    removed = sum(1 for k in p_keys if not _has_similar(k, c_keys))
    # 至少有 1 行实质性新内容出现，或原有内容移出视野且行数构成发生变化
    if added >= 1 and (added >= 2 or removed >= 1 or abs(len(c_keys) - len(p_keys)) >= 1):
        return True
    if removed >= 2:
        return True

    # 即使仍在同屏（小幅滚动），检查共有行的纵向 Y 位移中位数
    y_shifts: list[int] = []
    used_p: set[int] = set()
    for ck, cy in c_rows:
        best_i = -1
        best_dy = 10**9
        for pi, (pk, py) in enumerate(p_rows):
            if pi in used_p:
                continue
            if _lines_similar(ck, pk):
                dy = abs(cy - py)
                if dy < best_dy:
                    best_dy = dy
                    best_i = pi
        if best_i >= 0:
            used_p.add(best_i)
            y_shifts.append(best_dy)

    if y_shifts:
        y_shifts.sort()
        median_shift = y_shifts[len(y_shifts) // 2]
        if median_shift >= max(6, int(min_y_shift)):
            return True
    return False


def estimate_ocr_scroll_shift(prev_lines: list[dict], cur_lines: list[dict]) -> int | None:
    """估算相邻两页共有文字行的中位纵向位移（像素），供自适应步长校准使用。"""
    def _rows(lines: list[dict]) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        for ln in lines or []:
            if not isinstance(ln, dict):
                continue
            key = normalize_match_key(str(ln.get("text") or ""))
            if len(key) < 3:
                continue
            b = ln.get("bounds")
            if isinstance(b, (list, tuple)) and len(b) == 4:
                out.append((key, int(b[1])))
        return out

    p_rows = _rows(prev_lines)
    c_rows = _rows(cur_lines)
    if not p_rows or not c_rows:
        return None
    shifts: list[int] = []
    used: set[int] = set()
    for ck, cy in c_rows:
        best_i = -1
        best_dy = 10**9
        for pi, (pk, py) in enumerate(p_rows):
            if pi in used:
                continue
            if _lines_similar(ck, pk):
                dy = abs(cy - py)
                if dy < best_dy:
                    best_dy = dy
                    best_i = pi
        if best_i >= 0:
            used.add(best_i)
            if best_dy > 0:
                shifts.append(best_dy)
    if not shifts:
        return None
    shifts.sort()
    return shifts[len(shifts) // 2]


def _classify_unexpanded_text(text: str) -> tuple[str, str] | None:
    """对单行可见文本做确定性未展开项识别，返回 (kind, marker) 或 None。"""
    cleaned = clean_display_text(text)
    if not cleaned:
        return None
    m = _RE_UNEXPANDED_RECALLED.search(cleaned)
    if m:
        return "recalled", m.group(1)
    m = _RE_UNEXPANDED_FILE_TAG.search(cleaned)
    if m:
        return "file", m.group(1)
    if not _RE_URL_PREFIX.search(cleaned):
        m = _RE_UNEXPANDED_FILE_EXT.search(cleaned)
        if m:
            return "file", m.group(1)
    m = _RE_UNEXPANDED_CARD.search(cleaned)
    if m:
        return "card", m.group(1)
    m = _RE_UNEXPANDED_MEDIA.search(cleaned)
    if m:
        return "media", m.group(1)
    return None


def detect_unexpanded_items(
    ocr_lines: list[dict] | None = None,
    controls: list[dict] | None = None,
    *,
    window_origin: tuple[int, int] | None = None,
    max_items: int = 24,
) -> list[dict]:
    """从 OCR 行与 UIA 控件中提取「仅可见但未点开」的文件、压缩包、图片/表情、直播/链接卡片与撤回提示。

    所有返回的 bounds/center 均统一到窗口相对坐标系（与 ocrLines / crop_bounds / region_bounds 一致）。
    """
    limit = max(1, min(60, int(max_items or 24)))
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    ox, oy = (int(window_origin[0]), int(window_origin[1])) if window_origin else (0, 0)

    def _add(kind: str, marker: str, label: str, source: str, bounds=None, center=None, *, shift_origin: bool = False) -> None:
        if len(out) >= limit:
            return
        clean_lbl = clean_display_text(label)[:120]
        key = (kind, normalize_match_key(clean_lbl))
        if not key[1] or key in seen:
            return
        seen.add(key)
        entry: dict = {
            "kind": kind,
            "label": clean_lbl,
            "marker": marker[:64],
            "source": source,
            "opened": False,
        }
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4 and bounds[2] > 0 and bounds[3] > 0:
            bx = int(bounds[0]) - (ox if shift_origin else 0)
            by = int(bounds[1]) - (oy if shift_origin else 0)
            bw = int(bounds[2])
            bh = int(bounds[3])
            b_list = [bx, by, bw, bh]
            entry["bounds"] = b_list
            if isinstance(center, (list, tuple)) and len(center) == 2 and not shift_origin:
                entry["center"] = [int(center[0]), int(center[1])]
            else:
                entry["center"] = [bx + bw // 2, by + bh // 2]
        out.append(entry)

    for ln in ocr_lines or []:
        if not isinstance(ln, dict):
            continue
        raw_text = str(ln.get("text") or "")
        hit = _classify_unexpanded_text(raw_text)
        if hit:
            _add(hit[0], hit[1], raw_text, "ocr", bounds=ln.get("bounds"), center=ln.get("center"), shift_origin=False)

    for ctrl in controls or []:
        if len(out) >= limit:
            break
        if not isinstance(ctrl, dict):
            continue
        role = str(ctrl.get("role") or "")
        if role in _SKIP_UIA_ROLES_FOR_UNEXPANDED:
            continue
        if ctrl.get("offscreen"):
            continue
        cb = ctrl.get("bounds")
        is_tiny_icon = bool(isinstance(cb, (list, tuple)) and len(cb) == 4 and cb[2] <= 56 and cb[3] <= 56)
        for field in (ctrl.get("name"), ctrl.get("value")):
            txt = str(field or "").strip()
            if not txt or len(txt) > 160:
                continue
            hit = _classify_unexpanded_text(txt)
            if not hit:
                continue
            kind, marker = hit
            has_explicit_tag = bool(
                _RE_BRACKETED_TAG.search(txt)
                or _RE_UNEXPANDED_RECALLED.search(txt)
                or (not _RE_URL_PREFIX.search(txt) and _RE_UNEXPANDED_FILE_EXT.search(txt))
            )
            # 排除输入框工具栏的操作按钮（如 Button「语音消息」「视频号」或 <=56x56 图标按钮），避免把发消息按钮误报为收到的未展开媒体
            if (role in _ACTION_BUTTON_UIA_ROLES or is_tiny_icon) and not has_explicit_tag:
                continue
            _add(kind, marker, txt, "uia", bounds=cb, shift_origin=(window_origin is not None))
            break

    return out
