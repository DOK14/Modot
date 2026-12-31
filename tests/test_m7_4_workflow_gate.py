#!/usr/bin/env python3
"""Batch 26 M7-4 GitHub Actions workflow quota gate, entitlements plist, and manifest sync tests."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import unittest
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ENTITLEMENTS_PLIST = REPO_ROOT / "desktop" / "scripts" / "macos-entitlements.plist"
MANIFEST_SYNC_SCRIPT = REPO_ROOT / "desktop" / "scripts" / "release-manifest-sync.cjs"

REQUIRED_ENTITLEMENTS: tuple[str, ...] = (
    "com.apple.security.cs.allow-jit",
    "com.apple.security.cs.allow-unsigned-executable-memory",
    "com.apple.security.cs.disable-library-validation",
    "com.apple.security.device.audio-input",
    "com.apple.security.automation.apple-events",
)

FORBIDDEN_TRIGGERS: frozenset[str] = frozenset({
    "push",
    "pull_request",
    "pull_request_target",
    "schedule",
    "release",
    "workflow_run",
    "create",
    "delete",
    "merge_group",
})

# Base64-encoded forbidden internal tokens so this test file contains zero raw terms.
_ENCODED_PRIVATE_TERMS: tuple[bytes, ...] = (
    b"YnVkZHltaXg=",
    b"Z3p0eWluZ3lvbmc=",
    b"5pm66JCl5re35Ymq",
    b"5bm/5bee5aSp6Z+z",
)


def _extract_workflow_triggers(parsed: dict[str, Any]) -> Any:
    """Return workflow `on` mapping (YAML 1.1 parses bare `on` key as boolean True)."""
    if "on" in parsed:
        return parsed["on"]
    if True in parsed:
        return parsed[True]
    return None


def _validate_workflow_quota_policy(parsed: dict[str, Any], name: str) -> list[str]:
    """Validate strict workflow_dispatch-only trigger & timeout quota guardrails."""
    errors: list[str] = []
    if not isinstance(parsed, dict):
        return [f"{name}: workflow root must be a YAML mapping"]

    triggers = _extract_workflow_triggers(parsed)
    if isinstance(triggers, dict):
        keys = set(triggers.keys())
        bad = sorted(k for k in keys if str(k) in FORBIDDEN_TRIGGERS or str(k) != "workflow_dispatch")
        if bad:
            errors.append(f"{name}: forbidden/non-dispatch trigger(s) detected: {bad}")
        if "workflow_dispatch" not in keys:
            errors.append(f"{name}: missing workflow_dispatch trigger")
    elif isinstance(triggers, list):
        if [str(x) for x in triggers] != ["workflow_dispatch"]:
            errors.append(f"{name}: triggers list must be strictly ['workflow_dispatch'], got {triggers!r}")
    elif isinstance(triggers, str):
        if triggers != "workflow_dispatch":
            errors.append(f"{name}: trigger string must be 'workflow_dispatch', got {triggers!r}")
    else:
        errors.append(f"{name}: missing or invalid 'on' trigger section: {triggers!r}")

    jobs = parsed.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        errors.append(f"{name}: missing jobs mapping")
    else:
        for job_name, job_cfg in jobs.items():
            if not isinstance(job_cfg, dict):
                errors.append(f"{name}: job {job_name!r} must be a mapping")
                continue
            timeout = job_cfg.get("timeout-minutes")
            if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0 or timeout > 60:
                errors.append(
                    f"{name}: job {job_name!r} must set integer timeout-minutes in 1..60 (got {timeout!r})"
                )
    return errors


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


class TestM74WorkflowGate(unittest.TestCase):
    def test_all_github_workflows_are_strictly_workflow_dispatch_only_and_clean(self) -> None:
        self.assertTrue(WORKFLOWS_DIR.is_dir(), f"Missing workflows dir: {WORKFLOWS_DIR}")
        wf_files = sorted(
            p for p in WORKFLOWS_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in (".yml", ".yaml")
        )
        names = [p.name for p in wf_files]
        self.assertIn("ci.yml", names, "Expected .github/workflows/ci.yml")
        self.assertIn("release-macos.yml", names, "Expected .github/workflows/release-macos.yml")

        private_terms = [base64.b64decode(tok).decode("utf-8") for tok in _ENCODED_PRIVATE_TERMS]
        private_rx = re.compile("|".join(re.escape(t) for t in private_terms), re.IGNORECASE)

        for wf_path in wf_files:
            with self.subTest(workflow=wf_path.name):
                raw_bytes = wf_path.read_bytes()
                self.assertNotIn(b"\r", raw_bytes, f"{wf_path.name} must use pure LF line endings")
                text = raw_bytes.decode("utf-8")
                self.assertIsNone(
                    private_rx.search(text),
                    f"{wf_path.name} contains a forbidden privacy/internal term",
                )

                parsed = yaml.safe_load(text)
                errors = _validate_workflow_quota_policy(parsed, wf_path.name)
                self.assertEqual(errors, [], f"Quota gate failed for {wf_path.name}: {errors}")

                # Double-check explicit absence of push/pull_request/schedule keys
                triggers = _extract_workflow_triggers(parsed)
                if isinstance(triggers, dict):
                    for forbidden in ("push", "pull_request", "schedule"):
                        self.assertNotIn(forbidden, triggers, f"{wf_path.name} must not trigger on {forbidden}")

    def test_release_macos_workflow_contract_and_safety_guardrails(self) -> None:
        wf_path = WORKFLOWS_DIR / "release-macos.yml"
        self.assertTrue(wf_path.is_file(), f"Missing {wf_path}")
        raw_text = wf_path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw_text)
        self.assertIsInstance(parsed, dict)

        # 1. Trigger inputs contract
        triggers = _extract_workflow_triggers(parsed)
        self.assertIsInstance(triggers, dict)
        self.assertEqual(list(triggers.keys()), ["workflow_dispatch"])
        inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}

        runner_mode = inputs.get("runner_mode") or {}
        self.assertEqual(runner_mode.get("default"), "self-hosted")
        self.assertEqual(runner_mode.get("type"), "choice")
        self.assertEqual(runner_mode.get("options"), ["self-hosted", "github-hosted"])

        publish_release = inputs.get("publish_release") or {}
        self.assertEqual(publish_release.get("type"), "boolean")
        self.assertIs(publish_release.get("default"), False, "publish_release MUST default to false")

        notarize = inputs.get("notarize") or {}
        self.assertEqual(notarize.get("type"), "boolean")

        sign_mode = inputs.get("sign_mode") or {}
        self.assertEqual(sign_mode.get("type"), "choice")
        self.assertIn("developer-id", sign_mode.get("options") or [])
        self.assertIn("ad-hoc", sign_mode.get("options") or [])

        # 2. Concurrency & job timeouts + self-hosted default
        self.assertTrue(parsed.get("concurrency"), "release-macos.yml must configure concurrency")
        jobs = parsed.get("jobs") or {}
        self.assertGreaterEqual(len(jobs), 1)

        all_steps: list[dict[str, Any]] = []
        for job_name, job_cfg in jobs.items():
            timeout = job_cfg.get("timeout-minutes")
            self.assertIsInstance(timeout, int, f"{job_name}: timeout-minutes must be int")
            self.assertLessEqual(timeout, 60, f"{job_name}: timeout-minutes must be <= 60")
            self.assertGreater(timeout, 0)
            runs_on = str(job_cfg.get("runs-on") or "")
            self.assertIn("self-hosted", runs_on, f"{job_name}: must default to self-hosted")
            self.assertIn(
                "inputs.runner_mode == 'github-hosted'",
                runs_on,
                f"{job_name}: github-hosted must be opt-in only",
            )
            steps = job_cfg.get("steps") or []
            all_steps.extend(s for s in steps if isinstance(s, dict))

        # 3. Ephemeral keychain cleanup MUST run with if: always()
        cleanup_steps = [
            s for s in all_steps
            if "always()" in str(s.get("if", ""))
            and "delete-keychain" in str(s.get("run", ""))
        ]
        self.assertGreaterEqual(
            len(cleanup_steps),
            1,
            "release-macos.yml must clean up ephemeral keychain in an `if: always()` step",
        )

        # 4. Pipeline runs ci_check, build-macos.cjs --ci, and release-manifest-sync.cjs --check
        all_run_scripts = "\n".join(str(s.get("run", "")) for s in all_steps)
        unwrapped_scripts = re.sub(r"\\\s*\n\s*", " ", all_run_scripts)
        self.assertIn("ci_check.py", unwrapped_scripts)
        self.assertIn("build-macos.cjs", unwrapped_scripts)
        self.assertIn("--ci", unwrapped_scripts)
        self.assertIn("release-manifest-sync.cjs", unwrapped_scripts)
        self.assertRegex(unwrapped_scripts, r"release-manifest-sync\.cjs[^\n]*--check")

        # 5. Any `gh release upload` step MUST be gated behind inputs.publish_release
        upload_steps = [s for s in all_steps if "gh release upload" in str(s.get("run", ""))]
        self.assertGreaterEqual(len(upload_steps), 1, "Expected gh release upload step")
        for step in upload_steps:
            step_if = str(step.get("if", ""))
            self.assertIn(
                "publish_release",
                step_if,
                f"Release upload step {step.get('name')!r} must be gated on inputs.publish_release",
            )

    def test_quota_policy_validator_rejects_disallowed_triggers_and_excessive_timeout(self) -> None:
        base_job = {"build": {"runs-on": "self-hosted", "timeout-minutes": 30, "steps": []}}

        bad_push = {"on": {"push": {"branches": ["main"]}, "workflow_dispatch": {}}, "jobs": base_job}
        self.assertTrue(_validate_workflow_quota_policy(bad_push, "bad_push.yml"))

        bad_pr = {"on": {"pull_request": {}, "workflow_dispatch": {}}, "jobs": base_job}
        self.assertTrue(_validate_workflow_quota_policy(bad_pr, "bad_pr.yml"))

        bad_sched = {"on": {"schedule": [{"cron": "0 0 * * *"}]}, "jobs": base_job}
        self.assertTrue(_validate_workflow_quota_policy(bad_sched, "bad_sched.yml"))

        bad_timeout = {
            "on": {"workflow_dispatch": {}},
            "jobs": {"build": {"runs-on": "self-hosted", "timeout-minutes": 90, "steps": []}},
        }
        self.assertTrue(_validate_workflow_quota_policy(bad_timeout, "bad_timeout.yml"))

        good_wf = {"on": {"workflow_dispatch": {}}, "jobs": base_job}
        self.assertEqual(_validate_workflow_quota_policy(good_wf, "good.yml"), [])

    def test_macos_entitlements_plist_contains_all_five_required_boolean_true_keys(self) -> None:
        self.assertTrue(ENTITLEMENTS_PLIST.is_file(), f"Missing {ENTITLEMENTS_PLIST}")
        raw = ENTITLEMENTS_PLIST.read_bytes()
        self.assertNotIn(b"\r", raw, "macos-entitlements.plist must use pure LF line endings")

        parsed = plistlib.loads(raw)
        self.assertIsInstance(parsed, dict)
        for key in REQUIRED_ENTITLEMENTS:
            self.assertIn(key, parsed, f"Missing required entitlement key: {key}")
            self.assertIs(parsed[key], True, f"Entitlement {key} must be boolean True")

    def test_release_manifest_sync_cli_check_passes_aligned_and_fails_tampered(self) -> None:
        node_exe = shutil.which("node")
        self.assertIsNotNone(node_exe, "node executable is required in PATH")
        self.assertTrue(MANIFEST_SYNC_SCRIPT.is_file(), f"Missing {MANIFEST_SYNC_SCRIPT}")

        with tempfile.TemporaryDirectory(prefix="modot-m7-4-py-") as td:
            root = Path(td)
            win_bin = root / "Modot-CLI-Hub-1.1.16-x64-Setup.exe"
            mac_bin = root / "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg"
            win_payload = b"PY-CROSSCHECK-WIN-INSTALLER-" + b"A" * 2048
            mac_payload = b"PY-CROSSCHECK-MAC-DMG-" + b"B" * 4096
            win_bin.write_bytes(win_payload)
            mac_bin.write_bytes(mac_payload)

            update_json = root / "clihub-update.json"
            pages_json = root / "updates" / "clihub.json"
            sums_file = root / "SHA256SUMS.txt"
            mac_sha_file = root / "Modot-CLI-Hub-v1.1.16-macos-arm64.dmg.sha256"

            # Generate aligned dual-platform manifests
            gen = subprocess.run(
                [
                    node_exe,
                    str(MANIFEST_SYNC_SCRIPT),
                    "--version", "1.1.16",
                    "--tag", "clihub-v1.1.16",
                    "--repo", "DOK14/Modot",
                    "--release-date", "2026-12-31",
                    "--notes", "Automated M7-4 dual-platform fixture",
                    "--win-artifact", str(win_bin),
                    "--mac-artifact", str(mac_bin),
                    "--update-json", str(update_json),
                    "--pages-json", str(pages_json),
                    "--sums-file", str(sums_file),
                    "--mac-sha-file", str(mac_sha_file),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(gen.returncode, 0, gen.stdout + gen.stderr)

            # Verify aligned state exits 0
            check_cmd = [
                node_exe,
                str(MANIFEST_SYNC_SCRIPT),
                "--check",
                "--update-json", str(update_json),
                "--pages-json", str(pages_json),
                "--sums-file", str(sums_file),
                "--mac-sha-file", str(mac_sha_file),
            ]
            ok_check = subprocess.run(
                check_cmd,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(ok_check.returncode, 0, ok_check.stdout + ok_check.stderr)

            # Verify computed hashes match exact bytes
            upd_data = json.loads(update_json.read_text(encoding="utf-8"))
            self.assertEqual(upd_data["platforms"]["win32-x64"]["sha256"], _sha256_bytes(win_payload))
            self.assertEqual(upd_data["platforms"]["darwin-arm64"]["sha256"], _sha256_bytes(mac_payload))

            # Tamper SHA-256 in updates/clihub.json -> --check MUST fail non-zero
            orig_pages = pages_json.read_text(encoding="utf-8")
            tampered = json.loads(orig_pages)
            tampered["platforms"]["darwin-arm64"]["sha256"] = "0" * 64
            pages_json.write_text(json.dumps(tampered, indent=2) + "\n", encoding="utf-8", newline="\n")

            bad_check = subprocess.run(
                check_cmd,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(
                bad_check.returncode,
                0,
                "release-manifest-sync.cjs --check MUST exit non-zero on tampered SHA-256",
            )

            # Restore pages JSON, tamper SHA256SUMS.txt -> --check MUST fail non-zero
            pages_json.write_text(orig_pages, encoding="utf-8", newline="\n")
            orig_sums = sums_file.read_text(encoding="utf-8")
            sums_file.write_text("f" * 64 + "  Modot-CLI-Hub-v1.1.16-macos-arm64.dmg\n", encoding="utf-8", newline="\n")

            bad_sums = subprocess.run(
                check_cmd,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(
                bad_sums.returncode,
                0,
                "release-manifest-sync.cjs --check MUST exit non-zero when SHA256SUMS.txt diverges",
            )

            # Restore SHA256SUMS.txt -> passes cleanly again
            sums_file.write_text(orig_sums, encoding="utf-8", newline="\n")
            restored = subprocess.run(
                check_cmd,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)


if __name__ == "__main__":
    unittest.main()
