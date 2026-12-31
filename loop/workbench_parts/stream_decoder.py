"""Adaptive UTF-8 / Windows OEM stream decoder for workbench child processes."""

from __future__ import annotations

import os


def _windows_fallback_encodings(explicit_encoding: str | None = None) -> tuple[str, ...]:
    """返回子进程管道输出的非 UTF-8 回退编码顺序（Windows 优先本机 OEM 代码页，如 cp936）。"""
    ordered: list[str] = []
    if explicit_encoding and explicit_encoding.lower().replace("_", "-") not in {"utf-8", "utf8", "auto"}:
        ordered.append(explicit_encoding)
    if os.name == "nt":
        try:
            import ctypes
            oem = int(ctypes.WinDLL("kernel32").GetOEMCP())
            if oem > 0:
                ordered.append(f"cp{oem}")
        except Exception:
            pass
        ordered.extend(("gbk", "cp936", "mbcs"))
    try:
        import locale
        pref = locale.getpreferredencoding(False) or ""
        if pref and pref.lower().replace("_", "-") not in {"utf-8", "utf8"}:
            ordered.append(pref)
    except Exception:
        pass
    deduped: list[str] = []
    seen: set[str] = set()
    for enc in ordered:
        key = enc.lower().replace("_", "-")
        if key not in seen:
            seen.add(key)
            deduped.append(enc)
    return tuple(deduped)


class _AdaptiveStreamDecoder:
    """流式子进程输出自适应解码器：严格 UTF-8 优先，非法 UTF-8 字节自动按行回退本机 OEM/GBK 代码页。"""

    _LINE_BUFFER_LIMIT = 4096

    def __init__(self, preferred_encoding: str | None = None):
        self._fallbacks = _windows_fallback_encodings(preferred_encoding)
        self._pending = bytearray()
        self._line_encoding: str | None = None

    def _decode_segment(
        self,
        seg: bytes,
        *,
        final: bool,
        locked_encoding: str | None = None,
    ) -> tuple[str, bytes, str | None]:
        if not seg:
            return "", b"", locked_encoding
        candidates: list[str] = []
        if locked_encoding:
            candidates.append(locked_encoding)
        if "utf-8" not in candidates:
            candidates.append("utf-8")
        for enc in self._fallbacks:
            if enc not in candidates:
                candidates.append(enc)
        for enc in candidates:
            try:
                return seg.decode(enc, errors="strict"), b"", enc
            except UnicodeDecodeError as exc:
                max_tail = 3 if enc == "utf-8" else 2
                if (
                    not final
                    and exc.end == len(seg)
                    and len(seg) - exc.start <= max_tail
                    and (
                        "unexpected end of data" in exc.reason
                        or "incomplete multibyte sequence" in exc.reason
                    )
                ):
                    try:
                        return seg[: exc.start].decode(enc, errors="strict"), seg[exc.start :], enc
                    except UnicodeDecodeError:
                        continue
            except LookupError:
                continue
        best_text: str | None = None
        best_bad: int | None = None
        for enc in candidates:
            try:
                text = seg.decode(enc, errors="replace")
            except LookupError:
                continue
            bad = text.count("\ufffd")
            if best_bad is None or bad < best_bad:
                best_bad = bad
                best_text = text
                if bad == 0:
                    break
        return (
            best_text if best_text is not None else seg.decode("utf-8", errors="replace"),
            b"",
            locked_encoding,
        )

    def decode(self, chunk: bytes, final: bool = False) -> str:
        if not chunk and not self._pending:
            return ""
        buf = bytes(self._pending) + chunk
        self._pending.clear()
        parts: list[str] = []
        lines = buf.splitlines(keepends=True)
        last_index = len(lines) - 1
        for idx, line in enumerate(lines):
            ended = line.endswith((b"\n", b"\r"))
            is_tail = (idx == last_index) and not final and not ended
            if is_tail:
                if line.isascii():
                    parts.append(line.decode("ascii"))
                    continue
                if self._fallbacks and len(line) < self._LINE_BUFFER_LIMIT:
                    # 尚未收到行尾的非 ASCII 片段先暂存，避免单个 GBK 双字节字（如“默”\xc4\xac）被误判为 2 字节 UTF-8。
                    self._pending.extend(line)
                    continue
            text, rem, used = self._decode_segment(
                line,
                final=not is_tail,
                locked_encoding=self._line_encoding,
            )
            if text:
                parts.append(text)
            if rem:
                self._pending.extend(rem)
            if ended or final:
                self._line_encoding = None
            elif used and used != "utf-8":
                self._line_encoding = used
        return "".join(parts)
