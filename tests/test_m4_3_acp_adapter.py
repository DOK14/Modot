#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M4-3 ACP-First Universal Engine Adapter & Declarative Capabilities comprehensive verification suite."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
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
from loop import cli_warm_pool as CWP  # noqa: E402
from loop.engines import acp_turn as ACP_TURN  # noqa: E402
from loop.engines import agy as AGY  # noqa: E402
from loop.engines import workbuddy as WB  # noqa: E402
from loop.engines.acp_base import (  # noqa: E402
    AcpEngineAdapter,
    AcpEngineSpec,
    EngineCapabilities,
    translate_acp_update_to_ir,
)
from loop.engines.common import (  # noqa: E402
    CliEngineAdapter,
    ENGINE_IDS,
    FAILURE_CATEGORIES,
    FailureCategory,
)

FIXTURES_ROOT = ROOT / "tests" / "fixtures" / "cli"
ALL_12_ENGINE_IDS = frozenset({
    "codex", "agy", "workbuddy", "grok",
    "claude", "cursor", "gemini", "copilot",
    "kimi", "qwen", "opencode", "qoder",
})

_VALID_PROTOCOLS = frozenset({"acp", "stream_json", "codex_exec", "cli_oneshot"})
_VALID_WARM_KINDS = frozenset({"acp", "stream_json", "codex", "none"})
_VALID_PROMPT_STYLES = frozenset({"acp", "stream_json", "codex", "copilot", "grok", "generic"})
_VALID_TERMINAL_STYLES = frozenset({
    "nested_status_result", "turn_lifecycle", "stream_json_result",
    "data_envelope_result", "end_or_result", "generic_result",
})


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


def _find_hardcoded_engine_comparisons(file_path: Path) -> list[tuple[int, str, list[str]]]:
    """Scan Python AST for any comparison (==, !=, in, not in) or match literal against the 12 engine IDs."""
    lines = file_path.read_text(encoding="utf-8").splitlines()
    tree = ast.parse("\n".join(lines), filename=str(file_path))
    hits: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            ops = tuple(type(op) for op in node.ops)
            if any(op in (ast.Eq, ast.NotEq, ast.In, ast.NotIn) for op in ops):
                matched = [
                    n.value
                    for n in ast.walk(node)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in ALL_12_ENGINE_IDS
                ]
                if matched:
                    hits.append((node.lineno, lines[node.lineno - 1].strip(), matched))
        elif hasattr(ast, "MatchValue") and isinstance(node, ast.MatchValue):
            val = getattr(node, "value", None)
            if isinstance(val, ast.Constant) and isinstance(val.value, str) and val.value in ALL_12_ENGINE_IDS:
                hits.append((node.lineno, lines[node.lineno - 1].strip(), [val.value]))
    return hits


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

    def _capture(raw: str) -> list[dict]:
        evs = orig_parse(raw)
        all_events.extend(evs)
        return evs

    adapter.parse_line = _capture  # type: ignore[method-assign]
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


# ═══════════════════════════════════════════════════════════════════════════
# Test 1: Static AST Gate — 0 hardcoded engine-ID branches
# ═══════════════════════════════════════════════════════════════════════════


class TestM43StaticAstGate(unittest.TestCase):
    def test_01_zero_hardcoded_engine_id_branches_in_cli_engines(self) -> None:
        hits = _find_hardcoded_engine_comparisons(ROOT / "loop" / "cli_engines.py")
        self.assertEqual(hits, [], f"Found hardcoded engine-ID comparisons in loop/cli_engines.py: {hits}")

    def test_02_zero_hardcoded_engine_id_branches_in_cli_warm_pool(self) -> None:
        hits = _find_hardcoded_engine_comparisons(ROOT / "loop" / "cli_warm_pool.py")
        self.assertEqual(hits, [], f"Found hardcoded engine-ID comparisons in loop/cli_warm_pool.py: {hits}")

    def test_03_zero_hardcoded_engine_id_branches_in_acp_turn(self) -> None:
        hits = _find_hardcoded_engine_comparisons(ROOT / "loop" / "engines" / "acp_turn.py")
        self.assertEqual(hits, [], f"Found hardcoded engine-ID comparisons in loop/engines/acp_turn.py: {hits}")


