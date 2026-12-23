"""Historical attachments must be clearly distinguished from current-turn submissions."""

import base64
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from loop import attachments, image_evidence, projects, workbench as W


def _png_bytes():
    buf = BytesIO()
    Image.new("RGB", (8, 8), (240, 120, 40)).save(buf, format="PNG")
    return buf.getvalue()


class HistoricalAttachmentContextTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_root = Path(self._tmp.name) / "data"
        self.data_root.mkdir()
        patcher = patch.dict(os.environ, {"HARNESS_DATA": str(self.data_root)})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.chat_id = "app-historical-attachment-test"
        self.run_dir = self.data_root / "runs" / self.chat_id
        self.run_dir.mkdir(parents=True)
        self.ws_dir = self.data_root / "ws" / self.chat_id
        self.ws_dir.mkdir(parents=True)

        def seed(reg):
            reg.setdefault("workspaces", {})["ws1"] = {"id": "ws1", "path": str(self.ws_dir)}
            reg.setdefault("threads", {})[self.chat_id] = {
                "id": self.chat_id,
                "workspaceId": "ws1",
                "projectless": True,
                "resourceIds": [],
                "attachments": {},
            }

        W.change_registry(seed)

    def _import_attachment(self, name, raw_bytes):
        status, item = attachments.route(
            self.chat_id,
            "POST",
            {"name": name, "data": base64.b64encode(raw_bytes).decode("ascii")},
        )
        self.assertEqual(status, 200)
        return item

    def test_text_only_followup_marks_previous_image_as_historical(self):
        old_img = self._import_attachment("old-bug.png", _png_bytes())
        self.assertIsInstance(old_img.get("uploadedAt"), float)

        # Turn 1: user submits the image with this turn.
        turn1 = projects.prepare_turn(self.run_dir, "请看这张报错截图", attachment_ids=[old_img["id"]])
        self.assertIn('当前用户消息实际附带的文件：["old-bug.png"]', turn1)
        self.assertNotIn("historicalAttachment=true", turn1)

        # Turn 2: user sends a text-only follow-up later (no attachments).
        turn2 = projects.prepare_turn(self.run_dir, "帮我看看现在还有什么体验可以优化", attachment_ids=[])
        self.assertIn("当前用户消息实际附带的文件：无", turn2)
        self.assertIn("historicalAttachment=true", turn2)
        self.assertIn("请勿", turn2.replace("不要", "请勿"))  # contains guidance against misreading stale image

        listing = json.loads(turn2.split(projects.RESOURCE_NOTICE)[1])
        self.assertEqual(len(listing), 1)
        entry = listing[0]
        self.assertEqual(entry["id"], old_img["id"])
        self.assertIs(entry["historicalAttachment"], True)
        self.assertIs(entry["attachedToCurrentMessage"], False)
        self.assertIsInstance(entry.get("uploadedAt"), str)

        # Reading that older image via tool must stamp historical provenance and model caption.
        result = projects.tool_read(self.ws_dir, old_img["id"])
        self.assertTrue(result["ok"], result)
        self.assertIs(result.get("historicalAttachment"), True)
        self.assertIn("更早轮次的历史上传", result.get("historicalNote", ""))
        self.assertIs(result["image"].get("historicalAttachment"), True)

        msg = image_evidence.model_message(result["image"], "act1", "run2")
        caption = msg.content[0]["text"]
        self.assertIn("历史附件图片「old-bug.png」", caption)
        self.assertIn("非本条用户消息附带", caption)

        # Turn 3: after being read once, previouslyRead + lastReadAt also surface in manifest.
        turn3 = projects.prepare_turn(self.run_dir, "再确认一下", attachment_ids=[])
        listing3 = json.loads(turn3.split(projects.RESOURCE_NOTICE)[1])
        self.assertIs(listing3[0].get("previouslyRead"), True)
        self.assertIsInstance(listing3[0].get("lastReadAt"), str)

    def test_current_turn_document_is_not_marked_historical(self):
        doc = self._import_attachment("notes.txt", "hello world\n".encode("utf-8"))
        prompt = projects.prepare_turn(self.run_dir, "请读这份文档", attachment_ids=[doc["id"]])
        self.assertIn('当前用户消息实际附带的文件：["notes.txt"]', prompt)
        self.assertNotIn("historicalAttachment=true", prompt)
        listing = json.loads(prompt.split(projects.RESOURCE_NOTICE)[1])
        self.assertEqual(len(listing), 1)
        self.assertIs(listing[0].get("attachedToCurrentMessage"), True)
        self.assertNotIn("historicalAttachment", listing[0])

        result = projects.tool_read(self.ws_dir, doc["id"])
        self.assertTrue(result["ok"], result)
        self.assertNotIn("historicalAttachment", result)
        self.assertNotIn("historicalNote", result)


if __name__ == "__main__":
    unittest.main()
