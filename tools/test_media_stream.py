"""RFC 7233 Range streaming, opaque single-file media tickets, security boundaries, and HTTP loopback tests."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import formatdate
import errno
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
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

    def test_sliding_ttl_is_capped_by_max_expires_at_and_revoke_resource(self):
        video = self.base / "bounded.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42bounded")
        clock = [1000.0]

        with patch.object(media_stream.time, "time", side_effect=lambda: clock[0]):
            store = media_stream.TicketStore(max_tickets=16, ttl_sec=1800, max_lifetime_sec=4 * 3600)
            issued = store.issue(
                video,
                conversation_id="c1",
                kind="linked-file",
                project_id="proj-1",
                resource_id="res-1",
            )
            tok = issued["ticket"]
            rec = store.get(tok, touch=False)
            self.assertIsNotNone(rec)
            self.assertEqual(rec.max_expires_at, 1000.0 + 4 * 3600)
            self.assertEqual(rec.project_id, "proj-1")
            self.assertEqual(rec.resource_id, "res-1")
            self.assertTrue(rec.etag.startswith('"') and rec.etag.endswith('"'))

            # Repeated touches slide TTL forward but can never exceed max_expires_at.
            for step in range(1, 14):
                clock[0] = 1000.0 + step * 1000.0
                active = store.get(tok, touch=True)
                self.assertIsNotNone(active)
                self.assertLessEqual(active.expires_at, rec.max_expires_at)

            # Just before the hard cap: still valid, clamped exactly to max_expires_at.
            clock[0] = 1000.0 + 4 * 3600 - 10.0
            active = store.get(tok, touch=True)
            self.assertIsNotNone(active)
            self.assertEqual(active.expires_at, rec.max_expires_at)

            # At/after the hard cap: strictly expired even though recently touched.
            clock[0] = 1000.0 + 4 * 3600
            self.assertIsNone(store.get(tok, touch=True))

            # revoke_resource only revokes tickets matching both project_id and resource_id.
            t_a = store.issue(video, conversation_id="c1", kind="linked-file", project_id="p1", resource_id="r1")["ticket"]
            t_b = store.issue(video, conversation_id="c2", kind="linked-file", project_id="p1", resource_id="r1")["ticket"]
            t_c = store.issue(video, conversation_id="c1", kind="linked-file", project_id="p1", resource_id="r2")["ticket"]
            t_d = store.issue(video, conversation_id="c1", kind="linked-file", project_id="p2", resource_id="r1")["ticket"]
            self.assertEqual(store.revoke_resource("p1", "r1"), 2)
            self.assertIsNone(store.get(t_a, touch=False))
            self.assertIsNone(store.get(t_b, touch=False))
            self.assertIsNotNone(store.get(t_c, touch=False))
            self.assertIsNotNone(store.get(t_d, touch=False))

    def test_darwin_system_symlink_casefold_and_posix_disconnect_errnos(self):
        # Verify macOS APFS case-insensitive ancestor paths (/Var, /TMP, /ETC) are allowed
        # without opening any bypass for leaf symlinks, intermediate symlinks, or hijacked targets.
        def fake_is_link(p):
            posix = Path(p).as_posix()
            low = posix.casefold()
            if low in {"/var", "/tmp", "/etc"}:
                return True
            if low.endswith("evil_link.mp4") or low.endswith("/evil_dir"):
                return True
            return False

        def fake_realpath(p):
            posix = Path(p).as_posix()
            low = posix.casefold()
            if low in {"/var", "/tmp", "/etc"}:
                return f"/private{low}"
            return posix

        with (
            patch.object(media_stream.sys, "platform", "darwin"),
            patch.object(media_stream, "_is_link_or_junction", side_effect=fake_is_link),
            patch.object(media_stream.os.path, "realpath", side_effect=fake_realpath),
        ):
            self.assertFalse(media_stream.has_link_or_junction(Path("/var/folders/ab/clip.mp4")))
            self.assertFalse(media_stream.has_link_or_junction(Path("/Var/folders/ab/clip.mp4")))
            self.assertFalse(media_stream.has_link_or_junction(Path("/TMP/nested/clip.mp4")))
            self.assertFalse(media_stream.has_link_or_junction(Path("/ETC/nested/clip.mp4")))

            # The compat symlink itself as target MUST still be rejected.
            self.assertTrue(media_stream.has_link_or_junction(Path("/var")))
            self.assertTrue(media_stream.has_link_or_junction(Path("/Var")))
            # Any symlink inside /Var or /TMP MUST still be rejected.
            self.assertTrue(media_stream.has_link_or_junction(Path("/Var/folders/ab/evil_link.mp4")))
            self.assertTrue(media_stream.has_link_or_junction(Path("/TMP/evil_dir/clip.mp4")))

            # Case-folded stop_at matching on darwin.
            self.assertEqual(
                media_stream._norm_stop_key(Path("/Var/Folders/WS/")),
                media_stream._norm_stop_key(Path("/var/folders/ws")),
            )

        # If realpath does not point to /private/<raw>, reject (zero security bypass).
        with (
            patch.object(media_stream.sys, "platform", "darwin"),
            patch.object(media_stream, "_is_link_or_junction", side_effect=fake_is_link),
            patch.object(media_stream.os.path, "realpath", return_value="/hijacked/var"),
        ):
            self.assertTrue(media_stream.has_link_or_junction(Path("/Var/folders/ab/clip.mp4")))

        # POSIX disconnect errnos are recognized silently.
        for name in ("EPIPE", "ECONNRESET", "ECONNABORTED"):
            code = getattr(errno, name, None)
            if code is not None:
                self.assertTrue(media_stream._is_client_disconnect(OSError(code, name)))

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
            p = Path(s).as_posix()
            return "/private/var" if p.casefold() == "/var" else p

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

    def _http_json(self, method: str, path: str, *, body=None, headers: dict[str, str] | None = None, auth: bool = True):
        status, resp_headers, data = self._http(method, path, body=body, headers=headers, auth=auth)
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

    def test_active_linked_file_tickets_revoked_on_resource_scope_and_permission_changes(self):
        code, owner, resource, thread = self._create_thread_with_project()
        video = code / "scoped.mp4"
        raw = b"\x00\x00\x00\x18ftypmp42scoped-video-bytes"
        video.write_bytes(raw)

        # 1. Resource permission set to "none" immediately revokes existing active ticket (not just new ones).
        st, t_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "scoped.mp4"},
        )
        self.assertEqual(st, 200, t_res)
        self.assertEqual(self._http("GET", t_res["streamPath"], auth=False)[0], 200)

        st, _ = self._http_json(
            "POST",
            f"/api/v2/projects/{owner['id']}/resources/{resource['id']}/permission",
            body={"permission": "none"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(self._http("GET", t_res["streamPath"], auth=False)[0], 404)

        # Restore read permission, re-issue ticket, then remove resource from conversation scope.
        st, _ = self._http_json(
            "POST",
            f"/api/v2/projects/{owner['id']}/resources/{resource['id']}/permission",
            body={"permission": "read", "confirm": True},
        )
        self.assertEqual(st, 200)
        st, t_scope = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "scoped.mp4"},
        )
        self.assertEqual(st, 200, t_scope)
        self.assertEqual(self._http("GET", t_scope["streamPath"], auth=False)[0], 200)

        # 2. Changing conversation scope immediately revokes existing ticket.
        st, _ = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/scope",
            body={"projectId": owner["id"], "resourceIds": []},
        )
        self.assertEqual(st, 200)
        self.assertEqual(self._http("GET", t_scope["streamPath"], auth=False)[0], 404)

        # 3. Tightening conversation permissions (auto -> ask) immediately revokes existing local-file ticket.
        outside_dir = self.root / "outside-perm-revoke"
        outside_dir.mkdir()
        outside_vid = outside_dir / "local.mp4"
        outside_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42local-perm-test")

        prof = permissions.profile(thread["id"])
        st, auto_prof = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/permissions",
            body={"mode": "auto", "expectedRevision": prof["revision"]},
        )
        self.assertEqual(st, 200, auto_prof)

        st, t_local = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": str(outside_vid)},
        )
        self.assertEqual(st, 200, t_local)
        self.assertEqual(self._http("GET", t_local["streamPath"], auth=False)[0], 200)

        st, ask_prof = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/permissions",
            body={"mode": "ask", "expectedRevision": auto_prof["revision"]},
        )
        self.assertEqual(st, 200, ask_prof)
        self.assertEqual(self._http("GET", t_local["streamPath"], auth=False)[0], 404)

    def test_linked_file_external_modification_returns_409_and_etag_if_range_corp_headers(self):
        code, _, _, thread = self._create_thread_with_project()
        video = code / "mutable.mp4"
        raw = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 200
        video.write_bytes(raw)

        st, t_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "mutable.mp4"},
        )
        self.assertEqual(st, 200, t_res)

        # Verify ETag, Last-Modified, and Cross-Origin-Resource-Policy headers on 200/206/416.
        st, hdrs, body = self._http("GET", t_res["streamPath"], auth=False)
        self.assertEqual((st, body), (200, raw))
        lh = {k.lower(): v for k, v in hdrs.items()}
        etag = lh["etag"]
        last_mod = lh["last-modified"]
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        self.assertTrue(last_mod.endswith("GMT"))
        self.assertEqual(lh["cross-origin-resource-policy"], "cross-origin")
        self.assertIn("ETag", lh["access-control-expose-headers"])
        self.assertIn("Last-Modified", lh["access-control-expose-headers"])

        # Matching strong ETag in If-Range honors Range -> 206.
        st, hdrs206, part = self._http(
            "GET",
            t_res["streamPath"],
            headers={"Range": "bytes=0-63", "If-Range": etag},
            auth=False,
        )
        self.assertEqual((st, part), (206, raw[:64]))
        self.assertEqual({k.lower(): v for k, v in hdrs206.items()}["cross-origin-resource-policy"], "cross-origin")

        # Matching Last-Modified in If-Range honors Range -> 206.
        st, _, part = self._http(
            "GET",
            t_res["streamPath"],
            headers={"Range": "bytes=64-127", "If-Range": last_mod},
            auth=False,
        )
        self.assertEqual((st, part), (206, raw[64:128]))

        # Mismatched ETag, weak ETag, mismatched date, or invalid date in If-Range downgrades to 200 OK full stream.
        for bad_if_range in (
            '"stale-etag-000"',
            f"W/{etag}",
            formatdate(0, usegmt=True),
            "not-a-valid-http-date",
        ):
            with self.subTest(if_range=bad_if_range):
                st, rh, full_body = self._http(
                    "GET",
                    t_res["streamPath"],
                    headers={"Range": "bytes=0-63", "If-Range": bad_if_range},
                    auth=False,
                )
                self.assertEqual((st, full_body), (200, raw))
                self.assertNotIn("content-range", {k.lower(): v for k, v in rh.items()})

        # Out-of-bounds Range (416) also carries CORP, ETag, Last-Modified.
        st, hdrs416, _ = self._http(
            "GET", t_res["streamPath"], headers={"Range": f"bytes={len(raw)}-"}, auth=False
        )
        self.assertEqual(st, 416)
        lh416 = {k.lower(): v for k, v in hdrs416.items()}
        self.assertEqual(lh416["etag"], etag)
        self.assertEqual(lh416["last-modified"], last_mod)
        self.assertEqual(lh416["cross-origin-resource-policy"], "cross-origin")

        # Case 1: External truncation + out-of-bounds Range MUST return 409 Conflict (never hang on 416!) and revoke ticket.
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42short")
        st, hdrs409, err_body = self._http(
            "GET",
            t_res["streamPath"],
            headers={"Range": "bytes=40000-45000"},
            auth=False,
        )
        self.assertEqual(st, 409)
        self.assertEqual({k.lower(): v for k, v in hdrs409.items()}["cross-origin-resource-policy"], "cross-origin")
        err_json = json.loads(err_body.decode("utf-8"))
        self.assertFalse(err_json["ok"])
        self.assertIn("变化", err_json["error"])
        # Ticket must be revoked immediately after 409.
        self.assertEqual(self._http("GET", t_res["streamPath"], auth=False)[0], 404)

        # Case 2: Same-length atomic os.replace with IDENTICAL mtime_ns (detected via st_ino change -> 409!).
        video.write_bytes(raw)
        orig_stat = os.lstat(video)
        st, t_res2 = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "mutable.mp4"},
        )
        self.assertEqual(st, 200, t_res2)

        replacement = code / "mutable.tmp.mp4"
        replacement.write_bytes(raw[:-4] + b"DIFF")
        os.utime(replacement, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        os.replace(replacement, video)
        st, _, _ = self._http("GET", t_res2["streamPath"], headers={"Range": "bytes=0-31"}, auth=False)
        self.assertEqual(st, 409)
        self.assertEqual(self._http("GET", t_res2["streamPath"], auth=False)[0], 404)

        # Case 3: Same-length in-place overwrite with updated mtime_ns -> 409!
        st, t_res3 = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "mutable.mp4"},
        )
        self.assertEqual(st, 200, t_res3)
        cur_stat = os.lstat(video)
        with video.open("r+b") as fh:
            fh.seek(0)
            fh.write(b"\x00\x00\x00\x18ftypisom")
        os.utime(video, ns=(cur_stat.st_atime_ns, cur_stat.st_mtime_ns + 2_000_000_000))
        st, _, _ = self._http("GET", t_res3["streamPath"], headers={"Range": "bytes=0-31"}, auth=False)
        self.assertEqual(st, 409)
        self.assertEqual(self._http("GET", t_res3["streamPath"], auth=False)[0], 404)

    def test_multi_root_workspace_unrelated_junction_does_not_block_other_root_video(self):
        proj_a = self.root / "multi-root-a"
        proj_b = self.root / "multi-root-b"
        junc_target = self.root / "multi-root-junc-target"
        proj_a.mkdir()
        proj_b.mkdir()
        junc_target.mkdir()

        st, owner = self._http_json("POST", "/api/v2/projects", body={"name": "multi-root-proj"})
        self.assertEqual(st, 200, owner)
        res_ids = []
        for root_dir in (proj_a, proj_b):
            st, res = self._http_json(
                "POST",
                f"/api/v2/projects/{owner['id']}/resources",
                body={"path": str(root_dir), "kind": "code"},
            )
            self.assertEqual(st, 200, res)
            st, perm = self._http_json(
                "POST",
                f"/api/v2/projects/{owner['id']}/resources/{res['id']}/permission",
                body={"permission": "read", "confirm": True},
            )
            self.assertEqual(st, 200, perm)
            res_ids.append(res["id"])

        st, thread = self._http_json("POST", "/api/v2/conversations/threads", body={"title": "multi-root-video"})
        self.assertEqual(st, 200, thread)
        st, scope = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/scope",
            body={"projectId": owner["id"], "resourceIds": res_ids},
        )
        self.assertEqual(st, 200, scope)

        # Create a regular video in proj_b/media_junc/legit.mp4.
        (proj_b / "media_junc").mkdir()
        legit_bytes = b"\x00\x00\x00\x18ftypmp42proj-b-legit-video"
        (proj_b / "media_junc" / "legit.mp4").write_bytes(legit_bytes)

        # Create a junction (Windows) or symlink (POSIX) at proj_a/media_junc pointing to junc_target.
        junc_a = proj_a / "media_junc"
        if os.name == "nt":
            self.addCleanup(_remove_windows_junction, junc_a)
            self.assertTrue(_make_windows_junction(junc_a, junc_target))
        else:
            os.symlink(junc_target, junc_a)

        # Without resourceId, proj_a's unrelated junction MUST NOT falsely 403 proj_b's legitimate MP4.
        st, t_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "media_junc/legit.mp4"},
        )
        self.assertEqual(st, 200, t_res)
        self.assertEqual(self._http("GET", t_res["streamPath"], auth=False)[2], legit_bytes)

        # Even if junc_target also contains a same-named file, proj_a's junction is skipped and proj_b wins.
        (junc_target / "legit.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42evil-junc-payload")
        st, t_res2 = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "media_junc/legit.mp4"},
        )
        self.assertEqual(st, 200, t_res2)
        self.assertEqual(self._http("GET", t_res2["streamPath"], auth=False)[2], legit_bytes)

        # A file that ONLY exists behind proj_a's junction MUST still be rejected with 403.
        (junc_target / "only-behind-junc.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42junc-only")
        st, jerr = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "media_junc/only-behind-junc.mp4"},
        )
        self.assertEqual(st, 403, jerr)

        # Non-video GET /linked-file (reject_links=False) keeps same-root junction behavior intact (200),
        # while video-ticket (reject_links=True) still rejects the same-root junction with 403.
        real_docs = proj_a / "real_docs"
        real_docs.mkdir()
        (real_docs / "readme.md").write_text("# same-root junction doc\n", encoding="utf-8")
        (real_docs / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42same-root-junc")
        docs_junc = proj_a / "docs_junction"
        if os.name == "nt":
            self.addCleanup(_remove_windows_junction, docs_junc)
            self.assertTrue(_make_windows_junction(docs_junc, real_docs))
        else:
            os.symlink(real_docs, docs_junc)

        st, doc_meta = self._http_json(
            "GET",
            f"/api/v2/workroom/linked-file?conversationId={thread['id']}&path=docs_junction/readme.md",
        )
        self.assertEqual(st, 200, doc_meta)
        self.assertEqual(doc_meta["path"], "docs_junction/readme.md")

        st, vid_junc_err = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "docs_junction/clip.mp4"},
        )
        self.assertEqual(st, 403, vid_junc_err)

    def test_video_ticket_routes_are_exempt_from_operations_sqlite_persistence(self):
        code, _, _, thread = self._create_thread_with_project()
        video = code / "secret-ticket.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42ephemeral")

        source = ROOT / "tools" / "fixtures" / "video-attachments" / "blue-red.mp4"
        published = artifacts.publish(
            thread["id"],
            {"title": "不落库视频"},
            {"actor": "agent", "operationId": "op-ephemeral-1"},
            prepared_video=source,
        )
        aid = published["id"]
        vid = published["version"]["id"]

        req_linked = "req-linked-video-ticket-0001"
        req_artifact = "req-artifact-video-ticket-0002"
        req_normal = "req-normal-thread-create-0003"

        st, linked_res = self._http_json(
            "POST",
            "/api/v2/workroom/linked-file/video-ticket",
            body={"conversationId": thread["id"], "path": "secret-ticket.mp4"},
            headers={"X-Request-ID": req_linked},
        )
        self.assertEqual(st, 200, linked_res)
        self.assertNotIn("request_id", linked_res)

        st, art_res = self._http_json(
            "POST",
            f"/api/v2/conversations/threads/{thread['id']}/artifacts/{aid}/versions/{vid}/video-ticket",
            body={},
            headers={"X-Request-ID": req_artifact},
        )
        self.assertEqual(st, 200, art_res)
        self.assertNotIn("request_id", art_res)

        # Neither video-ticket request may appear in /api/operations or runs/operations.sqlite3.
        self.assertEqual(self._http("GET", f"/api/operations/{req_linked}")[0], 404)
        self.assertEqual(self._http("GET", f"/api/operations/{req_artifact}")[0], 404)

        # Normal POST with X-Request-ID still records normally in operations.sqlite3.
        st, created = self._http_json(
            "POST",
            "/api/v2/conversations/threads",
            body={"title": "normal-op-check"},
            headers={"X-Request-ID": req_normal},
        )
        self.assertEqual(st, 200, created)
        self.assertEqual(self._http("GET", f"/api/operations/{req_normal}")[0], 200)

        ops_db = self.root / "runs" / "operations.sqlite3"
        self.assertTrue(ops_db.is_file())
        conn = sqlite3.connect(ops_db)
        try:
            rows = conn.execute("SELECT id, path, response FROM operations").fetchall()
        finally:
            conn.close()
        ids = {r[0] for r in rows}
        self.assertIn(req_normal, ids)
        self.assertNotIn(req_linked, ids)
        self.assertNotIn(req_artifact, ids)
        joined = "\n".join(f"{r[1]} {r[2] or ''}" for r in rows)
        self.assertNotIn(linked_res["ticket"], joined)
        self.assertNotIn(art_res["ticket"], joined)
        self.assertNotIn("/video-ticket", joined)

    def test_unlocked_whitelist_allows_concurrent_requests_during_artifact_ticket_and_rewind(self):
        _, _, _, thread = self._create_thread_with_project()
        source = ROOT / "tools" / "fixtures" / "video-attachments" / "blue-red.mp4"
        published = artifacts.publish(
            thread["id"],
            {"title": "并发测试视频"},
            {"actor": "agent", "operationId": "op-unlock-1"},
            prepared_video=source,
        )
        aid = published["id"]
        vid = published["version"]["id"]
        ticket_route = f"/api/v2/conversations/threads/{thread['id']}/artifacts/{aid}/versions/{vid}/video-ticket"

        # 1. Artifact video-ticket SHA-256 phase runs WITHOUT holding global workbench._lock.
        entered_hash = threading.Event()
        release_hash = threading.Event()
        orig_digest = artifacts._video_digest

        def slow_digest(*args, **kwargs):
            entered_hash.set()
            release_hash.wait(timeout=5)
            return orig_digest(*args, **kwargs)

        ticket_outcome: list[tuple[int, dict]] = []

        def run_ticket():
            ticket_outcome.append(self._http_json("POST", ticket_route, body={}))

        with patch.object(artifacts, "_video_digest", side_effect=slow_digest):
            t_worker = threading.Thread(target=run_ticket)
            t_worker.start()
            self.assertTrue(entered_hash.wait(timeout=5), "artifact video-ticket did not enter hash phase")
            try:
                t0 = time.monotonic()
                st_other, other_thread = self._http_json(
                    "POST", "/api/v2/conversations/threads", body={"title": "concurrent-unrelated-1"}
                )
                elapsed = time.monotonic() - t0
                self.assertEqual(st_other, 200, other_thread)
                self.assertLess(elapsed, 2.0, f"unrelated POST blocked by artifact video-ticket: {elapsed:.2f}s")
            finally:
                release_hash.set()
                t_worker.join(timeout=5)

        self.assertEqual(len(ticket_outcome), 1)
        self.assertEqual(ticket_outcome[0][0], 200, ticket_outcome[0][1])

        # 2. Both /rewind and /rewind/undo run WITHOUT holding global workbench._lock.
        from loop import turn_rewind

        for suffix, fn_name in (("rewind", "rewind_route"), ("rewind/undo", "undo_route")):
            with self.subTest(route=suffix):
                entered = threading.Event()
                release = threading.Event()
                outcome: list[tuple[int, dict]] = []

                def fake_handler(th, body, sv):
                    entered.set()
                    release.wait(timeout=5)
                    return 200, {"ok": True, "route": suffix}

                def run_req():
                    outcome.append(
                        self._http_json(
                            "POST",
                            f"/api/v2/conversations/threads/{thread['id']}/{suffix}",
                            body={},
                        )
                    )

                with patch.object(turn_rewind, fn_name, side_effect=fake_handler):
                    worker = threading.Thread(target=run_req)
                    worker.start()
                    self.assertTrue(entered.wait(timeout=5), f"{suffix} did not enter route handler")
                    try:
                        t0 = time.monotonic()
                        st_other, other_thread = self._http_json(
                            "POST",
                            "/api/v2/conversations/threads",
                            body={"title": f"concurrent-unrelated-{suffix}"},
                        )
                        elapsed = time.monotonic() - t0
                        self.assertEqual(st_other, 200, other_thread)
                        self.assertLess(elapsed, 2.0, f"unrelated POST blocked by {suffix}: {elapsed:.2f}s")
                    finally:
                        release.set()
                        worker.join(timeout=5)

                self.assertEqual(len(outcome), 1)
                self.assertEqual(outcome[0][0], 200, outcome[0][1])


if __name__ == "__main__":
    unittest.main()
