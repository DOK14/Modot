#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M4-2 External CLI Contract Replay Fixtures, Declarative Failure Classification & Startup CLI Version Detection tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import cli_engines as CE  # noqa: E402
from loop.engines.common import (  # noqa: E402
    COMMON_FAILURE_RULES,
    CliEngineAdapter,
    ENGINE_IDS,
    FAILURE_CATEGORIES,
    FAILURE_CATEGORY_RETRYABLE,
    FailureCategory,
    FailureClassification,
    parse_cli_version,
)
from loop.engines import workbuddy as WB  # noqa: E402

FIXTURES_ROOT = ROOT / "tests" / "fixtures" / "cli"

_SECRET_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bghp_[0-9A-Za-z]{30,}\b"),
    re.compile(r"\bgho_[0-9A-Za-z]{30,}\b"),
    re.compile(r"\bxai-[0-9A-Za-z]{20,}\b"),
    re.compile(r"C:\\Users\\[^\\\"\s]+", re.I),
    re.compile(r"/Users/[^/\"\s]+"),
)


def _make_py_shim(root: Path, name: str, script_body: str) -> Path:
    py_file = root / f"{name}.py"
    py_file.write_text(script_body, encoding="utf-8")
    if sys.platform == "win32":
        shim = root / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_file}" %*\r\n', encoding="utf-8")
        return shim
    shim = root / f"{name}.sh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{py_file}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim


def _replay_fixture(fixture: dict) -> dict:
    engine_id = str(fixture["engine"]).strip().lower()
    adapter = CE.get_adapter(engine_id)
    state = CE._CliTurnState(
        engine_id=engine_id,
        adapter=adapter,
        eff_model="",
        resume_session_id="",
        started_at=time.monotonic(),
    )
    all_events: list[dict] = []
    orig_parse = adapter.parse_line

    def _capture_parse(raw: str) -> list[dict]:
        evs = orig_parse(raw)
        all_events.extend(evs)
        return evs

    adapter.parse_line = _capture_parse  # type: ignore[method-assign]
    stdout_lines = list(fixture.get("stdoutLines") or [])
    stderr_lines = list(fixture.get("stderrLines") or [])
    for line in stdout_lines:
        state.consume_line(line)

    text_out = CE._resolve_cli_text_output(
        state.final_message,
        state.message_chunks,
        state.chunks_after_final,
        stopped=False,
        segments=state.message_segments,
    )
    exit_code = int(fixture.get("exitCode", 0))
    ok = (exit_code == 0) and not (state.errors and not text_out)
    classification = None
    if not ok:
        classification = adapter.classify_failure(
            exit_code=exit_code,
            stdout="\n".join(stdout_lines),
            stderr="\n".join(stderr_lines),
            events=all_events,
        )
    return {
        "ok": ok,
        "exitCode": exit_code,
        "sessionId": state.external_session_id,
        "text": text_out,
        "stepCount": state.step_count,
        "usage": state.usage_total,
        "errors": list(state.errors),
        "events": all_events,
        "classification": classification,
    }


