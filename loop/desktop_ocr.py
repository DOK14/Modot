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
from difflib import SequenceMatcher
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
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
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asTaskUint = $asTaskGeneric.MakeGenericMethod([uint32])

function AwaitOp($op, $t) {
  return $asTaskGeneric.MakeGenericMethod($t).Invoke($null, @($op)).GetAwaiter().GetResult()
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
  foreach ($tag in @("zh-Hans-CN", "en-US")) {
    $lang = [Windows.Globalization.Language]::new($tag)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
      $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
      if ($engine) { break }
    }
  }
}

if (-not $engine) {
  [Console]::Out.WriteLine('{"ready":false,"error":"no_ocr_language"}')
  [Console]::Out.Flush()
  exit 0
}

$langTag = $engine.RecognizerLanguage.LanguageTag
[Console]::Out.WriteLine((@{ ready = $true; lang = $langTag } | ConvertTo-Json -Compress))
[Console]::Out.Flush()

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $trimmed = $line.Trim()
  if (-not $trimmed) { continue }
  try {
    $req = $trimmed | ConvertFrom-Json
    if ($req.cmd -eq "quit") { break }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $bytes = [Convert]::FromBase64String([string]$req.pngBase64)
    $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
    $writer = [Windows.Storage.Streams.DataWriter]::new($stream)
    $writer.WriteBytes($bytes)
    $null = $asTaskUint.Invoke($null, @($writer.StoreAsync())).GetAwaiter().GetResult()
    $null = $writer.DetachStream()
    $writer.Dispose()
    $stream.Seek(0)
    $decoder = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = AwaitOp ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = AwaitOp ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $bmp.Dispose()
    $stream.Dispose()
    $sw.Stop()

    $outLines = New-Object System.Collections.ArrayList
    foreach ($ln in $res.Lines) {
      $minX = 999999.0; $minY = 999999.0; $maxX = 0.0; $maxY = 0.0
      $words = New-Object System.Collections.ArrayList
      foreach ($w in $ln.Words) {
        $r = $w.BoundingRect
        if ($r.X -lt $minX) { $minX = $r.X }
        if ($r.Y -lt $minY) { $minY = $r.Y }
        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
        $null = $words.Add(@{
          text = $w.Text
          bounds = @([int][Math]::Round($r.X), [int][Math]::Round($r.Y), [int][Math]::Round($r.Width), [int][Math]::Round($r.Height))
        })
      }
      if ($maxX -gt $minX -and $maxY -gt $minY) {
        $null = $outLines.Add(@{
          text = $ln.Text
          bounds = @([int][Math]::Round($minX), [int][Math]::Round($minY), [int][Math]::Round($maxX - $minX), [int][Math]::Round($maxY - $minY))
          words = @($words)
        })
      }
    }
    $payload = @{
      ok = $true
      lang = $langTag
      ms = [int]$sw.ElapsedMilliseconds
      lines = @($outLines)
    } | ConvertTo-Json -Compress -Depth 6
    [Console]::Out.WriteLine($payload)
    [Console]::Out.Flush()
  } catch {
    $errPayload = @{
      ok = $false
      error = $_.Exception.Message
    } | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($errPayload)
    [Console]::Out.Flush()
  }
}
'''


class WindowsOcrWorker:
    """常驻预热 Windows.Media.Ocr 子进程；懒启动、线程安全、自动重连、退出即回收。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._lang: str = ""
        self._disabled_reason: str = ""
        self._temp_script: Path | None = None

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

    def _start_locked(self) -> bool:
        if not IS_WINDOWS:
            self._disabled_reason = "unsupported_os"
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._close_locked()
        try:
            script_path = self._worker_script_path()
            proc = subprocess.Popen(
                [
                    "powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                    "-ExecutionPolicy", "Bypass", "-File", str(script_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=_CREATE_NO_WINDOW,
            )
            ready_line = proc.stdout.readline() if proc.stdout else ""
            if not ready_line:
                proc.kill()
                self._disabled_reason = "ocr_worker_failed_to_start"
                return False
            info = json.loads(ready_line)
            if not info.get("ready"):
                proc.kill()
                self._disabled_reason = str(info.get("error") or "ocr_unavailable")
                return False
            self._proc = proc
            self._lang = str(info.get("lang") or "")
            self._disabled_reason = ""
            return True
        except Exception as exc:
            self._disabled_reason = str(exc)
            return False

    def _close_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin:
                proc.stdin.write('{"cmd":"quit"}\n')
                proc.stdin.flush()
                proc.wait(timeout=0.5)
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=1.0)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()
            if self._temp_script:
                try:
                    self._temp_script.unlink(missing_ok=True)
                except OSError:
                    pass
                self._temp_script = None

    def recognize_png(
        self,
        png_bytes: bytes,
        *,
        offset_xy: tuple[int, int] = (0, 0),
        scale: float = 1.0,
        max_lines: int = 260,
    ) -> dict:
        """对 PNG 字节执行本地 OCR，返回窗口相对坐标系下的结构化文字行与词框。"""
        if not png_bytes:
            return dict(ok=False, error="empty_image", lines=[])
        orig_w, orig_h = png_dimensions(png_bytes)
        work_png, applied_pad = pad_png_for_ocr(png_bytes, pad_px=16)
        applied_scale = 1.0
        if scale and scale > 1.05:
            work_png, applied_scale, _, _ = upscale_png(work_png, scale)
        req_line = json.dumps({"pngBase64": base64.b64encode(work_png).decode("ascii")}, separators=(",", ":")) + "\n"
        ox, oy = int(offset_xy[0]), int(offset_xy[1])

        with self._lock:
            for attempt in range(2):
                if not self._start_locked():
                    return dict(ok=False, error=self._disabled_reason or "ocr_unavailable", lines=[])
                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(req_line)
                    proc.stdin.flush()
                    raw_resp = proc.stdout.readline()
                    if not raw_resp:
                        raise BrokenPipeError("ocr worker EOF")
                    data = json.loads(raw_resp)
                    break
                except Exception:
                    self._close_locked()
                    if attempt == 1:
                        return dict(ok=False, error="ocr_worker_io_failed", lines=[])

        if not data.get("ok"):
            return dict(ok=False, error=str(data.get("error") or "ocr_failed"), lines=[])

        inv = 1.0 / max(0.25, float(applied_scale))
        out_lines = []
        raw_lines = data.get("lines") or []
        for idx, item in enumerate(raw_lines[:max_lines]):
            b = item.get("bounds") or [0, 0, 0, 0]
            raw_bx = max(0.0, float(b[0]) * inv - applied_pad)
            raw_by = max(0.0, float(b[1]) * inv - applied_pad)
            lx = ox + int(round(raw_bx))
            ly = oy + int(round(raw_by))
            lw = max(1, int(round(float(b[2]) * inv)))
            lh = max(1, int(round(float(b[3]) * inv)))
            if orig_w > 0:
                lw = min(lw, max(1, orig_w - (lx - ox)))
            if orig_h > 0:
                lh = min(lh, max(1, orig_h - (ly - oy)))
            words_out = []
            for w in item.get("words") or []:
                wb = w.get("bounds") or [0, 0, 0, 0]
                wbx = max(0.0, float(wb[0]) * inv - applied_pad)
                wby = max(0.0, float(wb[1]) * inv - applied_pad)
                words_out.append({
                    "text": str(w.get("text") or ""),
                    "bounds": [
                        ox + int(round(wbx)),
                        oy + int(round(wby)),
                        max(1, int(round(float(wb[2]) * inv))),
                        max(1, int(round(float(wb[3]) * inv))),
                    ],
                })
            cleaned = clean_display_text(item.get("text") or "")
            if not cleaned:
                continue
            rel_x = lx - ox
            rel_y = ly - oy
            clipped_edges: list[str] = []
            if orig_w > 0 and orig_h > 0:
                if rel_y <= 3:
                    clipped_edges.append("top")
                if rel_y + lh >= orig_h - 3:
                    clipped_edges.append("bottom")
                if rel_x <= 2:
                    clipped_edges.append("left")
                if rel_x + lw >= orig_w - 2:
                    clipped_edges.append("right")
            line_entry = {
                "id": f"ocr_{idx}",
                "text": cleaned,
                "bounds": [lx, ly, lw, lh],
                "center": [lx + lw // 2, ly + lh // 2],
                "words": words_out,
            }
            if clipped_edges:
                line_entry["clipped"] = True
                line_entry["clippedEdges"] = clipped_edges
            out_lines.append(line_entry)

        # 按自上而下、同水平行自左向右排序，确保聊天记录与列表顺序自然
        out_lines.sort(key=lambda ln: (ln["bounds"][1] // 8, ln["bounds"][0]))
        for idx, ln in enumerate(out_lines):
            ln["id"] = f"ocr_{idx}"

        return dict(
            ok=True,
            lang=str(data.get("lang") or self._lang),
            elapsedMs=int(data.get("ms") or 0),
            appliedScale=round(applied_scale, 2),
            lines=out_lines,
        )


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
