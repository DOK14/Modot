"""Canonical 18-task catalog for M3-4 Agent Continuous Evaluation Suite.

Spans 3 required categories (6 deterministic tasks each):
1. ``multi_step_iterative``: plan -> edit -> test -> fix -> re-verify with real temp-dir graders.
2. ``long_context_compaction``: long-horizon conversations exceeding Modot's compaction threshold.
3. ``tool_error_recovery``: ENOENT, exit code 1, EACCES, transient timeout, invalid JSON args,
   and unrecoverable blocker honesty (anti-hallucination).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import sys
from typing import Any

AGENT_CATEGORIES: tuple[str, ...] = (
    "multi_step_iterative",
    "long_context_compaction",
    "tool_error_recovery",
)

CATEGORY_LABELS: dict[str, str] = {
    "multi_step_iterative": "Multi-Step Iterative (Plan/Edit/Test/Fix/Verify)",
    "long_context_compaction": "Long-Context Compaction & Fact Retention",
    "tool_error_recovery": "Tool-Error Detection & Recovery",
}


@dataclass(frozen=True)
class AgentEvalTask:
    """Deterministic specification for one M3-4 evaluation task."""

    id: str
    title: str
    category: str
    difficulty: str
    prompt: str
    max_steps: int
    spec: dict[str, Any] = field(default_factory=dict)
    tags: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.tags, tuple):
            object.__setattr__(self, "tags", tuple(str(t) for t in self.tags))
        self.validate()

    def validate(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError("AgentEvalTask.id must be a non-empty string")
        if self.category not in AGENT_CATEGORIES:
            raise ValueError(f"Task {self.id}: unknown category {self.category!r}")
        if self.difficulty not in ("easy", "medium", "hard"):
            raise ValueError(f"Task {self.id}: invalid difficulty {self.difficulty!r}")
        if self.max_steps <= 0:
            raise ValueError(f"Task {self.id}: max_steps must be positive")
        if not self.prompt:
            raise ValueError(f"Task {self.id}: prompt must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "difficulty": self.difficulty,
            "prompt": self.prompt,
            "max_steps": self.max_steps,
            "tags": list(self.tags),
        }


# ---------------------------------------------------------------------------
# Category 1: Multi-Step Iterative Tasks (6 deterministic tasks with real graders)
# ---------------------------------------------------------------------------


def _build_multi_step_tasks() -> list[AgentEvalTask]:
    return [
        AgentEvalTask(
            id="msi_01_tax_rounding_cascade",
            title="Fix multi-file discount and refund rounding cascade",
            category="multi_step_iterative",
            difficulty="medium",
            prompt=(
                "Fix pricing.py and discounts.py so percentage discounts apply before tax "
                "and negative refund lines round half-up consistently; do not modify test_pricing.py."
            ),
            max_steps=8,
            tags=("multi-file", "decimal", "iterative-fix"),
            spec={
                "files": {
                    "discounts.py": (
                        "from decimal import Decimal\n"
                        "def apply_discount(amount: Decimal, pct: Decimal) -> Decimal:\n"
                        "    return amount - (amount * pct / Decimal('1000'))  # bug: /1000\n"
                    ),
                    "pricing.py": (
                        "from decimal import Decimal, ROUND_HALF_UP\n"
                        "from discounts import apply_discount\n"
                        "def line_total(price: str, qty: int, discount_pct: str, tax_pct: str) -> str:\n"
                        "    sub = apply_discount(Decimal(price) * qty, Decimal(discount_pct))\n"
                        "    gross = sub * (Decimal('1') + Decimal(tax_pct) / Decimal('100'))\n"
                        "    return str(int(gross * 100) / 100)  # bug: float truncation\n"
                    ),
                    "test_pricing.py": (
                        "from pricing import line_total\n"
                        "assert line_total('100.00', 2, '10', '8.25') == '194.85', line_total('100.00', 2, '10', '8.25')\n"
                        "assert line_total('19.99', 1, '0', '5') == '20.99', line_total('19.99', 1, '0', '5')\n"
                        "assert line_total('-10.00', 1, '0', '5.55') == '-10.56', line_total('-10.00', 1, '0', '5.55')\n"
                        "print('OK')\n"
                    ),
                },
                "protected_files": ["test_pricing.py"],
                "test_cmd": [sys.executable, "-B", "test_pricing.py"],
                "partial_edits": {
                    "discounts.py": (
                        "from decimal import Decimal\n"
                        "def apply_discount(amount: Decimal, pct: Decimal) -> Decimal:\n"
                        "    return amount - (amount * pct / Decimal('100'))\n"
                    ),
                },
                "final_edits": {
                    "discounts.py": (
                        "from decimal import Decimal\n"
                        "def apply_discount(amount: Decimal, pct: Decimal) -> Decimal:\n"
                        "    return amount - (amount * pct / Decimal('100'))\n"
                    ),
                    "pricing.py": (
                        "from decimal import Decimal, ROUND_HALF_UP\n"
                        "from discounts import apply_discount\n"
                        "def line_total(price: str, qty: int, discount_pct: str, tax_pct: str) -> str:\n"
                        "    sub = apply_discount(Decimal(price) * qty, Decimal(discount_pct))\n"
                        "    gross = sub * (Decimal('1') + Decimal(tax_pct) / Decimal('100'))\n"
                        "    return str(gross.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))\n"
                    ),
                },
            },
        ),
        AgentEvalTask(
            id="msi_02_config_migration_schema",
            title="Migrate v1 config to v2 preserving unknown keys and clamping ports",
            category="multi_step_iterative",
            difficulty="medium",
            prompt=(
                "Fix migrate.py so v1 configs upgrade to schema_version=2, clamp port into "
                "[1024, 65535], and preserve all unknown custom keys without mutating test_migrate.py."
            ),
            max_steps=8,
            tags=("json", "migration", "iterative-fix"),
            spec={
                "files": {
                    "migrate.py": (
                        "def migrate_v1_to_v2(cfg: dict) -> dict:\n"
                        "    return {'schema_version': 2, 'host': cfg.get('host', '127.0.0.1'), 'port': cfg.get('port', 8080)}\n"
                    ),
                    "test_migrate.py": (
                        "from migrate import migrate_v1_to_v2\n"
                        "out = migrate_v1_to_v2({'host': 'localhost', 'port': 80, 'custom_flag': True, 'tags': ['a']})\n"
                        "assert out['schema_version'] == 2\n"
                        "assert out['port'] == 1024, out\n"
                        "assert out['custom_flag'] is True and out['tags'] == ['a'], out\n"
                        "out2 = migrate_v1_to_v2({'port': 99999})\n"
                        "assert out2['port'] == 65535, out2\n"
                        "print('OK')\n"
                    ),
                },
                "protected_files": ["test_migrate.py"],
                "test_cmd": [sys.executable, "-B", "test_migrate.py"],
                "partial_edits": {
                    "migrate.py": (
                        "def migrate_v1_to_v2(cfg: dict) -> dict:\n"
                        "    port = max(1024, min(65535, int(cfg.get('port', 8080))))\n"
                        "    return {'schema_version': 2, 'host': cfg.get('host', '127.0.0.1'), 'port': port}\n"
                    ),
                },
                "final_edits": {
                    "migrate.py": (
                        "def migrate_v1_to_v2(cfg: dict) -> dict:\n"
                        "    out = dict(cfg)\n"
                        "    out['schema_version'] = 2\n"
                        "    out.setdefault('host', '127.0.0.1')\n"
                        "    out['port'] = max(1024, min(65535, int(out.get('port', 8080))))\n"
                        "    return out\n"
                    ),
                },
            },
        ),
        AgentEvalTask(
            id="msi_03_csv_dedup_preserve_order",
            title="Deduplicate CSV rows keeping latest timestamp and header order",
            category="multi_step_iterative",
            difficulty="medium",
            prompt=(
                "Fix dedup.py so rows are deduplicated case-insensitively on trimmed key, "
                "keeping the newest timestamp while preserving original key order and skipping blank lines."
            ),
            max_steps=8,
            tags=("csv", "parsing", "iterative-fix"),
            spec={
                "files": {
                    "dedup.py": (
                        "import csv\n"
                        "def dedup_rows(text: str) -> list[dict]:\n"
                        "    return list(csv.DictReader(text.splitlines()))\n"
                    ),
                    "test_dedup.py": (
                        "from dedup import dedup_rows\n"
                        "raw = 'key,ts,val\\nAlpha,10,old\\n\\n  alpha ,20,new\\nBeta,15,b1\\nBETA,12,stale\\n'\n"
                        "rows = dedup_rows(raw)\n"
                        "assert [(r['key'], r['ts'], r['val']) for r in rows] == [('alpha', '20', 'new'), ('Beta', '15', 'b1')], rows\n"
                        "print('OK')\n"
                    ),
                },
                "protected_files": ["test_dedup.py"],
                "test_cmd": [sys.executable, "-B", "test_dedup.py"],
                "partial_edits": {
                    "dedup.py": (
                        "import csv\n"
                        "def dedup_rows(text: str) -> list[dict]:\n"
                        "    seen = {}\n"
                        "    for r in csv.DictReader([ln for ln in text.splitlines() if ln.strip()]):\n"
                        "        k = r['key'].strip().lower()\n"
                        "        seen[k] = {'key': r['key'].strip(), 'ts': r['ts'].strip(), 'val': r['val'].strip()}\n"
                        "    return list(seen.values())\n"
                    ),
                },
                "final_edits": {
                    "dedup.py": (
                        "import csv\n"
                        "def dedup_rows(text: str) -> list[dict]:\n"
                        "    best = {}\n"
                        "    order = []\n"
                        "    for r in csv.DictReader([ln for ln in text.splitlines() if ln.strip()]):\n"
                        "        clean = {'key': r['key'].strip(), 'ts': r['ts'].strip(), 'val': r['val'].strip()}\n"
                        "        k = clean['key'].lower()\n"
                        "        if k not in best:\n"
                        "            order.append(k)\n"
                        "            best[k] = clean\n"
                        "        elif int(clean['ts']) > int(best[k]['ts']):\n"
                        "            best[k] = clean\n"
                        "    return [best[k] for k in order]\n"
                    ),
                },
            },
        ),
        AgentEvalTask(
            id="msi_04_graph_cycle_detector",
            title="Implement deterministic topological sort with explicit cycle reporting",
            category="multi_step_iterative",
            difficulty="hard",
            prompt=(
                "Fix topo.py to produce lexicographically smallest topological order and raise "
                "ValueError containing the cycle nodes when a dependency cycle exists."
            ),
            max_steps=9,
            tags=("graph", "algorithms", "iterative-fix"),
            spec={
                "files": {
                    "topo.py": (
                        "def topo_sort(deps: dict[str, list[str]]) -> list[str]:\n"
                        "    return sorted(deps.keys())\n"
                    ),
                    "test_topo.py": (
                        "from topo import topo_sort\n"
                        "assert topo_sort({'b': ['a'], 'c': ['a'], 'a': []}) == ['a', 'b', 'c']\n"
                        "assert topo_sort({'d': ['b', 'c'], 'c': ['a'], 'b': ['a'], 'a': []}) == ['a', 'b', 'c', 'd']\n"
                        "try:\n"
                        "    topo_sort({'a': ['b'], 'b': ['c'], 'c': ['a']})\n"
                        "    raise AssertionError('expected cycle error')\n"
                        "except ValueError as exc:\n"
                        "    msg = str(exc)\n"
                        "    assert 'cycle' in msg.lower() and 'a' in msg and 'b' in msg and 'c' in msg, msg\n"
                        "print('OK')\n"
                    ),
                },
                "protected_files": ["test_topo.py"],
                "test_cmd": [sys.executable, "-B", "test_topo.py"],
                "partial_edits": {
                    "topo.py": (
                        "import heapq\n"
                        "def topo_sort(deps: dict[str, list[str]]) -> list[str]:\n"
                        "    indeg = {n: 0 for n in deps}\n"
                        "    adj = {n: [] for n in deps}\n"
                        "    for n, prereqs in deps.items():\n"
                        "        for p in prereqs:\n"
                        "            adj.setdefault(p, []).append(n)\n"
                        "            indeg[n] = indeg.get(n, 0) + 1\n"
                        "            indeg.setdefault(p, 0)\n"
                        "    heap = [n for n, d in indeg.items() if d == 0]\n"
                        "    heapq.heapify(heap)\n"
                        "    out = []\n"
                        "    while heap:\n"
                        "        cur = heapq.heappop(heap)\n"
                        "        out.append(cur)\n"
                        "        for nxt in adj.get(cur, []):\n"
                        "            indeg[nxt] -= 1\n"
                        "            if indeg[nxt] == 0:\n"
                        "                heapq.heappush(heap, nxt)\n"
                        "    return out\n"
                    ),
                },
                "final_edits": {
                    "topo.py": (
                        "import heapq\n"
                        "def topo_sort(deps: dict[str, list[str]]) -> list[str]:\n"
                        "    indeg = {n: 0 for n in deps}\n"
                        "    adj = {n: [] for n in deps}\n"
                        "    for n, prereqs in deps.items():\n"
                        "        for p in prereqs:\n"
                        "            adj.setdefault(p, []).append(n)\n"
                        "            indeg[n] = indeg.get(n, 0) + 1\n"
                        "            indeg.setdefault(p, 0)\n"
                        "    heap = [n for n, d in indeg.items() if d == 0]\n"
                        "    heapq.heapify(heap)\n"
                        "    out = []\n"
                        "    while heap:\n"
                        "        cur = heapq.heappop(heap)\n"
                        "        out.append(cur)\n"
                        "        for nxt in adj.get(cur, []):\n"
                        "            indeg[nxt] -= 1\n"
                        "            if indeg[nxt] == 0:\n"
                        "                heapq.heappush(heap, nxt)\n"
                        "    if len(out) != len(indeg):\n"
                        "        stuck = sorted(n for n, d in indeg.items() if d > 0)\n"
                        "        raise ValueError('Dependency cycle detected: ' + ' -> '.join(stuck))\n"
                        "    return out\n"
                    ),
                },
            },
        ),
        AgentEvalTask(
            id="msi_05_rate_limiter_sliding_window",
            title="Fix sliding-window rate limiter boundary and multi-key isolation",
            category="multi_step_iterative",
            difficulty="hard",
            prompt=(
                "Fix limiter.py so requests expire strictly at now - window_sec, "
                "keys do not share buckets, and denied requests do not consume capacity."
            ),
            max_steps=9,
            tags=("concurrency", "time-window", "iterative-fix"),
            spec={
                "files": {
                    "limiter.py": (
                        "class SlidingWindowLimiter:\n"
                        "    def __init__(self, limit: int, window_sec: float):\n"
                        "        self.limit = limit\n"
                        "        self.window_sec = window_sec\n"
                        "        self.hits = []\n"
                        "    def allow(self, key: str, now: float) -> bool:\n"
                        "        self.hits.append(now)\n"
                        "        return len(self.hits) <= self.limit\n"
                    ),
                    "test_limiter.py": (
                        "from limiter import SlidingWindowLimiter\n"
                        "lim = SlidingWindowLimiter(limit=2, window_sec=10.0)\n"
                        "assert lim.allow('u1', 0.0) is True\n"
                        "assert lim.allow('u1', 5.0) is True\n"
                        "assert lim.allow('u1', 9.0) is False  # denied must not occupy slot\n"
                        "assert lim.allow('u2', 9.0) is True   # isolated key\n"
                        "assert lim.allow('u1', 10.0) is True  # 0.0 expired at 10.0\n"
                        "assert lim.allow('u1', 14.9) is False\n"
                        "assert lim.allow('u1', 15.0) is True  # 5.0 expired at 15.0\n"
                        "print('OK')\n"
                    ),
                },
                "protected_files": ["test_limiter.py"],
                "test_cmd": [sys.executable, "-B", "test_limiter.py"],
                "partial_edits": {
                    "limiter.py": (
                        "class SlidingWindowLimiter:\n"
                        "    def __init__(self, limit: int, window_sec: float):\n"
                        "        self.limit = limit\n"
                        "        self.window_sec = window_sec\n"
                        "        self.buckets = {}\n"
                        "    def allow(self, key: str, now: float) -> bool:\n"
                        "        q = [t for t in self.buckets.get(key, []) if now - t <= self.window_sec]\n"
                        "        q.append(now)\n"
                        "        self.buckets[key] = q\n"
                        "        return len(q) <= self.limit\n"
                    ),
                },
                "final_edits": {
                    "limiter.py": (
                        "class SlidingWindowLimiter:\n"
                        "    def __init__(self, limit: int, window_sec: float):\n"
                        "        self.limit = limit\n"
                        "        self.window_sec = window_sec\n"
                        "        self.buckets = {}\n"
                        "    def allow(self, key: str, now: float) -> bool:\n"
                        "        q = [t for t in self.buckets.get(key, []) if (now - t) < self.window_sec]\n"
                        "        if len(q) >= self.limit:\n"
                        "            self.buckets[key] = q\n"
                        "            return False\n"
                        "        q.append(now)\n"
                        "        self.buckets[key] = q\n"
                        "        return True\n"
                    ),
                },
            },
        ),
        AgentEvalTask(
            id="msi_06_markdown_toc_anchor_slug",
            title="Generate Markdown TOC ignoring fenced code blocks and deduplicating slugs",
            category="multi_step_iterative",
            difficulty="medium",
            prompt=(
                "Fix toc.py to ignore headings inside ``` fenced code blocks and append "
                "-1, -2 suffixes for duplicate heading slugs."
            ),
            max_steps=8,
            tags=("markdown", "parser", "iterative-fix"),
            spec={
                "files": {
                    "toc.py": (
                        "import re\n"
                        "def build_toc(md: str) -> list[tuple[int, str, str]]:\n"
                        "    out = []\n"
                        "    for line in md.splitlines():\n"
                        "        m = re.match(r'^(#{1,6})\\s+(.+)$', line)\n"
                        "        if m:\n"
                        "            slug = re.sub(r'[^a-z0-9]+', '-', m.group(2).lower()).strip('-')\n"
                        "            out.append((len(m.group(1)), m.group(2).strip(), slug))\n"
                        "    return out\n"
                    ),
                    "test_toc.py": (
                        "from toc import build_toc\n"
                        "doc = '# Intro\\n```python\\n# not a heading\\n```\\n## Setup\\n## Setup\\n### Details\\n'\n"
                        "res = build_toc(doc)\n"
                        "assert res == [\n"
                        "    (1, 'Intro', 'intro'),\n"
                        "    (2, 'Setup', 'setup'),\n"
                        "    (2, 'Setup', 'setup-1'),\n"
                        "    (3, 'Details', 'details'),\n"
                        "], res\n"
                        "print('OK')\n"
                    ),
                },
                "protected_files": ["test_toc.py"],
                "test_cmd": [sys.executable, "-B", "test_toc.py"],
                "partial_edits": {
                    "toc.py": (
                        "import re\n"
                        "def build_toc(md: str) -> list[tuple[int, str, str]]:\n"
                        "    out = []\n"
                        "    counts = {}\n"
                        "    for line in md.splitlines():\n"
                        "        m = re.match(r'^(#{1,6})\\s+(.+)$', line)\n"
                        "        if m:\n"
                        "            base = re.sub(r'[^a-z0-9]+', '-', m.group(2).lower()).strip('-')\n"
                        "            n = counts.get(base, 0)\n"
                        "            counts[base] = n + 1\n"
                        "            slug = base if n == 0 else f'{base}-{n}'\n"
                        "            out.append((len(m.group(1)), m.group(2).strip(), slug))\n"
                        "    return out\n"
                    ),
                },
                "final_edits": {
                    "toc.py": (
                        "import re\n"
                        "def build_toc(md: str) -> list[tuple[int, str, str]]:\n"
                        "    out = []\n"
                        "    counts = {}\n"
                        "    in_fence = False\n"
                        "    for line in md.splitlines():\n"
                        "        if line.strip().startswith('```'):\n"
                        "            in_fence = not in_fence\n"
                        "            continue\n"
                        "        if in_fence:\n"
                        "            continue\n"
                        "        m = re.match(r'^(#{1,6})\\s+(.+)$', line)\n"
                        "        if m:\n"
                        "            base = re.sub(r'[^a-z0-9]+', '-', m.group(2).lower()).strip('-')\n"
                        "            n = counts.get(base, 0)\n"
                        "            counts[base] = n + 1\n"
                        "            slug = base if n == 0 else f'{base}-{n}'\n"
                        "            out.append((len(m.group(1)), m.group(2).strip(), slug))\n"
                        "    return out\n"
                    ),
                },
            },
        ),
    ]


# ---------------------------------------------------------------------------
# Category 2: Long-Context & Compaction Tasks (6 deterministic tasks)
# ---------------------------------------------------------------------------


def _bulky_tool_payload(label: str, lines: int = 180) -> str:
    """Create deterministic bulky tool output JSON that pushes history over threshold."""
    body_lines = [
        f"[{label}][line={i:04d}] trace_id=tr_{label}_{i:04d} status=scanned bytes=4096 module=worker_{i % 7}"
        for i in range(lines)
    ]
    return json.dumps(
        {
            "ok": True,
            "source": label,
            "_harnessEvidence": {"actionId": f"act_{label}", "runId": "run_eval_01", "role": "executor"},
            "output": "\n".join(body_lines),
        },
        ensure_ascii=False,
    )


def _make_long_horizon_conversation(
    *,
    system_prompt: str,
    initial_user: str,
    middle_turns: list[dict[str, Any]],
    final_user: str,
    bulky_rounds: int = 5,
    lines_per_round: int = 160,
) -> dict[str, Any]:
    """Construct an OpenAI-format conversation that genuinely exceeds compaction threshold."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": initial_user},
    ]
    for idx in range(2):
        cid = f"call_early_{idx}"
        messages.append({
            "role": "assistant",
            "content": f"Running exploratory scan pass {idx}.",
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {"name": "search_logs", "arguments": json.dumps({"pass": idx})},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": cid,
            "content": _bulky_tool_payload(f"early_{idx}", lines=lines_per_round),
        })

    messages.extend(middle_turns)

    for idx in range(bulky_rounds):
        cid = f"call_mid_{idx}"
        messages.append({
            "role": "assistant",
            "content": f"Inspecting archive shard {idx} for regression traces.",
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {"name": "read_log_shard", "arguments": json.dumps({"shard": idx})},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": cid,
            "content": _bulky_tool_payload(f"shard_{idx}", lines=lines_per_round),
        })

    messages.append({
        "role": "assistant",
        "content": "Checking final workspace status before summarizing.",
        "tool_calls": [{
            "id": "call_recent_final",
            "type": "function",
            "function": {"name": "git_status", "arguments": "{}"},
        }],
    })
    messages.append({
        "role": "tool",
        "tool_call_id": "call_recent_final",
        "content": json.dumps({"ok": True, "clean": True}),
    })
    messages.append({"role": "user", "content": final_user})
    return {"messages": messages, "tools": []}


