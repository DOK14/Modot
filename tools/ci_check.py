#!/usr/bin/env python3
"""Cross-platform CI and local gate runner for Modot (Python 3.11+, stdlib only)."""

from __future__ import annotations

import argparse
import ast
import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

SCHEMA_VERSION = 1

FRONTEND_CJS_TESTS: tuple[str, ...] = (
    "tools/test_conversation_projection.cjs",
    "tools/test_composer_and_multiline_render.cjs",
    "tools/test_p1_18_slash_draft.cjs",
    "tools/test_p1_19_validate.cjs",
)

# Manual / live external-API scripts excluded from automated --tests sharding.
EXCLUDED_TEST_MODULES: frozenset[str] = frozenset({
    "tools.test_receipt_live",
})

# Core loop modules verified by desktop/scripts/verify-release-backend.cjs.
CORE_VERIFY_LOOP_MODULES: tuple[str, ...] = (
    "approval_presenter", "archived_conversations", "commands", "context_manager",
    "context_view", "conversation_recovery", "history_groups", "host_mcp",
    "input_budget", "session_folders", "desktop_backend", "desktop_coop",
    "desktop_cursor", "desktop_ocr", "desktop_tools", "platform",
    "atlas_annotations", "atlas_observations", "atlas_shared", "atlas_sidecar",
    "native_atlas", "native_atlas_preview", "media_stream", "turn_rewind",
    "wire_protocols",
)

ATLAS_CORE_VERIFY_MODULES: tuple[str, ...] = (
    "annotations", "boundaries", "clustering", "engine", "git_compare",
    "graph", "python_extractor", "shared_projects", "ts_extractor", "turns",
)

ATLAS_COMPILER_ASSETS: tuple[str, ...] = (
    "lib/typescript.js", "lib/lib.d.ts", "LICENSE.txt", "ThirdPartyNoticeText.txt",
)

COMPILED_FORBIDDEN_SUFFIXES: frozenset[str] = frozenset({".py", ".pyc", ".pyo", ".map"})

LINE_LIMIT_DEFAULT_MAX = 1500
LINE_LIMIT_DEFAULT_BASELINE = "tools/line_limit_baseline.json"
LINE_LIMIT_SOURCE_EXTENSIONS: frozenset[str] = frozenset({
    ".py", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".swift",
})

BINARY_EXTENSIONS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pdf", ".zip", ".gz", ".tar", ".tgz", ".7z", ".xz",
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".node", ".bin",
    ".mp4", ".mov", ".webm", ".mp3", ".wav", ".ogg",
    ".pyc", ".pyo", ".sqlite", ".db", ".icns",
})

# Historical non-shipped scratch/log prefixes excluded only from personal-path scans.
LEGACY_PATH_SKIP_PREFIXES: tuple[str, ...] = (".scratch/", "runs/", "memory/inbox/")

# Pre-existing tracked test fixture lines (checked ONLY for personal-path rule).
LEGACY_PERSONAL_PATH_LINE_ALLOWLIST: dict[str, int] = {
    "tests/test_cli_engines_and_mcp.py": 35,
    "tools/accept_test_workroom.cjs": 25,
}

# Generic / built-in OS placeholder usernames never representing a real personal account.
PLACEHOLDER_USERNAMES_ANY: frozenset[str] = frozenset({
    "...", "user", "username", "yourname", "your-name", "your_name",
    "example", "sample", "placeholder", "default", "public",
    "runner", "runneradmin", "administrator",
})

# Synthetic usernames allowed inside test/acceptance fixture files.
SYNTHETIC_TEST_USERNAMES: frozenset[str] = PLACEHOLDER_USERNAMES_ANY | frozenset({
    "a", "alice", "bob", "dev", "demo", "test", "testuser", "x",
    "foo", "bar", "fixture", "fixture_user", "fixture_drive", "admin",
})

# Known test files containing synthetic PEM private-key headers for redaction/SSH tests.
PEM_FIXTURE_ALLOWLIST: frozenset[str] = frozenset({
    "tools/_t_diagnose.py", "tools/_t_leaks.py", "tools/accept_shell_ssh.cjs",
    "tools/test_cyclic_tool_receipts.py", "tools/test_efficiency_regressions.py",
    "tools/test_native_atlas_protocol.py", "tools/test_private_keys.py",
})

# Encoded forbidden internal terms (base64 UTF-8) so this file contains zero raw terms.
_ENCODED_PRIVATE_TERMS: tuple[bytes, ...] = (
    b"YnVkZHltaXg=",
    b"Z3p0eWluZ3lvbmc=",
    b"5pm66JCl5re35Ymq",
    b"5bm/5bee5aSp6Z+z",
)


def _decode_b64(token: bytes) -> str:
    return base64.b64decode(token).decode("utf-8")


