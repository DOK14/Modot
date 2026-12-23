"""Generate non-sensitive real-model/human acceptance cases; never calls a model."""

from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--init-git", action="store_true")
    args = parser.parse_args()
    root = args.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    docs, images, code = (
        root / name for name in ("documents", "images", "code-project")
    )
    for directory in (docs, images, code):
        directory.mkdir()
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    from PIL import Image, ImageDraw

    writer = PdfWriter()
    for content in (
        "Project Cedar: offline first. Pilot: 12 users. Release requires human acceptance.",
        "Known limit: no OCR. Phase 1 excludes cloud sync. Risk: interrupted imports.",
    ):
        page = writer.add_blank_page(600, 300)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(
            ("BT /F1 10 Tf 10 200 Td (" + content + ") Tj ET").encode("ascii")
        )
        page[NameObject("/Contents")] = stream
    writer.write(docs / "cedar.pdf")
    with ZipFile(docs / "meeting.docx", "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            "<w:p><w:r><w:t>Meeting proposal: increase pilot to 20 users; this is unapproved.</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Accessibility: keyboard navigation and source citations required.</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )
    image = Image.new("RGB", (1200, 800), "#f5d061")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 599, 799), fill="#b84444")
    draw.rectangle((850, 500, 1150, 750), fill="#2450c0")
    draw.text((870, 550), "KEEP BLUE", fill="white")
    image.save(images / "banner.png")
    (code / "cart.py").write_text(
        'def total(items, discount=0):\n    """Toy inventory totals in integer cents."""\n    return sum(item["price"] for item in items)\n',
        encoding="utf8",
    )
    (code / "test_cart.py").write_text(
        "import unittest\nfrom cart import total\n\nclass CartTests(unittest.TestCase):\n"
        '    def test_quantity(self):\n        self.assertEqual(total([{"price":499,"quantity":2},{"price":250,"quantity":1}]),1248)\n'
        '    def test_discount_half_up(self):\n        self.assertEqual(total([{"price":105,"quantity":1}],10),95)\n'
        '    def test_zero_quantity(self):\n        self.assertEqual(total([{"price":999,"quantity":0}]),0)\n'
        '\nif __name__ == "__main__": unittest.main()\n',
        encoding="utf8",
    )
    (code / "README.md").write_text(
        "# Toy inventory fixture\n\nprice 为非负整数分，quantity 为非负整数；discount 为0—100的整数百分比。总价先乘数量再打折，最终取最接近整数分，恰好半分向上。不要修改测试。\n",
        encoding="utf8",
    )
    if args.init_git:
        git = os.environ.get("HARNESS_GIT")
        if not git:
            raise SystemExit("--init-git requires explicit HARNESS_GIT")
        empty = root / "empty-gitconfig"
        empty.write_text("", encoding="utf8")
        hooks = root / "empty-hooks"
        hooks.mkdir()
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(empty),
        }
        prefix = [
            git,
            "-c",
            "core.hooksPath=" + str(hooks),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "user.name=Acceptance Fixture",
            "-c",
            "user.email=fixture@example.invalid",
        ]
        for command in (
            ["init", "-b", "main"],
            ["add", "--", "cart.py", "test_cart.py", "README.md"],
            ["commit", "-m", "Synthetic failing baseline"],
        ):
            subprocess.run(
                prefix + command,
                cwd=code,
                env=env,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
    files = {
        str(p.relative_to(root)).replace(os.sep, "/"): hashlib.sha256(
            p.read_bytes()
        ).hexdigest()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }
    (root / "manifest.json").write_text(
        json.dumps(
            dict(
                format=1,
                files=files,
                modelCalls=0,
                realModelQuality="not-assessed",
                humanExperience="not-assessed",
            ),
            indent=2,
        ),
        encoding="utf8",
    )
    print(root)


if __name__ == "__main__":
    main()
