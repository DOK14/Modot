"""回归测试：Windows 终端/子进程流式输出的 UTF-8 / CP936(GBK) 自适应解码。"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import permissions, workbench as W


class TestAdaptiveStreamDecoder(unittest.TestCase):
    def test_utf8_split_across_chunks(self):
        raw = "中文输出测试-UTF8与Emoji🚀\n第二行正常\n".encode("utf-8")
        dec = W._AdaptiveStreamDecoder("utf-8")
        # 故意在 3 字节汉字中间切分
        out = []
        for idx in range(0, len(raw), 2):
            out.append(dec.decode(raw[idx : idx + 2]))
        out.append(dec.decode(b"", final=True))
        self.assertEqual("".join(out), "中文输出测试-UTF8与Emoji🚀\n第二行正常\n")
        self.assertNotIn("\ufffd", "".join(out))

    def test_gbk_chinese_decodes_cleanly_even_when_split(self):
        raw = "中文输出测试-默认\r\n驱动器 C 中的卷没有标签。\r\n".encode("gbk")
        dec = W._AdaptiveStreamDecoder(None)
        out = []
        for idx in range(0, len(raw), 3):
            out.append(dec.decode(raw[idx : idx + 3]))
        out.append(dec.decode(b"", final=True))
        joined = "".join(out)
        self.assertEqual(joined, "中文输出测试-默认\r\n驱动器 C 中的卷没有标签。\r\n")
        self.assertNotIn("\ufffd", joined)

    def test_mixed_gbk_and_utf8_lines_in_single_stream(self):
        raw = "中文GBK目录输出\r\n".encode("gbk") + "中文UTF8脚本输出\n".encode("utf-8")
        dec = W._AdaptiveStreamDecoder("utf-8")
        joined = dec.decode(raw) + dec.decode(b"", final=True)
        self.assertIn("中文GBK目录输出", joined)
        self.assertIn("中文UTF8脚本输出", joined)
        self.assertNotIn("\ufffd", joined)

    def test_explicit_cp936_still_accepts_utf8_switched_powershell(self):
        raw = "中文切换UTF8后正常\n".encode("utf-8")
        dec = W._AdaptiveStreamDecoder("cp936")
        joined = dec.decode(raw) + dec.decode(b"", final=True)
        self.assertEqual(joined, "中文切换UTF8后正常\n")
        self.assertNotIn("\ufffd", joined)

    def test_ascii_progress_streams_without_waiting_for_newline(self):
        dec = W._AdaptiveStreamDecoder(None)
        self.assertEqual(dec.decode(b"step 1..."), "step 1...")
        self.assertEqual(dec.decode(b" done\n"), " done\n")

    def test_long_single_line_gbk_locks_line_encoding_across_4k_boundary(self):
        line = ("测试长行中文" * 450) + "-默认\r\n"
        raw = line.encode("gbk")
        self.assertGreater(len(raw), 4096)
        dec = W._AdaptiveStreamDecoder(None)
        out = []
        # 故意按奇数步长跨过 4096 边界切分双字节 GBK
        for idx in range(0, len(raw), 1021):
            out.append(dec.decode(raw[idx : idx + 1021]))
        out.append(dec.decode(b"", final=True))
        joined = "".join(out)
        self.assertEqual(joined, line)
        self.assertNotIn("\ufffd", joined)

    @unittest.skipUnless(os.name == "nt", "Windows cmd/PowerShell OEM codepage integration test")
    def test_windows_host_cmd_and_powershell_chinese_via_workbench_launch(self):
        with tempfile.TemporaryDirectory(prefix="modot-win-enc-") as tmp:
            base = Path(tmp)
            project = base / "project"
            data = base / "data"
            project.mkdir()
            with (
                patch.object(W.P, "data_root", return_value=data),
                patch.dict(os.environ, HARNESS_DATA=str(data)),
            ):
                permissions.change_preset(dict(mode="full", confirm=True, expectedRevision=1))
                ws = W.register(str(project))
                for label, argv in (
                    ("cmd", ["cmd.exe", "/c", "echo 中文输出测试-cmd"]),
                    ("powershell", ["powershell.exe", "-NoProfile", "-Command", "Write-Output '中文输出测试-默认'"]),
                    (
                        "powershell-utf8",
                        [
                            "powershell.exe",
                            "-NoProfile",
                            "-Command",
                            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Write-Output '中文输出测试-UTF8'",
                        ],
                    ),
                ):
                    proc = W.launch(ws, argv, kind="check")
                    pid = proc["id"]
                    deadline = time.time() + 15
                    state = {}
                    while time.time() < deadline:
                        state = W.process_record(pid)
                        if state.get("state") not in {"starting", "running"}:
                            break
                        time.sleep(0.05)
                    self.assertEqual(state.get("state"), "completed", f"{label} unexpected state: {state!r}")
                    out = W.process_output(pid, 0).get("text", "")
                    self.assertNotIn("\ufffd", out, f"{label} produced replacement char: {out!r}")
                    if label == "cmd":
                        self.assertIn("中文输出测试-cmd", out)
                    elif label == "powershell":
                        self.assertIn("中文输出测试-默认", out)
                    else:
                        self.assertIn("中文输出测试-UTF8", out)


if __name__ == "__main__":
    unittest.main()