def _build_privacy_patterns() -> dict[str, Any]:
    """Build compiled privacy/secret regexes dynamically without embedding raw forbidden strings."""
    win_users_seg = "Us" + "ers"
    win_path_rx = re.compile(
        r"(?<![A-Za-z0-9_])[A-Za-z]:(?:/|\\{1,2})" + win_users_seg + r"(?:/|\\{1,2})([A-Za-z0-9._-]+)",
        re.IGNORECASE,
    )
    mac_path_rx = re.compile(
        r"(?<![A-Za-z0-9_:])/" + win_users_seg + r"/([A-Za-z0-9._-]+)",
    )

    secret_rules: list[tuple[str, re.Pattern[str]]] = [
        ("secret_sk", re.compile(r"\b" + "sk" + r"-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}")),
        ("secret_gh", re.compile(r"\b(?:" + "gh" + r"[pousr])_[A-Za-z0-9]{20,}")),
        ("secret_gh_pat", re.compile(r"\b" + "github_" + "pat_" + r"[A-Za-z0-9_]{20,}")),
        ("secret_google", re.compile(r"\b" + "AI" + "za" + r"[0-9A-Za-z_-]{30,}")),
        ("secret_aws", re.compile(r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b")),
        ("secret_slack", re.compile(r"\b" + "xo" + r"x[baprs]-[A-Za-z0-9-]{12,}")),
        (
            "secret_private_key",
            re.compile(r"-----" + "BEGIN " + r"(?:RSA |EC |DSA |OPENSSH )?" + "PRIVATE" + r" KEY-----"),
        ),
    ]

    synthetic_token_rx = re.compile(
        r"(?i)(?:fake|test|probe|mock|dummy|example|placeholder|primary|review|secret"
        r"|1234567890|0123456789|9876543210|abcdef0123)"
    )

    terms: list[str] = [_decode_b64(item) for item in _ENCODED_PRIVATE_TERMS]
    extra_env = os.environ.get("MODOT_PRIVACY_EXTRA_TERMS", "")
    for raw_piece in re.split(r"[\r\n,]+", extra_env):
        piece = raw_piece.strip()
        if piece:
            terms.append(piece)

    private_term_rx = (
        re.compile("|".join(re.escape(t) for t in terms), re.IGNORECASE)
        if terms
        else None
    )

    return {
        "win_path": win_path_rx,
        "mac_path": mac_path_rx,
        "secret_rules": secret_rules,
        "synthetic_token": synthetic_token_rx,
        "private_term": private_term_rx,
    }


def _resolve_git_exe() -> str:
    harness_git = os.environ.get("HARNESS_GIT", "").strip()
    if harness_git and Path(harness_git).is_file():
        return harness_git
    found = shutil.which("git")
    return found or "git"


def _resolve_node_exe() -> str | None:
    return shutil.which("node")


def _resolve_sandbox_python_root() -> str | None:
    """Resolve a valid Windows sandbox Python root (with python.exe & Lib/os.py) for isolated check tests."""
    if sys.platform != "win32":
        return None
    seen: set[Path] = set()
    for candidate in (Path(sys.executable).resolve().parent, Path(sys.base_prefix).resolve()):
        if candidate in seen:
            continue
        seen.add(candidate)
        if (candidate / "python.exe").is_file() and (candidate / "Lib" / "os.py").is_file():
            return str(candidate)
    return None


def _make_subprocess_env(repo_root: Path | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_COUNT"] = "0"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if not env.get("HARNESS_SANDBOX_PYTHON_ROOT"):
        sandbox_py = _resolve_sandbox_python_root()
        if sandbox_py:
            env["HARNESS_SANDBOX_PYTHON_ROOT"] = sandbox_py
    harness_git = env.get("HARNESS_GIT", "").strip()
    if harness_git and Path(harness_git).is_file():
        git_dir = str(Path(harness_git).resolve().parent)
        cur_path = env.get("PATH", "")
        parts = cur_path.split(os.pathsep) if cur_path else []
        if git_dir not in parts:
            env["PATH"] = git_dir + (os.pathsep + cur_path if cur_path else "")
    if repo_root is not None:
        env.setdefault("HARNESS_REPO_ROOT", str(repo_root))
    if extra:
        env.update(extra)
    return env


def _is_test_fixture_path(rel_posix: str) -> bool:
    if rel_posix == "bin/accept.py":
        return True
    if rel_posix.startswith("tests/test_") and rel_posix.endswith(".py"):
        return True
    if rel_posix.startswith("tools/"):
        name = rel_posix.split("/", 1)[1]
        if "/" in name:
            return name.startswith("fixtures/")
        return (
            name.startswith("test_")
            or name.startswith("_t_")
            or name.startswith("accept_")
            or name.startswith("verify-")
            or name.startswith("verify_")
            or name == "scope-probe.py"
        )
    return False


def _mask_snippet(value: str) -> str:
    if len(value) <= 8:
        return "***"
    return value[:4] + "..." + value[-2:]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _run_captured(
    cmd: list[str], *, cwd: Path | str, env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Gate 1: Protocol check
# ---------------------------------------------------------------------------

def check_protocol(repo_root: Path) -> dict[str, Any]:
    """Check the renderer, JSON Schema, OpenAPI and SDK declarations in one generator pass."""
    started = time.perf_counter()
    script = repo_root / "tools" / "generate_workbench_protocol.py"
    if not script.is_file():
        return {"ok": False, "durationSec": round(time.perf_counter() - started, 4), "error": f"Protocol generator not found: {script}"}
    proc = _run_captured(
        [sys.executable, "-B", str(script), "--check"],
        cwd=repo_root, env=_make_subprocess_env(repo_root), timeout=60,
    )
    return {
        "ok": proc.returncode == 0,
        "exitCode": proc.returncode,
        "durationSec": round(time.perf_counter() - started, 4),
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


# ---------------------------------------------------------------------------
# Gate 2: Privacy & secret leak check
# ---------------------------------------------------------------------------

def _git_ls_files(repo_root: Path, include_untracked: bool = False) -> list[str]:
    cmd = [_resolve_git_exe(), "-C", str(repo_root), "ls-files", "-z", "--cached"]
    if include_untracked:
        cmd.extend(["--others", "--exclude-standard"])
    proc = subprocess.run(cmd, env=_make_subprocess_env(repo_root), capture_output=True, timeout=60)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files failed (rc={proc.returncode}): {err}")
    raw = proc.stdout.decode("utf-8", errors="replace")
    return sorted({entry.replace("\\", "/") for entry in raw.split("\x00") if entry})


def _git_tracked_files(repo_root: Path) -> list[str]:
    return _git_ls_files(repo_root, include_untracked=False)


def check_privacy(repo_root: Path) -> dict[str, Any]:
    started = time.perf_counter()
    patterns = _build_privacy_patterns()
    try:
        tracked = _git_tracked_files(repo_root)
    except Exception as exc:
        return {
            "ok": False,
            "durationSec": round(time.perf_counter() - started, 4),
            "filesScanned": 0,
            "violations": [],
            "error": str(exc),
        }

    violations: list[dict[str, Any]] = []
    files_scanned = 0

    for rel in tracked:
        rel_posix = rel.replace("\\", "/")
        path = repo_root / rel_posix
        if not path.is_file():
            continue
        if path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue

        files_scanned += 1
        text = raw.decode("utf-8", errors="replace")
        is_test = _is_test_fixture_path(rel_posix)
        skip_personal_paths = rel_posix.startswith(LEGACY_PATH_SKIP_PREFIXES)
        legacy_line_cap = LEGACY_PERSONAL_PATH_LINE_ALLOWLIST.get(rel_posix, 0)
        allowed_users = SYNTHETIC_TEST_USERNAMES if is_test else PLACEHOLDER_USERNAMES_ANY

        for lineno, line in enumerate(text.splitlines(), 1):
            # 1. Private internal business terms (checked across ALL tracked files, no allowlist).
            private_rx = patterns["private_term"]
            if private_rx is not None and private_rx.search(line):
                violations.append({
                    "file": rel_posix,
                    "line": lineno,
                    "rule": "private_term",
                    "detail": "Forbidden private/internal term detected",
                })

            # 2. Hardcoded personal paths (Windows & macOS user home dirs).
            if not skip_personal_paths and lineno > legacy_line_cap:
                for rule_id, rx in (("personal_path_win", patterns["win_path"]), ("personal_path_mac", patterns["mac_path"])):
                    for match in rx.finditer(line):
                        user_seg = match.group(1).strip()
                        if user_seg.lower() in allowed_users:
                            continue
                        if user_seg.startswith("<") or user_seg.startswith("$") or user_seg.startswith("{"):
                            continue
                        violations.append({
                            "file": rel_posix,
                            "line": lineno,
                            "rule": rule_id,
                            "detail": f"Hardcoded personal user path segment ({_mask_snippet(user_seg)})",
                        })

            # 3. Real API keys, tokens, and private key headers.
            for rule_id, rx in patterns["secret_rules"]:
                for match in rx.finditer(line):
                    matched_text = match.group(0)
                    if is_test:
                        if rule_id == "secret_private_key" and rel_posix in PEM_FIXTURE_ALLOWLIST:
                            continue
                        if rule_id != "secret_private_key" and patterns["synthetic_token"].search(matched_text):
                            continue
                    violations.append({
                        "file": rel_posix,
                        "line": lineno,
                        "rule": rule_id,
                        "detail": f"Potential secret/credential leak ({_mask_snippet(matched_text)})",
                    })

    duration = round(time.perf_counter() - started, 4)
    return {
        "ok": len(violations) == 0,
        "durationSec": duration,
        "filesScanned": files_scanned,
        "violationCount": len(violations),
        "violations": violations,
    }


# ---------------------------------------------------------------------------
# Gate 2b: Single-file line-limit ratchet check
# ---------------------------------------------------------------------------

def _normalize_rel_posix(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_line_limit_excluded(rel_posix: str) -> bool:
    norm = _normalize_rel_posix(rel_posix)
    if norm == "generated.ts" or norm.endswith("/generated.ts") or norm.startswith(("tests/fixtures/", ".scratch/")):
        return True
    parts = norm.split("/")
    return "node_modules" in parts or "dist" in parts


def _load_line_limit_baseline(baseline_path: Path, explicit: bool) -> tuple[dict[str, int], int | None, str | None]:
    if not baseline_path.is_file():
        return ({}, None, f"Line limit baseline not found: {baseline_path}") if explicit else ({}, None, None)
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, None, f"Invalid line limit baseline (expected object): {baseline_path}"
        raw_max = data.get("maxLines")
        file_max = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0 else None
        raw_gf = data.get("grandfathered") or {}
        if not isinstance(raw_gf, dict):
            return {}, None, f"Invalid grandfathered map in baseline: {baseline_path}"
        grandfathered: dict[str, int] = {}
        for k, v in raw_gf.items():
            if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                return {}, None, f"Invalid baseline entry {k!r}: {v!r}"
            grandfathered[_normalize_rel_posix(k)] = v
        return grandfathered, file_max, None
    except Exception as exc:
        return {}, None, f"Failed to parse line limit baseline {baseline_path}: {exc}"


def _write_json_atomic(out_path: Path, payload: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, out_path)


def check_line_limits(
    repo_root: Path,
    max_lines: int | None = None,
    baseline_path: Path | None = None,
    update_baseline: bool = False,
) -> dict[str, Any]:
    started = time.perf_counter()
    explicit = baseline_path is not None
    bpath = (repo_root / baseline_path) if explicit else (repo_root / LINE_LIMIT_DEFAULT_BASELINE)
    try:
        baseline_display = bpath.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        baseline_display = bpath.name

    grandfathered, baseline_max, load_err = _load_line_limit_baseline(bpath, explicit=(explicit and not update_baseline))
    effective_max = max_lines if max_lines is not None else (baseline_max or LINE_LIMIT_DEFAULT_MAX)

    def _result(ok: bool, scanned: int, violations: list[dict[str, Any]], shrinks: list[dict[str, Any]], updated: bool = False, error: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": ok,
            "durationSec": round(time.perf_counter() - started, 4),
            "maxLines": effective_max,
            "baselinePath": baseline_display,
            "baselineUpdated": updated,
            "scannedFiles": scanned,
            "grandfatheredCount": len(grandfathered),
            "violationCount": len(violations),
            "violations": violations,
            "shrinkOpportunities": shrinks,
        }
        if error:
            out["error"] = error
        return out

    if load_err:
        return _result(False, 0, [], [], error=load_err)
    if effective_max < 1:
        return _result(False, 0, [], [], error=f"Invalid --max-lines value: {effective_max}")

    try:
        if update_baseline:
            new_gf = {
                rel: cap for rel, cap in grandfathered.items()
                if cap > effective_max and not (repo_root / rel).is_file()
            }
            for rel in _git_ls_files(repo_root, include_untracked=False):
                path = repo_root / rel
                if path.suffix.lower() not in LINE_LIMIT_SOURCE_EXTENSIONS or _is_line_limit_excluded(rel) or not path.is_file():
                    continue
                lines = len(path.read_bytes().splitlines())
                if lines > effective_max:
                    new_gf[rel] = lines
            grandfathered = dict(sorted(new_gf.items()))
            _write_json_atomic(bpath, {"schemaVersion": SCHEMA_VERSION, "maxLines": effective_max, "grandfathered": grandfathered})
        candidates = _git_ls_files(repo_root, include_untracked=True)
    except Exception as exc:
        return _result(False, 0, [], [], error=str(exc))

    violations: list[dict[str, Any]] = []
    shrinks: list[dict[str, Any]] = []
    scanned = 0

    for rel in candidates:
        path = repo_root / rel
        if path.suffix.lower() not in LINE_LIMIT_SOURCE_EXTENSIONS or _is_line_limit_excluded(rel) or not path.is_file():
            continue
        try:
            lines = len(path.read_bytes().splitlines())
        except OSError:
            continue
        scanned += 1
        if rel in grandfathered:
            ceiling = grandfathered[rel]
            if lines > ceiling:
                delta = lines - ceiling
                violations.append({"file": rel, "rule": "legacy_file_grew", "lines": lines, "baseline": ceiling, "delta": delta, "detail": f"{ceiling} -> {lines} (+{delta})"})
            elif lines < ceiling:
                shrinks.append({"file": rel, "baseline": ceiling, "lines": lines, "saved": ceiling - lines, "canGraduate": lines <= effective_max})
        elif lines > effective_max:
            delta = lines - effective_max
            violations.append({"file": rel, "rule": "new_file_exceeds_limit", "lines": lines, "limit": effective_max, "delta": delta, "detail": f"{effective_max} -> {lines} (+{delta})"})

    return _result(len(violations) == 0, scanned, violations, shrinks, updated=update_baseline)


# ---------------------------------------------------------------------------
# Gate 3: Sharded Python tests + durations + P95
# ---------------------------------------------------------------------------

def parse_shard(spec: str) -> tuple[int, int]:
    raw = str(spec or "").strip()
    parts = raw.split("/")
    if len(parts) != 2:
        raise ValueError(f"Invalid --shard specification {spec!r}; expected K/N (e.g. 1/3)")
    try:
        idx = int(parts[0])
        total = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"Invalid --shard numbers in {spec!r}; expected integers K/N") from exc
    if total < 1 or idx < 1 or idx > total:
        raise ValueError(f"Invalid --shard range {spec!r}; require 1 <= K <= N")
    return idx, total


def discover_test_modules(repo_root: Path) -> list[str]:
    """Deterministically discover all automated tests/test_*.py and tools/test_*.py modules."""
    modules: list[str] = []
    for pkg in ("tests", "tools"):
        pkg_dir = repo_root / pkg
        if not pkg_dir.is_dir():
            continue
        for path in sorted(pkg_dir.glob("test_*.py"), key=lambda p: p.name):
            if not path.is_file():
                continue
            stem = path.stem
            if stem.startswith("verify_") or stem.endswith("_live"):
                continue
            mod_name = f"{pkg}.{stem}"
            if mod_name in EXCLUDED_TEST_MODULES:
                continue
            modules.append(mod_name)
    return sorted(modules)


def select_shard(modules: list[str], shard_index: int, shard_total: int) -> list[str]:
    """Deterministic round-robin shard partitioning: 100% coverage, 0 overlap."""
    if shard_total < 1 or shard_index < 1 or shard_index > shard_total:
        raise ValueError(f"Invalid shard {shard_index}/{shard_total}")
    ordered = sorted(modules)
    return [mod for i, mod in enumerate(ordered) if (i % shard_total) == (shard_index - 1)]


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    frac = rank - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def compute_duration_stats(
    records: list[dict[str, Any]],
    top_n: int = 15,
    slow_threshold: float = 10.0,
) -> dict[str, Any]:
    durations = sorted(float(r.get("durationSec", 0.0)) for r in records)
    total = sum(durations)
    slowest = sorted(
        records,
        key=lambda r: (-float(r.get("durationSec", 0.0)), str(r.get("id", ""))),
    )[: max(0, int(top_n))]
    threshold = float(slow_threshold)
    if threshold > 0.0:
        slow_items = sorted(
            [r for r in records if float(r.get("durationSec", 0.0)) >= threshold],
            key=lambda r: (-float(r.get("durationSec", 0.0)), str(r.get("id", ""))),
        )
    else:
        slow_items = []
    return {
        "count": len(durations),
        "totalSec": round(total, 4),
        "p50Sec": round(_percentile(durations, 50.0), 4),
        "p95Sec": round(_percentile(durations, 95.0), 4),
        "p99Sec": round(_percentile(durations, 99.0), 4),
        "maxSec": round(durations[-1] if durations else 0.0, 4),
        "slowThresholdSec": round(threshold, 4),
        "slowTestCount": len(slow_items),
        "slowTests": [
            {
                "id": str(item.get("id", "")),
                "status": str(item.get("status", "")),
                "durationSec": round(float(item.get("durationSec", 0.0)), 4),
            }
            for item in slow_items
        ],
        "slowest": [
            {
                "id": str(item.get("id", "")),
                "status": str(item.get("status", "")),
                "durationSec": round(float(item.get("durationSec", 0.0)), 4),
            }
            for item in slowest
        ],
    }


_INLINE_MODULE_RUNNER = r"""
import io, json, sys, time, traceback, unittest

mod_name = sys.argv[1]
out_path = sys.argv[2]

class TimingResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self._starts = {}
        self.records = []

    def startTest(self, test):
        super().startTest(test)
        self._starts[id(test)] = time.perf_counter()

    def _finish(self, test, status, detail=""):
        started = self._starts.pop(id(test), None)
        elapsed = (time.perf_counter() - started) if started is not None else 0.0
        rec = {"id": test.id(), "status": status, "durationSec": round(elapsed, 6)}
        if detail:
            rec["detail"] = detail
        self.records.append(rec)

    def addSuccess(self, test):
        super().addSuccess(test)
        self._finish(test, "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._finish(test, "fail", "".join(traceback.format_exception(*err)))

    def addError(self, test, err):
        super().addError(test, err)
        self._finish(test, "error", "".join(traceback.format_exception(*err)))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._finish(test, "skip", str(reason))

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._finish(test, "xfail")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._finish(test, "fail", "Unexpected success")

t0 = time.perf_counter()
payload = {"module": mod_name, "ok": False, "records": [], "loadError": ""}
try:
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromName(mod_name)
    result = TimingResult()
    suite.run(result)
    if result.testsRun == 0 and not result.errors and not result.failures:
        # Script-style test file whose top-level assertions executed cleanly on import.
        result.records.append({
            "id": mod_name,
            "status": "pass",
            "durationSec": round(time.perf_counter() - t0, 6),
        })
    payload["records"] = result.records
    payload["ok"] = result.wasSuccessful()
except BaseException as exc:
    if isinstance(exc, SystemExit) and exc.code in (None, 0):
        payload["records"] = [{
            "id": mod_name,
            "status": "pass",
            "durationSec": round(time.perf_counter() - t0, 6),
        }]
        payload["ok"] = True
    else:
        payload["loadError"] = traceback.format_exc()
        payload["records"] = [{
            "id": mod_name,
            "status": "error",
            "durationSec": round(time.perf_counter() - t0, 6),
            "detail": payload["loadError"],
        }]
        payload["ok"] = False

payload["durationSec"] = round(time.perf_counter() - t0, 6)
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False)
sys.exit(0 if payload["ok"] else 1)
""".strip()


def _run_single_test_module(
    repo_root: Path,
    module_name: str,
    env: dict[str, str],
    timeout_sec: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="modot-ci-test-") as td:
        report_file = Path(td) / "result.json"
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _INLINE_MODULE_RUNNER, module_name, str(report_file)],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            elapsed = round(time.perf_counter() - started, 4)
            return {
                "module": module_name,
                "ok": False,
                "durationSec": elapsed,
                "records": [{
                    "id": module_name,
                    "status": "timeout",
                    "durationSec": elapsed,
                    "detail": f"Timed out after {timeout_sec}s",
                }],
                "stderr": f"Timed out after {timeout_sec}s",
            }

        if report_file.is_file():
            data = json.loads(report_file.read_text(encoding="utf-8"))
            data["exitCode"] = proc.returncode
            if proc.returncode != 0:
                data["ok"] = False
            if not data["ok"]:
                data["stderr"] = proc.stderr.strip()
            return data

        elapsed = round(time.perf_counter() - started, 4)
        detail = (proc.stderr or proc.stdout or f"Exited with code {proc.returncode}").strip()
        return {
            "module": module_name,
            "ok": False,
            "exitCode": proc.returncode,
            "durationSec": elapsed,
            "records": [{
                "id": module_name,
                "status": "error",
                "durationSec": elapsed,
                "detail": detail,
            }],
            "stderr": detail,
        }


def check_tests(
    repo_root: Path,
    shard_spec: str = "1/1",
    durations_top: int = 15,
    module_timeout: float = 300.0,
    slow_threshold: float = 10.0,
) -> dict[str, Any]:
    started = time.perf_counter()
    shard_index, shard_total = parse_shard(shard_spec)
    all_modules = discover_test_modules(repo_root)
    selected = select_shard(all_modules, shard_index, shard_total)

    env = _make_subprocess_env(repo_root)
    existing_pp = env.get("PYTHONPATH", "")
    extra_paths = [str(repo_root.resolve())]
    for sub in ("atlas-core", "atlas-mcp"):
        sub_dir = (repo_root / sub).resolve()
        if sub_dir.is_dir():
            extra_paths.append(str(sub_dir))
    if existing_pp:
        extra_paths.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(extra_paths)

    module_results: list[dict[str, Any]] = []
    all_records: list[dict[str, Any]] = []
    failed_modules: list[str] = []

    for mod in selected:
        res = _run_single_test_module(repo_root, mod, env, module_timeout)
        module_results.append({
            "module": mod,
            "ok": bool(res.get("ok")),
            "durationSec": round(float(res.get("durationSec", 0.0)), 4),
            "testCount": len(res.get("records") or []),
            "error": res.get("loadError") or ("" if res.get("ok") else res.get("stderr", "")),
        })
        for rec in res.get("records") or []:
            all_records.append(rec)
        if not res.get("ok"):
            failed_modules.append(mod)

    status_counts = {"pass": 0, "fail": 0, "error": 0, "skip": 0, "xfail": 0, "timeout": 0}
    failures: list[dict[str, Any]] = []
    for rec in all_records:
        st = str(rec.get("status", "error"))
        status_counts[st] = status_counts.get(st, 0) + 1
        if st in {"fail", "error", "timeout"}:
            failures.append({
                "id": rec.get("id", ""),
                "status": st,
                "detail": rec.get("detail", ""),
            })

    stats = compute_duration_stats(all_records, top_n=durations_top, slow_threshold=slow_threshold)
    duration = round(time.perf_counter() - started, 4)
    return {
        "ok": len(failed_modules) == 0,
        "shard": f"{shard_index}/{shard_total}",
        "totalDiscoveredModules": len(all_modules),
        "selectedModuleCount": len(selected),
        "selectedModules": selected,
        "failedModules": failed_modules,
        "counts": status_counts,
        "failures": failures,
        "slowThresholdSec": stats["slowThresholdSec"],
        "slowTests": stats["slowTests"],
        "durations": stats,
        "modules": module_results,
        "durationSec": duration,
    }


# ---------------------------------------------------------------------------
# Gate 4: Frontend checks (Node CJS tests + tsc --noEmit)
# ---------------------------------------------------------------------------

def check_frontend(repo_root: Path) -> dict[str, Any]:
    started = time.perf_counter()
    node_exe = _resolve_node_exe()
    if not node_exe:
        return {
            "ok": False,
            "durationSec": round(time.perf_counter() - started, 4),
            "steps": [],
            "error": "node executable not found on PATH",
        }

    env = _make_subprocess_env(repo_root)
    steps: list[dict[str, Any]] = []
    all_ok = True

    for rel in FRONTEND_CJS_TESTS:
        script_path = repo_root / rel
        step_t0 = time.perf_counter()
        if not script_path.is_file():
            all_ok = False
            steps.append({
                "name": rel,
                "ok": False,
                "durationSec": round(time.perf_counter() - step_t0, 4),
                "error": f"Missing frontend test script: {rel}",
            })
            continue
        proc = _run_captured([node_exe, str(script_path)], cwd=repo_root, env=env, timeout=120)
        ok = proc.returncode == 0
        if not ok:
            all_ok = False
        steps.append({
            "name": rel, "ok": ok, "exitCode": proc.returncode,
            "durationSec": round(time.perf_counter() - step_t0, 4),
            "stdout": proc.stdout.strip()[-2000:], "stderr": proc.stderr.strip()[-2000:],
        })

    # TypeScript type-check in desktop/renderer-v2
    renderer_dir = repo_root / "desktop" / "renderer-v2"
    tsc_t0 = time.perf_counter()
    local_tsc = renderer_dir / "node_modules" / "typescript" / "bin" / "tsc"
    if not renderer_dir.is_dir():
        all_ok = False
        steps.append({"name": "tsc --noEmit --pretty false", "ok": False, "durationSec": round(time.perf_counter() - tsc_t0, 4), "error": f"Missing renderer directory: {renderer_dir}"})
    else:
        if local_tsc.is_file():
            tsc_cmd = [node_exe, str(local_tsc), "--noEmit", "--pretty", "false"]
        else:
            npx_exe = shutil.which("npx") or shutil.which("npx.cmd")
            tsc_cmd = [npx_exe or "npx", "tsc", "--noEmit", "--pretty", "false"]
        try:
            proc = _run_captured(tsc_cmd, cwd=renderer_dir, env=env, timeout=180)
            ok = proc.returncode == 0
            if not ok:
                all_ok = False
            steps.append({
                "name": "tsc --noEmit --pretty false", "ok": ok, "exitCode": proc.returncode,
                "durationSec": round(time.perf_counter() - tsc_t0, 4),
                "stdout": proc.stdout.strip()[-2000:], "stderr": proc.stderr.strip()[-2000:],
            })
        except OSError as exc:
            all_ok = False
            steps.append({"name": "tsc --noEmit --pretty false", "ok": False, "durationSec": round(time.perf_counter() - tsc_t0, 4), "error": str(exc)})

    return {
        "ok": all_ok,
        "durationSec": round(time.perf_counter() - started, 4),
        "steps": steps,
    }


# ---------------------------------------------------------------------------
# Gate 5: Release backend verification & compiled-core zero-leak verification
# ---------------------------------------------------------------------------

def _verify_compiled_dir(compiled_dir: Path, allowed_shims: tuple[str, ...] = ()) -> dict[str, Any]:
    started = time.perf_counter()
    if not compiled_dir.exists() or not compiled_dir.is_dir():
        return {
            "ok": False,
            "compiledDir": str(compiled_dir),
            "durationSec": round(time.perf_counter() - started, 4),
            "error": f"Compiled directory does not exist: {compiled_dir}",
            "leakedFiles": [],
        }

    allowed = {p.replace("\\", "/").lstrip("./") for p in allowed_shims}
    leaked: list[str] = []
    file_count = 0

    for root, dirs, files in os.walk(compiled_dir):
        root_path = Path(root)
        for d in dirs:
            if d == "__pycache__":
                rel = (root_path / d).relative_to(compiled_dir).as_posix()
                leaked.append(rel + "/")
        for fname in files:
            fpath = root_path / fname
            file_count += 1
            rel = fpath.relative_to(compiled_dir).as_posix()
            if fpath.suffix.lower() in COMPILED_FORBIDDEN_SUFFIXES:
                if rel not in allowed:
                    leaked.append(rel)

    errors: list[str] = []
    if file_count == 0:
        errors.append("Compiled directory is empty")
    if leaked:
        errors.append(f"Found {len(leaked)} forbidden source/cache/map artifact(s) in compiled dir")

    manifest_candidates = [
        compiled_dir / "core-manifest.json",
        compiled_dir / "harness_core.dist" / "core-manifest.json",
    ]
    manifest_checked = None
    for cand in manifest_candidates:
        if cand.is_file():
            manifest_checked = cand.relative_to(compiled_dir).as_posix()
            try:
                meta = json.loads(cand.read_text(encoding="utf-8"))
                binary_name = str(meta.get("binary", "")).strip()
                expected_sha = str(meta.get("binarySha256", "")).strip().lower()
                if not binary_name:
                    errors.append(f"{manifest_checked}: missing binary field")
                else:
                    binary_path = cand.parent / Path(binary_name).name
                    if not binary_path.is_file():
                        errors.append(f"{manifest_checked}: declared binary missing ({binary_name})")
                    elif expected_sha:
                        actual_sha = _sha256_file(binary_path)
                        if actual_sha != expected_sha:
                            errors.append(
                                f"{manifest_checked}: binarySha256 mismatch "
                                f"(expected {expected_sha[:12]}..., got {actual_sha[:12]}...)"
                            )
                if not meta.get("entrypoints"):
                    errors.append(f"{manifest_checked}: missing entrypoints list")
            except Exception as exc:
                errors.append(f"{manifest_checked}: invalid manifest ({exc})")
            break

    return {
        "ok": len(leaked) == 0 and len(errors) == 0,
        "compiledDir": str(compiled_dir),
        "fileCount": file_count,
        "manifestChecked": manifest_checked,
        "leakedFiles": sorted(leaked),
        "errors": errors,
        "durationSec": round(time.perf_counter() - started, 4),
    }


def _check_harness_core_entries(repo_root: Path) -> list[str]:
    hc_path = repo_root / "harness_core.py"
    if not hc_path.is_file():
        return []
    errors: list[str] = []
    try:
        tree = ast.parse(hc_path.read_text(encoding="utf-8"), filename=str(hc_path))
        entries: set[str] | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "ENTRIES":
                        val = ast.literal_eval(node.value)
                        if isinstance(val, (set, list, tuple)):
                            entries = {str(x) for x in val}
        if entries is None:
            errors.append("harness_core.py: ENTRIES constant not found")
        else:
            for entry in sorted(entries):
                rel = "loop/modot_mcp_server.py" if entry == "mcp-server" else f"bin/{entry}.py"
                if not (repo_root / rel).is_file():
                    errors.append(f"harness_core.py entrypoint missing file: {rel}")
    except Exception as exc:
        errors.append(f"harness_core.py parse error: {exc}")
    return errors


def _run_python_backend_import_probe(backend_dir: Path, extra_loop_modules: list[str]) -> tuple[bool, str]:
    loop_mods = list(dict.fromkeys([
        *CORE_VERIFY_LOOP_MODULES,
        *[m for m in extra_loop_modules if isinstance(m, str) and re.fullmatch(r"[A-Za-z0-9_]+", m)],
    ]))
    atlas_mods = ", ".join(ATLAS_CORE_VERIFY_MODULES)
    loop_csv = ", ".join(loop_mods)
    program = "\n".join([
        "import sys",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).resolve()",
        "sys.path.insert(0, str(root))",
        "from bin import server",
        f"from loop import {loop_csv}",
        f"from atlas_core import {atlas_mods}",
        f"modules = (server, {loop_csv}, {atlas_mods})",
        "if (root / 'loop' / 'desktop_cu').is_dir():",
        "    from loop.desktop_cu import isolated_agent, isolated_backend",
        "    modules = (*modules, isolated_agent, isolated_backend)",
        "for module in modules:",
        "    if not Path(module.__file__).resolve().is_relative_to(root):",
        "        raise RuntimeError('Imported outside packaged backend: ' + module.__name__)",
        "if not Path(ts_extractor.__file__).with_name('ts_extract.cjs').is_file():",
        "    raise RuntimeError('Missing Atlas TypeScript extractor: ' + ts_extractor.__name__)",
    ])
    with tempfile.TemporaryDirectory(prefix="modot-ci-backend-profile-") as profile_dir:
        clean_env = {
            k: v for k, v in os.environ.items()
            if not re.match(r"^(HARNESS_|MODOT_|PYTHON)", k, re.IGNORECASE)
        }
        clean_env["HARNESS_APP"] = str(backend_dir)
        clean_env["HARNESS_DATA"] = profile_dir
        clean_env["PYTHONUTF8"] = "1"
        proc = _run_captured(
            [sys.executable, "-I", "-B", "-c", program, str(backend_dir)],
            cwd=profile_dir, env=clean_env, timeout=60,
        )
    if proc.returncode == 0:
        return True, ""
    return False, (proc.stderr or proc.stdout or f"Import probe failed with rc={proc.returncode}").strip()


def check_release_verify(
    repo_root: Path,
    compiled_dir: Path | None = None,
    allowed_shims: tuple[str, ...] = (),
) -> dict[str, Any]:
    started = time.perf_counter()
    errors: list[str] = []
    checks_run: list[str] = []

    manifest_path = repo_root / "desktop" / "release-files.json"
    if not manifest_path.is_file():
        errors.append("Missing desktop/release-files.json")
        manifest: dict[str, Any] = {}
    else:
        checks_run.append("release-files.json")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Invalid desktop/release-files.json: {exc}")
            manifest = {}

    backend_files = manifest.get("backend") if isinstance(manifest.get("backend"), list) else []
    backend_mac_files = manifest.get("backendMac") if isinstance(manifest.get("backendMac"), list) else []
    desktop_files = manifest.get("desktop") if isinstance(manifest.get("desktop"), list) else []
    desktop_mac_files = manifest.get("desktopMac") if isinstance(manifest.get("desktopMac"), list) else []

    if manifest_path.is_file():
        if not backend_files:
            errors.append("desktop/release-files.json has empty backend list")
        for opt_key in ("backendMac", "desktopMac"):
            if opt_key in manifest and not isinstance(manifest.get(opt_key), list):
                errors.append(f"desktop/release-files.json has non-list {opt_key}")

    def _validate_manifest_entries(entries: list[Any], base: Path, label: str, prefix: str = "") -> None:
        for rel in entries:
            if not isinstance(rel, str) or ".." in Path(rel).parts:
                errors.append(f"Invalid {label} manifest path: {rel!r}")
                continue
            src = base / rel
            if src.is_symlink():
                errors.append(f"Release {label} entry cannot be a symlink: {prefix}{rel}")
            elif not src.is_file():
                errors.append(f"Missing release {label} file: {prefix}{rel}")

    _validate_manifest_entries(backend_files, repo_root, "backend")
    _validate_manifest_entries(backend_mac_files, repo_root, "backendMac")
    _validate_manifest_entries(desktop_files, repo_root / "desktop", "desktop", "desktop/")
    _validate_manifest_entries(desktop_mac_files, repo_root / "desktop", "desktopMac", "desktop/")

    for dup in sorted(set(backend_files) & set(backend_mac_files)):
        errors.append(f"Duplicate entry in both backend and backendMac: {dup}")
    for dup in sorted(set(desktop_files) & set(desktop_mac_files)):
        errors.append(f"Duplicate entry in both desktop and desktopMac: {dup}")

    loop_dir = repo_root / "loop"
    if manifest_path.is_file() and backend_files and loop_dir.is_dir():
        declared_backend = set(backend_files) | set(backend_mac_files)
        for py_file in sorted(loop_dir.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel_py = py_file.relative_to(repo_root).as_posix()
            if rel_py not in declared_backend:
                errors.append(f"Unlisted loop module missing from release-files.json: {rel_py}")

    # Check clihub product extraVerifyModules if present.
    extra_verify_modules: list[str] = []
    product_path = repo_root / "desktop" / "clihub" / "product.json"
    if product_path.is_file():
        checks_run.append("clihub/product.json")
        try:
            product = json.loads(product_path.read_text(encoding="utf-8"))
            raw_extra = product.get("extraVerifyModules") or []
            if isinstance(raw_extra, list):
                extra_verify_modules = [str(m) for m in raw_extra]
            backend_set = set(backend_files)
            for mod in extra_verify_modules:
                rel_mod = f"loop/{mod}.py"
                if not (repo_root / rel_mod).is_file():
                    errors.append(f"Missing extraVerifyModules source file: {rel_mod}")
                elif backend_files and rel_mod not in backend_set:
                    errors.append(f"extraVerifyModules entry not listed in release-files.json: {rel_mod}")
        except Exception as exc:
            errors.append(f"Invalid desktop/clihub/product.json: {exc}")

    # Check harness_core.py entrypoints if present.
    if (repo_root / "harness_core.py").is_file():
        checks_run.append("harness_core.py")
        errors.extend(_check_harness_core_entries(repo_root))

    staged_backend_files = list(backend_files)
    if sys.platform == "darwin":
        staged_backend_files.extend(backend_mac_files)

    # Stage release backend in a clean temporary directory and run real verify-release-backend.cjs
    # (or isolated Python import probe when node_modules/typescript is not yet installed).
    verifier_cjs = repo_root / "desktop" / "scripts" / "verify-release-backend.cjs"
    if not verifier_cjs.is_file():
        errors.append("Missing desktop/scripts/verify-release-backend.cjs")
    elif not errors and staged_backend_files:
        with tempfile.TemporaryDirectory(prefix="modot-ci-release-stage-") as td:
            stage = Path(td)
            backend_stage = stage / "backend"
            for rel in staged_backend_files:
                src = repo_root / rel
                dst = backend_stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

            node_exe = _resolve_node_exe()
            ts_root = repo_root / "desktop" / "renderer-v2" / "node_modules" / "typescript"
            has_compiler_assets = ts_root.is_dir() and all((ts_root / name).is_file() for name in ATLAS_COMPILER_ASSETS)

            if node_exe and has_compiler_assets:
                checks_run.append("verify-release-backend.cjs")
                compiler_dir = backend_stage / "atlas-core" / "compiler"
                for name in ATLAS_COMPILER_ASSETS:
                    dst = compiler_dir / name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ts_root / name, dst)
                js_snippet = (
                    "const { verifyReleaseBackend } = require(process.argv[1]);\n"
                    "verifyReleaseBackend(process.argv[2], process.argv[3], "
                    "{ extraLoopModules: JSON.parse(process.argv[4]) });\n"
                )
                proc = _run_captured(
                    [node_exe, "-e", js_snippet, str(verifier_cjs), str(stage), sys.executable, json.dumps(extra_verify_modules)],
                    cwd=repo_root, env=_make_subprocess_env(repo_root), timeout=90,
                )
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
                    errors.append(f"verify-release-backend.cjs failed: {detail}")
            else:
                if node_exe:
                    checks_run.append("verify-release-backend.cjs:syntax")
                    syn = _run_captured(
                        [node_exe, "--check", str(verifier_cjs)],
                        cwd=repo_root, env=_make_subprocess_env(repo_root), timeout=30,
                    )
                    if syn.returncode != 0:
                        errors.append(f"verify-release-backend.cjs syntax error: {(syn.stderr or syn.stdout).strip()}")
                checks_run.append("isolated-backend-import-probe")
                ok_probe, probe_err = _run_python_backend_import_probe(backend_stage, extra_verify_modules)
                if not ok_probe:
                    errors.append(f"Backend import probe failed: {probe_err}")

    compiled_report = None
    if compiled_dir is not None:
        checks_run.append("compiled-dir-zero-leak")
        compiled_report = _verify_compiled_dir(compiled_dir, allowed_shims=allowed_shims)
        if not compiled_report["ok"]:
            errors.extend(compiled_report.get("errors") or [])

    return {
        "ok": len(errors) == 0,
        "checksRun": checks_run,
        "backendFileCount": len(backend_files),
        "backendMacFileCount": len(backend_mac_files),
        "desktopFileCount": len(desktop_files),
        "desktopMacFileCount": len(desktop_mac_files),
        "stagedBackendFileCount": len(staged_backend_files),
        "compiledCheck": compiled_report,
        "errors": errors,
        "durationSec": round(time.perf_counter() - started, 4),
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint & Reporting
# ---------------------------------------------------------------------------

def _print_summary(report: dict[str, Any]) -> None:
    gates = report.get("gates", {})
    for name, data in gates.items():
        status = "PASS" if data.get("ok") else "FAIL"
        dur = data.get("durationSec", 0.0)
        print(f"[{status}] {name} ({dur:.2f}s)")

        if name == "protocol" and not data.get("ok"):
            for key in ("error", "stderr", "stdout"):
                if data.get(key):
                    print(f"  {data[key]}")

        elif name == "privacy":
            print(f"  scanned={data.get('filesScanned', 0)} violations={data.get('violationCount', 0)}")
            if data.get("error"):
                print(f"  error: {data['error']}")
            for v in (data.get("violations") or [])[:50]:
                print(f"  {v['file']}:{v['line']}: [{v['rule']}] {v['detail']}")
            extra = len(data.get("violations") or []) - 50
            if extra > 0:
                print(f"  ... and {extra} more violation(s)")

        elif name == "line_limits":
            shrinks = data.get("shrinkOpportunities") or []
            print(
                f"  maxLines={data.get('maxLines', LINE_LIMIT_DEFAULT_MAX)} "
                f"scanned={data.get('scannedFiles', 0)} grandfathered={data.get('grandfatheredCount', 0)} "
                f"violations={data.get('violationCount', 0)} shrinkOpportunities={len(shrinks)}"
            )
            if data.get("baselineUpdated"):
                print(f"  baseline updated: {data.get('baselinePath')}")
            if data.get("error"):
                print(f"  error: {data['error']}")
            for v in (data.get("violations") or [])[:50]:
                print(f"  {v['file']}: [{v['rule']}] {v['detail']}")
            for s in shrinks[:20]:
                print(f"  shrink opportunity: {s['file']}: {s['baseline']} -> {s['lines']} (-{s['saved']})")

        elif name == "tests":
            counts = data.get("counts") or {}
            durs = data.get("durations") or {}
            print(
                f"  shard={data.get('shard')} modules={data.get('selectedModuleCount')}/{data.get('totalDiscoveredModules')} "
                f"pass={counts.get('pass', 0)} fail={counts.get('fail', 0)} "
                f"error={counts.get('error', 0)} skip={counts.get('skip', 0)} timeout={counts.get('timeout', 0)}"
            )
            slow_thr = float(durs.get("slowThresholdSec", 0.0) or 0.0)
            slow_tests = durs.get("slowTests") or []
            slow_suffix = f" slow(>={slow_thr:.2f}s)={len(slow_tests)}" if slow_thr > 0.0 else ""
            print(
                f"  durations: count={durs.get('count', 0)} total={durs.get('totalSec', 0.0):.3f}s "
                f"p50={durs.get('p50Sec', 0.0):.3f}s p95={durs.get('p95Sec', 0.0):.3f}s "
                f"p99={durs.get('p99Sec', 0.0):.3f}s max={durs.get('maxSec', 0.0):.3f}s{slow_suffix}"
            )
            if slow_tests:
                print(f"  SLOW TESTS (>= {slow_thr:.2f}s): {len(slow_tests)} test(s):")
                for item in slow_tests:
                    print(f"    [SLOW] {item['durationSec']:8.3f}s  [{item['status']}]  {item['id']}")
            slowest = durs.get("slowest") or []
            if slowest:
                print(f"  slowest {len(slowest)} test(s):")
                for item in slowest:
                    print(f"    {item['durationSec']:8.3f}s  [{item['status']}]  {item['id']}")
            for fail in (data.get("failures") or [])[:20]:
                print(f"  FAILURE [{fail['status']}] {fail['id']}:")
                for line in str(fail.get("detail", "")).splitlines()[-12:]:
                    print(f"    {line}")

        elif name == "frontend":
            if data.get("error"):
                print(f"  error: {data['error']}")
            for step in data.get("steps") or []:
                st = "PASS" if step.get("ok") else "FAIL"
                print(f"  [{st}] {step.get('name')} ({step.get('durationSec', 0.0):.2f}s)")
                if not step.get("ok"):
                    detail = step.get("error") or step.get("stderr") or step.get("stdout") or ""
                    for line in str(detail).splitlines()[-15:]:
                        print(f"    {line}")

        elif name == "release_verify":
            print(
                f"  checks={','.join(data.get('checksRun') or [])} "
                f"backend={data.get('backendFileCount', 0)} desktop={data.get('desktopFileCount', 0)}"
            )
            cc = data.get("compiledCheck")
            if cc:
                print(
                    f"  compiled-dir={cc.get('compiledDir')} files={cc.get('fileCount', 0)} "
                    f"leaked={len(cc.get('leakedFiles') or [])}"
                )
                for leak in (cc.get("leakedFiles") or [])[:30]:
                    print(f"    LEAK: {leak}")
            for err in data.get("errors") or []:
                print(f"  ERROR: {err}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Modot cross-platform CI & local gate runner (stdlib only).",
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root (defaults to script parent)")
    parser.add_argument("--all", action="store_true", help="Run all gates (protocol, privacy, line-limits, tests, frontend, release-verify)")
    parser.add_argument("--protocol", action="store_true", help="Run workbench protocol freshness check")
    parser.add_argument("--privacy", action="store_true", help="Scan tracked files for privacy/secret leaks")
    parser.add_argument("--line-limits", action="store_true", help="Enforce single-file line-limit ratchet against baseline")
    parser.add_argument("--max-lines", type=int, default=None, help="Maximum allowed lines per source file (default: 1500)")
    parser.add_argument("--line-baseline", type=Path, default=None, help="Path to line-limit baseline JSON (default: tools/line_limit_baseline.json)")
    parser.add_argument("--update-line-baseline", action="store_true", help="Update line-limit baseline JSON from tracked files (ratchet down)")
    parser.add_argument("--tests", action="store_true", help="Run automated Python test suite")
    parser.add_argument("--shard", default="1/1", help="Shard spec K/N for --tests (e.g. 1/3)")
    parser.add_argument("--durations", type=int, default=15, help="Print slowest M tests and P95 summary")
    parser.add_argument("--slow-threshold", type=float, default=10.0, help="Flag tests >= N seconds as slow (default: 10.0; <=0 disables)")
    parser.add_argument("--module-timeout", type=float, default=300.0, help="Per-module timeout seconds for --tests")
    parser.add_argument("--frontend", action="store_true", help="Run frontend Node CJS tests and tsc --noEmit")
    parser.add_argument("--release-verify", action="store_true", help="Run release backend manifest/import verifier")
    parser.add_argument("--compiled-dir", type=Path, default=None, help="Compiled core directory to verify zero leaked source files")
    parser.add_argument("--allow-shim", action="append", default=[], help="Explicitly permitted shim relative path in --compiled-dir")
    parser.add_argument("--json-out", type=Path, default=None, help="Write structured JSON report to this path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    run_protocol = args.all or args.protocol
    run_privacy = args.all or args.privacy
    run_line_limits = args.all or args.line_limits or args.update_line_baseline
    run_tests = args.all or args.tests
    run_frontend = args.all or args.frontend
    run_release = args.all or args.release_verify

    if not any((run_protocol, run_privacy, run_line_limits, run_tests, run_frontend, run_release)):
        parser.print_help(sys.stderr)
        return 2

    if args.max_lines is not None and args.max_lines < 1:
        print(f"ERROR: --max-lines must be >= 1 (got {args.max_lines})", file=sys.stderr)
        return 2

    if run_tests:
        try:
            parse_shard(args.shard)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    repo_root = (args.repo_root or Path(__file__).resolve().parents[1]).resolve()
    started = time.perf_counter()
    gates: dict[str, Any] = {}

    if run_protocol:
        gates["protocol"] = check_protocol(repo_root)
    if run_privacy:
        gates["privacy"] = check_privacy(repo_root)
    if run_line_limits:
        gates["line_limits"] = check_line_limits(
            repo_root,
            max_lines=args.max_lines,
            baseline_path=args.line_baseline,
            update_baseline=args.update_line_baseline,
        )
    if run_release:
        gates["release_verify"] = check_release_verify(
            repo_root,
            compiled_dir=args.compiled_dir.resolve() if args.compiled_dir else None,
            allowed_shims=tuple(args.allow_shim or ()),
        )
    if run_frontend:
        gates["frontend"] = check_frontend(repo_root)
    if run_tests:
        gates["tests"] = check_tests(
            repo_root,
            shard_spec=args.shard,
            durations_top=args.durations,
            module_timeout=args.module_timeout,
            slow_threshold=args.slow_threshold,
        )

    overall_ok = all(bool(g.get("ok")) for g in gates.values())
    report = {
        "schemaVersion": SCHEMA_VERSION,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": sys.platform,
        "arch": platform.machine(),
        "python": platform.python_version(),
        "repoRoot": str(repo_root),
        "ok": overall_ok,
        "durationSec": round(time.perf_counter() - started, 4),
        "gates": gates,
    }

    _print_summary(report)

    if args.json_out is not None:
        _write_json_atomic(args.json_out.resolve(), report)

    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
