"""Tests for scoped large local references and the original's lifetime."""

import base64
import hashlib
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from tools.test_conversations import ConversationFixture


CLIP = Path(__file__).parent / "fixtures" / "video-attachments" / "blue-red.mp4"


class LocalAttachmentReferenceTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from loop import projects, workbench as W
        from loop.tools import default_registry

        self.projects = projects
        self.W = W
        self.ident = self.call("POST")[1]["id"]
        self.uploads = f"/{self.ident}/attachments"
        workspace = W.workspace(W.registry()["threads"][self.ident]["workspaceId"])
        self.read = default_registry(Path(workspace["path"])).get("read_project_resource")
        directory = TemporaryDirectory(prefix="modot-original-")
        self.addCleanup(directory.cleanup)
        self.originals = Path(directory.name).resolve()

    def attach(self, path):
        rid = uuid4().hex
        status, item = self.call("POST", self.uploads, {
            "referencePath": str(path), "importId": rid, "staged": True,
        })
        self.assertEqual((status, item["status"]), (200, "staged"))
        self.assertNotIn("path", item)
        self.assertNotIn("fileIdentity", item)
        status, item = self.call("POST", self.uploads, {"activate": rid})
        self.assertEqual((status, item["storage"]), (200, "local_reference"))
        return item

    def test_large_original_seek_and_move(self):
        from loop import attachments, image_evidence

        data = CLIP.read_bytes()
        original = self.originals / "recording.mp4"
        box_size = 3 * 1024 * 1024 - len(data)
        with original.open("wb") as stream:
            stream.write(data)
            stream.write(struct.pack(">I4s", box_size, b"free"))
            stream.truncate(3 * 1024 * 1024)
        item = self.attach(original)
        self.assertEqual(item["bytes"], 3 * 1024 * 1024)
        self.assertEqual(list(attachments.import_directory(self.ident, item["id"]).iterdir()), [])
        question = self.projects.prepare_turn(self.root / self.ident, "Find the frame", attachment_ids=[item["id"]])
        self.assertIn(item["id"], question)
        self.assertNotIn(str(original.parent), question)
        args = dict(resource_id=item["id"], video={"start_seconds": 1.3})
        result = self.read(args)
        self.assertEqual(result.get("frames"), [{"requestedSeconds": 1.3, "timestampSeconds": 1.25}], result)
        self.assertLess(result["image"]["bytes"], 100_000)
        self.assertEqual(self.read(dict(args, path="neighbor.mp4"))["code"], "attachment_file_mismatch")

        moved = original.rename(original.with_name("moved.mp4"))
        self.assertEqual(self.read(args)["code"], "attachment_moved")
        with self.assertRaises(self.W.Problem) as denial:
            image_evidence.authorize(self.ident, result["image"])
        self.assertEqual(denial.exception.code, "attachment_moved")
        listing = self.call("GET", self.uploads)[1]["attachments"][0]
        self.assertEqual(listing["availability"], "moved")
        next_question = self.projects.prepare_turn(self.root / self.ident, "Look again")
        self.assertIn("重新定位", next_question)
        self.assertEqual(self.call("POST", self.uploads, {"remove": item["id"]})[0], 200)
        self.assertEqual(moved.stat().st_size, 3 * 1024 * 1024)

    def test_video_reference_is_resolved_for_native_input_only_after_requested_read(self):
        from unittest.mock import patch
        from loop import video_frames, video_inputs

        original = self.originals / "recording.mp4"
        data = CLIP.read_bytes()
        original.write_bytes(data)
        item = self.attach(original)
        rid = item["id"]
        self.projects.snapshot(self.ident)
        self.assertIsNone(video_inputs.submission_message(self.ident, item, "run-id"))
        metadata = {"durationSeconds": 4, "source": {"hash": item["hash"]}}
        with patch.object(video_frames, "read", return_value=metadata):
            result = self.projects.read_resource(
                self.ident, rid, video={"start_seconds": 1, "end_seconds": 2}, defer_video=True,
            )
        reference = result["_modot_video"]
        self.assertEqual((reference["start_seconds"], reference["end_seconds"]), (1, 2))
        self.assertEqual(video_inputs.resolve(self.ident, reference), data)
        original.rename(original.with_name("moved.mp4"))
        with self.assertRaises(self.W.Problem) as denial:
            video_inputs.resolve(self.ident, reference)
        self.assertEqual(denial.exception.code, "attachment_moved")

    def test_reference_folder_line_and_cursor_use_read_only_pages(self):
        from loop import evidence_ranges
        from loop.tools import reset_call, set_call

        file = self.originals / 'daily.txt'
        file.write_bytes(b'first\n' * 250 + b'needle\n' + b'last\n' * 450000)
        project = self.W.handle('POST', '/api/v2/projects', {}, {'name': 'Logs'}, self.sv)[1]['id']
        route = '/api/v2/projects/' + project + '/resources'
        folder = self.W.handle('POST', route, {}, dict(path=str(self.originals), kind='documents'), self.sv)[1]
        rid = folder['id']
        self.W.handle('POST', route + '/' + rid + '/permission', {}, dict(permission='read', confirm=True), self.sv)
        self.call('POST', '/' + self.ident + '/scope', dict(projectId=project, resourceIds=[rid]))
        self.projects.snapshot(self.ident)
        self.addCleanup(reset_call, set_call(dict(sessionId=self.ident, runId='read', role='executor',
                                                   nativeExecutor=True, actionId=uuid4().hex)))
        args = dict(resource_id=rid, path=file.name)
        page = self.read(dict(args, line=251, line_count=1))
        self.assertTrue(page['ok'], page)
        self.assertEqual(page['text'], 'needle\n')
        self.assertEqual(self.read(dict(args, cursor=page['nextCursor']))['startLine'], 252)
        self.assertEqual(self.read(dict(args, offset=1500))['startLine'], 251)
        small = self.originals / 'short.txt'
        small.write_bytes(b'123456789012345\n' * 250 + b'needle\n' + b'last\n' * 900)
        args['path'] = small.name
        first = self.read(args)
        second = self.read(dict(args, offset=first['nextOffset']))
        found = evidence_ranges.select({}, second, view='lines', line=251)
        self.assertEqual(found['text'], 'needle')
        self.assertTrue(found['hasMore'])
        self.assertEqual(self.read(dict(args, line=251, line_count=1))['text'], 'needle\n')
        self.call('POST', '/' + self.ident + '/scope', dict(projectId=project, resourceIds=[]))
        self.assertEqual(self.read(dict(args, line=251))['code'], 'resource_denied')

    def test_text_attachment_receipt_uses_original_line_numbers_across_pages(self):
        from loop import evidence_ranges

        file = self.originals / 'daily.txt'
        file.write_bytes(('号012345678901\n' * 1024 + '第二页\n' + '后文\n' * 5000).encode())
        rid = self.attach(file)['id']
        self.projects.snapshot(self.ident)
        first = self.read(dict(resource_id=rid))
        second = self.read(dict(resource_id=rid, offset=first['nextOffset']))
        self.assertEqual(first['nextOffset'], 16384)
        self.assertTrue(second['text'].startswith('第二页'))
        found = evidence_ranges.select({}, second, view='search', contains='第二页')
        self.assertEqual(found['startLine'], 1025)
        self.assertTrue(found['hasMore'])
        page = self.read(dict(resource_id=rid, line=1025, line_count=1))
        self.assertEqual(page['text'], '第二页\n')
        self.assertEqual(self.read(dict(resource_id=rid, cursor=page['nextCursor']))['startLine'], 1026)
        file.rename(file.with_name('moved.txt'))
        self.assertEqual(self.read(dict(resource_id=rid, line=1025))['code'], 'attachment_moved')

    def test_large_text_reads_selected_original_and_keeps_copy_import(self):
        original = self.originals / "notes.txt"
        beginning = b"TEXT-AT-START\n"
        with original.open("wb") as stream:
            stream.write(beginning)
            stream.write(b"x" * (2 * 1024 * 1024))
        item = self.attach(original)
        self.projects.snapshot(self.ident)
        result = self.read({"resource_id": item["id"]})
        self.assertTrue(result["text"].startswith(beginning.decode()))
        self.assertLess(len(result["text"]), 18_000)
        terminal = self.read({"resource_id": item["id"], "offset": item["bytes"] - 2})
        self.assertEqual(terminal["text"], "xx")
        self.assertIsNone(terminal["nextOffset"])
        self.assertEqual(self.call("POST", self.uploads, {"name": "copy.txt",
                                                          "data": base64.b64encode(b"small").decode()})[0], 200)
        # Replacing the linked file cannot silently change its bound content.
        original.write_bytes(b"replacement")
        self.assertEqual(self.read({"resource_id": item["id"]})["code"], "attachment_changed")
        self.assertEqual(self.call("POST", self.uploads, {"remove": item["id"]})[0], 200)
        self.assertEqual(original.read_bytes(), b"replacement")


    def test_referenced_image_preserves_submission_preview_and_view(self):
        from PIL import Image
        from loop import attachments, image_evidence

        original = self.originals / "image.png"
        Image.new("RGB", (30, 20), (13, 217, 88)).save(original)
        item = self.attach(original)
        rid = item["id"]
        self.assertEqual(list(attachments.import_directory(self.ident, rid).iterdir()), [])
        preview_status, preview = self.call("POST", self.uploads, {"preview": rid, "thumbnail": True})
        self.assertEqual(preview_status, 200, preview)
        self.assertTrue(preview["dataUrl"].startswith("data:image/"))

        self.projects.prepare_turn(self.root / self.ident, "What color?", attachment_ids=[rid])
        selection = attachments.message_attachments(self.ident, [rid])
        messages = attachments.message_images(self.ident, selection, "image-test")
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].content[1]["image_url"]["url"].startswith("data:image/"))
        self.assertEqual(messages[0].image_action["source"]["resourceId"], rid)
        result = self.projects.read_resource(self.ident, rid, image_only=True, view={"crop": [0, 0, 0.5, 0.5]})
        self.assertEqual(result["readKind"], "image")
        self.assertEqual(result["view"]["crop"], [0, 0, 0.5, 0.5])
        image_evidence.authorize(self.ident, result["image"])

        original.rename(original.with_name("moved.png"))
        self.assertEqual(self.call("POST", self.uploads, {"preview": rid})[0], 409)
        with self.assertRaises(self.W.Problem):
            image_evidence.authorize(self.ident, result["image"])

    def test_streamed_copy_above_soft_threshold_and_duplicate_chunk(self):
        from loop import attachments, attachment_references

        count = 21
        size = count * 1024 * 1024
        rid = uuid4().hex
        data = b"stream marker\n" + b"x" * (1024 * 1024 - len(b"stream marker\n"))
        encoded = base64.b64encode(data).decode()
        self.assertEqual(self.call("POST", self.uploads, {
            "streamBegin": rid, "name": "clipboard.txt", "bytes": size,
        })[0], 200)
        self.assertEqual(self.call("POST", self.uploads, {"streamFinish": rid})[0], 409)
        for index in range(count):
            status, receipt = self.call("POST", self.uploads, {
                "streamChunk": rid, "offset": index * len(data), "data": encoded,
            })
            self.assertEqual((status, receipt.get("received")), (200, (index + 1) * len(data)))
        self.assertEqual(self.call("POST", self.uploads, {
            "streamChunk": rid, "offset": 0, "data": encoded,
        })[1]["received"], size)
        self.assertEqual(self.call("POST", self.uploads, {"streamFinish": rid})[0], 200)
        self.assertEqual(self.call("POST", self.uploads, {"streamFinish": rid})[0], 200)
        self.assertEqual(self.call("POST", self.uploads, {"activate": rid})[0], 200)
        item = self.projects.conversation(self.ident)["attachments"][rid]
        self.assertEqual(item["storage"], attachment_references.STREAMED_COPY)
        self.assertEqual(item["bytes"], size)
        prepared = self.projects.prepare_turn(self.root / self.ident, "Read the source", attachment_ids=[rid])
        self.assertIn("clipboard.txt", prepared)
        self.assertTrue(self.read({"resource_id": rid})["text"].startswith("stream marker"))
        self.assertEqual(self.call("POST", self.uploads, {"name": "small.txt",
                                                          "data": base64.b64encode(b"small").decode()})[0], 200)
        self.assertEqual(self.call("POST", self.uploads, {"remove": rid})[0], 200)
        self.assertEqual(list(attachments.import_directory(self.ident, rid).iterdir()), [])

    def test_download_streamed_copy_with_current_conversation_access(self):
        from loop.attachment_stream import CHUNK_BYTES

        rid = uuid4().hex
        parts = [b"a" * CHUNK_BYTES, b"b" * CHUNK_BYTES, b"c"]
        original = b"".join(parts)
        expected = hashlib.sha256(original).hexdigest()
        status, receipt = self.call("POST", self.uploads, {
            "streamBegin": rid, "name": "clipboard.txt", "bytes": len(original),
        })
        self.assertEqual(status, 200, receipt)
        offset = 0
        for part in parts:
            status, receipt = self.call("POST", self.uploads, {
                "streamChunk": rid, "offset": offset, "data": base64.b64encode(part).decode("ascii"),
            })
            self.assertEqual(status, 200, receipt)
            offset += len(part)
        self.assertEqual(self.call("POST", self.uploads, {"streamFinish": rid})[0], 200)
        self.assertEqual(self.call("POST", self.uploads, {"activate": rid})[0], 200)
        status, meta = self.call("POST", self.uploads, {"download": rid})
        self.assertEqual((status, meta["streamed"], meta["bytes"], meta["hash"]),
                         (200, True, len(original), expected))
        self.assertNotIn("data", meta)

        def read_chunk(offset, uploads=self.uploads):
            return self.W.handle("GET", "/api/v2/conversations/threads" + uploads,
                                 {"download": [rid], "offset": [str(offset)]}, {}, self.sv)

        restored = bytearray()
        for part in parts:
            status, page = read_chunk(len(restored))
            self.assertEqual((status, page["hash"]), (200, expected))
            self.assertEqual(base64.b64decode(page["data"]), part)
            restored.extend(part)
            self.assertEqual(page["nextOffset"], len(restored))
        self.assertEqual(hashlib.sha256(restored).hexdigest(), expected)
        self.assertEqual(read_chunk(len(original))[0], 416)

        other = self.call("POST")[1]["id"]
        self.assertEqual(read_chunk(0, f"/{other}/attachments")[0], 404)
        self.assertEqual(self.call("POST", self.uploads, {"remove": rid})[0], 200)
        self.assertEqual(read_chunk(CHUNK_BYTES)[0], 404)
        self.assertEqual(self.call("POST", self.uploads, {"download": rid})[0], 404)

    def test_cancel_incomplete_stream_does_not_admit_late_chunks(self):
        from loop import attachments

        rid = uuid4().hex
        self.assertEqual(self.call("POST", self.uploads, {
            "streamBegin": rid, "name": "pending.txt", "bytes": 8,
        })[0], 200)
        chunk = {"streamChunk": rid, "offset": 0, "data": base64.b64encode(b"half").decode()}
        self.assertEqual(self.call("POST", self.uploads, chunk)[0], 200)
        self.assertEqual(self.call("POST", self.uploads, {"remove": rid})[0], 200)
        self.assertEqual(self.call("POST", self.uploads, chunk)[0], 409)
        self.assertEqual(list(attachments.import_directory(self.ident, rid).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
