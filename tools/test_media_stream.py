"""RFC 7233 Range streaming, opaque single-file media tickets, security boundaries, and HTTP loopback tests."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import artifacts, media_stream, permissions, project_workroom as R, projects, workbench as W
from tools.test_conversations import ConversationFixture


def _load_server_module():
    spec = importlib.util.spec_from_file_location("media_stream_test_server", ROOT / "bin" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_windows_junction(link_path: Path, target_dir: Path) -> bool:
    if os.name != "nt":
        return False
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
        capture_output=True,
        creationflags=0x08000000,
    )
    return res.returncode == 0 and link_path.exists()


def _remove_windows_junction(link_path: Path) -> None:
    if os.name != "nt":
        return
    try:
        if link_path.exists() or os.path.isjunction(link_path):
            subprocess.run(
                ["cmd", "/c", "rmdir", str(link_path)],
                capture_output=True,
                creationflags=0x08000000,
            )
    except OSError:
        pass


class ParseByteRangeTests(unittest.TestCase):
    def test_no_range_and_invalid_syntax_fall_back_to_200(self):
        for header in (None, "", "   ", "items=0-5", "bytes=", "bytes=,", "bytes=-", "bytes=abc-def", "bytes=10-5", "bytes=1-2-3"):
            with self.subTest(header=header):
                res = media_stream.parse_byte_range(header, 1000)
                self.assertEqual((res.status, res.start, res.end, res.length, res.content_range), (200, 0, 999, 1000, None))

    def test_prefix_middle_clamped_open_and_suffix_ranges(self):
        r = media_stream.parse_byte_range("bytes=0-99", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 0, 99, 100, "bytes 0-99/1000"))

        r = media_stream.parse_byte_range("BYTES=250-500", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 250, 500, 251, "bytes 250-500/1000"))

        # End beyond total_size is clamped to total_size - 1.
        r = media_stream.parse_byte_range("bytes=900-9999", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 900, 999, 100, "bytes 900-999/1000"))

        # Open-ended range.
        r = media_stream.parse_byte_range("bytes=750-", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 750, 999, 250, "bytes 750-999/1000"))

        # Suffix range (MP4 moov-at-end fast metadata seek).
        r = media_stream.parse_byte_range("bytes=-128", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 872, 999, 128, "bytes 872-999/1000"))

        # Suffix larger than file returns entire file as 206.
        r = media_stream.parse_byte_range("bytes=-5000", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 0, 999, 1000, "bytes 0-999/1000"))

    def test_unsatisfiable_ranges_return_416(self):
        for header in ("bytes=1000-", "bytes=1000-1005", "bytes=9999-10000", "bytes=-0"):
            with self.subTest(header=header):
                r = media_stream.parse_byte_range(header, 1000)
                self.assertEqual((r.status, r.length, r.content_range), (416, 0, "bytes */1000"))

    def test_multi_range_safely_takes_first_satisfiable_or_416(self):
        r = media_stream.parse_byte_range("bytes=0-10, 20-30", 1000)
        self.assertEqual((r.status, r.start, r.end, r.length, r.content_range), (206, 0, 10, 11, "bytes 0-10/1000"))

        r2 = media_stream.parse_byte_range("bytes=5000-6000, 20-30", 1000)
        self.assertEqual((r2.status, r2.start, r2.end, r2.length, r2.content_range), (206, 20, 30, 11, "bytes 20-30/1000"))

        r3 = media_stream.parse_byte_range("bytes=5000-6000, 7000-8000", 1000)
        self.assertEqual((r3.status, r3.length, r3.content_range), (416, 0, "bytes */1000"))

    def test_zero_byte_file_handling(self):
        r_full = media_stream.parse_byte_range(None, 0)
        self.assertEqual((r_full.status, r_full.length, r_full.content_range), (200, 0, None))
        for header in ("bytes=0-", "bytes=0-0", "bytes=-10"):
            with self.subTest(header=header):
                r = media_stream.parse_byte_range(header, 0)
                self.assertEqual((r.status, r.length, r.content_range), (416, 0, "bytes */0"))


class TicketStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="modot-media-store-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_supported_video_mimes_and_non_video_rejection(self):
        store = media_stream.TicketStore(max_tickets=16, ttl_sec=1800)
        expected = {
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".webm": "video/webm",
            ".mov": "video/quicktime",
            ".ogv": "video/ogg",
            ".mkv": "video/x-matroska",
        }
        for ext, mime in expected.items():
            f = self.base / f"clip{ext}"
            f.write_bytes(b"\x00\x00\x00\x18ftypmp42" + ext.encode("ascii"))
            res = store.issue(f, conversation_id="conv-1", kind="linked-file")
            self.assertTrue(res["ok"])
            self.assertEqual(res["mime"], mime)
            self.assertEqual(res["fileName"], f.name)
            self.assertEqual(res["sizeBytes"], f.stat().st_size)
            self.assertEqual(res["expiresInSec"], 1800)
            self.assertRegex(res["ticket"], r"^[A-Za-z0-9_-]{32,128}$")
            self.assertEqual(res["streamPath"], "/api/v2/media/stream/" + res["ticket"])

        for bad_ext in (".txt", ".py", ".png", ".html", ".json"):
            bad = self.base / f"notvideo{bad_ext}"
            bad.write_bytes(b"plain-data")
            with self.assertRaises(W.Problem) as caught:
                store.issue(bad, conversation_id="conv-1", kind="linked-file")
            self.assertEqual(caught.exception.status, 415)

    def test_lru_cap_sliding_ttl_and_conversation_revocation(self):
        video = self.base / "demo.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42data")
        clock = [1000.0]

        with patch.object(media_stream.time, "time", side_effect=lambda: clock[0]):
            store = media_stream.TicketStore(max_tickets=3, ttl_sec=1800)
            t1 = store.issue(video, conversation_id="c1", kind="linked-file")["ticket"]
            t2 = store.issue(video, conversation_id="c1", kind="linked-file")["ticket"]
            t3 = store.issue(video, conversation_id="c2", kind="linked-file")["ticket"]

            # Touch t1 to promote it to MRU and slide its expiry forward.
            clock[0] = 2000.0
            rec1 = store.get(t1, touch=True)
            self.assertIsNotNone(rec1)
            self.assertEqual(rec1.expires_at, 3800.0)

            # Issuing t4 must evict t2 (LRU), keeping t1, t3, t4.
            t4 = store.issue(video, conversation_id="c2", kind="linked-file")["ticket"]
            self.assertIsNone(store.get(t2))
            self.assertIsNotNone(store.get(t1, touch=False))
            self.assertIsNotNone(store.get(t3, touch=False))
            self.assertIsNotNone(store.get(t4, touch=False))

            # Advance past t3/t4 original expiry (1000+1800=2800 for t3, 2000+1800=3800 for t1/t4).
            clock[0] = 2900.0
            self.assertIsNone(store.get(t3))
            self.assertIsNotNone(store.get(t1, touch=False))

            # Revoking conversation c1 removes t1 only.
            removed = store.revoke_conversation("c1")
            self.assertEqual(removed, 1)
            self.assertIsNone(store.get(t1))
            self.assertIsNotNone(store.get(t4, touch=False))

    def test_concurrent_ticket_store_operations_respect_lru_cap(self):
        video = self.base / "concurrent.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42conc")
        store = media_stream.TicketStore(max_tickets=32, ttl_sec=1800)
        errors: list[BaseException] = []

        def worker(idx: int):
            try:
                cid = f"conv-{idx % 4}"
                for _ in range(30):
                    issued = store.issue(video, conversation_id=cid, kind="linked-file")
                    store.get(issued["ticket"], touch=True)
                if idx % 2 == 0:
                    store.revoke_conversation(cid)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertLessEqual(store.count(), 32)

    def test_posix_and_darwin_compatibility_guards(self):
        import errno as _errno

        video = self.base / "posix-check.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42posix")

        # When os.path.isjunction is absent (e.g. non-Windows or older Python), regular file still passes.
        with patch.object(media_stream.os.path, "isjunction", None, create=True):
            self.assertFalse(media_stream._is_link_or_junction(video))

        # On macOS (darwin), SIP root compat symlinks (/var, /tmp, /etc -> /private/*) are tolerated
        # strictly as ancestors, while any user symlink or targeting /var itself is still rejected.
        def fake_is_link(p):
            s = Path(p).as_posix()
            return s in {"/var", "/var/folders/xx/user-link"}

        def fake_realpath(s):
            return "/private/var" if s == "/var" else s

        with (
            patch.object(media_stream.sys, "platform", "darwin"),
            patch.object(media_stream, "_is_link_or_junction", side_effect=fake_is_link),
            patch.object(media_stream.os.path, "realpath", side_effect=fake_realpath),
        ):
            self.assertFalse(media_stream.has_link_or_junction(Path("/var/folders/xx/demo.mp4")))
            self.assertTrue(media_stream.has_link_or_junction(Path("/var/folders/xx/user-link/demo.mp4")))
            self.assertTrue(media_stream.has_link_or_junction(Path("/var")))

        self.assertTrue(media_stream._is_client_disconnect(OSError(_errno.EPIPE, "broken pipe")))


class LoopbackMediaStreamTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        media_stream.clear_all()
        self.addCleanup(media_stream.clear_all)

        self.server_mod = _load_server_module()
        self.token = "test-harness-secret-token-for-media-suite"
        self.patches = [
            patch.object(self.server_mod, "TOKEN", self.token),
            patch.object(self.server_mod, "ROOT", self.root),
            patch.object(self.server_mod, "RUNS", self.root / "runs"),
            patch.dict(sys.modules, {self.server_mod.__name__: self.server_mod}),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

        self.httpd = self.server_mod.WorkbenchHTTPServer(("127.0.0.1", 0), self.server_mod.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def _http(self, method: str, path: str, *, body=None, headers: dict[str, str] | None = None, auth: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            hdrs = dict(headers or {})
            if auth:
                hdrs.setdefault("X-Harness-Token", self.token)
                hdrs.setdefault("X-Harness-Client-Version", "2")
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def _http_json(self, method: str, path: str, *, body=None, auth: bool = True):
        status, headers, data = self._http(method, path, body=body, auth=auth)
        return status, json.loads(data.decode("utf-8")) if data else {}

    def _create_thread_with_project(self):
        code = self.root / "project-media"
        code.mkdir(exist_ok=True)
        status, owner = self._http_json("POST", "/api/v2/projects", body={"name": "media-proj"})
        self.assertEqual(status, 200, owner)
        status, resource = self._http_json(
            "POST",
            f"/api/v2/projects/{owner['id']}/resources",
            body={"path": str(code), "kind": "code"},
        )
        self.assertEqual(status, 200, resource)
        status, perm = self._http_json(
            "POST",
            f"/api/v2/projects/{owner['id']}/resources/{resource['id']}/permission",
            body={"permission": "read", "confirm": True},
        )
        self.assertEqual(status, 200, perm)
        status, thread = self._http_json("POST", "/api/v2/conversations/threads", body={"title": "video-test"})
        self.assertEqual(status, 200, thread)
        status, scope = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/scope",
            body={"projectId": owner["id"], "resourceIds": [resource["id"]]},
        )
        self.assertEqual(status, 200, scope)
        return code, owner, resource, thread

    def test_loopback_http_get_head_200_206_416_and_zero_byte_video(self):
        code, _, resource, thread = self._create_thread_with_project()
        video = code / "sample.mp4"
        # Build deterministic patterned payload (~150 KiB) with distinct header and moov tail.
        raw = b"\x00\x00\x00\x18ftypmp42" + bytes((i * 31 + 7) & 0xFF for i in range(150_000)) + b"moov-tail-marker"
        video.write_bytes(raw)

        # Issue ticket via HTTP API.
        status, ticket_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "sample.mp4"},
        )
        self.assertEqual(status, 200, ticket_res)
        self.assertTrue(ticket_res["ok"])
        self.assertEqual(ticket_res["mime"], "video/mp4")
        self.assertEqual(ticket_res["sizeBytes"], len(raw))
        self.assertEqual(ticket_res["fileName"], "sample.mp4")
        self.assertEqual(ticket_res["expiresInSec"], 1800)
        self.assertNotIn(self.token, ticket_res["streamUrl"])
        self.assertEqual(
            ticket_res["streamUrl"],
            f"http://127.0.0.1:{self.port}{ticket_res['streamPath']}",
        )
        self.assertRegex(
            ticket_res["streamUrl"],
            r"^http://127\.0\.0\.1:\d+/api/v2/media/stream/[A-Za-z0-9_-]{32,128}$",
        )
        stream_path = ticket_res["streamPath"]

        # Full GET WITHOUT X-Harness-Token (<video src> cannot send custom headers).
        status, hdrs, body = self._http("GET", stream_path, auth=False)
        self.assertEqual(status, 200)
        self.assertEqual(body, raw)
        lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs["content-type"], "video/mp4")
        self.assertEqual(lower_hdrs["accept-ranges"], "bytes")
        self.assertEqual(lower_hdrs["content-length"], str(len(raw)))
        self.assertEqual(lower_hdrs["cache-control"], "no-store, private")
        self.assertEqual(lower_hdrs["x-content-type-options"], "nosniff")

        # HEAD full (no body bytes returned).
        status, hdrs, body = self._http("HEAD", stream_path, auth=False)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs["content-length"], str(len(raw)))
        self.assertEqual(lower_hdrs["accept-ranges"], "bytes")

        # HEAD with Range.
        status, hdrs, body = self._http("HEAD", stream_path, headers={"Range": "bytes=0-1023"}, auth=False)
        self.assertEqual(status, 206)
        self.assertEqual(body, b"")
        lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs["content-length"], "1024")
        self.assertEqual(lower_hdrs["content-range"], f"bytes 0-1023/{len(raw)}")

        # Suffix Range (moov at tail).
        status, hdrs, body = self._http("GET", stream_path, headers={"Range": "bytes=-16"}, auth=False)
        self.assertEqual(status, 206)
        self.assertEqual(body, b"moov-tail-marker")
        lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs["content-range"], f"bytes {len(raw) - 16}-{len(raw) - 1}/{len(raw)}")

        # Open-ended Range.
        status, hdrs, body = self._http("GET", stream_path, headers={"Range": f"bytes={len(raw) - 32}-"}, auth=False)
        self.assertEqual(status, 206)
        self.assertEqual(body, raw[-32:])

        # Reassemble entire file across consecutive 206 slices and verify bit-for-bit equality.
        assembled = bytearray()
        step = 37_000
        for pos in range(0, len(raw), step):
            end = min(pos + step - 1, len(raw) - 1)
            st, rh, chunk = self._http("GET", stream_path, headers={"Range": f"bytes={pos}-{end}"}, auth=False)
            self.assertEqual(st, 206)
            self.assertEqual({k.lower(): v for k, v in rh.items()}["content-range"], f"bytes {pos}-{end}/{len(raw)}")
            assembled.extend(chunk)
        self.assertEqual(bytes(assembled), raw)

        # Out-of-bounds Range -> 416.
        status, hdrs, body = self._http("GET", stream_path, headers={"Range": f"bytes={len(raw)}-"}, auth=False)
        self.assertEqual(status, 416)
        self.assertEqual(body, b"")
        self.assertEqual({k.lower(): v for k, v in hdrs.items()}["content-range"], f"bytes */{len(raw)}")

        # Zero-byte .mp4 file.
        empty_vid = code / "empty.mp4"
        empty_vid.write_bytes(b"")
        st, empty_t = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "empty.mp4"},
        )
        self.assertEqual(st, 200, empty_t)
        self.assertEqual(empty_t["sizeBytes"], 0)
        st, hdrs, body = self._http("GET", empty_t["streamPath"], auth=False)
        self.assertEqual((st, body), (200, b""))
        self.assertEqual({k.lower(): v for k, v in hdrs.items()}["content-length"], "0")
        st, hdrs, body = self._http("GET", empty_t["streamPath"], headers={"Range": "bytes=0-0"}, auth=False)
        self.assertEqual(st, 416)
        self.assertEqual({k.lower(): v for k, v in hdrs.items()}["content-range"], "bytes */0")

    def test_invalid_expired_and_non_matching_stream_routes(self):
        # Valid regex format but unknown ticket -> 404 (never falls through).
        fake_path = "/api/v2/media/stream/" + ("A" * 43)
        st, _, _ = self._http("GET", fake_path, auth=False)
        self.assertEqual(st, 404)
        st, _, body = self._http("HEAD", fake_path, auth=False)
        self.assertEqual((st, body), (404, b""))

        # Short / malformed / traversal paths under /api/v2/media/stream/ MUST hit auth gate (401).
        for bad_path in (
            "/api/v2/media/stream/short",
            "/api/v2/media/stream/" + ("A" * 43) + "/extra",
            "/api/v2/media/stream/../health",
            "/api/health?full=1",
        ):
            with self.subTest(bad_path=bad_path):
                st, _, _ = self._http("GET", bad_path, auth=False)
                self.assertEqual(st, 401)
                st_h, _, body_h = self._http("HEAD", bad_path, auth=False)
                self.assertEqual((st_h, body_h), (401, b""))

        # Expired ticket -> 404.
        code, _, _, thread = self._create_thread_with_project()
        video = code / "expire.webm"
        video.write_bytes(b"\x1a\x45\xdf\xa3webmdata")
        st, ticket_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "expire.webm"},
        )
        self.assertEqual(st, 200, ticket_res)
        rec = media_stream.get_ticket(ticket_res["ticket"], touch=False)
        self.assertIsNotNone(rec)
        rec.expires_at = time.time() - 5
        st, _, _ = self._http("GET", ticket_res["streamPath"], auth=False)
        self.assertEqual(st, 404)
        st, _, body = self._http("HEAD", ticket_res["streamPath"], auth=False)
        self.assertEqual((st, body), (404, b""))

    def test_archive_and_delete_revoke_conversation_tickets(self):
        code, _, _, thread = self._create_thread_with_project()
        video = code / "clip.mov"
        video.write_bytes(b"\x00\x00\x00\x14ftypqt  movbytes")
        st, ticket_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "clip.mov"},
        )
        self.assertEqual(st, 200, ticket_res)
        self.assertEqual(self._http("GET", ticket_res["streamPath"], auth=False)[0], 200)

        # Archiving conversation revokes active tickets immediately.
        st, arch = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/archive",
            body={"archived": True},
        )
        self.assertEqual(st, 200, arch)
        self.assertEqual(self._http("GET", ticket_res["streamPath"], auth=False)[0], 404)

        # Even if a ticket exists before deletion, deleting the archived conversation revokes it.
        extra_ticket = media_stream.issue_ticket(video, conversation_id=thread["id"], kind="linked-file")
        self.assertEqual(self._http("GET", extra_ticket["streamPath"], auth=False)[0], 200)
        st, deleted = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/delete",
            body={"confirm": True},
        )
        self.assertEqual(st, 200, deleted)
        self.assertEqual(self._http("GET", extra_ticket["streamPath"], auth=False)[0], 404)

    def test_linked_file_authorization_403_local_grants_and_junction_symlink_guards(self):
        code, owner, resource, thread = self._create_thread_with_project()
        # Ensure ask mode (default).
        permissions.change_preset(
            {"mode": "ask", "confirm": True, "expectedRevision": permissions.profile(thread["id"])["revision"]},
            thread["id"],
        )

        # Outside directory & unauthorized video -> strictly 403.
        outside_dir = self.root / "outside-videos"
        outside_dir.mkdir()
        outside_video = outside_dir / "secret.mp4"
        outside_video.write_bytes(b"\x00\x00\x00\x18ftypmp42outside")
        other_outside = outside_dir / "other.mp4"
        other_outside.write_bytes(b"\x00\x00\x00\x18ftypmp42other")

        st, err = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": str(outside_video)},
        )
        self.assertEqual(st, 403, err)

        # Path traversal & .git metadata -> 403.
        for bad in ("../outside-videos/secret.mp4", ".git/config.mp4"):
            st, err = self._http_json(
                "POST",
                "/api/v2/workroom/linked-file/video-ticket",
                body={"conversationId": thread["id"], "path": bad},
            )
            self.assertEqual(st, 403, (bad, err))

        # Authorize outside_video for "once" -> ticket succeeds for outside_video, fails 403 for other_outside.
        st, auth_once = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/authorize",
            body={"conversationId": thread["id"], "path": str(outside_video), "scope": "once"},
        )
        self.assertEqual(st, 200, auth_once)
        st, local_ticket = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={
                "conversationId": thread["id"],
                "path": auth_once["path"],
                "resourceId": auth_once["resourceId"],
                "scopeRevision": auth_once["scopeRevision"],
                "absolutePath": auth_once["absolutePath"],
            },
        )
        self.assertEqual(st, 200, local_ticket)
        self.assertEqual(self._http("GET", local_ticket["streamPath"], auth=False)[2], outside_video.read_bytes())

        # Reusing once receipt for another file -> 403.
        st, bad_reuse = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={
                "conversationId": thread["id"],
                "path": str(other_outside),
                "resourceId": "local",
                "scopeRevision": auth_once["scopeRevision"],
                "absolutePath": str(other_outside),
            },
        )
        self.assertEqual(st, 403, bad_reuse)

        # Session-level authorization allows other regular video in same authorized dir, but still blocks junctions!
        st, auth_sess = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/authorize",
            body={"conversationId": thread["id"], "path": str(other_outside), "scope": "session"},
        )
        self.assertEqual(st, 200, auth_sess)
        st, sess_ticket = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={
                "conversationId": thread["id"],
                "path": str(other_outside),
                "resourceId": "local",
                "scopeRevision": "local",
                "absolutePath": str(other_outside),
            },
        )
        self.assertEqual(st, 200, sess_ticket)
        self.assertEqual(self._http("GET", sess_ticket["streamPath"], auth=False)[2], other_outside.read_bytes())

        if os.name == "nt":
            local_junc = outside_dir / "local-junc"
            self.addCleanup(_remove_windows_junction, local_junc)
            self.assertTrue(_make_windows_junction(local_junc, code))
            (code / "via-junc.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42vj")
            st, lj_err = self._http_json(
                "POST",
                "/api/v2/workroom/linked-file/video-ticket",
                body={"conversationId": thread["id"], "path": str(local_junc / "via-junc.mp4")},
            )
            self.assertEqual(st, 403, lj_err)

        # Verify GET /linked-file returns accurate video MIME for all 6 extensions.
        for ext, want_mime in (
            (".mp4", "video/mp4"),
            (".m4v", "video/mp4"),
            (".webm", "video/webm"),
            (".mov", "video/quicktime"),
            (".ogv", "video/ogg"),
            (".mkv", "video/x-matroska"),
        ):
            vf = code / f"check{ext}"
            vf.write_bytes(b"\x00\x00\x00\x18ftypmp42" + ext.encode("ascii"))
            st, lf = self._http_json(
                "GET",
                f"/api/v2/workroom/linked-file?conversationId={thread['id']}&path={vf.name}",
            )
            self.assertEqual(st, 200, lf)
            self.assertEqual((lf["mode"], lf["mimeType"]), ("binary", want_mime))

        # Non-video inside project -> 415.
        (code / "notes.txt").write_text("hello", encoding="utf-8")
        st, non_vid = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "notes.txt"},
        )
        self.assertEqual(st, 415, non_vid)

        # Windows NTFS Directory Junction tests (both pointing outside AND inside workspace!).
        if os.name == "nt":
            inside_real = code / "real-sub"
            inside_real.mkdir()
            (inside_real / "inner.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42inner")

            junc_out = code / "junc-out"
            junc_in = code / "junc-in"
            self.addCleanup(_remove_windows_junction, junc_out)
            self.addCleanup(_remove_windows_junction, junc_in)
            self.assertTrue(_make_windows_junction(junc_out, outside_dir), "mklink /J outside failed")
            self.assertTrue(_make_windows_junction(junc_in, inside_real), "mklink /J inside failed")

            for jpath in ("junc-out/secret.mp4", str(junc_out / "secret.mp4"), "junc-in/inner.mp4", str(junc_in / "inner.mp4")):
                with self.subTest(junction_path=jpath):
                    st, jerr = self._http_json(
                        "POST",
                        "/api/v2/workroom/linked-file/video-ticket",
                        body={"conversationId": thread["id"], "path": jpath},
                    )
                    self.assertEqual(st, 403, (jpath, jerr))

        # Symlink test (real symlink if OS permits, plus direct unit test of _is_link_or_junction guard at stream time).
        real_in_ws = code / "direct.mp4"
        real_in_ws.write_bytes(b"\x00\x00\x00\x18ftypmp42direct")
        sym = code / "sym.mp4"
        created_symlink = False
        try:
            os.symlink(real_in_ws, sym)
            created_symlink = True
        except OSError:
            created_symlink = False
        if created_symlink:
            st, serr = self._http_json(
                "POST",
                "/api/v2/workroom/linked-file/video-ticket",
                body={"conversationId": thread["id"], "path": "sym.mp4"},
            )
            self.assertEqual(st, 403, serr)

        # Post-issuance symlink/junction detection at stream time (TOCTOU defense).
        st, ok_t = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "direct.mp4"},
        )
        self.assertEqual(st, 200, ok_t)
        with patch.object(media_stream, "_is_link_or_junction", return_value=True):
            st_stream, _, _ = self._http("GET", ok_t["streamPath"], auth=False)
            self.assertEqual(st_stream, 403)
        # Ticket must also have been revoked after symlink/junction detection.
        self.assertIsNone(media_stream.get_ticket(ok_t["ticket"], touch=False))

        # Revoking project resource permission blocks new tickets with 403.
        self._http_json(
            "POST",
            f"/api/v2/projects/{owner['id']}/resources/{resource['id']}/permission",
            body={"permission": "none"},
        )
        st, denied = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "direct.mp4", "resourceId": resource["id"]},
        )
        self.assertEqual(st, 403, denied)

    def test_artifact_video_ticket_streaming_permissions_and_backwards_compat(self):
        _, _, _, thread = self._create_thread_with_project()
        st, other = self._http_json("POST", "/api/v2/conversations/threads", body={"title": "other"})
        self.assertEqual(st, 200, other)

        source = ROOT / "tools" / "fixtures" / "video-attachments" / "blue-red.mp4"
        raw = source.read_bytes()
        published = artifacts.publish(
            thread["id"],
            {"title": "演示视频"},
            {"actor": "agent", "operationId": "op-video-1"},
            prepared_video=source,
        )
        aid = published["id"]
        vid = published["version"]["id"]
        ticket_route = f"/api/v2/conversations/threads/{thread['id']}/artifacts/{aid}/versions/{vid}/video-ticket"

        st, t_res = self._http_json("POST", ticket_route, body={})
        self.assertEqual(st, 200, t_res)
        self.assertTrue(t_res["ok"])
        self.assertEqual(t_res["mime"], "video/mp4")
        self.assertEqual(t_res["sizeBytes"], len(raw))
        self.assertEqual(t_res["fileName"], "演示视频.mp4")
        self.assertEqual(t_res["expiresInSec"], 1800)
        self.assertEqual(t_res["streamUrl"], f"http://127.0.0.1:{self.port}{t_res['streamPath']}")

        # Full GET, HEAD, and 206 Range streaming of artifact video without X-Harness-Token.
        st, hdrs, body = self._http("GET", t_res["streamPath"], auth=False)
        self.assertEqual((st, body), (200, raw))
        st, hdrs, body = self._http("HEAD", t_res["streamPath"], auth=False)
        self.assertEqual((st, body), (200, b""))
        self.assertEqual({k.lower(): v for k, v in hdrs.items()}["content-length"], str(len(raw)))

        st, hdrs, body = self._http("GET", t_res["streamPath"], headers={"Range": "bytes=-256"}, auth=False)
        self.assertEqual((st, body), (206, raw[-256:]))

        # Existing legacy mediaOffset download route remains 100% intact.
        legacy_route = f"/api/v2/conversations/threads/{thread['id']}/artifacts/{aid}/versions/{vid}?mediaOffset=0"
        st, legacy = self._http_json("GET", legacy_route)
        self.assertEqual(st, 200, legacy)
        self.assertEqual(legacy["byteOffset"], 0)
        self.assertIn("data", legacy)

        # Cross-conversation access denied (404).
        other_route = f"/api/v2/conversations/threads/{other['id']}/artifacts/{aid}/versions/{vid}/video-ticket"
        st, _ = self._http_json("POST", other_route, body={})
        self.assertEqual(st, 404)

        # Non-video artifact returns 415.
        st, md_art = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/artifacts",
            body={"title": "文档", "format": "markdown", "text": "# hello"},
        )
        self.assertEqual(st, 200, md_art)
        md_route = (
            f"/api/v2/conversations/threads/{thread['id']}/artifacts/"
            f"{md_art['id']}/versions/{md_art['version']['id']}/video-ticket"
        )
        st, _ = self._http_json("POST", md_route, body={})
        self.assertEqual(st, 415)

        # Tampered artifact file rejected with 409.
        art_file = artifacts.path_for(thread["id"], aid, published["version"])
        art_file.write_bytes(raw[:-1] + bytes([raw[-1] ^ 0xFF]))
        st, _ = self._http_json("POST", ticket_route, body={})
        self.assertEqual(st, 409)
        # Existing ticket must also reject modified artifact file.
        self.assertEqual(self._http("GET", t_res["streamPath"], auth=False)[0], 409)
        art_file.write_bytes(raw)

        # Re-issue, then verify readonlyEvidence can still issue read-only artifact video ticket.
        W.change_registry(lambda data: data["threads"][thread["id"]].update(readonlyEvidence=True))
        st, ro_t = self._http_json("POST", ticket_route, body={})
        self.assertEqual(st, 200, ro_t)
        self.assertEqual(self._http("GET", ro_t["streamPath"], auth=False)[2], raw)
        W.change_registry(lambda data: data["threads"][thread["id"]].pop("readonlyEvidence", None))

        # Re-issue, then revoke artifact permission -> immediately invalidates existing ticket & blocks new ticket.
        st, t_res2 = self._http_json("POST", ticket_route, body={})
        self.assertEqual(st, 200, t_res2)
        self.assertEqual(self._http("GET", t_res2["streamPath"], auth=False)[0], 200)
        st, _ = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/artifacts/{aid}/permission",
            body={"permission": "none"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(self._http("GET", t_res2["streamPath"], auth=False)[0], 404)
        st, _ = self._http_json("POST", ticket_route, body={})
        self.assertEqual(st, 403)

    def test_large_file_chunked_streaming_bounded_memory_and_silent_client_abort(self):
        code, _, _, thread = self._create_thread_with_project()
        large = code / "large-8mb.mp4"
        total_size = 8 * 1024 * 1024
        block = (b"\x00\x00\x00\x18ftypmp42" + os.urandom(64 * 1024 - 12))
        expected_sha = hashlib.sha256()
        with large.open("wb") as fh:
            for _ in range(total_size // len(block)):
                fh.write(block)
                expected_sha.update(block)
        expected_digest = expected_sha.hexdigest()

        st, t_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "large-8mb.mp4"},
        )
        self.assertEqual(st, 200, t_res)

        # Measure peak heap allocation inside serve_stream using a counting sink (no full-file load).
        write_sizes: list[int] = []
        stream_sha = hashlib.sha256()

        class CountingWriter:
            def write(self, data: bytes):
                write_sizes.append(len(data))
                stream_sha.update(data)
                return len(data)

        class FakeHandler:
            def __init__(self):
                self.headers = {}
                self.wfile = CountingWriter()
                self.status = None
                self.sent_headers: dict[str, str] = {}
                self.close_connection = False

            def send_response(self, status):
                self.status = status

            def send_header(self, k, v):
                self.sent_headers[k.lower()] = v

            def _cors(self):
                pass

            def end_headers(self):
                pass

        fake = FakeHandler()
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            media_stream.serve_stream(fake, t_res["ticket"], head_only=False)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(fake.status, 200)
        self.assertEqual(stream_sha.hexdigest(), expected_digest)
        self.assertGreaterEqual(len(write_sizes), total_size // media_stream.CHUNK_SIZE)
        self.assertTrue(all(0 < sz <= media_stream.CHUNK_SIZE for sz in write_sizes))
        # Peak Python heap during an 8 MiB stream must stay bounded (well under 2 MiB).
        self.assertLess(peak_bytes, 2 * 1024 * 1024, f"peak memory too high: {peak_bytes}")

        # Verify silent handling of BrokenPipeError / ConnectionResetError / ConnectionAbortedError.
        for exc_cls in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            with self.subTest(exc=exc_cls.__name__):
                class AbortWriter:
                    def __init__(self):
                        self.calls = 0

                    def write(self, data: bytes):
                        self.calls += 1
                        if self.calls == 2:
                            raise exc_cls("client seeked away")
                        return len(data)

                abort_h = FakeHandler()
                abort_h.wfile = AbortWriter()
                media_stream.serve_stream(abort_h, t_res["ticket"], head_only=False)
                self.assertTrue(abort_h.close_connection)
                self.assertEqual(abort_h.wfile.calls, 2)

        # Real loopback socket abrupt close mid-stream: server stays healthy for next request.
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            req = f"GET {t_res['streamPath']} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii")
            sock.sendall(req)
            _ = sock.recv(4096)
        finally:
            sock.close()

        # Immediately verify server still serves subsequent Range requests cleanly.
        st2, _, slice_bytes = self._http(
            "GET", t_res["streamPath"], headers={"Range": "bytes=0-15"}, auth=False
        )
        self.assertEqual((st2, slice_bytes), (206, block[:16]))


if __name__ == "__main__":
    unittest.main()