# ═══════════════════════════════════════════════════════════════════════════
# Test 2: Declarative EngineCapabilities & AcpEngineSpec / AcpEngineAdapter
# ═══════════════════════════════════════════════════════════════════════════


class TestM43CapabilitiesAndAcpSpec(unittest.TestCase):
    def test_01_every_registered_adapter_declares_valid_frozen_capabilities(self) -> None:
        self.assertEqual(frozenset(ENGINE_IDS), ALL_12_ENGINE_IDS)
        acp_engines: set[str] = set()
        for eid in ENGINE_IDS:
            adapter = CE.get_adapter(eid)
            caps = adapter.capabilities
            self.assertIsInstance(caps, EngineCapabilities, f"{eid} missing EngineCapabilities")
            self.assertIn(caps.protocol, _VALID_PROTOCOLS, f"{eid} invalid protocol: {caps.protocol}")
            self.assertIn(caps.warm_pool_kind, _VALID_WARM_KINDS, f"{eid} invalid warm_pool_kind: {caps.warm_pool_kind}")
            self.assertIn(caps.prompt_delivery_style, _VALID_PROMPT_STYLES, f"{eid} invalid prompt_delivery_style")
            self.assertIn(caps.terminal_event_style, _VALID_TERMINAL_STYLES, f"{eid} invalid terminal_event_style")
            with self.assertRaises(Exception):
                caps.protocol = "mutated"  # type: ignore[misc]
            if caps.supports_acp:
                acp_engines.add(eid)
                self.assertIsInstance(adapter, AcpEngineAdapter, f"ACP-capable {eid} must inherit AcpEngineAdapter")
                spec = adapter.acp_spec
                self.assertIsInstance(spec, AcpEngineSpec, f"ACP-capable {eid} must declare AcpEngineSpec")
                self.assertTrue(len(spec.acp_args) >= 1, f"{eid} ACP_SPEC.acp_args must be non-empty")
                self.assertTrue(spec.legacy_fallback_supported, f"{eid} must preserve legacy fallback")
                with self.assertRaises(Exception):
                    spec.acp_args = ()  # type: ignore[misc]

        self.assertEqual(acp_engines, {"agy", "workbuddy"})

        generic = CE.GenericCliAdapter({"id": "custom-cli", "executablePath": "custom.exe"})
        self.assertIsInstance(generic.capabilities, EngineCapabilities)
        self.assertFalse(generic.capabilities.supports_acp)
        self.assertEqual(generic.capabilities.warm_pool_kind, "none")

    def test_02_declarative_acp_command_builder_supports_all_mcp_injection_modes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-m43-spec-") as td:
            work = Path(td) / "work"
            extra = Path(td) / "extra"
            work.mkdir()
            extra.mkdir()
            mcp_cmd = [sys.executable, "-m", "loop.modot_mcp_server"]
            mcp_env = {"MODOT_MCP_TOKEN": "tok-spec-test"}

            # 1. workspace_overlay (AGY)
            hooks: list = []
            tfiles: list[Path] = []
            agy = CE.get_adapter("agy")
            argv_agy, srv_agy = agy.build_acp_command(
                "agy.exe", cwd=str(work), mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env,
                temp_files=tfiles, cleanup_hooks=hooks, extra_read_dirs=[str(extra)],
            )
            self.assertEqual(srv_agy, [])
            self.assertIn("acp", argv_agy)
            self.assertIn("--sandbox", argv_agy)
            self.assertIn(str(extra.resolve()), argv_agy)
            self.assertTrue((work / ".agents" / "mcp_config.json").is_file())
            for hk in hooks:
                hk()
            self.assertFalse((work / ".agents" / "mcp_config.json").exists())

            # 2. temp_mcp_config (WorkBuddy)
            wb_tfiles: list[Path] = []
            wb = CE.get_adapter("workbuddy")
            argv_wb, srv_wb = wb.build_acp_command(
                "codebuddy.exe", cwd=str(work), mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env,
                temp_files=wb_tfiles, cleanup_hooks=[], extra_read_dirs=[str(extra)],
            )
            self.assertEqual(srv_wb, [])
            self.assertIn("--acp", argv_wb)
            self.assertIn("--strict-mcp-config", argv_wb)
            self.assertIn("mcp__modot__*", argv_wb)
            self.assertEqual(len(wb_tfiles), 1)
            self.assertTrue(wb_tfiles[0].is_file())
            wb_tfiles[0].unlink(missing_ok=True)

            # 3. session_params (new declarative ACP adapter subclass with zero orchestration edits)
            class _SessionParamAcpAdapter(AcpEngineAdapter):
                engine_id = "demo_acp"
                ACP_SPEC = AcpEngineSpec(
                    acp_args=("--acp-stdio",),
                    step_title_prefix="DemoACP · ",
                    mcp_injection_mode="session_params",
                    supports_approval_turn=True,
                )

            demo = _SessionParamAcpAdapter()
            argv_d, srv_d = demo.build_acp_command(
                "demo.exe", cwd=str(work), mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env,
                extra_read_dirs=[str(extra)],
            )
            self.assertIn("--acp-stdio", argv_d)
            self.assertEqual(len(srv_d), 1)
            self.assertEqual(srv_d[0]["name"], "modot")
            self.assertEqual(srv_d[0]["command"], sys.executable)

    def test_03_declarative_aliases_resolve_identically(self) -> None:
        cases = [
            ("antigravity", "agy"),
            ("codebuddy", "workbuddy"),
            ("cbc", "workbuddy"),
            ("claude-code", "claude"),
            ("cursor-agent", "cursor"),
            ("gemini-cli", "gemini"),
            ("github-copilot", "copilot"),
            ("kimi-code", "kimi"),
            ("qwen-code", "qwen"),
            ("qodercli", "qoder"),
            ("iflow", "qoder"),
        ]
        for alias, expected_eid in cases:
            resolved = CE.resolve_engine_choice(alias, "m-test", "high")
            self.assertIsNotNone(resolved, f"Alias {alias} failed to resolve")
            self.assertEqual(resolved["engine"], expected_eid)
            self.assertEqual(resolved["kind"], "cli")


