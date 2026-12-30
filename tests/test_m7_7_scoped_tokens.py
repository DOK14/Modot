"""Comprehensive tests for M7-7: four-tier scoped tokens, 403 matrix, Batch 21 routes, and multi-tenant isolation."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bin import server as sv
from loop import permissions, scoped_auth as SA


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    use_bearer: bool = False,
    body: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        if use_bearer:
            headers["Authorization"] = f"Bearer {token}"
        else:
            headers["X-Harness-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw}
        return int(err.code), parsed


def _seed_pending_approval(request_id: str, session_id: str, fingerprint: str) -> None:
    row = {
        "id": request_id,
        "sessionId": session_id,
        "runId": "run-test-1",
        "actionId": "act-test-1",
        "mode": "ask",
        "state": "pending",
        "fingerprint": fingerprint,
        "createdAt": time.time(),
        "expiresAt": time.time() + 300.0,
        "action": {"kind": "host-shell", "argv": ["echo", "ok"], "cwd": str(ROOT)},
    }
    with permissions.database() as db:
        db.execute(
            "INSERT OR REPLACE INTO requests(id, run, data) VALUES(?,?,?)",
            (request_id, row["runId"], json.dumps(row, ensure_ascii=False)),
        )


class ScopedAuthUnitTests(unittest.TestCase):
    def test_scope_implication_and_explicit_combinations(self):
        self.assertEqual(SA.expand_scopes(["read"]), frozenset({"read"}))
        self.assertEqual(SA.expand_scopes(["run"]), frozenset({"read", "run"}))
        self.assertEqual(SA.expand_scopes(["approve"]), frozenset({"read", "approve"}))
        self.assertEqual(SA.expand_scopes(["admin"]), frozenset({"read", "run", "approve", "admin"}))
        self.assertEqual(
            SA.expand_scopes(["read", "run", "approve"]),
            frozenset({"read", "run", "approve"}),
        )
        for bad in ([], None, 123, ["superuser"], ["read", "root"]):
            with self.assertRaises(SA.ScopedAuthError):
                SA.normalize_scopes(bad)

    def test_route_scope_policy_and_fail_closed_defaults(self):
        read_cases = [
            ("GET", "/api/health"),
            ("GET", "/api/v2/conversations/threads"),
            ("GET", "/api/v2/conversations/threads/s1"),
            ("GET", "/api/v2/conversations/threads/s1/plan"),
            ("GET", "/api/v2/conversations/threads/s1/export"),
            ("POST", "/api/v2/conversations/threads/s1/export"),
            ("GET", "/api/v2/metrics/cache"),
            ("GET", "/api/v2/events/stream"),
            ("GET", "/api/v2/onboarding/status"),
            ("GET", "/api/v2/permissions"),
            ("GET", "/api/v2/cli-engines"),
            ("GET", "/api/v2/desktop/trace/s1"),
            ("GET", "/api/v2/auth/whoami"),
            ("HEAD", "/api/v2/conversations/threads"),
        ]
        for method, path in read_cases:
            self.assertEqual(SA.required_scope_for_request(method, path), "read", f"{method} {path}")

        run_cases = [
            ("POST", "/api/v2/conversations/threads"),
            ("POST", "/api/v2/conversations/threads/s1/send"),
            ("POST", "/api/v2/conversations/threads/s1/stop"),
            ("POST", "/api/v2/conversations/threads/s1/rewind"),
            ("POST", "/api/v2/conversations/threads/s1/rewind/undo"),
            ("PUT", "/api/v2/conversations/threads/s1/host-context"),
            ("DELETE", "/api/v2/conversations/threads/s1/host-context"),
            ("POST", "/api/v2/events/trigger"),
            ("POST", "/api/v2/voice/transcribe"),
            ("POST", "/api/v2/desktop/trace/s1/export-bench"),
        ]
        for method, path in run_cases:
            self.assertEqual(SA.required_scope_for_request(method, path), "run", f"{method} {path}")

        approve_cases = [
            ("POST", "/api/v2/permissions/decide"),
            ("POST", "/api/v2/permissions/requests/req-1/decide"),
            ("POST", "/api/v2/permissions/req-1"),
            ("POST", "/api/v2/approvals/req-1/decide"),
            ("POST", "/api/v2/approvals/req-1/allow"),
            ("POST", "/api/v2/approvals/req-1/deny"),
            ("POST", "/api/grants"),
        ]
        for method, path in approve_cases:
            self.assertEqual(SA.required_scope_for_request(method, path), "approve", f"{method} {path}")

        admin_cases = [
            ("GET", "/api/v2/auth/tokens"),
            ("POST", "/api/v2/auth/tokens"),
            ("DELETE", "/api/v2/auth/tokens/tok_0123456789abcdef"),
            ("POST", "/api/v2/permissions"),
            ("POST", "/api/v2/conversations/threads/s1/permissions"),
            ("POST", "/api/v2/lifecycle"),
            ("POST", "/api/v2/settings"),
            ("POST", "/api/v2/settings/model"),
            ("POST", "/api/v2/scheduled-tasks"),
            ("POST", "/api/v2/scheduled-tasks/p1/delete"),
            ("POST", "/api/v2/scheduled-tasks/p1/toggle"),
            ("POST", "/api/v2/plugins/install"),
            ("POST", "/api/v2/events/callbacks"),
            ("DELETE", "/api/v2/events/callbacks/cb-1"),
            ("POST", "/api/v2/host/mcp-servers"),
            ("DELETE", "/api/v2/host/mcp-servers/srv-1"),
            # Fail-closed defaults for unknown mutating routes:
            ("POST", "/api/v2/unknown/mutation"),
            ("PUT", "/api/v2/unknown/resource"),
            ("DELETE", "/api/v2/unknown/resource"),
            ("PATCH", "/api/v2/unknown/resource"),
        ]
        for method, path in admin_cases:
            self.assertEqual(SA.required_scope_for_request(method, path), "admin", f"{method} {path}")

    def test_token_store_hashing_expiry_and_revocation(self):
        with tempfile.TemporaryDirectory(prefix="m7-7-store-") as td:
            root = Path(td).resolve()
            root_tok = "root-secret-fixture-value"
            minted = SA.mint_token(scopes=["read", "run"], label="ci-runner", ttl_sec=60, data_root=root)
            raw_tok = minted["token"]
            self.assertTrue(raw_tok.startswith("modot_st_"))

            store_file = root / "security" / "scoped_tokens.json"
            self.assertTrue(store_file.is_file())
            raw_disk = store_file.read_text(encoding="utf-8")
            self.assertNotIn(raw_tok, raw_disk)
            expected_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
            self.assertIn(expected_hash, raw_disk)

            listed = SA.list_tokens(data_root=root)
            self.assertEqual(len(listed), 1)
            self.assertNotIn("token", listed[0])
            self.assertNotIn("tokenHash", listed[0])
            self.assertNotIn(raw_tok, json.dumps(listed))
            self.assertNotIn(expected_hash, json.dumps(listed))

            # Root token always gets full admin scope
            p_root = SA.authenticate_token(root_tok, root_tok, data_root=root)
            self.assertIsNotNone(p_root)
            self.assertTrue(p_root.is_root)
            self.assertEqual(p_root.canonical_effective_scopes(), ["read", "run", "approve", "admin"])

            # Scoped token authenticates before expiry, fails after expiry
            p_ok = SA.authenticate_token(raw_tok, root_tok, data_root=root, now=minted["createdAt"] + 1.0)
            self.assertIsNotNone(p_ok)
            self.assertEqual(p_ok.token_id, minted["id"])
            self.assertEqual(p_ok.canonical_effective_scopes(), ["read", "run"])
            self.assertIsNone(SA.authenticate_token(raw_tok, root_tok, data_root=root, now=minted["expiresAt"] + 1.0))

            # Immediate revocation
            rev = SA.revoke_token(minted["id"], data_root=root)
            self.assertIsNotNone(rev)
            self.assertIsNotNone(rev["revokedAt"])
            self.assertFalse(rev["active"])
            self.assertIsNone(SA.authenticate_token(raw_tok, root_tok, data_root=root, now=minted["createdAt"] + 1.0))

    def test_tenant_validation_and_spec_isolation(self):
        for valid in ("a", "tenant-1", "org_42", "t" * 48):
            self.assertEqual(SA.validate_tenant_id(valid), valid)
        for bad in ("", "../etc", "a/b", "a\\b", "-lead", "_lead", "Upper", "dot.name", "a b", "t" * 49):
            with self.assertRaises(SA.ScopedAuthError):
                SA.validate_tenant_id(bad)

        with tempfile.TemporaryDirectory(prefix="m7-7-spec-") as td:
            base = Path(td).resolve()
            with patch.dict(os.environ, {"HARNESS_TOKEN": "leaked-parent-token", "HARNESS_AUTH_TOKEN": "leaked-2"}):
                spec_a = SA.build_tenant_instance_spec("tenant-a", base, port=0)
                spec_b = SA.build_tenant_instance_spec("tenant-b", base, port=0)

            self.assertEqual(spec_a["host"], "127.0.0.1")
            self.assertEqual(spec_a["dataDir"], (base / "tenants" / "tenant-a" / "data").resolve())
            self.assertEqual(spec_a["readyFile"], (base / "tenants" / "tenant-a" / "ready.json").resolve())
            self.assertEqual(spec_a["tokenFile"], (base / "tenants" / "tenant-a" / "data" / "api-token").resolve())
            self.assertNotEqual(spec_a["dataDir"], spec_b["dataDir"])
            self.assertNotEqual(spec_a["tokenFile"], spec_b["tokenFile"])
            self.assertEqual(spec_a["env"]["HARNESS_DATA"], str(spec_a["dataDir"]))
            self.assertNotIn("HARNESS_TOKEN", spec_a["env"])
            self.assertNotIn("HARNESS_AUTH_TOKEN", spec_a["env"])
            with self.assertRaises(SA.ScopedAuthError):
                SA.build_tenant_instance_spec("tenant-a", base, extra_env={"HARNESS_DATA": str(spec_b["dataDir"])})


class ScopedAuthRealServerMatrixTests(unittest.TestCase):
    """Real ephemeral localhost `bin/server.py` HTTP server tests for M7-7 & Batch 21 routes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m7-7-http-")
        self.addCleanup(self.tmp.cleanup)
        self.data_root = Path(self.tmp.name).resolve()
        self._prev_env_data = os.environ.get("HARNESS_DATA")
        self._prev_token = sv.TOKEN
        self._prev_root = sv.ROOT

        sv._bind_data_dir(self.data_root)
        self.root_token = "root-m7-7-fixture-token-0123456789"
        sv.TOKEN = self.root_token

        self.srv = sv.WorkbenchHTTPServer(("127.0.0.1", 0), sv.H)
        self.port = int(self.srv.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        sv._set_active_server(self.srv)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._teardown_server)

    def _teardown_server(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass
        self.thread.join(timeout=3.0)
        sv._set_active_server(None)
        sv.TOKEN = self._prev_token
        if self._prev_env_data is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = self._prev_env_data
        sv._bind_data_dir(self._prev_root)

    def _mint_via_api(self, scopes: list[str], *, label: str = "", ttl_sec=None, session_ids=None) -> dict:
        payload: dict = {"scopes": scopes, "label": label}
        if ttl_sec is not None:
            payload["ttlSec"] = ttl_sec
        if session_ids is not None:
            payload["sessionIds"] = session_ids
        code, body = _http_json("POST", f"{self.base_url}/api/v2/auth/tokens", token=self.root_token, body=payload)
        self.assertEqual(code, 201, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["token"].startswith("modot_st_"))
        return body

    def _create_thread(self, title: str = "Test Thread") -> str:
        code, body = _http_json(
            "POST", f"{self.base_url}/api/v2/conversations/threads", token=self.root_token, body={"title": title}
        )
        self.assertEqual(code, 200, body)
        return body["id"]

    def test_full_4x4_permission_matrix_and_combinations(self):
        sid = self._create_thread("Matrix Thread")
        tokens = {
            tier: self._mint_via_api([tier], label=f"tier-{tier}")
            for tier in ("read", "run", "approve", "admin")
        }

        # Verify whoami for root and all 4 tiers (both X-Harness-Token and Authorization: Bearer)
        c_root, b_root = _http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token=self.root_token, use_bearer=True)
        self.assertEqual(c_root, 200)
        self.assertTrue(b_root["isRoot"])
        self.assertIsNone(b_root["tokenId"])
        self.assertEqual(b_root["scopes"], ["read", "run", "approve", "admin"])

        expected_whoami = {
            "read": ["read"],
            "run": ["read", "run"],
            "approve": ["read", "approve"],
            "admin": ["read", "run", "approve", "admin"],
        }
        for tier, exp_scopes in expected_whoami.items():
            code, who = _http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token=tokens[tier]["token"], use_bearer=(tier == "approve"))
            self.assertEqual(code, 200, who)
            self.assertFalse(who["isRoot"])
            self.assertEqual(who["tokenId"], tokens[tier]["id"])
            self.assertEqual(who["scopes"], exp_scopes)

        # Complete 4 scopes x 4 endpoint tiers = 16 cells
        expected_matrix = {
            "read":    {"read": 200, "run": 403, "approve": 403, "admin": 403},
            "run":     {"read": 200, "run": 200, "approve": 403, "admin": 403},
            "approve": {"read": 200, "run": 403, "approve": 200, "admin": 403},
            "admin":   {"read": 200, "run": 200, "approve": 200, "admin": 200},
        }
        cells_checked = 0
        for tok_tier in ("read", "run", "approve", "admin"):
            raw_tok = tokens[tok_tier]["token"]
            for ep_tier in ("read", "run", "approve", "admin"):
                exp_code = expected_matrix[tok_tier][ep_tier]
                if ep_tier == "read":
                    status, resp = _http_json("GET", f"{self.base_url}/api/v2/conversations/threads", token=raw_tok)
                elif ep_tier == "run":
                    status, resp = _http_json(
                        "PUT",
                        f"{self.base_url}/api/v2/conversations/threads/{sid}/host-context",
                        token=raw_tok,
                        body={"tier": tok_tier},
                    )
                elif ep_tier == "approve":
                    req_id = f"req-matrix-{tok_tier}"
                    fp = f"fp-matrix-{tok_tier}"
                    _seed_pending_approval(req_id, sid, fp)
                    status, resp = _http_json(
                        "POST",
                        f"{self.base_url}/api/v2/permissions/requests/{req_id}/decide",
                        token=raw_tok,
                        body={"decision": "allow", "fingerprint": fp},
                    )
                else:
                    status, resp = _http_json("GET", f"{self.base_url}/api/v2/auth/tokens", token=raw_tok)

                self.assertEqual(status, exp_code, f"cell ({tok_tier} -> {ep_tier}): got {status} {resp}")
                if exp_code == 403:
                    self.assertFalse(resp["ok"])
                    self.assertEqual(resp["errorCode"], "insufficient_scope")
                    self.assertEqual(resp["requiredScope"], ep_tier)
                    self.assertEqual(resp["grantedScopes"], expected_whoami[tok_tier])
                cells_checked += 1
        self.assertEqual(cells_checked, 16)

        # Approval alias `/api/v2/approvals/<id>/decide` allows approve, denies run
        _seed_pending_approval("req-alias-1", sid, "fp-alias-1")
        c_run_app, b_run_app = _http_json(
            "POST", f"{self.base_url}/api/v2/approvals/req-alias-1/decide",
            token=tokens["run"]["token"], body={"decision": "deny", "fingerprint": "fp-alias-1"},
        )
        self.assertEqual(c_run_app, 403)
        self.assertEqual(b_run_app["requiredScope"], "approve")
        c_ok_app, b_ok_app = _http_json(
            "POST", f"{self.base_url}/api/v2/approvals/req-alias-1/decide",
            token=tokens["approve"]["token"], body={"decision": "deny", "fingerprint": "fp-alias-1"},
        )
        self.assertEqual(c_ok_app, 200, b_ok_app)

        # Fail-closed default: unknown mutating route denied (403, requiredScope="admin") for non-admin tokens
        for non_admin in ("read", "run", "approve"):
            c_unk, b_unk = _http_json(
                "POST", f"{self.base_url}/api/v2/unregistered/mutation", token=tokens[non_admin]["token"], body={}
            )
            self.assertEqual(c_unk, 403)
            self.assertEqual(b_unk["errorCode"], "insufficient_scope")
            self.assertEqual(b_unk["requiredScope"], "admin")

        # Explicit multi-scope combination ["read", "run", "approve"] (no admin)
        combo = self._mint_via_api(["read", "run", "approve"], label="combo")
        _seed_pending_approval("req-combo-1", sid, "fp-combo-1")
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/conversations/threads", token=combo["token"])[0], 200)
        self.assertEqual(
            _http_json("PUT", f"{self.base_url}/api/v2/conversations/threads/{sid}/host-context", token=combo["token"], body={"c": 1})[0],
            200,
        )
        self.assertEqual(
            _http_json(
                "POST", f"{self.base_url}/api/v2/permissions/requests/req-combo-1/decide",
                token=combo["token"], body={"decision": "allow", "fingerprint": "fp-combo-1"},
            )[0],
            200,
        )
        c_combo_adm, b_combo_adm = _http_json("GET", f"{self.base_url}/api/v2/auth/tokens", token=combo["token"])
        self.assertEqual(c_combo_adm, 403)
        self.assertEqual(b_combo_adm["requiredScope"], "admin")

    def test_session_ids_restriction_denies_foreign_sessions_and_approvals(self):
        sid_a = self._create_thread("Session Alpha")
        sid_b = self._create_thread("Session Beta")
        _seed_pending_approval("req-sess-a", sid_a, "fp-a")
        _seed_pending_approval("req-sess-b", sid_b, "fp-b")

        scoped = self._mint_via_api(["run", "approve"], label="only-alpha", session_ids=[sid_a])
        tok = scoped["token"]

        c_who, b_who = _http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token=tok)
        self.assertEqual(c_who, 200)
        self.assertEqual(b_who["sessionIds"], [sid_a])

        # Allowed session A
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/conversations/threads/{sid_a}", token=tok)[0], 200)
        self.assertEqual(
            _http_json("PUT", f"{self.base_url}/api/v2/conversations/threads/{sid_a}/host-context", token=tok, body={"ok": True})[0],
            200,
        )
        self.assertEqual(
            _http_json(
                "POST", f"{self.base_url}/api/v2/permissions/requests/req-sess-a/decide",
                token=tok, body={"decision": "allow", "fingerprint": "fp-a"},
            )[0],
            200,
        )

        # Foreign session B denied with 403 session_scope_denied (including decoy query/body spoof attempts)
        for method, path, body in (
            ("GET", f"/api/v2/conversations/threads/{sid_b}", None),
            ("PUT", f"/api/v2/conversations/threads/{sid_b}/host-context", {"bad": True}),
            ("GET", f"/api/v2/events/stream?sessionId={sid_b}", None),
            ("GET", f"/api/v2/events/stream?sessionId={sid_a}&sessionId={sid_b}", None),
            ("GET", "/api/v2/events/stream", None),
            ("POST", "/api/v2/permissions/requests/req-sess-b/decide", {"decision": "allow", "fingerprint": "fp-b"}),
            # Body-spoof bypass regression: decoy sessionId=sid_a with foreign requestId=req-sess-b
            ("POST", "/api/v2/permissions/decide", {"requestId": "req-sess-b", "sessionId": sid_a, "decision": "allow", "fingerprint": "fp-b"}),
            # Query-spoof bypass regression: decoy ?sessionId=sid_a with foreign requestId=req-sess-b
            ("POST", f"/api/v2/permissions/decide?sessionId={sid_a}", {"requestId": "req-sess-b", "decision": "allow", "fingerprint": "fp-b"}),
            # Query/body mismatch regressions on POST routes reading body session fields
            ("POST", f"/api/v2/events/trigger?sessionId={sid_a}", {"event": "demo", "sessionId": sid_b}),
            ("POST", f"/api/v2/events/trigger?sessionId={sid_a}", {"event": "demo", "threadId": sid_b}),
            ("POST", f"/api/grants?sessionId={sid_a}", {"act": "allow", "sig": "s1", "session": sid_b}),
            # Unowned/unknown approval ID must fail closed for session-scoped tokens
            ("POST", f"/api/v2/permissions/decide?sessionId={sid_a}", {"requestId": "req-nonexistent", "decision": "allow"}),
            ("GET", f"/api/v2/metrics/cache?sessionId={sid_b}", None),
        ):
            code, err = _http_json(method, self.base_url + path, token=tok, body=body)
            self.assertEqual(code, 403, f"{method} {path} -> {code} {err}")
            self.assertFalse(err["ok"])
            self.assertEqual(err["errorCode"], "session_scope_denied")

        # Verify req-sess-b remained untouched (still pending) after every spoof attempt
        with permissions.database() as db:
            row_b = json.loads(db.execute("SELECT data FROM requests WHERE id=?", ("req-sess-b",)).fetchone()[0])
        self.assertEqual(row_b["state"], "pending")

    def test_ttl_expiry_revocation_unauthenticated_and_zero_secret_leakage(self):
        # Unauthenticated checks
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/health")[0], 200)
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/health?full=1")[0], 401)
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/auth/whoami")[0], 401)
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token="modot_st_invalid")[0], 401)

        # TTL expiry -> 401
        short = self._mint_via_api(["read"], label="short-lived", ttl_sec=0.25)
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token=short["token"])[0], 200)
        time.sleep(0.35)
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token=short["token"])[0], 401)

        # Instant revocation + zero plaintext/hash exposure
        live = self._mint_via_api(["read"], label="revocable")
        raw_tok = live["token"]
        tok_id = live["id"]
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/health?full=1", token=raw_tok)[0], 200)

        store_text = (self.data_root / "security" / "scoped_tokens.json").read_text(encoding="utf-8")
        self.assertNotIn(raw_tok, store_text)

        c_list, b_list = _http_json("GET", f"{self.base_url}/api/v2/auth/tokens", token=self.root_token)
        self.assertEqual(c_list, 200)
        list_dump = json.dumps(b_list)
        self.assertNotIn(raw_tok, list_dump)
        self.assertNotIn("tokenHash", list_dump)
        self.assertNotIn(hashlib.sha256(raw_tok.encode("utf-8")).hexdigest(), list_dump)

        # Non-admin cannot revoke
        c_deny_del, _ = _http_json("DELETE", f"{self.base_url}/api/v2/auth/tokens/{tok_id}", token=raw_tok)
        self.assertEqual(c_deny_del, 403)

        # Admin revokes -> immediate 401
        c_del, b_del = _http_json("DELETE", f"{self.base_url}/api/v2/auth/tokens/{tok_id}", token=self.root_token)
        self.assertEqual(c_del, 200, b_del)
        self.assertTrue(b_del["revoked"])
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/auth/whoami", token=raw_tok)[0], 401)

    def test_batch21_plan_export_and_cache_routes_with_read_scope(self):
        from loop import cache_metrics, plan_todo

        sid = self._create_thread("Batch21 Real Routes")
        read_tok = self._mint_via_api(["read"], label="b21-reader")["token"]

        # Seed real plan, real conversation turn with synthetic secret + host-context, and real cache metric
        plan_todo.update_plan(sid, [{"id": "s1", "title": "Verify routes", "status": "done"}])
        sdir = sv._resolve_sid(sid)
        self.assertIsNotNone(sdir)
        synth_key = "sk" + "-test-0123456789abcdefghijkl"
        (sdir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "act": "user", "text": f"Hello with {synth_key}"}) + "\n"
            + json.dumps({"seq": 2, "act": "say", "text": "Handled safely"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            _http_json(
                "PUT", f"{self.base_url}/api/v2/conversations/threads/{sid}/host-context",
                token=self.root_token, body={"privateSlot": "host-context-only-secret"},
            )[0],
            200,
        )
        cache_metrics.record_turn(
            session_id=sid, model="gpt-5", input_tokens=10000, cache_read_tokens=8000, cache_write_tokens=1000, output_tokens=200
        )

        c_plan, b_plan = _http_json("GET", f"{self.base_url}/api/v2/conversations/threads/{sid}/plan", token=read_tok)
        self.assertEqual(c_plan, 200, b_plan)
        self.assertTrue(b_plan["ok"])
        self.assertEqual(b_plan["summary"]["percent"], 100)
        self.assertEqual(len(b_plan["items"]), 1)

        c_eg, b_eg = _http_json(
            "GET", f"{self.base_url}/api/v2/conversations/threads/{sid}/export?format=markdown", token=read_tok
        )
        self.assertEqual(c_eg, 200, b_eg)
        self.assertEqual(b_eg["format"], "markdown")
        self.assertNotIn(synth_key, b_eg["content"])
        self.assertNotIn("host-context-only-secret", b_eg["content"])
        self.assertGreater(b_eg["redactionCount"], 0)

        # POST /export MUST succeed with read-only token
        c_ep, b_ep = _http_json(
            "POST", f"{self.base_url}/api/v2/conversations/threads/{sid}/export",
            token=read_tok, body={"format": "html", "includeTools": False, "includePlan": True},
        )
        self.assertEqual(c_ep, 200, b_ep)
        self.assertEqual(b_ep["format"], "html")
        self.assertNotIn(synth_key, b_ep["content"])
        self.assertNotIn("host-context-only-secret", b_ep["content"])

        c_bad, b_bad = _http_json(
            "POST", f"{self.base_url}/api/v2/conversations/threads/{sid}/export",
            token=read_tok, body={"format": "pdf"},
        )
        self.assertEqual(c_bad, 400)
        self.assertEqual(b_bad["errorCode"], "invalid_format")

        c_cm, b_cm = _http_json("GET", f"{self.base_url}/api/v2/metrics/cache?sessionId={sid}&limitTurns=10", token=read_tok)
        self.assertEqual(c_cm, 200, b_cm)
        self.assertTrue(b_cm["ok"])
        self.assertGreaterEqual(b_cm["global"]["cacheReadTokens"], 8000)
        self.assertIsNotNone(b_cm["session"])


class MultiTenantProcessIsolationTests(unittest.TestCase):
    """Real multi-process isolation test spawning two headless `bin/server.py` tenant servers."""

    def test_two_isolated_tenant_servers_zero_cross_access_and_clean_shutdown(self):
        with tempfile.TemporaryDirectory(prefix="m7-7-tenants-") as td:
            base = Path(td).resolve()
            spec_a = SA.build_tenant_instance_spec("tenant-alpha", base, port=0, server_script=ROOT / "bin" / "server.py")
            spec_b = SA.build_tenant_instance_spec("tenant-beta", base, port=0, server_script=ROOT / "bin" / "server.py")

            inst_a = SA.launch_tenant_server(spec_a, timeout=25.0)
            self.addCleanup(
                SA.stop_tenant_server, inst_a["process"], base_url=inst_a["baseUrl"], root_token=inst_a["rootToken"]
            )
            inst_b = SA.launch_tenant_server(spec_b, timeout=25.0)
            self.addCleanup(
                SA.stop_tenant_server, inst_b["process"], base_url=inst_b["baseUrl"], root_token=inst_b["rootToken"]
            )

            self.assertNotEqual(inst_a["pid"], inst_b["pid"])
            self.assertNotEqual(inst_a["port"], inst_b["port"])
            self.assertEqual(inst_a["host"], "127.0.0.1")
            self.assertEqual(inst_b["host"], "127.0.0.1")
            self.assertNotEqual(inst_a["rootToken"], inst_b["rootToken"])

            # Cross-tenant root token rejection (401)
            self.assertEqual(_http_json("GET", f"{inst_a['baseUrl']}/api/v2/auth/whoami", token=inst_a["rootToken"])[0], 200)
            self.assertEqual(_http_json("GET", f"{inst_b['baseUrl']}/api/v2/auth/whoami", token=inst_a["rootToken"])[0], 401)
            self.assertEqual(_http_json("GET", f"{inst_a['baseUrl']}/api/v2/auth/whoami", token=inst_b["rootToken"])[0], 401)

            # Cross-tenant scoped token rejection (401)
            c_mint, minted_a = _http_json(
                "POST", f"{inst_a['baseUrl']}/api/v2/auth/tokens",
                token=inst_a["rootToken"], body={"scopes": ["read"], "label": "alpha-reader"},
            )
            self.assertEqual(c_mint, 201)
            self.assertEqual(_http_json("GET", f"{inst_a['baseUrl']}/api/v2/auth/whoami", token=minted_a["token"])[0], 200)
            self.assertEqual(_http_json("GET", f"{inst_b['baseUrl']}/api/v2/auth/whoami", token=minted_a["token"])[0], 401)

            # Tenant A thread + host-context NEVER visible on Tenant B
            c_th, th_a = _http_json(
                "POST", f"{inst_a['baseUrl']}/api/v2/conversations/threads",
                token=inst_a["rootToken"], body={"title": "Tenant Alpha Secret Thread"},
            )
            self.assertEqual(c_th, 200, th_a)
            sid_a = th_a["id"]
            c_hc, _ = _http_json(
                "PUT", f"{inst_a['baseUrl']}/api/v2/conversations/threads/{sid_a}/host-context",
                token=inst_a["rootToken"], body={"note": "alpha-only-context"},
            )
            self.assertEqual(c_hc, 200)

            c_list_a, list_a = _http_json("GET", f"{inst_a['baseUrl']}/api/v2/conversations/threads", token=inst_a["rootToken"])
            c_list_b, list_b = _http_json("GET", f"{inst_b['baseUrl']}/api/v2/conversations/threads", token=inst_b["rootToken"])
            self.assertEqual(c_list_a, 200)
            self.assertEqual(c_list_b, 200)
            self.assertEqual([t["id"] for t in list_a["threads"]], [sid_a])
            self.assertEqual(list_b["threads"], [])

            c_hc_b, hc_b = _http_json(
                "GET", f"{inst_b['baseUrl']}/api/v2/conversations/threads/{sid_a}/host-context", token=inst_b["rootToken"]
            )
            self.assertEqual(c_hc_b, 200)
            self.assertNotIn("alpha-only-context", json.dumps(hc_b))

            # Explicit graceful shutdown -> 0 orphan processes, ready files cleaned up
            SA.stop_tenant_server(inst_a["process"], base_url=inst_a["baseUrl"], root_token=inst_a["rootToken"])
            SA.stop_tenant_server(inst_b["process"], base_url=inst_b["baseUrl"], root_token=inst_b["rootToken"])
            self.assertIsNotNone(inst_a["process"].poll())
            self.assertIsNotNone(inst_b["process"].poll())
            self.assertEqual(inst_a["process"].returncode, 0)
            self.assertEqual(inst_b["process"].returncode, 0)
            self.assertFalse(inst_a["readyFile"].exists())
            self.assertFalse(inst_b["readyFile"].exists())


if __name__ == "__main__":
    unittest.main()
