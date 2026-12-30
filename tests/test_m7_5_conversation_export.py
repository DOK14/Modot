"""Batch 21 M7-5 comprehensive zero-leak redaction & export tests (Markdown & standalone HTML)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import unittest

from loop import conversation_export as CE
from loop import workbench as W


def _pem_block(label: str, body: str) -> str:
    head = "-----" + "BEGIN " + label + "-----"
    tail = "-----" + "END " + label + "-----"
    return f"{head}\n{body}\n{tail}"


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class TestM75ConversationExport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-m7-5-")
        self.root = Path(self._tmp.name)
        self._prev_data = os.environ.get("HARNESS_DATA")
        os.environ["HARNESS_DATA"] = str(self.root)

    def tearDown(self) -> None:
        if self._prev_data is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = self._prev_data
        self._tmp.cleanup()

    def _make_session_dir(self, sid: str = "sess-export-demo") -> Path:
        sdir = self.root / "runs" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        return sdir

    def test_adversarial_26_vector_zero_leak_matrix_markdown_and_html(self) -> None:
        """All 26+ adversarial secret, PII, sensitive-window, and XSS vectors have 0 leaks in MD & HTML."""
        sdir = self._make_session_dir("sess-adversarial-01")

        # Build 26 synthetic adversarial secrets/PII/XSS payloads
        v_openai = "sk-test" + "0123456789fakeopenai999"
        v_openai_proj = "sk-proj-test" + "0123456789fakeproj888"
        v_ghp = "ghp_test" + "0123456789fakeghptoken12"
        v_gh_pat = "github_pat_test" + "0123456789fakepat99999"
        v_google = "AIzaSyTest" + "0123456789FakeGoogleApiKey1234"
        v_aws_akia = "AKIATEST" + "0123456789AB"
        v_aws_asia = "ASIATEST" + "0123456789CD"
        v_slack = "xoxb-test" + "-0123456789-fake-slack"
        v_mmcp = "mmcp_test" + "_0123456789fakemcptok"
        v_scoped = "modot_st_test" + "_0123456789fakescoped"
        v_pem_body = "MIIEvFakeTestPayload0123456789SecretKeyBodyLine1"
        v_pem = _pem_block("PRIVATE KEY", v_pem_body)
        v_rsa_body = "MIIEpFakeRsaPayload0123456789SecretRsaBodyLine2"
        v_rsa_pem = _pem_block("RSA PRIVATE KEY", v_rsa_body)
        v_bearer_hdr = "tok_test_0123456789_bearer_hdr"
        v_bearer_raw = "tok_test_0123456789_bearer_raw"
        v_basic_b64 = "dGVzdHVzZXI6ZmFrZXBhc3MwMTIzNDU2Nzg5"
        v_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0MDEyMzQ1Njc4OSJ9.fakeSigTest0123456789"
        v_cookie_val = "session=fake_cookie_test_0123456789; csrf=fake_csrf_999"
        v_set_cookie_val = "sid=fake_setcookie_test_0123456789; HttpOnly; Path=/"
        v_x_api_key = "xapi_test_0123456789_secret"
        v_pg_pass = "PgFakeSecret0123456789"
        v_redis_pass = "RedisFakePass0123456789"
        v_mongo_pass = "MongoFakePass0123456789"
        v_query_secret = "QueryFakeSecret0123456789"
        v_win_path = r"C:\Users\alice\Documents\vault\notes.txt"
        v_win_escaped = r"C:\\Users\\bob\\AppData\\Local\\secret.log"
        v_mac_path = "/Users/alice/Projects/app/config.py"
        v_linux_path = "/home/bob/.ssh/config"
        v_pw_mgr_title = "1Password - Engineering Production Vault"
        v_pw_mgr_title2 = "Bitwarden - Personal Master Passwords"
        v_pw_mgr_title3 = "KeePassXC - corporate-secrets.kdbx"
        v_bank_title = "招商银行网上银行 - 个人账户总览"
        v_xss_script = "<script>alert(1)</script>"
        v_xss_img = "<img src=x onerror=alert(1)>"
        v_xss_svg = "<svg onload=alert(2)>"
        v_xss_js_uri = "javascript:alert(1)"

        # Write non-chat host-context sidecar AND inline host-context rows (must NEVER leak!)
        host_ctx_sentinel = "HOST_CONTEXT_PRIVATE_NEVER_EXPORT_987654"
        hc_dir = self.root / "host-context"
        hc_dir.mkdir(parents=True, exist_ok=True)
        (hc_dir / "sess-adversarial-01.json").write_text(
            json.dumps({"sessionId": "sess-adversarial-01", "context": {"secretNote": host_ctx_sentinel}}),
            encoding="utf-8",
        )
        (sdir / "host-context.json").write_text(
            json.dumps({"internal": host_ctx_sentinel}),
            encoding="utf-8",
        )

        # Write plan.json with secrets & XSS in title/note
        (sdir / "plan.json").write_text(
            json.dumps({
                "revision": 2,
                "items": [
                    {"id": "p1", "title": f"Rotate {v_openai_proj}", "status": "done", "note": f"Check {v_mac_path}"},
                    {"id": "p2", "title": f"Sanitize {v_xss_script}", "status": "in_progress", "note": f"[bad]({v_xss_js_uri})"},
                    {"id": "p3", "title": "Verify output", "status": "blocked", "note": f"Window: {v_pw_mgr_title3}"},
                    {"id": "p4", "title": "Final review", "status": "pending"},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        events = [
            {"act": "host_context", "text": host_ctx_sentinel},
            {"act": "user", "source": "host-context", "text": host_ctx_sentinel},
            {"act": "say", "metadata": {"hostContext": True}, "text": host_ctx_sentinel},
            {
                "act": "user",
                "t": "10:00:01",
                "text": (
                    f"Please debug keys: {v_openai}, {v_ghp}, {v_gh_pat}, {v_google}, "
                    f"{v_aws_akia}, {v_aws_asia}, {v_slack}, {v_mmcp}, {v_scoped}.\n"
                    f"Auth headers:\nAuthorization: Bearer {v_bearer_hdr}\n"
                    f"Authorization: Basic {v_basic_b64}\n"
                    f"Standalone Bearer {v_bearer_raw}\n"
                    f"JWT: {v_jwt}\n"
                    f"Cookie: {v_cookie_val}\n"
                    f"Set-Cookie: {v_set_cookie_val}\n"
                    f"X-API-Key: {v_x_api_key}\n"
                    f"DB URLs: postgres://dbuser:{v_pg_pass}@db.internal:5432/app "
                    f"redis://:{v_redis_pass}@cache.internal:6379/0 "
                    f"mongodb+srv://admin:{v_mongo_pass}@cluster.example/prod\n"
                    f"Query: https://api.example.com/v1/items?api_key={v_query_secret}&page=1"
                ),
            },
            {
                "act": "say",
                "t": "10:00:05",
                "model": "demo-model",
                "text": (
                    f"Found key:\n{v_pem}\n"
                    f"Paths: {v_win_path} | {v_win_escaped} | {v_mac_path} | {v_linux_path}\n"
                    f"Sensitive window: {v_pw_mgr_title}\n"
                    f"当前窗口：{v_bank_title}\n"
                    f"XSS probes: {v_xss_script} {v_xss_img} {v_xss_svg} [click]({v_xss_js_uri})"
                ),
            },
            {
                "act": "action",
                "action_id": "act-1",
                "tool": "desktop_observe",
                "state": "completed",
                "targetTitle": v_pw_mgr_title2,
                "targetExe": "Bitwarden.exe",
                "args": {
                    "targetTitle": v_pw_mgr_title2,
                    "targetExe": "Bitwarden.exe",
                    "api_key": "inline_arg_secret_test_0123456789",
                    "cookie": "arg_cookie_secret_test_0123456789",
                    "argv": ["curl", "-H", f"Authorization: Bearer {v_bearer_hdr}", "--password", "CliFlagPassTest0123"],
                },
                "result": {
                    "windows": [{"title": v_pw_mgr_title, "exe": "1password.exe"}],
                    "trace": f"Read {v_win_path}\n{v_rsa_pem}",
                },
            },
            {
                "act": "error",
                "t": "10:00:09",
                "error": f"Failed connecting to postgres://u:{v_pg_pass}@host/db with {v_openai} at {v_linux_path}",
            },
        ]
        _write_jsonl(sdir / "events.jsonl", events)

        adversarial_title = f"Debug {v_openai} {v_win_path} {v_xss_script}"
        md_res = CE.export_conversation(
            "sess-adversarial-01",
            fmt="markdown",
            include_tools=True,
            include_plan=True,
            title=adversarial_title,
        )
        html_res = CE.export_conversation(
            "sess-adversarial-01",
            fmt="html",
            include_tools=True,
            include_plan=True,
            title=adversarial_title,
        )

        # Contract & metadata assertions
        for res, expected_fmt, expected_ct, expected_ext in (
            (md_res, "markdown", "text/markdown; charset=utf-8", ".md"),
            (html_res, "html", "text/html; charset=utf-8", ".html"),
        ):
            self.assertTrue(res["ok"])
            self.assertEqual(res["sessionId"], "sess-adversarial-01")
            self.assertEqual(res["format"], expected_fmt)
            self.assertEqual(res["contentType"], expected_ct)
            self.assertTrue(res["filename"].endswith(expected_ext))
            self.assertGreater(res["redactionCount"], 20)
            self.assertEqual(res["messageCount"], 3)  # user + say + error; 3 host-context rows excluded!

            # Filename MUST NOT leak secrets, usernames, or HTML tags
            for bad_fn in (v_openai, "alice", "<script>", "alert(1)", ".."):
                self.assertNotIn(bad_fn, res["filename"])

        # ZERO LEAK assertions across BOTH Markdown AND HTML outputs!
        forbidden_leaks = [
            v_openai,
            v_openai_proj,
            v_ghp,
            v_gh_pat,
            v_google,
            v_aws_akia,
            v_aws_asia,
            v_slack,
            v_mmcp,
            v_scoped,
            v_pem_body,
            v_rsa_body,
            v_bearer_hdr,
            v_bearer_raw,
            v_basic_b64,
            v_jwt,
            "fake_cookie_test_0123456789",
            "fake_setcookie_test_0123456789",
            v_x_api_key,
            v_pg_pass,
            v_redis_pass,
            v_mongo_pass,
            v_query_secret,
            "inline_arg_secret_test_0123456789",
            "arg_cookie_secret_test_0123456789",
            "CliFlagPassTest0123",
            r"C:\Users\alice",
            r"C:\\Users\\bob",
            "/Users/alice",
            "/home/bob",
            "Engineering Production Vault",
            "Personal Master Passwords",
            "corporate-secrets.kdbx",
            "招商银行网上银行",
            "1password.exe",
            "Bitwarden.exe",
            host_ctx_sentinel,
            v_xss_script,
            v_xss_img,
            v_xss_svg,
            v_xss_js_uri,
        ]
        for label, content in (("markdown", md_res["content"]), ("html", html_res["content"])):
            for needle in forbidden_leaks:
                self.assertNotIn(needle, content, f"LEAKED {needle!r} in {label} export!")

        # Positive checks: home-path placeholder, redaction markers, plan & tool sections present
        self.assertIn("<USER_HOME>/", md_res["content"])
        self.assertIn("&lt;USER_HOME&gt;/", html_res["content"])
        self.assertIn("«凭据已遮", md_res["content"])
        self.assertIn("«凭据已遮", html_res["content"])
        self.assertIn("[已隐藏敏感窗口标题]", md_res["content"])
        self.assertIn("[已隐藏敏感窗口标题]", html_res["content"])
        self.assertIn("## Plan / 任务计划", md_res["content"])
        self.assertIn("<details>", md_res["content"])

        # Standalone HTML structural & zero-CDN/zero-JS invariants
        html_doc = html_res["content"]
        self.assertTrue(html_doc.startswith("<!DOCTYPE html>"))
        self.assertIn("Content-Security-Policy", html_doc)
        self.assertIn("prefers-color-scheme: dark", html_doc)
        self.assertNotRegex(html_doc, re.compile(r"<script\b", re.IGNORECASE))
        self.assertNotRegex(html_doc, re.compile(r"<img\b[^>]*onerror\s*=", re.IGNORECASE))
        self.assertNotRegex(html_doc, re.compile(r'href\s*=\s*["\']?\s*javascript:', re.IGNORECASE))
        self.assertNotRegex(html_doc, re.compile(r"<(?:link|script)\b[^>]*(?:href|src)\s*=\s*[\"']https?://", re.IGNORECASE))

    def test_nested_backticks_and_code_blocks_in_markdown_and_html(self) -> None:
        sdir = self._make_session_dir("sess-backticks")
        nested_code = "Outer snippet:\n```python\nprint('hi')\n```\nEnd"
        _write_jsonl(sdir / "events.jsonl", [
            {"act": "user", "text": "Show nested markdown code fence"},
            {"act": "say", "text": "````markdown\n" + nested_code + "\n````"},
            {
                "act": "action",
                "action_id": "a1",
                "tool": "read_file",
                "state": "completed",
                "output": nested_code,
            },
        ])
        md_res = CE.export_conversation(sdir, fmt="markdown")
        html_res = CE.export_conversation(sdir, fmt="html")
        # Tool output containing ``` MUST be fenced with >= 4 backticks (````)
        self.assertIn("````text\nOuter snippet:\n```python", md_res["content"])
        self.assertIn("<pre><code", html_res["content"])
        self.assertIn("print(&#x27;hi&#x27;)", html_res["content"])

    def test_include_tools_and_include_plan_toggles_and_plan_event_fallback(self) -> None:
        sdir = self._make_session_dir("sess-toggles")
        _write_jsonl(sdir / "events.jsonl", [
            {"act": "user", "text": "Start work"},
            {"act": "plan_updated", "items": [{"id": "1", "title": "Step One", "status": "done"}]},
            {"act": "action", "action_id": "t1", "tool": "run_cmd", "state": "running", "args": {"cmd": "echo ok"}},
            {"act": "action", "action_id": "t1", "tool": "run_cmd", "state": "completed", "output": "ok"},
            {"act": "say", "text": "Finished step one."},
        ])
        full_md = CE.export_conversation(sdir, fmt="markdown", include_tools=True, include_plan=True)
        self.assertIn("Step One", full_md["content"])
        self.assertIn("run_cmd", full_md["content"])
        self.assertEqual(full_md["content"].count("<details>"), 1, "action_id lifecycle rows must deduplicate")

        minimal_md = CE.export_conversation(sdir, fmt="markdown", include_tools=False, include_plan=False)
        self.assertNotIn("Step One", minimal_md["content"])
        self.assertNotIn("run_cmd", minimal_md["content"])
        self.assertNotIn("<details>", minimal_md["content"])
        self.assertEqual(minimal_md["messageCount"], 2)

    def test_session_json_fallback_and_host_context_exclusion(self) -> None:
        sdir = self._make_session_dir("sess-json-fallback")
        (sdir / "session.json").write_text(
            json.dumps({
                "title": "Fallback Session",
                "hostContext": {"secret": "NEVER_LEAK_SESSION_HOST_CTX"},
                "msgs": [
                    {"role": "system", "content": "internal system prompt"},
                    {"role": "host-context", "content": "NEVER_LEAK_ROLE_HOST_CTX"},
                    {"role": "user", "content": "Hello from /Users/alice/app"},
                    {"role": "assistant", "content": "Safe link [docs](https://example.com/docs) and [bad](javascript:alert(1))"},
                ],
            }),
            encoding="utf-8",
        )
        html_res = CE.export_conversation(sdir, fmt="html")
        self.assertEqual(html_res["messageCount"], 2)
        self.assertNotIn("NEVER_LEAK_SESSION_HOST_CTX", html_res["content"])
        self.assertNotIn("NEVER_LEAK_ROLE_HOST_CTX", html_res["content"])
        self.assertNotIn("internal system prompt", html_res["content"])
        self.assertNotIn("/Users/alice", html_res["content"])
        self.assertIn('href="https://example.com/docs"', html_res["content"])
        self.assertNotIn("javascript:alert", html_res["content"])

    def test_path_traversal_and_invalid_arguments_rejected(self) -> None:
        for bad_sid in ("", ".", "..", "../secret", "a/b", "a\\b"):
            with self.assertRaises(W.Problem) as ctx:
                CE.export_conversation(bad_sid)
            self.assertEqual(ctx.exception.status, 400)

        sdir = self._make_session_dir("sess-valid-fmt")
        _write_jsonl(sdir / "events.jsonl", [{"act": "user", "text": "hi"}])
        with self.assertRaises(W.Problem) as ctx_fmt:
            CE.export_conversation(sdir, fmt="pdf")
        self.assertEqual(ctx_fmt.exception.status, 400)

        with self.assertRaises(W.Problem) as ctx_missing:
            CE.export_conversation("nonexistent-session-xyz")
        self.assertEqual(ctx_missing.exception.status, 404)

    def test_streamed_delta_and_format_aliases(self) -> None:
        sdir = self._make_session_dir("sess-stream")
        _write_jsonl(sdir / "events.jsonl", [
            {"act": "user", "text": "Stream test"},
            {"act": "delta", "run_id": "r1", "text": "Part 1 "},
            {"act": "delta", "run_id": "r1", "text": "Part 2"},
        ])
        md_res = CE.export_conversation(sdir, fmt="md")
        html_res = CE.export_conversation(str(sdir), fmt="htm")
        self.assertEqual(md_res["format"], "markdown")
        self.assertEqual(html_res["format"], "html")
        self.assertIn("Part 1 Part 2", md_res["content"])
        self.assertIn("Part 1 Part 2", html_res["content"])
        self.assertEqual(md_res["redactionCount"], 0)
        self.assertEqual(html_res["redactionCount"], 0)

    def test_dap_named_secret_window_email_obfuscated_js_and_reserved_filename(self) -> None:
        sdir = self._make_session_dir("sess-edge-cases")
        _write_jsonl(sdir / "events.jsonl", [
            {"act": "user", "text": "窗口标题：alice.smith@example.com - Mail\nTry j a v a s c r i p t :alert(5)"},
            {
                "act": "action",
                "action_id": "dap-1",
                "tool": "<script>alert(3)</script>",
                "state": "completed",
                "args": {"name": "api_key", "value": "dap_secret_test_0123456789", "variablesReference": 7},
                "output": "<img src=x onerror=alert(4)>",
            },
        ])
        md_res = CE.export_conversation(sdir, fmt="markdown", title="CON")
        html_res = CE.export_conversation(sdir, fmt="html", title="NUL")
        self.assertEqual(md_res["filename"], "chat-CON-redacted.md")
        self.assertEqual(html_res["filename"], "chat-NUL-redacted.html")
        for out in (md_res["content"], html_res["content"]):
            self.assertNotIn("alice.smith@example.com", out)
            self.assertNotIn("dap_secret_test_0123456789", out)
            self.assertNotIn("<script>alert(3)</script>", out)
            self.assertNotIn("j a v a s c r i p t :alert(5)", out)
        self.assertNotIn("<img src=x onerror=alert(4)>", html_res["content"])
        self.assertIn('"variablesReference": 0', md_res["content"])
        self.assertGreater(md_res["redactionCount"], 0)

    def test_multiline_html_xss_bypass_blocked_in_markdown_and_html(self) -> None:
        """Multi-line <img\\nsrc=x\\nonerror=...> and <script\\n>...</script> must be escaped in MD & HTML."""
        sdir = self._make_session_dir("sess-multiline-xss")
        multiline_img = "<img\nsrc=x\nonerror=alert(1)>"
        multiline_script = "<script\n>alert(2)</script>"
        multiline_svg = "<svg\nonload=alert(3)>"
        multiline_js_uri = "java\nscript:alert(4)"
        _write_jsonl(sdir / "events.jsonl", [
            {
                "act": "user",
                "text": (
                    f"Before fence:\n{multiline_img}\n"
                    "```python\nprint('safe code block')\n```\n"
                    f"After fence:\n{multiline_script}\n{multiline_svg}\n{multiline_js_uri}"
                ),
            },
        ])
        md_res = CE.export_conversation(sdir, fmt="markdown")
        html_res = CE.export_conversation(sdir, fmt="html")

        for label, content in (("markdown", md_res["content"]), ("html", html_res["content"])):
            self.assertNotIn(multiline_img, content, f"Multi-line <img> XSS leaked in {label}")
            self.assertNotIn(multiline_script, content, f"Multi-line <script> XSS leaked in {label}")
            self.assertNotIn(multiline_svg, content, f"Multi-line <svg> XSS leaked in {label}")
            self.assertNotRegex(content, re.compile(r"<\s*script\b", re.IGNORECASE))
            self.assertNotRegex(content, re.compile(r"<\s*img\b[^>]*\bonerror\s*=", re.IGNORECASE | re.DOTALL))
            self.assertNotRegex(content, re.compile(r"<\s*svg\b[^>]*\bonload\s*=", re.IGNORECASE | re.DOTALL))
            self.assertNotRegex(content, re.compile(r"java\s*script\s*:\s*alert", re.IGNORECASE))

        # Verify safe fenced code block and escaped representation remain intact
        self.assertIn("print('safe code block')", md_res["content"])
        self.assertIn("&lt;img\nsrc=x\nonerror=alert(1)&gt;", md_res["content"])
        self.assertIn("&lt;script\n&gt;alert(2)&lt;/script&gt;", md_res["content"])


if __name__ == "__main__":
    unittest.main()