# ═══════════════════════════════════════════════════════════════════════════
# Test 3: Universal AcpEngineAdapter ACP-First + Automatic Legacy Fallback
# ═══════════════════════════════════════════════════════════════════════════


class TestM43AcpFirstAndLegacyFallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-m43-acp-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_CLI_ENGINES": str(self.tmp / "cli_engines.json"),
                "MODOT_CLI_WARM_DISABLED": "1",
                "MODOT_CLI_ACP_DISABLED": "0",
                "MODOT_CLI_ACP_ASK_DISABLED": "0",
            },
        )
        self._env.start()
        WB.clear_workbuddy_auth_failure()

    def tearDown(self) -> None:
        WB.clear_workbuddy_auth_failure()
        self._env.stop()
        self._tmp.cleanup()

    def _make_dual_mode_shim(self, name: str, engine: str, *, acp_fail_mode: str = "ok") -> Path:
        """Create a real subprocess shim supporting BOTH ACP JSON-RPC and legacy stream-json."""
        body = textwrap.dedent(f"""\
            import json, sys

            engine = {engine!r}
            acp_fail_mode = {acp_fail_mode!r}
            args = sys.argv[1:]
            is_acp = ("acp" in args) or ("--acp" in args)

            if is_acp:
                if acp_fail_mode == "handshake_exit":
                    sys.stderr.write("ACP unsupported in legacy binary\\n")
                    sys.exit(2)
                if acp_fail_mode == "bad_json":
                    print("NOT JSON-RPC", flush=True)
                    sys.exit(0)
                for raw in sys.stdin:
                    s = raw.strip()
                    if not s:
                        continue
                    msg = json.loads(s)
                    m = msg.get("method")
                    rid = msg.get("id")
                    if m == "initialize":
                        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1}}}}), flush=True)
                    elif m == "session/new":
                        print(json.dumps({{
                            "jsonrpc": "2.0", "id": rid,
                            "result": {{"sessionId": f"{{engine}}-acp-s1", "models": {{"currentModelId": "m1", "availableModels": [{{"modelId": "m1", "name": "M1"}}]}}}},
                        }}), flush=True)
                    elif m == "session/prompt":
                        print(json.dumps({{
                            "jsonrpc": "2.0", "method": "session/update",
                            "params": {{"update": {{"sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {{"text": "PARITY_OUTPUT_OK"}}}}}},
                        }}), flush=True)
                        print(json.dumps({{
                            "jsonrpc": "2.0", "id": rid,
                            "result": {{"usage": {{"inputTokens": 10, "outputTokens": 5}}}},
                        }}), flush=True)
                        break
            else:
                if engine == "agy":
                    print(json.dumps({{"event": "init", "conversation_id": "agy-legacy-s1"}}), flush=True)
                    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "conversation_id": "agy-legacy-s1", "response": "PARITY_OUTPUT_OK", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}}}), flush=True)
                else:
                    print(json.dumps({{"type": "assistant", "session_id": "wb-legacy-s1", "message": {{"id": "m1", "stop_reason": "end_turn", "content": [{{"type": "text", "text": "PARITY_OUTPUT_OK"}}]}}}}, ensure_ascii=False), flush=True)
                    print(json.dumps({{"type": "result", "subtype": "success", "session_id": "wb-legacy-s1", "result": "PARITY_OUTPUT_OK", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}, ensure_ascii=False), flush=True)
        """)
        return _make_py_shim(self.tmp, name, body)

    def test_01_acp_first_executes_acp_and_fallback_matches_output_on_handshake_failure_or_disable(self) -> None:
        for eid in ("agy", "workbuddy"):
            with self.subTest(engine=eid):
                # 1) ACP-first succeeds via ACP protocol
                shim_ok = self._make_dual_mode_shim(f"dual_ok_{eid}", eid, acp_fail_mode="ok")
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_ok), True)):
                    res_acp = CE.run_cli_turn(
                        engine_id=eid,
                        prompt="hello parity",
                        cwd=self.work,
                        conversation_id=f"conv-acp-ok-{eid}",
                        run_id=f"run-acp-ok-{eid}",
                        permission_mode="ask",
                        timeout_sec=10.0,
                    )
                self.assertTrue(res_acp.get("ok"), res_acp)
                self.assertEqual((res_acp.get("metrics") or {}).get("mode"), "acp")
                self.assertEqual(res_acp.get("text"), "PARITY_OUTPUT_OK")

                # 2) ACP handshake fails -> automatic fallback to legacy parser with IDENTICAL output
                shim_fb = self._make_dual_mode_shim(f"dual_fb_{eid}", eid, acp_fail_mode="handshake_exit")
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_fb), True)):
                    res_fb = CE.run_cli_turn(
                        engine_id=eid,
                        prompt="hello parity",
                        cwd=self.work,
                        conversation_id=f"conv-acp-fb-{eid}",
                        run_id=f"run-acp-fb-{eid}",
                        permission_mode="ask",
                        timeout_sec=10.0,
                    )
                self.assertTrue(res_fb.get("ok"), res_fb)
                self.assertEqual((res_fb.get("metrics") or {}).get("mode"), "oneshot")
                self.assertEqual(res_fb.get("text"), res_acp.get("text"))

                # 3) ACP launch raises OSError -> automatic fallback to legacy parser with IDENTICAL output
                real_popen = ACP_TURN.subprocess.Popen

                def _fail_acp_popen(argv, *args, **kwargs):
                    if any(str(a) in {"acp", "--acp"} for a in argv):
                        raise OSError("acp spawn failed")
                    return real_popen(argv, *args, **kwargs)

                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_ok), True)), \
                     mock.patch.object(ACP_TURN.subprocess, "Popen", side_effect=_fail_acp_popen):
                    res_ose = CE.run_cli_turn(
                        engine_id=eid,
                        prompt="hello parity",
                        cwd=self.work,
                        conversation_id=f"conv-acp-ose-{eid}",
                        run_id=f"run-acp-ose-{eid}",
                        permission_mode="ask",
                        timeout_sec=10.0,
                    )
                self.assertTrue(res_ose.get("ok"), res_ose)
                self.assertEqual((res_ose.get("metrics") or {}).get("mode"), "oneshot")
                self.assertEqual(res_ose.get("text"), res_acp.get("text"))

                # 4) ACP disabled via MODOT_CLI_ACP_DISABLED=1 -> bypasses ACP cleanly to legacy parser
                with mock.patch.dict(os.environ, {"MODOT_CLI_ACP_DISABLED": "1"}), \
                     mock.patch.object(CE, "detect_executable", return_value=(str(shim_ok), True)):
                    res_dis = CE.run_cli_turn(
                        engine_id=eid,
                        prompt="hello parity",
                        cwd=self.work,
                        conversation_id=f"conv-acp-dis-{eid}",
                        run_id=f"run-acp-dis-{eid}",
                        permission_mode="ask",
                        timeout_sec=10.0,
                    )
                self.assertTrue(res_dis.get("ok"), res_dis)
                self.assertEqual((res_dis.get("metrics") or {}).get("mode"), "oneshot")
                self.assertEqual(res_dis.get("text"), res_acp.get("text"))

    def test_02_acp_adapter_parse_line_handles_both_acp_jsonrpc_and_legacy_stream_json(self) -> None:
        agy = CE.get_adapter("agy")
        wb = CE.get_adapter("workbuddy")

        acp_thought = json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "analyzing"}}},
        })
        acp_msg = json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {"text": "done"}}},
        })
        acp_tool = json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc1", "name": "custom_tool", "status": "running"}},
        })

        for adp, want_prefix in ((agy, "AGY · "), (wb, "WorkBuddy · ")):
            ev_t = adp.parse_line(acp_thought)
            self.assertEqual(ev_t[0]["type"], "thought")
            self.assertEqual(ev_t[0]["text"], "analyzing")

            ev_m = adp.parse_line(acp_msg)
            self.assertEqual(ev_m[0]["type"], "message")
            self.assertEqual(ev_m[0]["text"], "done")

            ev_s = adp.parse_line(acp_tool)
            self.assertEqual(ev_s[0]["type"], "step")
            self.assertTrue(ev_s[0]["title"].startswith(want_prefix), ev_s[0])

        # Legacy stream-json still parses identically
        ev_legacy_agy = agy.parse_line(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "LEGACY_AGY"}}))
        self.assertTrue(any(e["type"] == "message" and e["text"] == "LEGACY_AGY" for e in ev_legacy_agy))
        ev_legacy_wb = wb.parse_line(json.dumps({"type": "result", "subtype": "success", "result": "LEGACY_WB"}))
        self.assertTrue(any(e["type"] == "message" and e["text"] == "LEGACY_WB" for e in ev_legacy_wb))

        # Standalone translator smoke check
        direct = translate_acp_update_to_ir(json.loads(acp_msg), prefix="Test · ")
        self.assertEqual(direct[0]["text"], "done")


