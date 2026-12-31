"""P1-19 protocol source, generator parity, real route replay, and compat tests."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import change_history as CH
from loop import change_ranges as CRG
from loop import context_inspection as CI
from loop import operations as OPS
from loop import scheduled_tasks as ST
from loop import turn_rewind as TR
from loop import workbench as W
from loop import workbench_protocol as WP
from loop.filelock import atomic_json
from loop.windows_paths import io_path, resolve_path
from tools import generate_workbench_protocol as GEN


def _write_events(events_path: Path, rows: list[dict]) -> None:
    lines = []
    for seq, row in enumerate(rows, 1):
        rec = {"seq": seq, "t": "12:00:00", "at": 1700000000.0 + seq}
        rec.update(row)
        lines.append(json.dumps(rec, ensure_ascii=False))
    events_path.write_text(
        "\n".join(lines) + ("\n" if lines else ""),
        encoding="utf-8",
        newline="\n",
    )


def _extract_workbench_schemas(generated_ts: str) -> dict:
    match = re.search(r"^export const WORKBENCH_SCHEMAS = (\{.*\});\s*$", generated_ts, re.M)
    if not match:
        raise AssertionError("WORKBENCH_SCHEMAS export not found in generated.ts")
    return json.loads(match.group(1))


def _extract_ts_declared_names(generated_ts: str) -> list[str]:
    return re.findall(r"^export (?:interface|type) ([A-Za-z0-9_]+)\b", generated_ts, re.M)


class ProtocolSourceAndGeneratorTests(unittest.TestCase):
    def test_generator_check_and_idempotency(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "generate_workbench_protocol.py"), "--check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}")

        first = GEN.render_outputs(WP.SCHEMA)
        second = GEN.render_outputs(WP.SCHEMA)
        self.assertEqual(first, second)

        for rel_path, expected in first.items():
            actual = (ROOT / rel_path).read_text(encoding="utf-8")
            self.assertEqual(actual, expected, f"{rel_path} does not match generator output")

    def test_source_json_ts_runtime_exact_parity(self):
        defs = WP.SCHEMA["$defs"]
        schema_json = json.loads((ROOT / "harness" / "workbench-v2.schema.json").read_text(encoding="utf-8"))
        generated_ts = (ROOT / "desktop" / "renderer-v2" / "src" / "generated.ts").read_text(encoding="utf-8")
        runtime_defs = _extract_workbench_schemas(generated_ts)
        ts_names = _extract_ts_declared_names(generated_ts)

        self.assertEqual(schema_json, WP.SCHEMA)
        self.assertEqual(runtime_defs, defs)
        self.assertEqual(ts_names, list(defs.keys()))

    def test_nullable_ref_and_unresolved_ref_guards(self):
        nullable_ref = {"anyOf": [WP.ref("ScheduledWaiting"), {"type": "null"}]}
        self.assertEqual(GEN.ts(nullable_ref), "ScheduledWaiting | null")

        conv_prop = WP.SCHEMA["$defs"]["Conversation"]["properties"]["scheduledWaiting"]
        self.assertEqual(conv_prop, nullable_ref)

        bad_schema = copy.deepcopy(WP.SCHEMA)
        bad_schema["$defs"]["BrokenRef"] = {
            "type": "object",
            "required": [],
            "properties": {"x": {"anyOf": [WP.ref("DoesNotExist"), {"type": "null"}]}},
        }
        with self.assertRaises(ValueError):
            GEN.render_outputs(bad_schema)

    def test_field_check_table_contracts(self):
        defs = WP.SCHEMA["$defs"]

        # ContextSnapshot: 5 optional CLI fields aligned with generated.ts & Mac source
        cs = defs["ContextSnapshot"]
        for key in ("engineKind", "cliEngine", "contextWindowSource"):
            self.assertNotIn(key, cs["required"])
            self.assertEqual(cs["properties"][key], {"type": "string"})
        for key in ("outputTokens", "reasoningTokens"):
            self.assertNotIn(key, cs["required"])
            self.assertEqual(cs["properties"][key], {"type": "number"})

        # ScheduledWaiting: planId required string; optional nullable strings
        sw = defs["ScheduledWaiting"]
        self.assertEqual(sw["required"], ["planId"])
        self.assertEqual(sw["properties"]["planId"], {"type": "string"})
        for key in ("runId", "activeRunId", "reasonCode", "reason"):
            self.assertNotIn(key, sw["required"])
            self.assertEqual(sw["properties"][key], {"type": ["string", "null"]})

        # Conversation: existing required fields untouched + optional nullable ScheduledWaiting
        conv = defs["Conversation"]
        self.assertEqual(conv["required"], ["id", "title", "workspaceId", "projectId"])
        self.assertNotIn("scheduledWaiting", conv["required"])
        self.assertEqual(
            conv["properties"]["scheduledWaiting"],
            {"anyOf": [{"$ref": "#/$defs/ScheduledWaiting"}, {"type": "null"}]},
        )

        # ChangeTotals & WorktreeDiffSummary: imported fields remain optional numbers
        self.assertNotIn("imported", defs["ChangeTotals"]["required"])
        self.assertEqual(defs["ChangeTotals"]["properties"]["imported"], {"type": "number"})
        self.assertNotIn("importedCount", defs["WorktreeDiffSummary"]["required"])
        self.assertEqual(defs["WorktreeDiffSummary"]["properties"]["importedCount"], {"type": "number"})

        # Platform-specific requiredComponent stays macOS/cross-platform scoped (dokan2, macfuse, fuse3)
        eo = defs["EvidenceOutput"]
        self.assertEqual(eo["properties"]["requiredComponent"], {"enum": ["dokan2", "macfuse", "fuse3"]})

        # Explicit contracts for events, rewind, rewind/undo exist
        for name in (
            "ThreadEventsPage",
            "RewindConflictItem",
            "RewindFileRollback",
            "RewindReply",
            "RewindUndoReply",
        ):
            self.assertIn(name, defs)
            self.assertNotEqual(defs[name].get("additionalProperties"), False)


class RealBackendRouteReplayTests(unittest.TestCase):
    def setUp(self):
        temporary = io_path(tempfile.gettempdir(), tree=True)
        self.temp = tempfile.TemporaryDirectory(prefix="modot-p1-19-replay-", dir=temporary)
        self.addCleanup(self.temp.cleanup)
        self.root = resolve_path(self.temp.name, strict=True)

        p = patch.object(W.P, "data_root", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)

        env_patch = {
            "HARNESS_HOOKS": str(self.root / "no-user-hooks.json"),
            "HARNESS_HABITS": str(self.root / "owned-habits.md"),
            "HARNESS_HABITS_INDEX": str(self.root / "owned-habits.json"),
            "HARNESS_BASELINE_HITS": str(self.root / "baseline-hits.jsonl"),
        }
        ep = patch.dict("os.environ", env_patch)
        ep.start()
        self.addCleanup(ep.stop)

        root = self.root

        class FakeServer:
            APP = root
            POLICY = "trusted"

            def _start(self, text, cwd, blank, *, reserved_sid=None):
                ident = reserved_sid or "session-" + str(len(list((root / "runs").glob("session-*"))))
                d = root / "runs" / ident
                d.mkdir(parents=True, exist_ok=True)
                (d / "cwd.txt").write_text(cwd, encoding="utf-8")
                return 200, {"session": ident}

            def _resolve_sid(self, ident):
                p_runs = root / "runs" / ident
                if p_runs.is_dir():
                    return p_runs
                p_direct = root / ident
                return p_direct if p_direct.is_dir() else None

            def _active_proc(self, d):
                return None

            def _continue(self, directory, text, **kwargs):
                return 200, {"text": text}

        self.sv = FakeServer()

        def _join_record_worker():
            from loop import conversation_record as CR

            with CR._queue:
                worker = CR._worker
            if worker is not None:
                worker.join(timeout=5)

        self.addCleanup(_join_record_worker)

    def _run_node_validate_replay(self, cases: list[dict]) -> None:
        fixture_path = self.root / "replay-fixtures.json"
        fixture_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            ["node", str(ROOT / "tools" / "test_p1_19_validate.cjs"), "--replay", str(fixture_path)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"validate.ts replay failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_real_backend_routes_and_compat_validate_end_to_end(self):
        cases: list[dict] = []

        # 1. Ordinary chat: create, list, detail
        c_post, r_post = W.handle("POST", "/api/v2/conversations/threads", {}, {"title": "普通聊天"}, self.sv)
        self.assertEqual(c_post, 200)
        cid = r_post["id"]
        run_dir = self.sv._resolve_sid(cid)
        c_list, r_list = W.handle("GET", "/api/v2/conversations/threads", {}, {}, self.sv)
        c_one, r_one = W.handle("GET", f"/api/v2/conversations/threads/{cid}", {}, {}, self.sv)
        self.assertEqual(c_list, 200)
        self.assertEqual(c_one, 200)
        cases.extend([
            {"label": "ordinary_chat_create", "path": "/api/v2/conversations/threads", "method": "POST", "status": c_post, "body": r_post, "expectValid": True},
            {"label": "ordinary_chat_list", "path": "/api/v2/conversations/threads", "method": "GET", "status": c_list, "body": r_list, "expectValid": True},
            {"label": "ordinary_chat_detail", "path": f"/api/v2/conversations/threads/{cid}", "method": "GET", "status": c_one, "body": r_one, "expectValid": True},
        ])

        # 2. CLI context snapshot with 0 and null values
        snap_id = "run001-cli-a1b2c3d4"
        req_ver = CI.fingerprint({"engine": "codex", "model": "gpt-5", "runId": "run001"})
        prefs = CI.preferences(cid)
        snap_row = {
            "id": snap_id,
            "runId": "run001",
            "role": "executor",
            "purpose": "dialogue",
            "at": time.time(),
            "state": "prepared",
            "engineKind": "cli",
            "cliEngine": "codex",
            "contextWindowSource": "unknown",
            "outputTokens": 0,
            "reasoningTokens": 0,
            "checkpointId": None,
            "notice": "CLI 0/null context test",
            "model": {"name": "codex:gpt-5", "endpoint": "cli://codex", "source": "cli_engine"},
            "requestVersion": req_ver,
            "systemVersion": CI.fingerprint("codex"),
            "messageCount": 2,
            "toolNames": [],
            "preferences": prefs,
            "sources": [],
            "results": [],
            "omittedResults": 0,
            "capacity": {
                "estimated": False,
                "method": "cli_usage",
                "inputTokens": 0,
                "estimatedInputTokens": 0,
                "toolTokens": 0,
                "protocolTokens": 0,
                "reservedOutput": 0,
                "outputReservationKnown": False,
                "safetyReserve": 0,
                "estimatedTotal": 0,
                "capacity": None,
                "state": "unknown",
            },
        }
        (run_dir / "context-requests").mkdir(parents=True, exist_ok=True)
        atomic_json(run_dir / "context-requests" / f"{snap_id}.json", snap_row)
        (run_dir / "model-responses").mkdir(parents=True, exist_ok=True)
        atomic_json(run_dir / "model-responses" / f"{snap_id}.json", {
            "version": 1,
            "snapshot_id": snap_id,
            "runId": "run001",
            "role": "executor",
            "requestVersion": req_ver,
            "replyReturned": True,
            "frames": 1,
            "reply": {"usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0}},
        })
        c_ctx, r_ctx = W.handle("GET", f"/api/v2/conversations/threads/{cid}/context", {}, {}, self.sv)
        self.assertEqual(c_ctx, 200)
        self.assertEqual(r_ctx["snapshot"]["outputTokens"], 0)
        self.assertEqual(r_ctx["snapshot"]["reasoningTokens"], 0)
        self.assertIsNone(r_ctx["snapshot"]["checkpointId"])
        self.assertIsNone(r_ctx["snapshot"]["capacity"]["capacity"])
        cases.append({
            "label": "cli_context_zero_and_null",
            "path": f"/api/v2/conversations/threads/{cid}/context",
            "method": "GET",
            "status": c_ctx,
            "body": r_ctx,
            "expectValid": True,
        })

        # 3. Scheduled waiting replies (string reason + null reason + cleared)
        c_sp, r_sp = W.handle("POST", "/api/v2/conversations/threads", {}, {"title": "定时会话"}, self.sv)
        self.assertEqual(c_sp, 200)
        sp_cid = r_sp["id"]
        plan_id = "plan-p1-19"
        W.change_registry(lambda data: data["threads"][sp_cid].__setitem__("scheduledPlanId", plan_id))
        with ST._database(write=True) as db:
            db.execute(
                "INSERT INTO plans(id, data) VALUES(?, ?)",
                (plan_id, json.dumps({"id": plan_id, "conversationId": sp_cid, "enabled": True})),
            )
            db.execute(
                "INSERT INTO runs(id, plan_id, trigger_key, state, data) VALUES(?, ?, ?, ?, ?)",
                (
                    "srun-1",
                    plan_id,
                    "trig-1",
                    "waiting",
                    json.dumps({
                        "id": "srun-1",
                        "planId": plan_id,
                        "conversationId": sp_cid,
                        "activeRunId": "run-sched-1",
                        "state": "waiting",
                        "reasonCode": "need_human",
                        "reason": "请确认是否继续",
                    }),
                ),
            )
        c_sw_list, r_sw_list = W.handle("GET", "/api/v2/conversations/threads", {}, {}, self.sv)
        c_sw_one, r_sw_one = W.handle("GET", f"/api/v2/conversations/threads/{sp_cid}", {}, {}, self.sv)
        self.assertEqual(r_sw_one["scheduledWaiting"]["planId"], plan_id)
        cases.extend([
            {"label": "scheduled_waiting_list", "path": "/api/v2/conversations/threads", "method": "GET", "status": c_sw_list, "body": r_sw_list, "expectValid": True},
            {"label": "scheduled_waiting_detail", "path": f"/api/v2/conversations/threads/{sp_cid}", "method": "GET", "status": c_sw_one, "body": r_sw_one, "expectValid": True},
        ])

        with ST._database(write=True) as db:
            db.execute(
                "UPDATE runs SET data=? WHERE id=?",
                (
                    json.dumps({
                        "id": "srun-1",
                        "planId": plan_id,
                        "conversationId": sp_cid,
                        "activeRunId": None,
                        "state": "waiting",
                        "reasonCode": None,
                        "reason": None,
                    }),
                    "srun-1",
                ),
            )
        c_sw_null, r_sw_null = W.handle("GET", f"/api/v2/conversations/threads/{sp_cid}", {}, {}, self.sv)
        self.assertIsNone(r_sw_null["scheduledWaiting"]["reason"])
        cases.append({
            "label": "scheduled_waiting_null_reason",
            "path": f"/api/v2/conversations/threads/{sp_cid}",
            "method": "GET",
            "status": c_sw_null,
            "body": r_sw_null,
            "expectValid": True,
        })

        # 4. /events pagination & reset (409)
        c_ev_empty, r_ev_empty = W.handle(
            "GET", f"/api/v2/conversations/threads/{cid}/events", {"tail": ["1"], "limit": ["200"]}, {}, self.sv
        )
        self.assertEqual(c_ev_empty, 200)
        self.assertEqual(r_ev_empty["next_offset"], -1)
        cases.append({
            "label": "events_empty",
            "path": f"/api/v2/conversations/threads/{cid}/events?tail=1&limit=200",
            "method": "GET",
            "status": c_ev_empty,
            "body": r_ev_empty,
            "expectValid": True,
        })

        _write_events(run_dir / "events.jsonl", [
            {"act": "user", "run_id": "run-a", "text": "第一轮"},
            {"act": "say", "run_id": "run-a", "text": "答复一"},
            {"act": "user", "run_id": "run-b", "text": "第二轮"},
            {"act": "say", "run_id": "run-b", "text": "答复二"},
        ])
        c_ev_tail, r_ev_tail = W.handle(
            "GET", f"/api/v2/conversations/threads/{cid}/events", {"tail": ["1"], "limit": ["2"]}, {}, self.sv
        )
        gen = r_ev_tail["generation"]
        first_off = r_ev_tail["events"][0]["sourceOffset"]
        next_off = r_ev_tail["next_offset"]
        c_ev_before, r_ev_before = W.handle(
            "GET",
            f"/api/v2/conversations/threads/{cid}/events",
            {"tail": ["1"], "limit": ["2"], "before_offset": [str(first_off)], "generation": [gen]},
            {},
            self.sv,
        )
        c_ev_after, r_ev_after = W.handle(
            "GET",
            f"/api/v2/conversations/threads/{cid}/events",
            {"after_offset": [str(next_off)], "limit": ["200"]},
            {},
            self.sv,
        )
        c_ev_bare, r_ev_bare = W.handle("GET", f"/api/v2/conversations/threads/{cid}/events", {}, {}, self.sv)
        try:
            c_ev_reset, r_ev_reset = W.handle(
                "GET",
                f"/api/v2/conversations/threads/{cid}/events",
                {"generation": ["stale-gen"], "tail": ["1"], "limit": ["50"]},
                {},
                self.sv,
            )
        except W.Problem as err:
            c_ev_reset, r_ev_reset = err.status, {"code": err.code, "error": err.message}
        self.assertEqual(c_ev_reset, 409)
        self.assertEqual(r_ev_reset["code"], "history_changed")
        cases.extend([
            {"label": "events_tail", "path": f"/api/v2/conversations/threads/{cid}/events?tail=1&limit=2", "method": "GET", "status": c_ev_tail, "body": r_ev_tail, "expectValid": True},
            {"label": "events_before", "path": f"/api/v2/conversations/threads/{cid}/events?tail=1&limit=2&before_offset={first_off}&generation={gen}", "method": "GET", "status": c_ev_before, "body": r_ev_before, "expectValid": True},
            {"label": "events_after", "path": f"/api/v2/conversations/threads/{cid}/events?after_offset={next_off}&limit=200", "method": "GET", "status": c_ev_after, "body": r_ev_after, "expectValid": True},
            {"label": "events_bare_full", "path": f"/api/v2/conversations/threads/{cid}/events", "method": "GET", "status": c_ev_bare, "body": r_ev_bare, "expectValid": True},
            {"label": "events_reset_409", "path": f"/api/v2/conversations/threads/{cid}/events?generation=stale-gen&tail=1&limit=50", "method": "GET", "status": c_ev_reset, "body": r_ev_reset, "expectErrorCode": "history_changed"},
        ])

        # 5. P0 /rewind & /rewind/undo (queued, no_checkpoint, no_changes, rolled_back, partial, undo, 409 conflicts)
        atomic_json(run_dir / OPS.PENDING_HEAD, {
            "kind": "say",
            "request": {"text": "排队追问", "_request_id": "req-q-1", "attachment_ids": []},
        })
        c_rw_q, r_rw_q = W.handle(
            "POST", f"/api/v2/conversations/threads/{cid}/rewind", {}, {"target": "queued", "requestId": "req-q-1"}, self.sv
        )
        self.assertEqual(c_rw_q, 200)
        self.assertTrue(r_rw_q["cancelledQueued"])

        c_rw_nc, r_rw_nc = W.handle(
            "POST", f"/api/v2/conversations/threads/{cid}/rewind", {}, {"target": "last_turn", "restoreFiles": True}, self.sv
        )
        self.assertEqual(c_rw_nc, 200)
        self.assertEqual(r_rw_nc["fileRollback"]["status"], "no_checkpoint")

        c_undo_nc, r_undo_nc = W.handle(
            "POST", f"/api/v2/conversations/threads/{cid}/rewind/undo", {}, {"rewindId": r_rw_nc["rewindId"]}, self.sv
        )
        self.assertEqual(c_undo_nc, 200)

        c_rw_nochg, r_rw_nochg = W.handle(
            "POST", f"/api/v2/conversations/threads/{cid}/rewind", {}, {"target": "last_turn", "restoreFiles": False}, self.sv
        )
        self.assertEqual(c_rw_nochg, 200)
        self.assertEqual(r_rw_nochg["fileRollback"]["status"], "no_changes")

        # Workspace file rollback, undo 409 conflict, clean undo, partial rewind with conflicts, and Batch A SourceChange/SourceRange
        ws_dir = self.root / "ws-code"
        ws_dir.mkdir()
        (ws_dir / "a.txt").write_bytes(b"before-a\n")
        (ws_dir / "b.txt").write_bytes(b"before-b\n")
        c_f, r_f = W.handle("POST", "/api/v2/conversations/threads", {}, {"title": "文件撤回"}, self.sv)
        self.assertEqual(c_f, 200)
        fcid = r_f["id"]
        frun_dir = self.sv._resolve_sid(fcid)
        ws = W.register(str(ws_dir))
        res = {"id": "res-code-1", "name": ws_dir.name, "path": str(ws_dir), "kind": "code", "permission": "read", "write": True}
        W.change_registry(lambda data: data["threads"][fcid].update(
            workResource=dict(res),
            workspaceId=ws["id"],
            resourceIds=[res["id"]],
            resourceSnapshot={"resources": [dict(res)]},
            lastDiffSummary={"available": True, "filesChanged": 0, "added": 0, "removed": 0, "importedCount": 0, "branch": "main", "files": []},
        ))

        run_id = "run-file-01"
        _write_events(frun_dir / "events.jsonl", [])
        TR.capture_turn_checkpoint(frun_dir, run_id, [ws_dir], conversation_id=fcid)
        CH.prepare(
            fcid,
            res,
            ws,
            {
                "id": "op-a-1",
                "operation": "write",
                "source": {"runId": run_id, "actor": "agent", "tool": "write_project_file"},
                "target": {"relative_path": "a.txt"},
                "fileOnly": True,
            },
            file_effect=(b"before-a\n", b"after-a\n"),
        )
        (ws_dir / "a.txt").write_bytes(b"after-a\n")
        CH.finish(
            fcid,
            "op-a-1",
            ws,
            verified=[{"path": "a.txt", "before": W.digest(b"before-a\n"), "after": W.digest(b"after-a\n")}],
        )
        # Also record a Batch A incomplete CLI scan + imported_then_edited entry to verify SourceChange & SourceRange compat
        CH.record_external_cli_changes(
            fcid,
            res,
            ws,
            run_id="run-scan-batch-a",
            action_id="act-batch-a",
            engine="codex",
            files_diff=[{
                "path": "imp_edit.txt",
                "status": "added",
                "beforeBytes": None,
                "afterBytes": b"line1\nline2\nadded\n",
                "importedBaselineBytes": b"line1\nline2\n",
            }],
            scan_incomplete=True,
            scan_issues=[{"code": "file_read_failed", "path": "unreadable.bin"}],
            unverified_paths=["unreadable.bin"],
        )
        c_ch_list, r_ch_list = W.handle("GET", f"/api/v2/conversations/threads/{fcid}/changes", {}, {}, self.sv)
        self.assertEqual(c_ch_list, 200)
        batch_a_id = r_ch_list["changes"][0]["id"]
        c_ch_det, r_ch_det = W.handle("GET", f"/api/v2/conversations/threads/{fcid}/changes/{batch_a_id}", {}, {}, self.sv)
        self.assertEqual(c_ch_det, 200)
        self.assertTrue(r_ch_det.get("scanIncomplete"))
        c_rng, r_rng = W.handle(
            "GET", f"/api/v2/conversations/threads/{fcid}/change-ranges", {"scope": ["run-summary"], "runId": ["run-scan-batch-a"]}, {}, self.sv
        )
        self.assertEqual(c_rng, 200)

        # Verify thread with lastDiffSummary importedCount=0 validates cleanly
        c_f_det, r_f_det = W.handle("GET", f"/api/v2/conversations/threads/{fcid}", {}, {}, self.sv)
        self.assertEqual(c_f_det, 200)

        _write_events(frun_dir / "events.jsonl", [
            {"act": "user", "run_id": run_id, "text": "修改 a.txt"},
            {"act": "say", "run_id": run_id, "text": "已完成"},
        ])
        c_rw_ok, r_rw_ok = W.handle(
            "POST", f"/api/v2/conversations/threads/{fcid}/rewind", {}, {"restoreFiles": True}, self.sv
        )
        self.assertEqual(c_rw_ok, 200)
        self.assertEqual(r_rw_ok["fileRollback"]["status"], "rolled_back")

        (ws_dir / "a.txt").write_bytes(b"manual-conflict\n")
        c_undo_409, r_undo_409 = W.handle(
            "POST", f"/api/v2/conversations/threads/{fcid}/rewind/undo", {}, {"rewindId": r_rw_ok["rewindId"]}, self.sv
        )
        self.assertEqual(c_undo_409, 409)
        self.assertEqual(r_undo_409["code"], "rewind_undo_file_conflict")

        (ws_dir / "a.txt").write_bytes(b"before-a\n")
        c_undo_ok, r_undo_ok = W.handle(
            "POST", f"/api/v2/conversations/threads/{fcid}/rewind/undo", {}, {"rewindId": r_rw_ok["rewindId"]}, self.sv
        )
        self.assertEqual(c_undo_ok, 200)
        self.assertEqual(r_undo_ok["restoredFiles"], ["a.txt"])

        (ws_dir / "b.txt").write_bytes(b"external-edit-b\n")
        c_rw_part, r_rw_part = W.handle(
            "POST", f"/api/v2/conversations/threads/{fcid}/rewind", {}, {"restoreFiles": True}, self.sv
        )
        self.assertEqual(c_rw_part, 200)
        self.assertEqual(r_rw_part["fileRollback"]["status"], "partial")
        self.assertTrue(r_rw_part["fileRollback"].get("conflicts"))

        try:
            c_rw_409, r_rw_409 = W.handle(
                "POST", f"/api/v2/conversations/threads/{fcid}/rewind", {}, {"expectedGeneration": "wrong-gen"}, self.sv
            )
        except W.Problem as err:
            c_rw_409, r_rw_409 = err.status, {"code": err.code, "error": err.message}
        self.assertEqual(c_rw_409, 409)
        self.assertEqual(r_rw_409["code"], "generation_conflict")

        cases.extend([
            {"label": "thread_zero_imported_count", "path": f"/api/v2/conversations/threads/{fcid}", "method": "GET", "status": c_f_det, "body": r_f_det, "expectValid": True},
            {"label": "batch_a_source_change_incomplete", "path": f"/api/v2/conversations/threads/{fcid}/changes/{batch_a_id}", "method": "GET", "status": c_ch_det, "body": r_ch_det, "expectValid": True},
            {"label": "batch_a_run_change_summary", "path": f"/api/v2/conversations/threads/{fcid}/change-ranges?scope=run-summary&runId=run-scan-batch-a", "method": "GET", "status": c_rng, "body": r_rng, "expectValid": True},
            {"label": "rewind_queued_cancel", "path": f"/api/v2/conversations/threads/{cid}/rewind", "method": "POST", "status": c_rw_q, "body": r_rw_q, "expectValid": True},
            {"label": "rewind_no_checkpoint", "path": f"/api/v2/conversations/threads/{cid}/rewind", "method": "POST", "status": c_rw_nc, "body": r_rw_nc, "expectValid": True},
            {"label": "rewind_no_changes", "path": f"/api/v2/conversations/threads/{cid}/rewind", "method": "POST", "status": c_rw_nochg, "body": r_rw_nochg, "expectValid": True},
            {"label": "rewind_undo_no_files", "path": f"/api/v2/conversations/threads/{cid}/rewind/undo", "method": "POST", "status": c_undo_nc, "body": r_undo_nc, "expectValid": True},
            {"label": "rewind_rolled_back", "path": f"/api/v2/conversations/threads/{fcid}/rewind", "method": "POST", "status": c_rw_ok, "body": r_rw_ok, "expectValid": True},
            {"label": "rewind_undo_409_conflict", "path": f"/api/v2/conversations/threads/{fcid}/rewind/undo", "method": "POST", "status": c_undo_409, "body": r_undo_409, "expectErrorCode": "rewind_undo_file_conflict"},
            {"label": "rewind_undo_with_files", "path": f"/api/v2/conversations/threads/{fcid}/rewind/undo", "method": "POST", "status": c_undo_ok, "body": r_undo_ok, "expectValid": True},
            {"label": "rewind_partial_conflicts", "path": f"/api/v2/conversations/threads/{fcid}/rewind", "method": "POST", "status": c_rw_part, "body": r_rw_part, "expectValid": True},
            {"label": "rewind_409_generation", "path": f"/api/v2/conversations/threads/{fcid}/rewind", "method": "POST", "status": c_rw_409, "body": r_rw_409, "expectErrorCode": "generation_conflict"},
        ])

        self._run_node_validate_replay(cases)


if __name__ == "__main__":
    unittest.main()