class TestM42ContractFixtures(unittest.TestCase):
    def setUp(self) -> None:
        WB.clear_workbuddy_auth_failure()
        CE.invalidate_engine_probe_cache()

    def tearDown(self) -> None:
        WB.clear_workbuddy_auth_failure()
        CE.invalidate_engine_probe_cache()

    def test_01_every_registered_engine_has_at_least_five_sanitized_fixtures(self) -> None:
        self.assertTrue(FIXTURES_ROOT.is_dir(), f"Missing fixtures directory: {FIXTURES_ROOT}")
        total_fixtures = 0
        for eid in ENGINE_IDS:
            edir = FIXTURES_ROOT / eid
            self.assertTrue(edir.is_dir(), f"Missing fixture directory for engine: {eid}")
            files = sorted(edir.glob("*.json"))
            self.assertGreaterEqual(
                len(files),
                5,
                f"Engine {eid} has only {len(files)} fixtures; minimum required is 5",
            )
            total_fixtures += len(files)
            for fpath in files:
                raw_text = fpath.read_text(encoding="utf-8")
                for pat in _SECRET_LEAK_PATTERNS:
                    self.assertIsNone(
                        pat.search(raw_text),
                        f"Fixture {fpath} matched forbidden secret/path pattern: {pat.pattern}",
                    )
                data = json.loads(raw_text)
                self.assertEqual(data.get("engine"), eid)
                self.assertIn("expected", data)
        self.assertGreaterEqual(total_fixtures, len(ENGINE_IDS) * 5)

    def test_02_every_registered_adapter_declares_rules_and_version_spec(self) -> None:
        for eid in ENGINE_IDS:
            adapter = CE.get_adapter(eid)
            self.assertTrue(
                isinstance(adapter.VERSION_ARGS, (tuple, list)) and len(adapter.VERSION_ARGS) >= 1,
                f"{eid} missing VERSION_ARGS",
            )
            self.assertTrue(
                isinstance(adapter.MIN_CLI_VERSION, tuple) and len(adapter.MIN_CLI_VERSION) >= 2,
                f"{eid} missing MIN_CLI_VERSION tuple",
            )
            self.assertGreaterEqual(
                len(adapter.FAILURE_RULES),
                5,
                f"{eid} must declare engine-specific FAILURE_RULES",
            )
            rule_cats = {r.category for r in adapter.FAILURE_RULES}
            for req_cat in (
                FailureCategory.AUTH_EXPIRED,
                FailureCategory.QUOTA,
                FailureCategory.RATE_LIMIT,
                FailureCategory.TRANSIENT,
                FailureCategory.CRASH,
                FailureCategory.VERSION_UNSUPPORTED,
            ):
                self.assertIn(req_cat, rule_cats, f"{eid} missing declarative rule for {req_cat.value}")

    def test_03_replay_all_contract_fixtures_through_real_adapters(self) -> None:
        replayed = 0
        seen_failure_categories: set[str] = set()
        for eid in ENGINE_IDS:
            edir = FIXTURES_ROOT / eid
            for fpath in sorted(edir.glob("*.json")):
                fixture = json.loads(fpath.read_text(encoding="utf-8"))
                exp = fixture["expected"]
                with self.subTest(engine=eid, fixture=fpath.name):
                    res = _replay_fixture(fixture)
                    self.assertEqual(res["ok"], exp["ok"], f"{eid}/{fpath.name} ok mismatch: {res}")
                    if "sessionId" in exp:
                        self.assertEqual(res["sessionId"], exp["sessionId"])
                    if "textExact" in exp:
                        self.assertEqual(res["text"], exp["textExact"])
                    for needle in exp.get("textContains") or []:
                        self.assertIn(needle, res["text"])
                    if "minSteps" in exp:
                        self.assertGreaterEqual(res["stepCount"], int(exp["minSteps"]))
                    if exp.get("hasUsage"):
                        usage = res["usage"]
                        self.assertGreater(
                            int(usage.get("inputTokens") or 0)
                            + int(usage.get("promptTokens") or 0)
                            + int(usage.get("outputTokens") or 0),
                            0,
                        )
                    if exp["ok"]:
                        self.assertIsNone(res["classification"])
                    else:
                        fc = res["classification"]
                        self.assertIsNotNone(fc)
                        self.assertEqual(fc.category.value, exp["failureCategory"])
                        self.assertEqual(fc.retryable, exp["retryable"])
                        self.assertEqual(fc.engine_id, eid)
                        seen_failure_categories.add(fc.category.value)
                        combined_err = "\n".join(res["errors"] + list(fixture.get("stderrLines") or []))
                        for needle in exp.get("errorContains") or []:
                            self.assertIn(needle, combined_err)
                    replayed += 1
        self.assertGreaterEqual(replayed, len(ENGINE_IDS) * 5)
        self.assertEqual(seen_failure_categories, set(FAILURE_CATEGORIES))