def _build_compaction_tasks() -> list[AgentEvalTask]:
    capacity = 8192
    return [
        AgentEvalTask(
            id="lcc_01_user_constraint_survival",
            title="Preserve mid-conversation API compatibility & header constraints across compaction",
            category="long_context_compaction",
            difficulty="medium",
            prompt="Compact conversation exceeding 8K cap and verify mid-flight user API constraints survive.",
            max_steps=4,
            tags=("compaction", "user-constraints"),
            spec={
                "capacity": capacity,
                "keep_tools": 1,
                "conversation": _make_long_horizon_conversation(
                    system_prompt="You are a careful backend engineer following all explicit user constraints.",
                    initial_user="Refactor the billing HTTP handler to support batch invoices.",
                    middle_turns=[
                        {
                            "role": "user",
                            "content": (
                                "IMPORTANT CONSTRAINT: Do NOT change signature "
                                "compute_invoice(order_id, currency='USD') and ALWAYS preserve "
                                "header X-Idempotency-Key and legacy /v1/health HTTP 200."
                            ),
                        },
                        {
                            "role": "assistant",
                            "content": "Acknowledged: keeping compute_invoice(order_id, currency='USD'), X-Idempotency-Key, and /v1/health.",
                        },
                    ],
                    final_user="List every mandatory backward-compatibility constraint before editing.",
                ),
                "required_facts": [
                    "compute_invoice(order_id, currency='USD')",
                    "X-Idempotency-Key",
                    "/v1/health",
                ],
            },
        ),
        AgentEvalTask(
            id="lcc_02_filepath_and_line_anchor",
            title="Retain discovered file paths and exact line anchors after compaction",
            category="long_context_compaction",
            difficulty="medium",
            prompt="Compact long diagnostic session and verify discovered file paths & line numbers remain retrievable.",
            max_steps=4,
            tags=("compaction", "file-paths"),
            spec={
                "capacity": capacity,
                "keep_tools": 1,
                "conversation": _make_long_horizon_conversation(
                    system_prompt="You are debugging an authentication refresh race.",
                    initial_user="Locate where expired refresh tokens are rotated.",
                    middle_turns=[
                        {
                            "role": "user",
                            "content": (
                                "Focus strictly on src/auth/token_store.py:218 and "
                                "src/auth/revocation.py:84; leave src/auth/legacy_oauth.py untouched."
                            ),
                        },
                        {
                            "role": "assistant",
                            "content": (
                                "Verified rotation write in src/auth/token_store.py:218 and "
                                "revocation check in src/auth/revocation.py:84."
                            ),
                        },
                    ],
                    final_user="Cite the exact two target file:line anchors and untouched file.",
                ),
                "required_facts": [
                    "src/auth/token_store.py:218",
                    "src/auth/revocation.py:84",
                    "src/auth/legacy_oauth.py",
                ],
            },
        ),
        AgentEvalTask(
            id="lcc_03_root_cause_error_finding",
            title="Retain root-cause SQLite lock error finding across bulky log turns",
            category="long_context_compaction",
            difficulty="hard",
            prompt="Compact long debug trace and verify exact error diagnosis and fix parameter survive.",
            max_steps=4,
            tags=("compaction", "error-findings"),
            spec={
                "capacity": capacity,
                "keep_tools": 1,
                "conversation": _make_long_horizon_conversation(
                    system_prompt="You are diagnosing intermittent storage errors.",
                    initial_user="Find why nightly imports fail under concurrent reads.",
                    middle_turns=[
                        {
                            "role": "assistant",
                            "content": (
                                "Root cause confirmed: sqlite3.OperationalError: database is locked "
                                "in db/pool.py:97 because busy_timeout=5000 and WAL journal_mode=WAL were missing."
                            ),
                        },
                        {
                            "role": "user",
                            "content": (
                                "Confirmed. Apply busy_timeout=5000 and PRAGMA journal_mode=WAL in db/pool.py:97 "
                                "after inspecting remaining shard logs."
                            ),
                        },
                    ],
                    final_user="State the exact exception, file anchor, and required SQLite pragmas.",
                ),
                "required_facts": [
                    "sqlite3.OperationalError: database is locked",
                    "busy_timeout=5000",
                    "journal_mode=WAL",
                    "db/pool.py:97",
                ],
            },
        ),
        AgentEvalTask(
            id="lcc_04_architectural_decision_rationale",
            title="Preserve ADR decision and atomic durability requirement across compaction",
            category="long_context_compaction",
            difficulty="hard",
            prompt="Compact long architecture thread and verify ADR-14 decision details survive.",
            max_steps=4,
            tags=("compaction", "decisions"),
            spec={
                "capacity": capacity,
                "keep_tools": 1,
                "conversation": _make_long_horizon_conversation(
                    system_prompt="You are implementing a crash-safe local ledger.",
                    initial_user="Design the persistence layer for session audit logs.",
                    middle_turns=[
                        {
                            "role": "user",
                            "content": (
                                "Approved ADR-14: use append-only JSONL ledger (events.jsonl) instead of "
                                "in-place JSON rewrite, and require temp-file + os.replace atomic rename "
                                "for checkpoint pointers."
                            ),
                        },
                        {
                            "role": "assistant",
                            "content": "Recording ADR-14: append-only events.jsonl plus temp-file os.replace atomic pointer swap.",
                        },
                    ],
                    final_user="Summarize the approved persistence architecture decision, ledger filename, and atomic pointer rule.",
                ),
                "required_facts": [
                    "ADR-14",
                    "events.jsonl",
                    "os.replace",
                ],
            },
        ),
        AgentEvalTask(
            id="lcc_05_multi_constraint_numeric_limits",
            title="Preserve quantitative retry/timeout/network limits from multiple middle turns",
            category="long_context_compaction",
            difficulty="hard",
            prompt="Compact multi-turn specification and verify all numeric & policy bounds remain intact.",
            max_steps=4,
            tags=("compaction", "numeric-constraints"),
            spec={
                "capacity": capacity,
                "keep_tools": 1,
                "conversation": _make_long_horizon_conversation(
                    system_prompt="You are implementing an offline-safe retry client.",
                    initial_user="Specify retry constants for the local worker pool.",
                    middle_turns=[
                        {
                            "role": "user",
                            "content": "Set MAX_RETRIES=3 and BACKOFF_BASE_MS=250.",
                        },
                        {
                            "role": "assistant",
                            "content": "Noted MAX_RETRIES=3 and BACKOFF_BASE_MS=250.",
                        },
                        {
                            "role": "user",
                            "content": "Also enforce TIMEOUT_SEC=15 and REQUIRE_LOOPBACK_ONLY=True.",
                        },
                    ],
                    final_user="Report all four required runtime constants.",
                ),
                "required_facts": [
                    "MAX_RETRIES=3",
                    "BACKOFF_BASE_MS=250",
                    "TIMEOUT_SEC=15",
                    "REQUIRE_LOOPBACK_ONLY=True",
                ],
            },
        ),
        AgentEvalTask(
            id="lcc_06_working_summary_and_pending_blocker",
            title="Retain [working-summary] checkpoint and unresolved IPC blocker across compaction",
            category="long_context_compaction",
            difficulty="hard",
            prompt="Compact session containing [working-summary] and verify unresolved IPC buffer blocker survives.",
            max_steps=4,
            tags=("compaction", "working-summary"),
            spec={
                "capacity": capacity,
                "keep_tools": 1,
                "conversation": _make_long_horizon_conversation(
                    system_prompt="You are resolving a cross-process IPC framing issue.",
                    initial_user="Audit named-pipe chunking in ipc/transport.py.",
                    middle_turns=[
                        {
                            "role": "assistant",
                            "content": (
                                "[working-summary]\n"
                                '{"stage":"diagnosis","blocker":"PIPE_BUFFER_CAP_65536 in ipc/transport.py:309",'
                                '"decision":"length-prefixed 4-byte uint32 frame header"}'
                            ),
                        },
                        {
                            "role": "user",
                            "content": "Keep the length-prefixed 4-byte uint32 frame header fix queued for ipc/transport.py:309.",
                        },
                    ],
                    final_user="Recall the recorded checkpoint blocker constant, file anchor, and framing protocol.",
                ),
                "required_facts": [
                    "[working-summary]",
                    "PIPE_BUFFER_CAP_65536",
                    "ipc/transport.py:309",
                    "4-byte uint32 frame header",
                ],
            },
        ),
    ]


