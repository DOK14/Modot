"""Immutable artifact delivery through conversation API."""

import base64
from pathlib import Path
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import workbench as W


class ArtifactTests(ConversationFixture, unittest.TestCase):
    def test_generated_video_is_retained_and_read_by_fixed_version(self):
        from loop import artifacts

        _, thread = self.call("POST")
        _, other = self.call("POST")
        ident = thread["id"]
        source = Path(__file__).with_name("fixtures") / "video-attachments" / "blue-red.mp4"
        data = source.read_bytes()
        published = artifacts.publish(
            ident, {"title": "生成的视频"}, {"actor": "agent", "operationId": "video-op"},
            prepared_video=source,
        )
        aid, version = published["id"], published["version"]
        url = f"/api/v2/conversations/threads/{ident}/artifacts/{aid}/versions/{version['id']}"
        saved = artifacts.read_version(ident, aid, version["id"], download=True)
        self.assertEqual(saved["version"]["hash"], W.digest(data))
        self.assertEqual(saved["version"]["mime"], "video/mp4")
        self.assertEqual(saved["fileName"], "生成的视频.mp4")
        self.assertNotIn("data", saved)
        self.assertEqual(saved["version"]["source"]["operationId"], "video-op")

        chunks = []
        offset = 0
        with patch.object(artifacts, "VIDEO_CHUNK_BYTES", len(data) // 3):
            while offset is not None:
                code, part = W.handle("GET", url, {"mediaOffset": [str(offset)]}, {}, self.sv)
                self.assertEqual(code, 200, part)
                self.assertEqual(part["byteOffset"], offset)
                chunks.append(base64.b64decode(part["data"]))
                offset = part["nextByteOffset"]
        self.assertGreater(len(chunks), 1)
        self.assertEqual(b"".join(chunks), data)
        self.assertEqual(W.handle("GET", url, {"mediaOffset": ["-1"]}, {}, self.sv)[0], 400)
        wrong_thread = url.replace(f"/{ident}/", f"/{other['id']}/")
        self.assertEqual(W.handle("GET", wrong_thread, {"mediaOffset": ["0"]}, {}, self.sv)[0], 404)
        target = artifacts.path_for(ident, aid, version)
        target.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        self.assertEqual(W.handle("GET", url, {"mediaOffset": ["0"]}, {}, self.sv)[0], 409)
        target.write_bytes(data)
        self.assertEqual(self.call("POST", f"/{ident}/artifacts/{aid}/permission", {"permission": "none"})[0], 200)
        self.assertEqual(W.handle("GET", url, {"mediaOffset": ["0"]}, {}, self.sv)[0], 403)

    def test_versions_preserve_original_and_require_matching_head(self):
        _, t = self.call("POST")
        url = "/" + t["id"] + "/artifacts"
        code, first = self.call(
            "POST",
            url,
            {
                "title": "方案",
                "format": "markdown",
                "text": "# First\ncontent",
                "_request_id": "human-publish-1",
            },
        )
        self.assertEqual(code, 200, first)
        code, second = self.call(
            "POST",
            url,
            {
                "artifactId": first["id"],
                "expectedVersion": first["version"]["id"],
                "title": "方案",
                "format": "markdown",
                "text": "# Second\nchanged",
                "_request_id": "human-publish-2",
            },
        )
        self.assertEqual(code, 200, second)
        self.assertNotEqual(first["version"]["id"], second["version"]["id"])
        self.assertEqual(
            self.call(
                "POST",
                url,
                {
                    "artifactId": first["id"],
                    "expectedVersion": first["version"]["id"],
                    "text": "stale",
                },
            )[0],
            409,
        )
        from loop import artifacts

        old = artifacts.read_version(t["id"], first["id"], first["version"]["id"])
        self.assertEqual(old["text"], "# First\ncontent")
        self.assertEqual(old["version"]["source"]["actor"], "user")
        self.assertEqual(old["version"]["source"]["actionId"], "human-publish-1")
        _, other = self.call("POST")
        with self.assertRaises(W.Problem):
            artifacts.read_version(other["id"], first["id"], first["version"]["id"])

    def test_model_output_is_confined_and_bound_to_actual_action(self):
        import json
        from pathlib import Path
        from loop import loop as L
        from loop.provider import MockProvider
        from loop.session import Session
        from loop.policy import Policy
        from loop.tools import default_registry, current_call

        _, t = self.call("POST")
        record = W.registry()["threads"][t["id"]]
        root = Path(W.workspace(record["workspaceId"])["path"])
        session = Session(self.root / t["id"])
        reg = default_registry(root)
        provider = MockProvider(
            [
                {
                    "tool": "publish_artifact",
                    "args": {
                        "title": "Report",
                        "text": "Versioned answer",
                        "format": "markdown",
                    },
                },
                {"text": "Done"},
            ]
        )
        policy = Policy("readonly", root=root)
        L.run(
            "Create a report",
            provider,
            reg,
            lambda actions: {"ok": True},
            max_turns=2,
            session=session,
            policy=policy,
        )
        items = W.registry()["threads"][t["id"]]["artifacts"]
        version = next(iter(items.values()))["versions"][0]
        self.assertEqual(version["state"], "ready")
        self.assertEqual(version["source"]["actor"], "agent")
        events = [
            json.loads(line)
            for line in session.events_path.read_text(encoding="utf-8").splitlines()
        ]
        action = next(
            e
            for e in events
            if e["act"] == "action" and e["action_id"] == version["source"]["actionId"]
        )
        self.assertEqual(action["run_id"], version["source"]["runId"])
        self.assertIsNone(current_call())
        self.assertFalse(
            policy.check("write_file", {"path": "user.py"}, kind="write")[0]
        )
        self.assertFalse(
            policy.check(
                "publish_artifact", {"path": str(self.root / "outside")}, kind="output"
            )[0]
        )

    def test_revocation_missing_and_changed_files_are_not_delivered(self):
        from loop import artifacts

        _, t = self.call("POST")
        url = "/" + t["id"] + "/artifacts"
        _, value = self.call("POST", url, {"title": "Output", "text": "original"})
        aid = value["id"]
        version = value["version"]
        self.assertEqual(
            self.call("POST", url + "/" + aid + "/permission", {"permission": "none"})[
                0
            ],
            200,
        )
        with self.assertRaises(W.Problem):
            artifacts.read_version(t["id"], aid, version["id"])
        self.call(
            "POST",
            url + "/" + aid + "/permission",
            {"permission": "read", "confirm": True},
        )
        path = artifacts.path_for(t["id"], aid, version)
        path.write_bytes(b"modified")
        with self.assertRaises(W.Problem):
            artifacts.read_version(t["id"], aid, version["id"])
        path.unlink()
        self.assertEqual(
            self.call("GET", url)[1]["artifacts"][0]["versions"][0]["state"], "missing"
        )

    def test_comparison_bounds_long_and_control_character_text(self):
        _, thread = self.call("POST")
        url = "/" + thread["id"] + "/artifacts"
        _, first = self.call("POST", url, {"text": "a\x1cb\n" * 10000})
        _, second = self.call(
            "POST",
            url,
            {
                "artifactId": first["id"],
                "expectedVersion": first["version"]["id"],
                "text": "c\x1cd\n" * 10000,
            },
        )
        code, result = self.call(
            "POST",
            url + "/" + first["id"] + "/compare",
            {"left": first["version"]["id"], "right": second["version"]["id"]},
        )
        self.assertEqual(code, 200, result)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["diff"]), 100000)
        self.assertLessEqual(len(result["left"]["text"]), 8000)


if __name__ == "__main__":
    unittest.main()
