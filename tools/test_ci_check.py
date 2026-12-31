#!/usr/bin/env python3
"""Unit and negative mutation tests for tools/ci_check.py (runs strictly in TemporaryDirectory)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import ci_check


def _git_exe() -> str:
    return ci_check._resolve_git_exe()


def _init_git_repo(root: Path) -> None:
    git = _git_exe()
    env = ci_check._make_subprocess_env(root)
    for args in (
        ["init"],
        ["config", "user.name", "CI Test"],
        ["config", "user.email", "ci-test@example.invalid"],
    ):
        subprocess.run([git, *args], cwd=str(root), env=env, check=True, capture_output=True)


def _git_add_all(root: Path) -> None:
    git = _git_exe()
    env = ci_check._make_subprocess_env(root)
    subprocess.run([git, "add", "-A"], cwd=str(root), env=env, check=True, capture_output=True)


def _run_ci_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = ci_check._make_subprocess_env(cwd or REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "tools" / "ci_check.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def _build_minimal_release_repo(root: Path, *, include_ts_compiler: bool = False) -> None:
    """Populate a self-contained minimal backend repo structure matching release-files.json."""
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "bin" / "__init__.py").write_text("", encoding="utf-8")
    (root / "bin" / "server.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "_atlas = str(Path(__file__).resolve().parents[1] / 'atlas-core')\n"
        "if _atlas not in sys.path:\n"
        "    sys.path.insert(0, _atlas)\n"
        "def main():\n"
        "    return 0\n",
        encoding="utf-8",
    )

    (root / "loop").mkdir(parents=True, exist_ok=True)
    (root / "loop" / "__init__.py").write_text("", encoding="utf-8")
    backend_files = [
        "bin/__init__.py",
        "bin/server.py",
        "loop/__init__.py",
    ]
    for mod in (*ci_check.CORE_VERIFY_LOOP_MODULES, "cli_engines"):
        if mod == "platform":
            (root / "loop" / "platform").mkdir(parents=True, exist_ok=True)
            (root / "loop" / "platform" / "__init__.py").write_text("MODULE_NAME = 'platform'\n", encoding="utf-8")
            backend_files.append("loop/platform/__init__.py")
        else:
            (root / "loop" / f"{mod}.py").write_text(f"MODULE_NAME = {mod!r}\n", encoding="utf-8")
            backend_files.append(f"loop/{mod}.py")

    atlas_pkg = root / "atlas-core" / "atlas_core"
    atlas_pkg.mkdir(parents=True, exist_ok=True)
    (atlas_pkg / "__init__.py").write_text("", encoding="utf-8")
    backend_files.append("atlas-core/atlas_core/__init__.py")
    for mod in ci_check.ATLAS_CORE_VERIFY_MODULES:
        (atlas_pkg / f"{mod}.py").write_text(f"ATLAS_MOD = {mod!r}\n", encoding="utf-8")
        backend_files.append(f"atlas-core/atlas_core/{mod}.py")
    (atlas_pkg / "ts_extract.cjs").write_text("module.exports = {};\n", encoding="utf-8")
    backend_files.append("atlas-core/atlas_core/ts_extract.cjs")

    desktop_dir = root / "desktop"
    (desktop_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (desktop_dir / "clihub").mkdir(parents=True, exist_ok=True)
    (desktop_dir / "main.js").write_text("console.log('ok');\n", encoding="utf-8")
    shutil.copy2(
        REPO_ROOT / "desktop" / "scripts" / "verify-release-backend.cjs",
        desktop_dir / "scripts" / "verify-release-backend.cjs",
    )
    (desktop_dir / "release-files.json").write_text(
        json.dumps({"backend": backend_files, "desktop": ["main.js"]}, indent=2) + "\n",
        encoding="utf-8",
    )
    (desktop_dir / "clihub" / "product.json").write_text(
        json.dumps({"extraVerifyModules": ["cli_engines"]}, indent=2) + "\n",
        encoding="utf-8",
    )

    if include_ts_compiler:
        ts_dir = desktop_dir / "renderer-v2" / "node_modules" / "typescript"
        for rel in ci_check.ATLAS_COMPILER_ASSETS:
            target = ts_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("// fixture\n", encoding="utf-8")


class TestCiCheckNegativeAndPositive(unittest.TestCase):
    def test_protocol_rejects_independent_openapi_renderer_and_sdk_drift(self):
        # Use the real producer and the real --protocol path, never mutate the checkout.
        with tempfile.TemporaryDirectory(prefix="ci-v2-") as temp:
            root = Path(temp)
            for source in ("tools/generate_workbench_protocol.py", "tools/openapi_v2.py",
                           "loop/workbench_protocol.py"):
                (root / source).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / source, root / source)
            subprocess.run([sys.executable, "-B", "tools/generate_workbench_protocol.py"],
                           cwd=root, check=True, env=ci_check._make_subprocess_env(root))
            self.assertTrue(ci_check.check_protocol(root)["ok"])
            for path in ("docs/api/openapi.v2.json", "desktop/renderer-v2/src/generated.ts",
                         "sdk/typescript/contracts.ts"):
                with self.subTest(path=path):
                    target = root / path
                    original = target.read_bytes()
                    target.write_bytes(original.replace(b"HostContext", b"IncompatibleContext"))
                    result = _run_ci_cli("--repo-root", str(root), "--protocol")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(path, result.stdout + result.stderr)
                    target.write_bytes(original)
            self.assertTrue(ci_check.check_protocol(root)["ok"])

    # ------------------------------------------------------------------
    # Test 1: Negative mutation — broken / drifted protocol check
    # ------------------------------------------------------------------
    def test_protocol_check_fails_on_drift_and_passes_when_synced(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci-proto-") as td:
            root = Path(td)
            (root / "tools").mkdir(parents=True)
            (root / "harness").mkdir(parents=True)
            expected_file = root / "harness" / "workbench-v2.schema.json"
            expected_content = '{"version": 2}\n'
            expected_file.write_text(expected_content, encoding="utf-8")

            # Fake protocol generator that checks freshness of workbench-v2.schema.json.
            (root / "tools" / "generate_workbench_protocol.py").write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "ROOT = Path(__file__).resolve().parents[1]\n"
                "EXPECTED = '{\"version\": 2}\\n'\n"
                "if '--check' in sys.argv:\n"
                "    target = ROOT / 'harness' / 'workbench-v2.schema.json'\n"
                "    if not target.exists() or target.read_text(encoding='utf-8') != EXPECTED:\n"
                "        raise SystemExit('Generated protocol out of date: harness/workbench-v2.schema.json')\n",
                encoding="utf-8",
            )

            ok_proc = _run_ci_cli("--repo-root", str(root), "--protocol")
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertIn("[PASS] protocol", ok_proc.stdout)

            # Mutate generated schema so it drifts out of sync -> must fail non-zero.
            expected_file.write_text('{"version": 999, "drifted": true}\n', encoding="utf-8")
            bad_proc = _run_ci_cli("--repo-root", str(root), "--protocol")
            self.assertNotEqual(bad_proc.returncode, 0)
            self.assertIn("[FAIL] protocol", bad_proc.stdout)
            self.assertIn("out of date", bad_proc.stdout)

    # ------------------------------------------------------------------
    # Test 2: Negative mutation — privacy / personal-path / token / private-term
    # ------------------------------------------------------------------
    def test_privacy_check_catches_paths_tokens_and_private_terms(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci-priv-") as td:
            root = Path(td)
            _init_git_repo(root)
            (root / "loop").mkdir(parents=True)
            (root / "docs").mkdir(parents=True)
            (root / "tools").mkdir(parents=True)

            # Clean baseline repo must pass.
            (root / "loop" / "clean.py").write_text("VALUE = 'hello world'\n", encoding="utf-8")
            (root / "tools" / "test_synthetic.py").write_text(
                "SAMPLE_PATH = '/" + "Us" + "ers" + "/dev/repo'\n"
                "SAMPLE_KEY = '" + "sk" + "-fake-local-test-1234567890'\n",
                encoding="utf-8",
            )
            _git_add_all(root)

            clean_proc = _run_ci_cli("--repo-root", str(root), "--privacy")
            self.assertEqual(clean_proc.returncode, 0, clean_proc.stdout + clean_proc.stderr)
            self.assertIn("[PASS] privacy", clean_proc.stdout)

            # Inject 4 distinct leaks dynamically (so this test file stays 100% clean).
            win_leak = "C:\\" + "Us" + "ers" + "\\realperson99\\Documents\\secret.txt"
            mac_leak = "/" + "Us" + "ers" + "/realperson99/Desktop/notes.txt"
            sk_leak = "sk" + "-proj-Kx9mPq2vRt8wLz4nYb6cJf3hDs7gVa1e"
            gh_leak = "gh" + "p_Kx9mPq2vRt8wLz4nYb6cJf3hDs7gVa1e"
            google_leak = "AI" + "za" + "SyB9xK3mPq2vRt8wLz4nYb6cJf3hDs7gVa1"
            term_leak = base64.b64decode(b"YnVkZHltaXg=").decode("utf-8")

            (root / "loop" / "leak_paths.py").write_text(
                f"A = {win_leak!r}\nB = {mac_leak!r}\n",
                encoding="utf-8",
            )
            (root / "docs" / "leak_tokens.md").write_text(
                f"line1\nkey1 = {sk_leak}\nkey2 = {gh_leak}\nkey3 = {google_leak}\n",
                encoding="utf-8",
            )
            (root / "loop" / "leak_term.py").write_text(
                f"PRODUCT = {term_leak!r}\n",
                encoding="utf-8",
            )
            _git_add_all(root)

            json_out = root / "privacy-report.json"
            bad_proc = _run_ci_cli(
                "--repo-root", str(root),
                "--privacy",
                "--json-out", str(json_out),
            )
            self.assertNotEqual(bad_proc.returncode, 0)
            self.assertIn("[FAIL] privacy", bad_proc.stdout)
            self.assertIn("loop/leak_paths.py:1:", bad_proc.stdout)
            self.assertIn("loop/leak_paths.py:2:", bad_proc.stdout)
            self.assertIn("docs/leak_tokens.md:2:", bad_proc.stdout)
            self.assertIn("docs/leak_tokens.md:3:", bad_proc.stdout)
            self.assertIn("docs/leak_tokens.md:4:", bad_proc.stdout)
            self.assertIn("loop/leak_term.py:1:", bad_proc.stdout)

            # Raw secret values must NOT be echoed into stdout or JSON report.
            self.assertNotIn(sk_leak, bad_proc.stdout)
            self.assertNotIn(gh_leak, bad_proc.stdout)
            self.assertNotIn(google_leak, bad_proc.stdout)

            report = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertFalse(report["gates"]["privacy"]["ok"])
            rules_hit = {v["rule"] for v in report["gates"]["privacy"]["violations"]}
            self.assertTrue(
                {"personal_path_win", "personal_path_mac", "secret_sk", "secret_gh", "secret_google", "private_term"}
                .issubset(rules_hit),
                rules_hit,
            )

    # ------------------------------------------------------------------
    # Test 3: Negative mutation — compiled-dir .py leak & missing backend module
    # ------------------------------------------------------------------
    def test_release_verify_fails_on_leaked_py_and_missing_backend_module(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci-rel-") as td:
            root = Path(td) / "repo"
            compiled = Path(td) / "compiled"
            _build_minimal_release_repo(root, include_ts_compiler=True)
            compiled.mkdir(parents=True)

            # Create a clean compiled-dir with binary + valid core-manifest.json.
            bin_name = "harness-core.exe" if sys.platform == "win32" else "harness-core"
            bin_path = compiled / bin_name
            bin_bytes = b"MODOT_COMPILED_BINARY_FIXTURE"
            bin_path.write_bytes(bin_bytes)
            bin_sha = hashlib.sha256(bin_bytes).hexdigest()
            (compiled / "harness").mkdir()
            (compiled / "harness" / "charter.json").write_text("{}\n", encoding="utf-8")
            (compiled / "core-manifest.json").write_text(
                json.dumps({
                    "format": 1,
                    "binary": bin_name,
                    "binarySha256": bin_sha,
                    "entrypoints": ["server"],
                }),
                encoding="utf-8",
            )

            # Clean repo + clean compiled-dir must pass.
            ok_proc = _run_ci_cli(
                "--repo-root", str(root),
                "--release-verify",
                "--compiled-dir", str(compiled),
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertIn("[PASS] release_verify", ok_proc.stdout)

            # Mutation A: leak a .py source file into compiled-dir -> must fail non-zero.
            leaked_py = compiled / "loop" / "secret_source.py"
            leaked_py.parent.mkdir(parents=True, exist_ok=True)
            leaked_py.write_text("SECRET = 1\n", encoding="utf-8")
            leak_proc = _run_ci_cli(
                "--repo-root", str(root),
                "--release-verify",
                "--compiled-dir", str(compiled),
            )
            self.assertNotEqual(leak_proc.returncode, 0)
            self.assertIn("[FAIL] release_verify", leak_proc.stdout)
            self.assertIn("loop/secret_source.py", leak_proc.stdout)

            # Remove leaked .py, verify SHA mismatch is also caught.
            leaked_py.unlink()
            bin_path.write_bytes(b"TAMPERED_BINARY")
            sha_proc = _run_ci_cli(
                "--repo-root", str(root),
                "--release-verify",
                "--compiled-dir", str(compiled),
            )
            self.assertNotEqual(sha_proc.returncode, 0)
            self.assertIn("binarySha256 mismatch", sha_proc.stdout)

            # Restore binary, then Mutation B: delete a required backend module -> must fail non-zero.
            bin_path.write_bytes(bin_bytes)
            (root / "loop" / "turn_rewind.py").unlink()
            missing_proc = _run_ci_cli(
                "--repo-root", str(root),
                "--release-verify",
            )
            self.assertNotEqual(missing_proc.returncode, 0)
            self.assertIn("[FAIL] release_verify", missing_proc.stdout)
            self.assertIn("loop/turn_rewind.py", missing_proc.stdout)

    # ------------------------------------------------------------------
    # Test 4: Positive — deterministic shards cover 100% with 0 overlap + JSON P95
    # ------------------------------------------------------------------
    def test_sharding_full_coverage_zero_overlap_and_json_p95(self) -> None:
        # 4a. Verify deterministic partitioning over real repository modules.
        real_modules = ci_check.discover_test_modules(REPO_ROOT)
        self.assertGreater(len(real_modules), 50)
        self.assertNotIn("tools.test_receipt_live", real_modules)
        self.assertFalse(any(m.split(".")[-1].startswith("verify_") for m in real_modules))

        real_shards = [ci_check.select_shard(real_modules, k, 3) for k in (1, 2, 3)]
        union_real: list[str] = []
        for s in real_shards:
            union_real.extend(s)
        self.assertEqual(sorted(union_real), sorted(real_modules))
        self.assertEqual(len(union_real), len(set(union_real)))
        self.assertEqual(set(real_shards[0]) & set(real_shards[1]), set())
        self.assertEqual(set(real_shards[1]) & set(real_shards[2]), set())
        self.assertEqual(set(real_shards[0]) & set(real_shards[2]), set())

        # 4b. End-to-end execution across 3 shards in an isolated TemporaryDirectory.
        with tempfile.TemporaryDirectory(prefix="ci-shards-") as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tools").mkdir()

            # Add 7 automated test modules across tests/ and tools/ plus 2 excluded manual scripts.
            expected_modules = []
            for idx in range(1, 5):
                mod_file = root / "tools" / f"test_mod_{idx}.py"
                mod_file.write_text(
                    "import os, time, unittest\n"
                    f"class T{idx}(unittest.TestCase):\n"
                    "    def test_env_and_timing(self):\n"
                    "        self.assertEqual(os.environ.get('GIT_CONFIG_COUNT'), '0')\n"
                    "        self.assertEqual(os.environ.get('PYTHONUTF8'), '1')\n"
                    "        self.assertEqual(os.environ.get('PYTHONDONTWRITEBYTECODE'), '1')\n"
                    f"        time.sleep({0.005 * idx:.3f})\n",
                    encoding="utf-8",
                )
                expected_modules.append(f"tools.test_mod_{idx}")
            for idx in range(1, 4):
                mod_file = root / "tests" / f"test_suite_{idx}.py"
                mod_file.write_text(
                    "import unittest\n"
                    f"class S{idx}(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n",
                    encoding="utf-8",
                )
                expected_modules.append(f"tests.test_suite_{idx}")

            # Manual scripts that MUST be excluded from discovery.
            (root / "tools" / "verify_hardware_manual.py").write_text("raise RuntimeError('must not run')\n", encoding="utf-8")
            (root / "tools" / "test_external_live.py").write_text("raise RuntimeError('must not run')\n", encoding="utf-8")

            seen_modules: list[str] = []
            for k in (1, 2, 3):
                out_json = root / f"shard_{k}.json"
                proc = _run_ci_cli(
                    "--repo-root", str(root),
                    "--tests",
                    "--shard", f"{k}/3",
                    "--durations", "5",
                    "--json-out", str(out_json),
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("[PASS] tests", proc.stdout)
                self.assertIn("p95=", proc.stdout)

                data = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertTrue(data["ok"])
                tgate = data["gates"]["tests"]
                self.assertEqual(tgate["shard"], f"{k}/3")
                self.assertEqual(tgate["totalDiscoveredModules"], len(expected_modules))
                self.assertGreaterEqual(tgate["durations"]["p95Sec"], 0.0)
                self.assertGreaterEqual(tgate["durations"]["maxSec"], tgate["durations"]["p95Sec"])
                self.assertGreater(len(tgate["durations"]["slowest"]), 0)
                seen_modules.extend(tgate["selectedModules"])

            self.assertEqual(sorted(seen_modules), sorted(expected_modules))
            self.assertEqual(len(seen_modules), len(set(seen_modules)))

            # Invalid shard specification must exit non-zero (code 2).
            bad_shard = _run_ci_cli("--repo-root", str(root), "--tests", "--shard", "4/3")
            self.assertEqual(bad_shard.returncode, 2)

    # ------------------------------------------------------------------
    # Test 5: Sanitized CI workflow syntax & self-privacy hygiene
    # ------------------------------------------------------------------
    def test_github_workflow_yaml_and_self_privacy_hygiene(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(wf_path.is_file(), "Missing .github/workflows/ci.yml")
        text = wf_path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore
        except ImportError:
            yaml = None
        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict)
            triggers = parsed.get("on") or parsed.get(True)
            self.assertIsInstance(triggers, dict)
            self.assertNotIn("push", triggers, "ci.yml must NOT auto-trigger on push (protects private-repo Actions quota)")
            self.assertNotIn("pull_request", triggers, "ci.yml must NOT auto-trigger on pull_request")
            self.assertEqual(list(triggers.keys()), ["workflow_dispatch"])
            wd_inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
            runner_mode = wd_inputs.get("runner_mode") or {}
            self.assertEqual(runner_mode.get("default"), "self-hosted")
            self.assertEqual(runner_mode.get("type"), "choice")
            self.assertEqual(runner_mode.get("options"), ["self-hosted", "github-hosted"])
            jobs = parsed.get("jobs") or {}
            for job_name in ("protocol-and-privacy", "frontend", "python-tests"):
                self.assertIn(job_name, jobs)
            for job_name, job_cfg in jobs.items():
                self.assertEqual(job_cfg.get("timeout-minutes"), 20, f"job {job_name} must set timeout-minutes: 20")
                runs_on = str(job_cfg.get("runs-on") or "")
                self.assertIn("self-hosted", runs_on, f"job {job_name} must default to self-hosted runners")
                self.assertIn("inputs.runner_mode == 'github-hosted'", runs_on, f"job {job_name} must gate github-hosted behind opt-in")
            shards = jobs["python-tests"]["strategy"]["matrix"]["shard"]
            self.assertEqual(shards, ["1/3", "2/3", "3/3"])
            oses = jobs["python-tests"]["strategy"]["matrix"]["os"]
            self.assertEqual(oses, ["windows", "macos"])
            top_env = parsed.get("env") or {}
            self.assertEqual(str(top_env.get("CI_TIME_SCALE")), "1.5")
            pp_steps = jobs["protocol-and-privacy"].get("steps") or []
            pp_run = next((s for s in pp_steps if "ci_check.py" in str(s.get("run", ""))), None)
            self.assertIsNotNone(pp_run)
            pp_cmd = str(pp_run.get("run", ""))
            for flag in ("--protocol", "--privacy", "--line-limits", "--release-verify"):
                self.assertIn(flag, pp_cmd)
            py_steps = jobs["python-tests"].get("steps") or []
            run_step = next((s for s in py_steps if "ci_check.py --tests" in str(s.get("run", ""))), None)
            self.assertIsNotNone(run_step)
            self.assertIn("--slow-threshold", str(run_step.get("run", "")))
            self.assertIn("--json-out", str(run_step.get("run", "")))
            upload_step = next((s for s in py_steps if str(s.get("uses", "")).startswith("actions/upload-artifact@v4")), None)
            self.assertIsNotNone(upload_step)
            self.assertEqual(str(upload_step.get("if", "")), "always()")
        else:
            self.assertIn("workflow_dispatch:", text)
            self.assertNotIn("\n  push:", text)
            self.assertNotIn("\n  pull_request:", text)
            self.assertIn("--line-limits", text)

        # Verify real baseline manifest schema, sorted POSIX paths, and <=1500 line cap on CI scripts.
        baseline_path = REPO_ROOT / "tools" / "line_limit_baseline.json"
        self.assertTrue(baseline_path.is_file(), "Missing tools/line_limit_baseline.json")
        baseline_data = json.loads(baseline_path.read_text(encoding="utf-8"))
        self.assertEqual(baseline_data.get("schemaVersion"), 1)
        self.assertEqual(baseline_data.get("maxLines"), 1500)
        gf = baseline_data.get("grandfathered")
        self.assertIsInstance(gf, dict)
        self.assertEqual(list(gf.keys()), sorted(gf.keys()))
        for rel_key, line_cap in gf.items():
            self.assertNotIn("\\", rel_key)
            self.assertFalse(rel_key.startswith("/"))
            self.assertIsInstance(line_cap, int)
            self.assertGreater(line_cap, 1500)
        self.assertLessEqual(len((REPO_ROOT / "tools" / "ci_check.py").read_bytes().splitlines()), 1500)
        self.assertLessEqual(len((REPO_ROOT / "tools" / "test_ci_check.py").read_bytes().splitlines()), 1500)

        # Confirm our own newly created CI files pass --privacy with zero violations.
        with tempfile.TemporaryDirectory(prefix="ci-self-priv-") as td:
            root = Path(td)
            _init_git_repo(root)
            for rel in (
                "tools/ci_check.py",
                "tools/test_ci_check.py",
                "tools/line_limit_baseline.json",
                ".github/workflows/ci.yml",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)
            _git_add_all(root)
            res = ci_check.check_privacy(root)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["filesScanned"], 4)
            self.assertEqual(res["violations"], [])

    # ------------------------------------------------------------------
    # Test 6: Negative test for --tests failure reporting & --compiled-dir .pyc/.map
    # ------------------------------------------------------------------
    def test_failing_unit_test_and_compiled_map_leak_fail_nonzero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci-neg-extra-") as td:
            root = Path(td) / "repo"
            (root / "tools").mkdir(parents=True)
            (root / "tools" / "test_boom.py").write_text(
                "import unittest\n"
                "class Boom(unittest.TestCase):\n"
                "    def test_fail(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            json_out = Path(td) / "fail_report.json"
            proc = _run_ci_cli(
                "--repo-root", str(root),
                "--tests",
                "--shard", "1/1",
                "--durations", "5",
                "--json-out", str(json_out),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("[FAIL] tests", proc.stdout)
            report = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertEqual(report["gates"]["tests"]["failedModules"], ["tools.test_boom"])
            self.assertEqual(report["gates"]["tests"]["counts"]["fail"], 1)

            # Verify .map / .pyc / __pycache__ leaks in --compiled-dir are caught.
            compiled = Path(td) / "compiled"
            compiled.mkdir()
            (compiled / "harness-core.exe").write_bytes(b"BIN")
            (compiled / "bundle.js.map").write_text("{}", encoding="utf-8")
            (compiled / "__pycache__").mkdir()
            (compiled / "__pycache__" / "mod.pyc").write_bytes(b"PYC")
            res = ci_check._verify_compiled_dir(compiled)
            self.assertFalse(res["ok"])
            self.assertIn("bundle.js.map", res["leakedFiles"])
            self.assertIn("__pycache__/", res["leakedFiles"])
            self.assertIn("__pycache__/mod.pyc", res["leakedFiles"])

    # ------------------------------------------------------------------
    # Test 7: --slow-threshold flags slow tests in stdout & JSON + percentiles
    # ------------------------------------------------------------------
    def test_slow_threshold_flagging_and_percentile_stats(self) -> None:
        # 7a. Direct compute_duration_stats check for p50/p95/p99 and slowTests ordering.
        synthetic_records = [
            {"id": f"suite.t_{i:02d}", "status": "pass", "durationSec": float(i)}
            for i in range(1, 21)
        ]
        stats = ci_check.compute_duration_stats(synthetic_records, top_n=5, slow_threshold=18.0)
        self.assertEqual(stats["count"], 20)
        self.assertEqual(stats["slowThresholdSec"], 18.0)
        self.assertEqual(stats["slowTestCount"], 3)
        self.assertEqual([s["id"] for s in stats["slowTests"]], ["suite.t_20", "suite.t_19", "suite.t_18"])
        self.assertAlmostEqual(stats["p50Sec"], 10.5, places=3)
        self.assertGreaterEqual(stats["p95Sec"], 19.0)
        self.assertGreaterEqual(stats["p99Sec"], stats["p95Sec"])

        # Disabled threshold (<=0) produces empty slowTests.
        stats_disabled = ci_check.compute_duration_stats(synthetic_records, top_n=5, slow_threshold=0.0)
        self.assertEqual(stats_disabled["slowTestCount"], 0)
        self.assertEqual(stats_disabled["slowTests"], [])

        # 7b. End-to-end CLI check with --slow-threshold in an isolated TemporaryDirectory.
        with tempfile.TemporaryDirectory(prefix="ci-slow-") as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tests" / "test_timing_sample.py").write_text(
                "import time, unittest\n"
                "class TimingSample(unittest.TestCase):\n"
                "    def test_fast(self):\n"
                "        self.assertTrue(True)\n"
                "    def test_slow(self):\n"
                "        time.sleep(0.12)\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            out_json = root / "slow_report.json"
            proc = _run_ci_cli(
                "--repo-root", str(root),
                "--tests",
                "--shard", "1/1",
                "--durations", "5",
                "--slow-threshold", "0.06",
                "--json-out", str(out_json),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("SLOW TESTS (>= 0.06s): 1 test(s):", proc.stdout)
            self.assertIn("[SLOW]", proc.stdout)
            self.assertIn("test_slow", proc.stdout)

            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(data["ok"])
            tgate = data["gates"]["tests"]
            durs = tgate["durations"]
            self.assertEqual(durs["slowThresholdSec"], 0.06)
            self.assertEqual(durs["slowTestCount"], 1)
            self.assertEqual(len(durs["slowTests"]), 1)
            self.assertEqual(durs["slowTests"], tgate["slowTests"])
            self.assertTrue(durs["slowTests"][0]["id"].endswith(".test_slow"))
            self.assertGreaterEqual(durs["slowTests"][0]["durationSec"], 0.06)
            for key in ("p50Sec", "p95Sec", "p99Sec"):
                self.assertIn(key, durs)
                self.assertGreaterEqual(durs[key], 0.0)
            if sys.platform == "win32":
                env = ci_check._make_subprocess_env(REPO_ROOT)
                sb = env.get("HARNESS_SANDBOX_PYTHON_ROOT", "")
                self.assertTrue(sb and (Path(sb) / "python.exe").is_file() and (Path(sb) / "Lib" / "os.py").is_file(), sb)

    # ------------------------------------------------------------------
    # Test 8: M3-6 line-limit ratchet gate, negative mutations & exclusions
    # ------------------------------------------------------------------
    def test_line_limits_ratchet_new_file_legacy_growth_shrink_and_exclusions(self) -> None:
        def _write_lines(path: Path, count: int) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x = 1\n" * count, encoding="utf-8", newline="\n")

        with tempfile.TemporaryDirectory(prefix="ci-lines-") as td:
            root = Path(td)
            _init_git_repo(root)

            # Seed clean source file, grandfathered legacy file (1800L), and excluded big files.
            _write_lines(root / "loop" / "clean.py", 120)
            _write_lines(root / "loop" / "legacy.py", 1800)
            _write_lines(root / "desktop" / "renderer-v2" / "src" / "generated.ts", 2200)
            _write_lines(root / "desktop" / "renderer-v2" / "node_modules" / "pkg" / "index.js", 2100)
            _write_lines(root / "desktop" / "renderer-v2" / "dist" / "bundle.js", 2100)
            _write_lines(root / "tests" / "fixtures" / "large_fixture.py", 1900)
            _write_lines(root / ".scratch" / "temp_notes.py", 1900)

            baseline_file = root / "tools" / "line_limit_baseline.json"
            baseline_file.parent.mkdir(parents=True, exist_ok=True)
            baseline_file.write_text(
                json.dumps({
                    "schemaVersion": 1,
                    "maxLines": 1500,
                    "grandfathered": {
                        "bin/modot-mac-desktop.swift": 2100,
                        "loop/legacy.py": 1800,
                    },
                }, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            _git_add_all(root)

            # 8a. Baseline passes: excluded files ignored, Mac-only missing baseline key ignored.
            out_ok = root / "line_ok.json"
            ok_proc = _run_ci_cli("--repo-root", str(root), "--line-limits", "--json-out", str(out_ok))
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertIn("[PASS] line_limits", ok_proc.stdout)
            ok_data = json.loads(out_ok.read_text(encoding="utf-8"))
            self.assertTrue(ok_data["ok"])
            lg = ok_data["gates"]["line_limits"]
            self.assertEqual(lg["maxLines"], 1500)
            self.assertEqual(lg["scannedFiles"], 2)
            self.assertEqual(lg["grandfatheredCount"], 2)
            self.assertEqual(lg["violations"], [])
            self.assertEqual(lg["shrinkOpportunities"], [])

            # 8b. New untracked AND tracked 1,501-line source file must FAIL with new_file_exceeds_limit.
            new_big = root / "loop" / "new_bloated.py"
            _write_lines(new_big, 1501)
            out_new = root / "line_new.json"
            untracked_proc = _run_ci_cli("--repo-root", str(root), "--line-limits", "--json-out", str(out_new))
            self.assertNotEqual(untracked_proc.returncode, 0)
            self.assertIn("[FAIL] line_limits", untracked_proc.stdout)
            self.assertIn("loop/new_bloated.py", untracked_proc.stdout)
            self.assertIn("1501", untracked_proc.stdout)
            new_data = json.loads(out_new.read_text(encoding="utf-8"))
            self.assertFalse(new_data["ok"])
            v_new = new_data["gates"]["line_limits"]["violations"]
            self.assertEqual(len(v_new), 1)
            self.assertEqual(v_new[0]["file"], "loop/new_bloated.py")
            self.assertEqual(v_new[0]["rule"], "new_file_exceeds_limit")
            self.assertEqual(v_new[0]["lines"], 1501)
            self.assertEqual(v_new[0]["limit"], 1500)

            _git_add_all(root)
            tracked_big_proc = _run_ci_cli("--repo-root", str(root), "--line-limits")
            self.assertNotEqual(tracked_big_proc.returncode, 0)
            self.assertIn("new_file_exceeds_limit", tracked_big_proc.stdout)

            # Trim new file back to exact 1,500 lines -> passes cleanly.
            _write_lines(new_big, 1500)
            at_cap_proc = _run_ci_cli("--repo-root", str(root), "--line-limits")
            self.assertEqual(at_cap_proc.returncode, 0, at_cap_proc.stdout + at_cap_proc.stderr)

            # 8c. Grandfathered legacy file grows 1,800 -> 1,801 lines -> FAIL with legacy_file_grew.
            _write_lines(root / "loop" / "legacy.py", 1801)
            out_grow = root / "line_grow.json"
            grow_proc = _run_ci_cli("--repo-root", str(root), "--line-limits", "--json-out", str(out_grow))
            self.assertNotEqual(grow_proc.returncode, 0)
            self.assertIn("[FAIL] line_limits", grow_proc.stdout)
            self.assertIn("legacy_file_grew", grow_proc.stdout)
            self.assertIn("1800 -> 1801 (+1)", grow_proc.stdout)
            grow_data = json.loads(out_grow.read_text(encoding="utf-8"))
            v_grow = grow_data["gates"]["line_limits"]["violations"]
            self.assertEqual(len(v_grow), 1)
            self.assertEqual(v_grow[0]["file"], "loop/legacy.py")
            self.assertEqual(v_grow[0]["rule"], "legacy_file_grew")
            self.assertEqual(v_grow[0]["baseline"], 1800)
            self.assertEqual(v_grow[0]["lines"], 1801)
            self.assertEqual(v_grow[0]["delta"], 1)

            # 8d. Grandfathered legacy file shrinks 1,800 -> 1,750 -> PASS + report shrinkOpportunities.
            _write_lines(root / "loop" / "legacy.py", 1750)
            out_shrink = root / "line_shrink.json"
            shrink_proc = _run_ci_cli("--repo-root", str(root), "--line-limits", "--json-out", str(out_shrink))
            self.assertEqual(shrink_proc.returncode, 0, shrink_proc.stdout + shrink_proc.stderr)
            self.assertIn("shrink opportunity: loop/legacy.py: 1800 -> 1750 (-50)", shrink_proc.stdout)
            shrink_data = json.loads(out_shrink.read_text(encoding="utf-8"))
            opps = shrink_data["gates"]["line_limits"]["shrinkOpportunities"]
            self.assertEqual(len(opps), 1)
            self.assertEqual(opps[0]["file"], "loop/legacy.py")
            self.assertEqual(opps[0]["baseline"], 1800)
            self.assertEqual(opps[0]["lines"], 1750)
            self.assertEqual(opps[0]["saved"], 50)
            self.assertFalse(opps[0]["canGraduate"])

            # 8e. --update-line-baseline ratchets legacy.py down to 1,750 and preserves Mac-only entry.
            upd_proc = _run_ci_cli("--repo-root", str(root), "--update-line-baseline")
            self.assertEqual(upd_proc.returncode, 0, upd_proc.stdout + upd_proc.stderr)
            updated_bl = json.loads(baseline_file.read_text(encoding="utf-8"))
            self.assertEqual(updated_bl["grandfathered"], {
                "bin/modot-mac-desktop.swift": 2100,
                "loop/legacy.py": 1750,
            })

            # Shrinking below 1,500 reports canGraduate=True and --update-line-baseline removes it.
            _write_lines(root / "loop" / "legacy.py", 1490)
            grad_check = ci_check.check_line_limits(root)
            self.assertTrue(grad_check["ok"])
            self.assertTrue(grad_check["shrinkOpportunities"][0]["canGraduate"])
            upd2 = _run_ci_cli("--repo-root", str(root), "--update-line-baseline")
            self.assertEqual(upd2.returncode, 0, upd2.stdout + upd2.stderr)
            updated_bl2 = json.loads(baseline_file.read_text(encoding="utf-8"))
            self.assertEqual(updated_bl2["grandfathered"], {"bin/modot-mac-desktop.swift": 2100})

            # 8f. Explicit missing baseline fails non-zero; invalid --max-lines exits code 2.
            missing_bl = _run_ci_cli("--repo-root", str(root), "--line-limits", "--line-baseline", "tools/does_not_exist.json")
            self.assertNotEqual(missing_bl.returncode, 0)
            self.assertIn("Line limit baseline not found", missing_bl.stdout)
            bad_max = _run_ci_cli("--repo-root", str(root), "--line-limits", "--max-lines", "0")
            self.assertEqual(bad_max.returncode, 2)

    # ------------------------------------------------------------------
    # Test 9: M5-1 backendMac/desktopMac manifest validation & Win staging exclusion
    # ------------------------------------------------------------------
    def test_release_verify_validates_mac_manifest_keys_and_excludes_from_win_stage(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory(prefix="ci-mac-man-") as td:
            root = Path(td) / "repo"
            _build_minimal_release_repo(root, include_ts_compiler=False)

            # Add Mac-only backend & desktop files and register them in backendMac/desktopMac.
            (root / "bin" / "modot-mac-desktop.swift").write_text("// mac swift fixture\n", encoding="utf-8")
            (root / "loop" / "posix_only_fixture.py").write_text("import fcntl\n", encoding="utf-8")
            (root / "desktop" / "mac-desktop-host.cjs").write_text("module.exports = () => ({});\n", encoding="utf-8")
            (root / "desktop" / "mac-updater.cjs").write_text("module.exports = {};\n", encoding="utf-8")

            manifest_path = root / "desktop" / "release-files.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["backendMac"] = ["bin/modot-mac-desktop.swift", "loop/posix_only_fixture.py"]
            manifest["desktopMac"] = ["mac-desktop-host.cjs", "mac-updater.cjs"]
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

            # Verify Windows staging excludes backendMac while darwin staging includes it.
            staged_files_seen: list[set[str]] = []
            orig_probe = ci_check._run_python_backend_import_probe

            def spy_probe(backend_dir: Path, extra_mods: list[str]) -> tuple[bool, str]:
                staged_files_seen.append(
                    {p.relative_to(backend_dir).as_posix() for p in backend_dir.rglob("*") if p.is_file()}
                )
                return orig_probe(backend_dir, extra_mods)

            with mock.patch.object(ci_check, "_run_python_backend_import_probe", side_effect=spy_probe):
                with mock.patch.object(ci_check.sys, "platform", "win32"):
                    win_res = ci_check.check_release_verify(root)
                self.assertTrue(win_res["ok"], win_res)
                self.assertEqual(win_res["backendMacFileCount"], 2)
                self.assertEqual(win_res["desktopMacFileCount"], 2)
                self.assertEqual(win_res["stagedBackendFileCount"], win_res["backendFileCount"])
                self.assertNotIn("bin/modot-mac-desktop.swift", staged_files_seen[-1])
                self.assertNotIn("loop/posix_only_fixture.py", staged_files_seen[-1])

                with mock.patch.object(ci_check.sys, "platform", "darwin"):
                    mac_res = ci_check.check_release_verify(root)
                self.assertTrue(mac_res["ok"], mac_res)
                self.assertEqual(mac_res["stagedBackendFileCount"], mac_res["backendFileCount"] + 2)
                self.assertIn("bin/modot-mac-desktop.swift", staged_files_seen[-1])
                self.assertIn("loop/posix_only_fixture.py", staged_files_seen[-1])

            # Unlisted loop module must fail release-verify.
            unlisted = root / "loop" / "forgotten_module.py"
            unlisted.write_text("X = 1\n", encoding="utf-8")
            unlisted_res = ci_check.check_release_verify(root)
            self.assertFalse(unlisted_res["ok"])
            self.assertTrue(any("forgotten_module.py" in e for e in unlisted_res["errors"]), unlisted_res["errors"])
            unlisted.unlink()

            # Missing backendMac entry must fail release-verify.
            (root / "bin" / "modot-mac-desktop.swift").unlink()
            miss_mac = ci_check.check_release_verify(root)
            self.assertFalse(miss_mac["ok"])
            self.assertTrue(any("backendMac" in e and "modot-mac-desktop.swift" in e for e in miss_mac["errors"]), miss_mac["errors"])
            (root / "bin" / "modot-mac-desktop.swift").write_text("// restored\n", encoding="utf-8")

            # Missing desktopMac entry must fail release-verify.
            (root / "desktop" / "mac-updater.cjs").unlink()
            miss_desk_mac = ci_check.check_release_verify(root)
            self.assertFalse(miss_desk_mac["ok"])
            self.assertTrue(any("desktopMac" in e and "mac-updater.cjs" in e for e in miss_desk_mac["errors"]), miss_desk_mac["errors"])
            (root / "desktop" / "mac-updater.cjs").write_text("module.exports = {};\n", encoding="utf-8")

            # Overlapping entry between backend and backendMac must fail release-verify.
            manifest["backendMac"].append(manifest["backend"][0])
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            dup_res = ci_check.check_release_verify(root)
            self.assertFalse(dup_res["ok"])
            self.assertTrue(any("Duplicate entry in both backend and backendMac" in e for e in dup_res["errors"]), dup_res["errors"])


if __name__ == "__main__":
    unittest.main()