class TestM42FailureClassification(unittest.TestCase):
    def test_01_all_seven_canonical_categories_and_retryable_contract(self) -> None:
        self.assertEqual(
            set(FAILURE_CATEGORIES),
            {
                "auth_expired",
                "quota",
                "rate_limit",
                "transient",
                "crash",
                "version_unsupported",
                "unknown",
            },
        )
        expected_retryable = {
            FailureCategory.AUTH_EXPIRED: False,
            FailureCategory.QUOTA: False,
            FailureCategory.RATE_LIMIT: True,
            FailureCategory.TRANSIENT: True,
            FailureCategory.CRASH: False,
            FailureCategory.VERSION_UNSUPPORTED: False,
            FailureCategory.UNKNOWN: False,
        }
        self.assertEqual(FAILURE_CATEGORY_RETRYABLE, expected_retryable)

        adapter = CE.get_adapter("claude")
        samples = [
            (1, "", "401 Unauthorized: authentication_error OAuth token has expired", FailureCategory.AUTH_EXPIRED, False),
            (1, "", "billing_error: credit balance is too low", FailureCategory.QUOTA, False),
            (1, "", "HTTP 429 rate_limit_error: Too Many Requests", FailureCategory.RATE_LIMIT, True),
            (1, "", "503 Service Unavailable: ECONNRESET unexpected EOF", FailureCategory.TRANSIENT, True),
            (139, "", "Segmentation fault (core dumped)", FailureCategory.CRASH, False),
            (2, "", "error: unknown option '--strict-mcp-config' (version 0.1.0 is unsupported)", FailureCategory.VERSION_UNSUPPORTED, False),
            (1, "", "X-UNRECOGNIZED-99123: incomprehensible opaque blob", FailureCategory.UNKNOWN, False),
        ]
        for rc, out, err, want_cat, want_retry in samples:
            with self.subTest(category=want_cat.value):
                fc = adapter.classify_failure(rc, out, err)
                self.assertEqual(fc.category, want_cat)
                self.assertEqual(fc.retryable, want_retry)
                payload = fc.to_dict()
                self.assertEqual(payload["failureCategory"], want_cat.value)
                self.assertEqual(payload["retryable"], want_retry)

    def test_02_unrecognized_and_gibberish_formats_never_classify_as_retryable(self) -> None:
        gibberish_samples = [
            "",
            "flurble-blarg-9999 unexpected widget foo",
            "ERROR_CODE_ZZZ_0001: arbitrary proprietary failure",
            "!!!@@@###$$$%%%^^^&&&***",
            "line 500 failed syntax check in module bar",
            '{"weird_frame": true, "mystery": [1, 2, 3]}',
            "exit status 42 without details",
        ]
        for eid in ENGINE_IDS:
            adapter = CE.get_adapter(eid)
            for sample in gibberish_samples:
                fc = adapter.classify_failure(1, sample, sample)
                self.assertEqual(fc.category, FailureCategory.UNKNOWN, f"{eid} misclassified {sample!r} as {fc}")
                self.assertFalse(fc.retryable, f"{eid} falsely marked {sample!r} retryable!")

        # Guard invariant: constructing FailureClassification with retryable=True on non-retryable category forces False
        for non_retry_cat in (
            FailureCategory.AUTH_EXPIRED,
            FailureCategory.QUOTA,
            FailureCategory.CRASH,
            FailureCategory.VERSION_UNSUPPORTED,
            FailureCategory.UNKNOWN,
        ):
            forced = FailureClassification(category=non_retry_cat, retryable=True, reason="forced test")
            self.assertFalse(forced.retryable)

    def test_03_precedence_and_assistant_text_isolation(self) -> None:
        # 429 + monthly spending cap MUST classify as quota (non-retryable), NEVER rate_limit
        agy = CE.get_adapter("agy")
        fc_cap = agy.classify_failure(
            1,
            "",
            "429 RESOURCE_EXHAUSTED: Your project has exceeded its monthly spending cap",
        )
        self.assertEqual(fc_cap.category, FailureCategory.QUOTA)
        self.assertFalse(fc_cap.retryable)

        # AGY denied_actions MUST classify as unknown (non-retryable), even if text mentions 503
        fc_denied = agy.classify_failure(
            1,
            "",
            "AGY 在当前权限档位下被拒绝执行动作（run_command），工具摘要含 503",
        )
        self.assertEqual(fc_denied.category, FailureCategory.UNKNOWN)
        self.assertFalse(fc_denied.retryable)

        # Normal assistant JSON reply mentioning HTTP 503 MUST NOT poison unknown stderr into transient!
        claude = CE.get_adapter("claude")
        normal_stdout = json.dumps({
            "type": "assistant",
            "message": {
                "id": "m-normal",
                "content": [{"type": "text", "text": "HTTP 503 Service Unavailable usually means retry later."}],
            },
        })
        parsed_events = claude.parse_line(normal_stdout)
        fc_isolated = claude.classify_failure(
            1,
            normal_stdout,
            "OPAQUE-7777: completely unknown trailing diagnostic",
            events=parsed_events,
        )
        self.assertEqual(fc_isolated.category, FailureCategory.UNKNOWN)
        self.assertFalse(fc_isolated.retryable)

    def test_04_crash_exit_codes_without_stderr(self) -> None:
        adapter = CE.get_adapter("codex")
        for crash_rc in (134, 137, 139, -11, -1073741819):
            fc = adapter.classify_failure(crash_rc, "", "")
            self.assertEqual(fc.category, FailureCategory.CRASH)
            self.assertFalse(fc.retryable)
        # Generic exit code 1 or 2 with empty stderr must be unknown, NOT crash
        for generic_rc in (1, 2, 42):
            fc = adapter.classify_failure(generic_rc, "", "")
            self.assertEqual(fc.category, FailureCategory.UNKNOWN)
            self.assertFalse(fc.retryable)

    def test_05_classify_cli_transient_failure_uses_declarative_classifier(self) -> None:
        self.assertTrue(CE.classify_cli_transient_failure({"ok": False, "engine": "agy", "error": "HTTP 503 No capacity available"})[0])
        self.assertTrue(CE.classify_cli_transient_failure({"ok": False, "engine": "codex", "error": "429 Too Many Requests"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "engine": "agy", "error": "429 RESOURCE_EXHAUSTED: monthly spending cap"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "engine": "workbuddy", "error": "401 Authentication required. Please use /login"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "engine": "claude", "code": "version_unsupported", "error": "CLI version too old"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "engine": "gemini", "exitCode": 139, "error": "Segmentation fault"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "engine": "grok", "error": "ZORG-9999 unrecognized error"})[0])

    def test_06_run_cli_turn_exposes_failure_category_and_retryable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-m42-turn-") as td:
            tmp = Path(td)
            work = tmp / "ws"
            work.mkdir()
            shim_429 = _make_py_shim(
                tmp,
                "fake_codex_429",
                textwrap.dedent("""\
                    import json, sys
                    print(json.dumps({"type": "thread.started", "thread_id": "cx-t-429"}), flush=True)
                    print(json.dumps({"type": "turn.failed", "error": {"message": "HTTP 429 rate_limit_exceeded"}}), flush=True)
                    sys.exit(1)
                """),
            )
            shim_unk = _make_py_shim(
                tmp,
                "fake_codex_unk",
                textwrap.dedent("""\
                    import sys
                    sys.stderr.write("MYSTERY-ERR-888: unreadable internal code\\n")
                    sys.exit(1)
                """),
            )
            with mock.patch.dict(os.environ, {"HARNESS_CLI_ENGINES": str(tmp / "cfg.json"), "MODOT_CLI_WARM_DISABLED": "1"}):
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_429), True)):
                    res_429 = CE.run_cli_turn(
                        engine_id="codex",
                        prompt="hello",
                        cwd=work,
                        conversation_id="c-m42-1",
                        run_id="r-m42-1",
                        timeout_sec=10.0,
                    )
                self.assertFalse(res_429["ok"])
                self.assertEqual(res_429["failureCategory"], "rate_limit")
                self.assertTrue(res_429["retryable"])
                self.assertEqual(res_429["metrics"]["failureCategory"], "rate_limit")
                self.assertTrue(res_429["metrics"]["retryable"])
                self.assertTrue(CE.classify_cli_transient_failure(res_429)[0])

                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_unk), True)):
                    res_unk = CE.run_cli_turn(
                        engine_id="codex",
                        prompt="hello",
                        cwd=work,
                        conversation_id="c-m42-2",
                        run_id="r-m42-2",
                        timeout_sec=10.0,
                    )
                self.assertFalse(res_unk["ok"])
                self.assertEqual(res_unk["failureCategory"], "unknown")
                self.assertFalse(res_unk["retryable"])
                self.assertFalse(CE.classify_cli_transient_failure(res_unk)[0])


