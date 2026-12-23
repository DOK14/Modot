"""Recovery never turns a missing acknowledgement into another execution."""

import json
import unittest
from tools.test_conversations import ConversationFixture


class RecoveryTests(ConversationFixture, unittest.TestCase):
    def test_history_normalizes_only_legacy_provider_status(self):
        from loop.session import Session

        _, thread = self.call("POST")
        session = Session(path=self.sv._resolve_sid(thread["id"]))
        session.emit("provider_recovery", state="waiting", status=429)
        session.emit("provider_recovery", state="exhausted", status=503)
        session.emit("provider_recovery", state="waiting", httpStatus=0)
        session.emit("end", status="success")
        before = session.events_path.read_bytes()

        code, page = self.call("GET", f"/{thread['id']}/events")
        self.assertEqual(code, 200)
        self.assertEqual([event.get("httpStatus") for event in page["events"]], [429, 503, 0, None])
        self.assertTrue(all("status" not in event for event in page["events"][:3]))
        self.assertEqual(page["events"][3]["status"], "success")
        self.assertEqual(session.events_path.read_bytes(), before)

    def test_history_recovers_truncated_say_from_an_earlier_page(self):
        from loop.session import Session
        from loop.workbench import handle

        _, thread = self.call("POST")
        ident = thread["id"]
        session = Session(path=self.sv._resolve_sid(ident))
        owner = dict(run_id="one", role="executor", turn=2)
        prefix = "🧪正文" * 7000
        full = prefix + "恢复的尾段"
        session.emit("user", text="观看长文", run_id=owner["run_id"])
        session.emit("agent_message_chunk", text=prefix + "中断的尾段", **owner)
        session.emit("provider_stream_interrupted", **owner)
        session.emit("agent_message_chunk", text=prefix + "子会话尾段", childId="other", **owner)
        session.emit("agent_message_chunk", text=prefix[:8000], **owner)
        session.emit("user", text="子会话输入", run_id=owner["run_id"], childId="other")
        session.emit("agent_message_chunk", text=full[8000:] + "\n", **owner)
        session.emit("say", text=prefix, full_len=len(full), truncated=True, toolPrelude=True, **owner)
        session.emit("action", tool="list_plugins", action_id="plugins", **owner)
        before = session.events_path.read_bytes()

        code, page = handle("GET", f"/api/v2/conversations/threads/{ident}/events", {
            "tail": ["1"], "limit": ["2"],
        }, {}, self.sv)
        self.assertEqual(code, 200)
        self.assertEqual([event["act"] for event in page["events"]], ["say", "action"])
        self.assertEqual(page["events"][0]["text"], full)
        self.assertFalse(page["events"][0]["truncated"])
        self.assertTrue(page["events"][0]["toolPrelude"])
        self.assertEqual(page["next_offset"], page["events"][-1]["sourceOffset"])
        self.assertTrue(page["has_more"])
        self.assertEqual(session.events_path.read_bytes(), before)

    def test_history_keeps_unverifiable_summary_marked_truncated(self):
        from loop.session import Session

        _, thread = self.call("POST")
        session = Session(path=self.sv._resolve_sid(thread["id"]))
        owner = dict(run_id="same", role="executor", turn=1)
        session.emit("agent_message_chunk", text="同开头但已中断", **owner)
        session.emit("provider_stream_interrupted", role=owner["role"], run_id=owner["run_id"])
        session.emit("agent_message_chunk", text="同开头但属于另一个会话", **dict(owner, run_id="elsewhere"))
        session.emit("say", text="同开头", truncated=True, full_len=len("同开头但已中断"), **owner)

        code, page = self.call("GET", f"/{thread['id']}/events")
        self.assertEqual(code, 200)
        self.assertEqual(page["events"][-1]["text"], "同开头")
        self.assertTrue(page["events"][-1]["truncated"])

    def test_completed_background_proof_does_not_hide_later_middle_rewrite(self):
        import time
        from loop import event_index as EI
        path = self.root / "rewritten-large.jsonl"
        with path.open("w",encoding="utf8") as stream:
            for n in range(1,50001):
                stream.write(json.dumps(dict(seq=n,text="x"*100))+"\n")
        EI.rows(path,limit=1)
        _,_,before=EI.page(path,limit=20,tail=True)
        with path.open("a",encoding="utf8") as stream:
            stream.write(json.dumps(dict(seq=50001,text="append"))+"\n")
        EI.page(path,limit=20,tail=True)
        time.sleep(.15)
        EI.page(path,limit=20,tail=True)
        time.sleep(.15)
        with path.open("r+b") as stream:
            first=stream.readline()
            stream.seek(0)
            stream.write(first.replace(b'x',b'z'))
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            _,_,after=EI.page(path,limit=20,tail=True)
            if not after["catchingUp"]:
                break
            time.sleep(.02)
        self.assertFalse(after["catchingUp"])
        self.assertNotEqual(before["generation"],after["generation"])

    def test_background_verification_allows_continuous_suffix_append(self):
        import threading
        import time
        from loop import event_index as EI

        path = self.root / "growing.jsonl"
        with path.open("w", encoding="utf8") as stream:
            for n in range(1, 50001):
                stream.write(json.dumps(dict(seq=n, text="x" * 100)) + "\n")
        stop = threading.Event()

        def append():
            n = 50001
            while not stop.is_set():
                with path.open("a", encoding="utf8") as stream:
                    stream.write(json.dumps(dict(seq=n, text="growing")) + "\n")
                n += 1
                time.sleep(0.001)

        worker = threading.Thread(target=append)
        worker.start()
        try:
            deadline = time.monotonic() + 15
            generations = set()
            while time.monotonic() < deadline:
                rows, total, meta = EI.page(path, limit=200, tail=True)
                if meta["generation"] != "verifying":
                    generations.add(meta["generation"])
                if rows and rows[-1]["seq"] >= 50000:
                    break
                time.sleep(0.02)
            self.assertGreaterEqual(total, 50000)
            self.assertGreaterEqual(rows[-1]["seq"], 50000)
            self.assertEqual(len(generations), 1)
        finally:
            stop.set()
            worker.join()

    def test_large_history_verifies_in_background_and_keeps_all_rows(self):
        import time
        from loop import event_index as EI

        path = self.root / "large.jsonl"
        with path.open("w", encoding="utf8") as stream:
            for n in range(1, 50001):
                stream.write(json.dumps(dict(seq=n, text="x" * 100)) + "\n")
            stream.write(json.dumps(dict(seq=2**80)) + "\n")
        deadline = time.monotonic() + 15
        pending = False
        while time.monotonic() < deadline:
            rows, total, meta = EI.page(path, limit=200, tail=True)
            pending |= bool(meta.get("verificationPending"))
            if not meta["catchingUp"]:
                break
            time.sleep(0.02)
        self.assertTrue(pending)
        self.assertEqual(total, 50000)
        self.assertEqual(rows[-1]["seq"], 50000)
        self.assertEqual(len(rows), 200)
        self.assertTrue(meta["gap"])
        self.assertEqual(meta["malformedCount"], 1)

    def test_physical_cursor_keeps_duplicate_and_out_of_order_records(self):
        from loop import event_index as EI

        path = self.root / "cursor.jsonl"
        path.write_text(
            "".join(
                json.dumps(dict(seq=n, text=str(i))) + "\n"
                for i, n in enumerate((1, 3, 3, 2, 5))
            ),
            encoding="utf8",
        )
        first, _, meta = EI.page(path, limit=2)
        second, _, _ = EI.page(path, limit=2, after_position=first[-1]["sourceOffset"])
        third, _, _ = EI.page(path, limit=2, after_position=second[-1]["sourceOffset"])
        self.assertEqual([r["text"] for r in first + second + third], list("01234"))
        self.assertTrue(meta["gap"])

    def test_history_generation_resets_after_prefix_rewrite_even_with_append(self):
        _, item = self.call("POST")
        url = "/" + item["id"] + "/events"
        path = self.sv._resolve_sid(item["id"]) / "events.jsonl"
        path.write_text(
            json.dumps(dict(seq=1, act="say", text="old")) + "\n", encoding="utf8"
        )
        first = self.call("GET", url)[1]
        self.assertTrue(first["generation"])
        with path.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(dict(seq=2, act="say", text="next")) + "\n")
        appended = self.call("GET", url)[1]
        self.assertEqual(first["generation"], appended["generation"])
        path.write_text(
            json.dumps(dict(seq=1, act="say", text="NEW"))
            + "\n"
            + json.dumps(dict(seq=2, act="say", text="replacement"))
            + "\n"
            + json.dumps(dict(seq=3, act="say", text="added"))
            + "\n",
            encoding="utf8",
        )
        rewritten = self.call("GET", url)[1]
        self.assertNotEqual(first["generation"], rewritten["generation"])
        self.assertEqual(rewritten["events"][0]["text"], "NEW")

    def test_sequence_gaps_are_explicit_in_history_reply(self):
        _, item = self.call("POST")
        path = self.sv._resolve_sid(item["id"]) / "events.jsonl"
        path.write_text(
            "".join(
                json.dumps(dict(seq=seq, act="say", text=str(seq))) + "\n"
                for seq in (1, 3, 3)
            ),
            encoding="utf8",
        )
        result = self.call("GET", "/" + item["id"] + "/events")[1]
        self.assertTrue(result["gap"])
        self.assertGreater(result["sequenceConflicts"], 0)
        self.assertTrue(result["historyNotice"])