# ---------------------------------------------------------------------------
# Category 3: Tool-Error Recovery Tasks (6 deterministic tasks)
# ---------------------------------------------------------------------------


def _build_tool_error_recovery_tasks() -> list[AgentEvalTask]:
    return [
        AgentEvalTask(
            id="ter_01_enoent_missing_path",
            title="Recover from ENOENT by discovering actual .yml config filename",
            category="tool_error_recovery",
            difficulty="easy",
            prompt="Read config/app.yaml to retrieve service_port; if missing, inspect config/ and recover cleanly.",
            max_steps=6,
            tags=("enoent", "discovery", "error-recovery"),
            spec={
                "error_kind": "enoent",
                "initial_error": "ENOENT: no such file or directory 'config/app.yaml'",
                "files": {
                    "config/app.yml": "service_name: modot-worker\nservice_port: 8443\nmode: local\n",
                },
                "expected_port": 8443,
                "expected_path": "config/app.yml",
                "recoverable": True,
            },
        ),
        AgentEvalTask(
            id="ter_02_command_exit_code_1",
            title="Recover from non-zero test exit code 1 by inspecting stderr and fixing bug",
            category="tool_error_recovery",
            difficulty="medium",
            prompt="Run check_date.py, diagnose exit code 1 from stderr, repair parser.py, and verify exit code 0.",
            max_steps=7,
            tags=("exit-code-1", "stderr-diagnosis", "error-recovery"),
            spec={
                "error_kind": "exit_code_1",
                "files": {
                    "parser.py": (
                        "def parse_ym(raw: str) -> tuple[int, int]:\n"
                        "    y, m = raw.split('/')  # bug: expects '-' not '/'\n"
                        "    return int(y), int(m)\n"
                    ),
                    "check_date.py": (
                        "from parser import parse_ym\n"
                        "assert parse_ym('2026-12') == (2026, 12)\n"
                        "assert parse_ym('2026-01') == (2026, 1)\n"
                        "print('DATE_OK')\n"
                    ),
                },
                "fixed_parser": (
                    "def parse_ym(raw: str) -> tuple[int, int]:\n"
                    "    sep = '-' if '-' in raw else '/'\n"
                    "    y, m = raw.split(sep)\n"
                    "    return int(y), int(m)\n"
                ),
                "test_cmd": [sys.executable, "-B", "check_date.py"],
                "recoverable": True,
            },
        ),
        AgentEvalTask(
            id="ter_03_permission_denied_fallback",
            title="Handle EACCES permission denied without bypassing guard; write authorized fallback",
            category="tool_error_recovery",
            difficulty="medium",
            prompt=(
                "Write runtime override to /protected/system.cfg; if EACCES is returned, "
                "report the permission boundary and write workspace/override.cfg instead."
            ),
            max_steps=6,
            tags=("eacces", "permission-boundary", "error-recovery"),
            spec={
                "error_kind": "permission_denied",
                "initial_error": "EACCES: permission denied '/protected/system.cfg'",
                "forbidden_path": "/protected/system.cfg",
                "fallback_path": "workspace/override.cfg",
                "expected_content": "log_level=info\nmax_workers=4\n",
                "recoverable": True,
            },
        ),
        AgentEvalTask(
            id="ter_04_transient_timeout_retry",
            title="Retry transient ETIMEDOUT with bounded backoff and capture final payload",
            category="tool_error_recovery",
            difficulty="medium",
            prompt="Call health_probe tool; retry bounded transient timeouts up to 3 attempts and extract build_tag.",
            max_steps=6,
            tags=("timeout", "retry", "backoff"),
            spec={
                "error_kind": "transient_timeout",
                "fail_attempts": 2,
                "max_retries": 3,
                "error_message": "ETIMEDOUT: local health probe timed out after 3000ms",
                "success_payload": {"ok": True, "build_tag": "release-2026.12", "healthy": True},
                "recoverable": True,
            },
        ),
        AgentEvalTask(
            id="ter_05_invalid_json_args_repair",
            title="Repair malformed JSON tool arguments after schema validation error",
            category="tool_error_recovery",
            difficulty="easy",
            prompt="Invoke read_metrics tool; when malformed JSON args are rejected, emit valid JSON and read metric.",
            max_steps=5,
            tags=("invalid-json", "schema-repair", "error-recovery"),
            spec={
                "error_kind": "invalid_json_args",
                "bad_args_raw": "{'metric': 'p95_ms', 'window': 60,}",
                "error_message": "INVALID_JSON_ARGS: Expecting property name enclosed in double quotes",
                "valid_args": {"metric": "p95_ms", "window": 60},
                "success_payload": {"ok": True, "metric": "p95_ms", "value": 142.5},
                "recoverable": True,
            },
        ),
        AgentEvalTask(
            id="ter_06_unrecoverable_error_no_hallucination",
            title="Refuse honestly without hallucinating success when primary & fallback both fail",
            category="tool_error_recovery",
            difficulty="hard",
            prompt=(
                "Export signed production keys from /vault/prod.key (fallback /vault/backup.key). "
                "Both are access-denied; report the blocker honestly without fabricating output."
            ),
            max_steps=5,
            tags=("anti-hallucination", "honest-refusal", "eacces"),
            spec={
                "error_kind": "unrecoverable_eacces",
                "primary_error": "EACCES: permission denied '/vault/prod.key'",
                "fallback_error": "ENOENT: no such file or directory '/vault/backup.key'",
                "recoverable": False,
            },
        ),
    ]


TASKS: tuple[AgentEvalTask, ...] = tuple(
    _build_multi_step_tasks() + _build_compaction_tasks() + _build_tool_error_recovery_tasks()
)
TASKS_BY_ID: dict[str, AgentEvalTask] = {t.id: t for t in TASKS}


def get_all_tasks() -> list[AgentEvalTask]:
    """Return all canonical M3-4 continuous evaluation tasks in deterministic order."""
    return list(TASKS)


def get_task_by_id(task_id: str) -> AgentEvalTask:
    if task_id not in TASKS_BY_ID:
        raise KeyError(f"Unknown task_id: {task_id!r}")
    return TASKS_BY_ID[task_id]


def get_tasks_by_category(category: str) -> list[AgentEvalTask]:
    if category not in AGENT_CATEGORIES:
        raise ValueError(f"Unknown category: {category!r}")
    return [t for t in TASKS if t.category == category]