# ═══════════════════════════════════════════════════════════════════════════
# Test 4: Full 96-Fixture Replay Parity Across All 12 Engines
# ═══════════════════════════════════════════════════════════════════════════


class TestM43Full96FixtureParity(unittest.TestCase):
    def setUp(self) -> None:
        WB.clear_workbuddy_auth_failure()

    def tearDown(self) -> None:
        WB.clear_workbuddy_auth_failure()

    def test_01_all_96_fixtures_replay_with_exact_parity(self) -> None:
        total = 0
        seen_cats: set[str] = set()
        for eid in ENGINE_IDS:
            edir = FIXTURES_ROOT / eid
            self.assertTrue(edir.is_dir(), f"Missing fixture dir: {edir}")
            files = sorted(edir.glob("*.json"))
            self.assertGreaterEqual(len(files), 8, f"{eid} expected >=8 fixtures, found {len(files)}")
            for fpath in files:
                fixture = json.loads(fpath.read_text(encoding="utf-8"))
                exp = fixture["expected"]
                with self.subTest(engine=eid, fixture=fpath.name):
                    res = _replay_fixture(fixture)
                    self.assertEqual(res["ok"], exp["ok"], f"{eid}/{fpath.name}: {res}")
                    if "sessionId" in exp:
                        self.assertEqual(res["sessionId"], exp["sessionId"])
                    if "textExact" in exp:
                        self.assertEqual(res["text"], exp["textExact"])
                    for needle in exp.get("textContains") or []:
                        self.assertIn(needle, res["text"])
                    if "minSteps" in exp:
                        self.assertGreaterEqual(res["stepCount"], int(exp["minSteps"]))
                    if exp["ok"]:
                        self.assertIsNone(res["classification"])
                    else:
                        fc = res["classification"]
                        self.assertIsNotNone(fc)
                        self.assertEqual(fc.category.value, exp["failureCategory"])
                        self.assertEqual(fc.retryable, exp["retryable"])
                        self.assertEqual(fc.engine_id, eid)
                        seen_cats.add(fc.category.value)
                    total += 1
        self.assertGreaterEqual(total, 96, f"Expected >= 96 fixtures replayed, got {total}")
        self.assertEqual(seen_cats, set(FAILURE_CATEGORIES))

    def test_02_declarative_terminal_result_detection_parity_all_12_engines(self) -> None:
        cases = [
            ("agy", {"event": "result", "result": {"status": "SUCCESS"}}, (True, False)),
            ("agy", {"event": "result", "result": {"status": "ERROR", "error": "boom"}}, (True, True)),
            ("agy", {"event": "step_update"}, (False, False)),
            ("codex", {"type": "turn.completed"}, (True, False)),
            ("codex", {"type": "turn.failed"}, (True, True)),
            ("codex", {"type": "result"}, (False, False)),
            ("workbuddy", {"type": "result", "subtype": "success"}, (True, False)),
            ("workbuddy", {"type": "result", "subtype": "error_during_execution", "is_error": True}, (True, True)),
            ("claude", {"type": "result", "status": "error"}, (True, True)),
            ("cursor", {"type": "result", "is_error": False}, (True, False)),
            ("gemini", {"type": "result", "status": "error"}, (True, True)),
            ("qwen", {"type": "result", "error": "fail"}, (True, True)),
            ("qoder", {"type": "result"}, (True, False)),
            ("kimi", {"type": "result", "subtype": "error"}, (True, True)),
            ("copilot", {"type": "session.idle"}, (True, False)),
            ("copilot", {"type": "result", "data": {"is_error": True}}, (True, True)),
            ("grok", {"type": "end"}, (True, False)),
            ("grok", {"type": "end", "is_error": True}, (True, True)),
            ("opencode", {"type": "result"}, (True, False)),
            ("opencode", {"type": "result", "error": "err"}, (True, True)),
            ("custom_unknown_cli", {"type": "result"}, (True, False)),
        ]
        for eid, obj, expected in cases:
            with self.subTest(engine=eid, obj=obj):
                self.assertEqual(CE._parse_terminal_result(eid, json.dumps(obj)), expected)


