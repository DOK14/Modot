"""Real pixel transforms through the Agent tool boundary."""

import base64
from io import BytesIO
import unittest
from tools.test_conversations import ConversationFixture
from loop import workbench as W, projects, artifacts
from loop.tools import default_registry
from loop.provider import MockProvider
from loop.session import Session
from loop.policy import Policy
from loop import loop as L


class ImageProcessingTests(ConversationFixture, unittest.TestCase):
    def test_real_crop_resize_conversion_preserves_source_and_version_chain(self):
        from PIL import Image

        _, thread = self.call("POST")
        url = "/" + thread["id"]
        output = BytesIO()
        Image.new("RGB", (12, 8), "red").save(output, "PNG")
        _, attachment = self.call(
            "POST",
            url + "/attachments",
            {
                "name": "original.png",
                "data": base64.b64encode(output.getvalue()).decode(),
            },
        )
        projects.snapshot(thread["id"])
        root = W.workspace(W.registry()["threads"][thread["id"]]["workspaceId"])["path"]
        from pathlib import Path

        root = Path(root)
        session = Session(self.root / thread["id"])
        before = projects.scope(thread["id"])["revision"]
        L.run(
            "crop and convert",
            MockProvider(
                [
                    {
                        "tool": "transform_image",
                        "args": {
                            "source_attachment_id": attachment["id"],
                            "crop": [2, 1, 10, 7],
                            "width": 4,
                            "height": 3,
                            "format": "jpeg",
                        },
                    },
                    {"text": "done"},
                ]
            ),
            default_registry(root),
            lambda _: {"ok": True},
            session=session,
            max_turns=2,
            policy=Policy("readonly", root=root),
        )
        result = self.call("GET", url + "/artifacts")[1]["artifacts"]
        self.assertEqual(len(result), 1, result)
        first = result[0]["versions"][0]
        self.assertEqual(
            (first["width"], first["height"], first["mime"]), (4, 3, "image/jpeg")
        )
        with Image.open(
            artifacts.path_for(thread["id"], result[0]["id"], first)
        ) as image:
            self.assertEqual(image.size, (4, 3))
            self.assertEqual(image.format, "JPEG")
            self.assertGreater(image.getpixel((0, 0))[0], 240)
        L.run(
            "convert again",
            MockProvider(
                [
                    {
                        "tool": "transform_image",
                        "args": {
                            "artifact_id": result[0]["id"],
                            "version_id": first["id"],
                            "format": "png",
                        },
                    },
                    {"text": "done"},
                ]
            ),
            default_registry(root),
            lambda _: {"ok": True},
            session=session,
            max_turns=2,
            policy=Policy("readonly", root=root),
        )
        versions = self.call("GET", url + "/artifacts")[1]["artifacts"][0]["versions"]
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[1]["inputResource"]["versionId"], first["id"])
        self.assertEqual(versions[1]["mime"], "image/png")
        self.assertEqual(first["inputResource"]["hash"], attachment["hash"])
        original = W.file_path({"path": attachment["path"]}, attachment["file"])
        self.assertEqual(original.read_bytes(), output.getvalue())
        self.assertEqual(projects.scope(thread["id"])["revision"], before)
        L.run(
            "derive historical version",
            MockProvider(
                [
                    {
                        "tool": "transform_image",
                        "args": {
                            "artifact_id": result[0]["id"],
                            "version_id": first["id"],
                            "width": 2,
                            "height": 2,
                            "format": "png",
                        },
                    },
                    {"text": "done"},
                ]
            ),
            default_registry(root),
            lambda _: {"ok": True},
            session=session,
            max_turns=2,
            policy=Policy("readonly", root=root),
        )
        forked = self.call("GET", url + "/artifacts")[1]["artifacts"]
        self.assertEqual(len(forked), 2)
        self.assertEqual(len(forked[0]["versions"]), 2)
        self.assertEqual(
            forked[1]["versions"][0]["inputResource"]["versionId"], first["id"]
        )

    def test_invalid_limits_corruption_cancellation_and_revocation_publish_nothing(
        self,
    ):
        from PIL import Image
        from pathlib import Path
        from loop.tools import set_call, reset_call, set_stop

        _, thread = self.call("POST")
        url = "/" + thread["id"]
        data = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(data, "PNG")
        _, attachment = self.call(
            "POST",
            url + "/attachments",
            {"name": "image.png", "data": base64.b64encode(data.getvalue()).decode()},
        )
        projects.snapshot(thread["id"])
        root = Path(
            W.workspace(W.registry()["threads"][thread["id"]]["workspaceId"])["path"]
        )
        tool = default_registry(root).get("transform_image")
        token = set_call(
            {
                "sessionId": thread["id"],
                "runId": "fixture-run",
                "actionId": "fixture-action",
                "tool": "transform_image",
            }
        )
        try:
            for params in (
                {"width": 9000, "height": 9000},
                {"crop": [-1, 0, 8, 8]},
                {"format": "generate"},
            ):
                self.assertFalse(
                    tool(dict(source_attachment_id=attachment["id"], **params))["ok"]
                )
            previous = set_stop(lambda: True)
            try:
                self.assertEqual(
                    tool({"source_attachment_id": attachment["id"]})["code"],
                    "cancelled",
                )
            finally:
                set_stop(previous)
            path = W.file_path({"path": attachment["path"]}, attachment["file"])
            path.write_bytes(b"corrupted")
            self.assertFalse(tool({"source_attachment_id": attachment["id"]})["ok"])
            self.call("POST", url + "/attachments", {"remove": attachment["id"]})
            self.assertFalse(tool({"source_attachment_id": attachment["id"]})["ok"])
            self.assertEqual(self.call("GET", url + "/artifacts")[1]["artifacts"], [])
        finally:
            reset_call(token)

    def test_cancel_or_revoke_while_publication_lock_is_busy_creates_no_version(self):
        import threading
        import time
        from pathlib import Path
        from concurrent.futures import ThreadPoolExecutor
        from PIL import Image
        from loop.filelock import FileLock
        from loop.tools import set_call, reset_call, set_stop

        for mode in ("cancel", "revoke"):
            _, thread = self.call("POST")
            url = "/" + thread["id"]
            data = BytesIO()
            Image.new("RGB", (8, 8), "green").save(data, "PNG")
            _, attachment = self.call(
                "POST",
                url + "/attachments",
                {
                    "name": "image.png",
                    "data": base64.b64encode(data.getvalue()).decode(),
                },
            )
            projects.snapshot(thread["id"])
            root = Path(
                W.workspace(W.registry()["threads"][thread["id"]]["workspaceId"])[
                    "path"
                ]
            )
            tool = default_registry(root).get("transform_image")
            cancel = threading.Event()

            def invoke():
                token = set_call(
                    {
                        "sessionId": thread["id"],
                        "runId": thread["id"],
                        "actionId": mode,
                        "tool": "transform_image",
                    }
                )
                previous = set_stop(cancel.is_set)
                try:
                    return tool({"source_attachment_id": attachment["id"]})
                finally:
                    set_stop(previous)
                    reset_call(token)

            from unittest.mock import patch
            publishing = threading.Event()
            publish = artifacts.publish
            def observed_publish(*args, **kwargs):
                publishing.set()
                return publish(*args, **kwargs)
            with patch.object(artifacts,'publish',side_effect=observed_publish), ThreadPoolExecutor(1) as executor:
                with FileLock(W.home() / ("artifact-" + thread["id"] + ".lock")):
                    result = executor.submit(invoke)
                    self.assertTrue(publishing.wait(30), 'parser must reach publication before testing lock cancellation')
                    self.assertFalse(result.done())
                    if mode == "cancel":
                        cancel.set()
                    else:
                        self.call(
                            "POST", url + "/attachments", {"remove": attachment["id"]}
                        )
                self.assertFalse(result.result(timeout=5)["ok"])
            self.assertEqual(self.call("GET", url + "/artifacts")[1]["artifacts"], [])


if __name__ == "__main__":
    unittest.main()