class TestM42VersionProbe(unittest.TestCase):
    def setUp(self) -> None:
        CE.invalidate_engine_probe_cache()

    def tearDown(self) -> None:
        CE.invalidate_engine_probe_cache()

    def test_01_parse_cli_version_formats(self) -> None:
        self.assertEqual(parse_cli_version("codex-cli 0.42.0"), (0, 42, 0))
        self.assertEqual(parse_cli_version("2.1.12 (Claude Code)"), (2, 1, 12))
        self.assertEqual(parse_cli_version("\x1b[32m@tencent-ai/codebuddy-code v1.4.2\x1b[0m"), (1, 4, 2))
        self.assertEqual(parse_cli_version("grok 2.0.25-beta.1\ncommit abcdef"), (2, 0, 25))
        self.assertEqual(parse_cli_version("0.1"), (0, 1, 0))
        self.assertEqual(parse_cli_version("node v22.11.0\nqwen-code 0.9.1"), (0, 9, 1))
        self.assertIsNone(parse_cli_version("dev-snapshot-unversioned"))
        self.assertIsNone(parse_cli_version("connected to 127.0.0.1"))
        self.assertIsNone(parse_cli_version(""))

    def test_02_supported_version_above_minimum_and_cached(self) -> None:
        calls = {"n": 0, "timeouts": []}

        def _runner(argv, *, exe_path="", timeout=3.0):
            calls["n"] += 1
            calls["timeouts"].append(timeout)
            return 0, "2.1.12 (Claude Code)", ""

        r1 = CE.probe_cli_version("claude", binary_path="/fake/claude", runner=_runner, timeout=10.0)
        r2 = CE.probe_cli_version("claude", binary_path="/fake/claude", runner=_runner, timeout=10.0)
        self.assertEqual(calls["n"], 1, "Second probe_cli_version call must hit cache")
        self.assertLessEqual(calls["timeouts"][0], 3.0, "Version probe timeout must be bounded <= 3s")
        self.assertEqual(r1["engineId"], "claude")
        self.assertEqual(r1["rawVersion"], "2.1.12 (Claude Code)")
        self.assertEqual(r1["parsedVersion"], (2, 1, 12))
        self.assertEqual(r1["minVersion"], CE.get_adapter("claude").MIN_CLI_VERSION)
        self.assertTrue(r1["supported"])
        self.assertIsNone(r1["failureCategory"])
        self.assertFalse(r1["retryable"])
        self.assertIsNone(r1["probeError"])
        self.assertEqual(r1, r2)

    def test_03_below_min_version_marks_version_unsupported_non_retryable(self) -> None:
        for eid in ENGINE_IDS:
            with self.subTest(engine=eid):
                res = CE.probe_cli_version(
                    eid,
                    binary_path=f"/fake/{eid}",
                    runner=lambda argv, _e=eid: (0, f"{_e} 0.0.1", ""),
                )
                self.assertEqual(res["engineId"], eid)
                self.assertEqual(res["parsedVersion"], (0, 0, 1))
                self.assertFalse(res["supported"])
                self.assertEqual(res["failureCategory"], "version_unsupported")
                self.assertFalse(res["retryable"])
                self.assertTrue(bool(res["probeError"]))

    def test_04_unparseable_and_timeout_probes_handled_gracefully(self) -> None:
        res_unparsed = CE.probe_cli_version(
            "gemini",
            binary_path="/fake/gemini",
            runner=lambda argv: (0, "gemini nightly-custom-build", ""),
        )
        self.assertTrue(res_unparsed["supported"])
        self.assertIsNone(res_unparsed["parsedVersion"])
        self.assertIsNone(res_unparsed["failureCategory"])
        self.assertEqual(res_unparsed["probeError"], "unparseable_version")

        def _timeout_runner(argv, *, exe_path="", timeout=3.0):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

        res_to = CE.probe_cli_version("codex", binary_path="/fake/codex", runner=_timeout_runner)
        self.assertTrue(res_to["supported"])
        self.assertIsNone(res_to["parsedVersion"])
        self.assertIsNone(res_to["failureCategory"])
        self.assertFalse(res_to["retryable"])
        self.assertIn("timeout", str(res_to["probeError"]).lower())

        res_to_rc = CE.probe_cli_version(
            "grok",
            binary_path="/fake/grok",
            runner=lambda argv: (-1, "", "command timed out"),
        )
        self.assertTrue(res_to_rc["supported"])
        self.assertIsNone(res_to_rc["failureCategory"])
        self.assertIn("timeout", str(res_to_rc["probeError"]).lower())

    def test_05_probe_engine_and_run_cli_turn_wire_version_unsupported(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-m42-ver-") as td:
            tmp = Path(td)
            work = tmp / "ws"
            work.mkdir()
            fake_exe = str(tmp / "claude.cmd")
            with mock.patch.dict(os.environ, {"HARNESS_CLI_ENGINES": str(tmp / "cfg.json"), "MODOT_CLI_WARM_DISABLED": "1"}), \
                 mock.patch.object(CE, "detect_executable", return_value=(fake_exe, True)), \
                 mock.patch.object(CE, "read_user_path", return_value=str(tmp)), \
                 mock.patch.object(CE, "_run_quick_cmd", return_value=(0, "0.1.0 (Claude Code)", "")), \
                 mock.patch.object(CE.ClaudeAdapter, "check_auth_status", return_value={"authenticated": True, "source": "mock", "detail": "ok"}):
                row = CE.probe_engine("claude", force=True)
                self.assertEqual(row["version"], "0.1.0 (Claude Code)")
                self.assertFalse(row["versionSupported"])
                self.assertEqual(row["failureCategory"], "version_unsupported")
                self.assertEqual(row["versionInfo"]["failureCategory"], "version_unsupported")
                self.assertFalse(row["versionInfo"]["retryable"])

                # Cached version_unsupported blocks run_cli_turn immediately with non-retryable version_unsupported
                turn_res = CE.run_cli_turn(
                    engine_id="claude",
                    prompt="hi",
                    cwd=work,
                    conversation_id="c-m42-ver",
                    run_id="r-m42-ver",
                )
                self.assertFalse(turn_res["ok"])
                self.assertEqual(turn_res["code"], "version_unsupported")
                self.assertEqual(turn_res["failureCategory"], "version_unsupported")
                self.assertFalse(turn_res["retryable"])
                self.assertFalse(CE.classify_cli_transient_failure(turn_res)[0])

    def test_06_runtime_unsupported_version_failure_and_cache_invalidation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-m42-rtver-") as td:
            tmp = Path(td)
            work = tmp / "ws"
            work.mkdir()
            shim_old = _make_py_shim(
                tmp,
                "fake_claude_old",
                textwrap.dedent("""\
                    import sys
                    sys.stderr.write("error: unknown option '--strict-mcp-config' (claude code version 0.1.2 is unsupported)\\n")
                    sys.exit(2)
                """),
            )
            with mock.patch.dict(os.environ, {"HARNESS_CLI_ENGINES": str(tmp / "cfg.json"), "MODOT_CLI_WARM_DISABLED": "1"}), \
                 mock.patch.object(CE, "detect_executable", return_value=(str(shim_old), True)):
                # Non-blocking cache miss returns None without spawning subprocess
                self.assertIsNone(CE.get_cached_cli_version("claude", str(shim_old)))
                res = CE.run_cli_turn(
                    engine_id="claude",
                    prompt="hi",
                    cwd=work,
                    conversation_id="c-m42-rtver",
                    run_id="r-m42-rtver",
                    timeout_sec=10.0,
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "version_unsupported")
            self.assertEqual(res["failureCategory"], "version_unsupported")
            self.assertFalse(res["retryable"])
            self.assertFalse(CE.classify_cli_transient_failure(res)[0])

            # Cache population + explicit invalidation
            with mock.patch.object(CE, "_run_quick_cmd", return_value=(0, "2.2.0 (Claude Code)", "")) as m_cmd:
                v1 = CE.probe_cli_version("claude", binary_path=str(shim_old))
                v2 = CE.probe_cli_version("claude", binary_path=str(shim_old))
                self.assertEqual(m_cmd.call_count, 1)
                self.assertEqual(v1["parsedVersion"], (2, 2, 0))
                self.assertEqual(v1, v2)
                self.assertIsNotNone(CE.get_cached_cli_version("claude", str(shim_old)))
                CE.invalidate_engine_probe_cache("claude")
                self.assertIsNone(CE.get_cached_cli_version("claude", str(shim_old)))

    def test_07_not_installed_probe_and_custom_generic_adapter(self) -> None:
        with mock.patch.object(CE, "detect_executable", return_value=("", False)):
            res = CE.probe_cli_version("codex")
        self.assertFalse(res["supported"])
        self.assertIsNone(res["parsedVersion"])
        self.assertIsNone(res["failureCategory"])
        self.assertFalse(res["retryable"])
        self.assertEqual(res["probeError"], "cli_not_installed")

        custom = CE.GenericCliAdapter({"id": "mycli", "versionArgs": ["-V"], "minVersion": "1.2.0"})
        self.assertEqual(custom.VERSION_ARGS, ("-V",))
        self.assertEqual(custom.MIN_CLI_VERSION, (1, 2, 0))
        res_old = CE.probe_cli_version("mycli", binary_path="/fake/mycli", runner=lambda argv: (0, "mycli 1.1.9", ""), adapter=custom)
        self.assertFalse(res_old["supported"])
        self.assertEqual(res_old["failureCategory"], "version_unsupported")
        self.assertFalse(res_old["retryable"])
        fc_unk = custom.classify_failure(1, "", "custom-gibberish-error-xyz")
        self.assertEqual(fc_unk.category, FailureCategory.UNKNOWN)
        self.assertFalse(fc_unk.retryable)


if __name__ == "__main__":
    unittest.main()