# ═══════════════════════════════════════════════════════════════════════════
# Test 5: Capability-Driven Warm Pool, Auth Detection, MCP Refresh & Codex Models
# ═══════════════════════════════════════════════════════════════════════════


class TestM43CapabilityDrivenBehaviors(unittest.TestCase):
    def setUp(self) -> None:
        WB.clear_workbuddy_auth_failure()
        CE.invalidate_engine_probe_cache()

    def tearDown(self) -> None:
        WB.clear_workbuddy_auth_failure()
        CE.invalidate_engine_probe_cache()

    def test_01_capability_driven_warm_pool_routing_and_dynamic_codex_loader(self) -> None:
        warm_kinds = {eid: CE.get_adapter(eid).capabilities.warm_pool_kind for eid in ENGINE_IDS}
        self.assertEqual(warm_kinds["agy"], "stream_json")
        self.assertEqual(warm_kinds["workbuddy"], "stream_json")
        self.assertEqual(warm_kinds["claude"], "stream_json")
        self.assertEqual(warm_kinds["codex"], "codex")
        for non_warm in ("grok", "cursor", "gemini", "copilot", "kimi", "qwen", "opencode", "qoder"):
            self.assertEqual(warm_kinds[non_warm], "none")
            self.assertFalse(CE.get_adapter(non_warm).is_warm_pool_enabled())

        with mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "0", "MODOT_AGY_WARM": "1", "MODOT_CODEX_WARM": "0"}, clear=False):
            self.assertTrue(CE.get_adapter("agy").is_warm_pool_enabled())
            self.assertFalse(CE.get_adapter("codex").is_warm_pool_enabled())

        with mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}, clear=False):
            for eid in ("agy", "workbuddy", "claude", "codex"):
                self.assertFalse(CE.get_adapter(eid).is_warm_pool_enabled())

        # Dynamic lazy loader resolves Codex pool purely via capabilities.warm_pool_loader
        self.assertEqual(CE.get_adapter("codex").capabilities.warm_pool_loader, "loop.codex_app_server_pool:POOL")
        codex_pool = CWP.get_pool("codex")
        self.assertIsNotNone(codex_pool)
        all_engines = set(CWP.all_pools_status()["engines"].keys())
        self.assertTrue({"agy", "workbuddy", "claude", "codex"}.issubset(all_engines))

    def test_02_workbuddy_auth_error_detection_and_guidance_via_capabilities(self) -> None:
        wb = CE.get_adapter("workbuddy")
        self.assertTrue(wb.capabilities.check_auth_error_on_stream_line)
        self.assertTrue(wb.capabilities.refresh_auth_on_cache_hit)
        self.assertFalse(CE.get_adapter("claude").capabilities.check_auth_error_on_stream_line)

        raw_401 = "401 Authentication required. Please use /login"
        self.assertTrue(wb.is_auth_error_text(raw_401))
        msg = wb.format_auth_failure_message(raw_401)
        self.assertIsNotNone(msg)
        self.assertIn("/logout", msg)
        self.assertIn("/login", msg)
        self.assertIsNone(wb.format_auth_failure_message("503 Service Unavailable"))

        # Turn lifecycle hooks record and clear runtime auth failure cleanly
        self.assertTrue(wb.on_turn_failure(raw_401))
        with WB._WB_AUTH_LOCK:
            self.assertTrue(bool(WB._WB_LAST_AUTH_FAILURE))
        wb.on_turn_success()
        with WB._WB_AUTH_LOCK:
            self.assertEqual(WB._WB_LAST_AUTH_FAILURE, {})

        # Launch banner & notice provided polymorphically
        self.assertTrue(any("/login" in ln for ln in wb.auth_launch_banner("login")))
        self.assertTrue(any("/logout" in ln for ln in wb.auth_launch_banner("logout")))
        self.assertIn("/logout", wb.auth_launch_notice("login"))
        self.assertEqual(CE.get_adapter("codex").auth_launch_banner("login"), [])

    def test_03_workbuddy_warm_pool_evicts_on_401_via_capability(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-m43-wbwarm-") as td:
            work = Path(td) / "work"
            work.mkdir()
            shim = _make_py_shim(
                Path(td),
                "wb_401_warm",
                textwrap.dedent("""\
                    import json, sys
                    for raw in sys.stdin:
                        if not raw.strip():
                            continue
                        print(json.dumps({
                            "type": "result",
                            "subtype": "error_during_execution",
                            "is_error": True,
                            "session_id": "wb-s1",
                            "errors": ["401 Authentication required. Please use /login"],
                        }), flush=True)
                """),
            )
            pool = CWP.StreamJsonWarmPool(CWP.WORKBUDDY_WARM_SPEC, ttl_sec=60.0, max_sessions=2)
            try:
                lines = list(pool.run_turn_stream(
                    conversation_id="conv-wb-401",
                    run_id="run-wb-401",
                    prompt="hi",
                    cwd=str(work),
                    exe=str(shim),
                ))
                self.assertTrue(any('"_modot_warm_end": true' in ln for ln in lines), lines)
                # Session evicted on 401 and runtime auth failure recorded
                self.assertEqual(pool.status_snapshot()["count"], 0)
                with WB._WB_AUTH_LOCK:
                    self.assertTrue(bool(WB._WB_LAST_AUTH_FAILURE))
            finally:
                pool.shutdown_all()

    def test_04_agy_warm_pool_mcp_token_refresh_and_overlay_release_via_capabilities(self) -> None:
        agy = CE.get_adapter("agy")
        self.assertTrue(agy.capabilities.warm_pool_refresh_mcp_token)
        self.assertTrue(agy.capabilities.has_session_mcp_overlay)
        self.assertFalse(CE.get_adapter("workbuddy").capabilities.warm_pool_refresh_mcp_token)
        self.assertFalse(CE.get_adapter("workbuddy").capabilities.has_session_mcp_overlay)

        with tempfile.TemporaryDirectory(prefix="modot-m43-agywarm-") as td:
            work = Path(td) / "work"
            work.mkdir()
            shim = _make_py_shim(
                Path(td),
                "agy_warm_echo",
                textwrap.dedent("""\
                    import json, sys
                    turn = 0
                    for raw in sys.stdin:
                        if not raw.strip():
                            continue
                        turn += 1
                        print(json.dumps({
                            "event": "result",
                            "result": {"status": "SUCCESS", "conversation_id": "agy-w1", "response": f"TURN_{turn}"},
                        }), flush=True)
                """),
            )
            pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=60.0, max_sessions=2)
            mcp_file = work / ".agents" / "mcp_config.json"
            try:
                # Turn 1 (cold spawn): acquires workspace MCP overlay, then releases it at turn end
                lines1 = list(pool.run_turn_stream(
                    conversation_id="conv-agy-ov",
                    run_id="run-1",
                    prompt="first",
                    cwd=str(work),
                    exe=str(shim),
                    mcp_endpoint="http://127.0.0.1:18791/api/v2/cli-engines/mcp-call",
                    mcp_groups=["core"],
                ))
                self.assertTrue(any("TURN_1" in ln for ln in lines1), lines1)
                self.assertFalse(mcp_file.exists(), "Turn-end overlay must be released via has_session_mcp_overlay")

                # Turn 2 (warm reuse): reacquires overlay via warm_pool_refresh_mcp_token and releases at end
                prep_calls: list[str] = []
                orig_prep = AGY._prepare_agy_workspace_mcp

                def _spy_prep(cwd, cmd, env):
                    prep_calls.append(str((env or {}).get("MODOT_RUN_ID") or ""))
                    return orig_prep(cwd, cmd, env)

                with mock.patch.object(CE, "_prepare_agy_workspace_mcp", side_effect=_spy_prep):
                    lines2 = list(pool.run_turn_stream(
                        conversation_id="conv-agy-ov",
                        run_id="run-2",
                        prompt="second",
                        cwd=str(work),
                        exe=str(shim),
                        resume_session_id="agy-w1",
                        mcp_endpoint="http://127.0.0.1:18791/api/v2/cli-engines/mcp-call",
                        mcp_groups=["core"],
                    ))
                self.assertTrue(any('"warmHit": true' in ln for ln in lines2), lines2)
                self.assertIn("run-2", prep_calls, "Warm reuse must refresh workspace MCP overlay with new runId")
                self.assertFalse(mcp_file.exists(), "Overlay must be released again after warm turn 2")
            finally:
                pool.shutdown_all()

    def test_05_codex_default_reasoning_models_and_preamble_and_fast_session_count(self) -> None:
        codex = CE.get_adapter("codex")
        self.assertEqual(
            codex.capabilities.default_reasoning_models,
            ("gpt-5.4", "gpt-5.3-codex", "gpt-5-codex", "o3"),
        )
        # Unavailable placeholder model cleared to ""
        with mock.patch.object(codex, "list_models", return_value=[{"id": "gpt-6.3-astra", "label": "Astra"}]):
            self.assertEqual(codex.normalize_model("o3", "codex.exe"), "")
            self.assertEqual(codex.normalize_model("gpt-5.4", "codex.exe"), "")
            self.assertEqual(codex.normalize_model("gpt-6.3-astra", "codex.exe"), "gpt-6.3-astra")
        # Available model preserved
        with mock.patch.object(codex, "list_models", return_value=[{"id": "o3", "label": "o3"}]):
            self.assertEqual(codex.normalize_model("o3", "codex.exe"), "o3")
        # Non-codex adapter keeps model untouched
        self.assertEqual(CE.get_adapter("claude").normalize_model("o3", "claude.exe"), "o3")

        # AGY preamble includes server-restart note via runtime_context_notes(); others do not
        pre_agy = CE.build_runtime_context_preamble("agy", "c1")
        pre_claude = CE.build_runtime_context_preamble("claude", "c1")
        self.assertIn("server restart", pre_agy)
        self.assertNotIn("server restart", pre_claude)

        # Grok skips slow session count on probe hot-path via capability; AGY uses fast conversations list
        grok = CE.get_adapter("grok")
        self.assertEqual(grok.capabilities.fast_session_count_mode, "skip")
        with mock.patch.object(grok, "list_local_sessions", side_effect=AssertionError("must skip on probe hot path")):
            self.assertEqual(CE._fast_local_sessions_count("grok", grok, "grok.exe"), 0)

        agy = CE.get_adapter("agy")
        fake_out = "11111111-1111-1111-1111-111111111111  12KB  2026-12-20 10:00  idle  Test Chat\n"
        with mock.patch.object(CE, "_run_quick_cmd", return_value=(0, fake_out, "")):
            self.assertEqual(CE._fast_local_sessions_count("agy", agy, "agy.exe"), 1)


if __name__ == "__main__":
    unittest.main()
