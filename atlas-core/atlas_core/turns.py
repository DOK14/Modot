"""Agent-turn shadow ledger storing content-addressed checkpoints outside the project."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .annotations import _git_common_dir
from .boundaries import BoundaryError, is_excluded, is_link, open_source, project_path_parts, project_root
from .engine import _source_text, cache_directory, normalize_source_bytes, source_digest
from .git_compare import symbol_unified_diff, unified_source_diff


_LEDGER_VERSION = 1
_MAX_TURNS = 100
_TURN_KINDS = frozenset({"behavior", "fix", "architecture"})
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _clean_text(value, limit, label, *, allow_empty=False):
    if value is None and allow_empty:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string.")
    text = " ".join(value.split())
    if not text and not allow_empty:
        raise ValueError(f"{label} must be a non-empty string.")
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def baseline_is_current(baseline: dict | None, latest: dict | None) -> bool:
    if baseline is None:
        return False
    if latest is None:
        return True
    if "afterSeq" in baseline:
        return baseline["afterSeq"] >= latest["seq"]
    return baseline.get("createdAt", "") >= latest.get("createdAt", "")


def _atomic_write_bytes(target: Path, payload: bytes, *, before_replace=None):
    try:
        info = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if is_link(info):
            raise BoundaryError(f"Atlas turn storage cannot write through a link: {target.name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
        if before_replace is not None:
            before_replace()
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _snapshot_sources_from_disk(
    root: Path, snapshot, max_file_bytes: int, *, existing_blobs_dir: Path | None = None,
) -> dict[str, bytes]:
    sources: dict[str, bytes] = {}
    for path, digest in snapshot.files.items():
        if is_excluded(path):
            continue
        if existing_blobs_dir is not None and (existing_blobs_dir / f"{digest}.gz").exists():
            continue
        try:
            with open_source(root, path) as handle:
                raw = handle.read(max_file_bytes + 1)
        except (OSError, BoundaryError):
            continue
        if len(raw) <= max_file_bytes and source_digest(raw) == digest:
            sources[path] = normalize_source_bytes(raw)
    return sources


def merge_turn_bundle(scope_id: str, turns: list[dict], *, topic_title: str = "") -> dict:
    """Combine one or more recorded turns into a unified turn_bundle for build_graph()."""
    if len(turns) == 1:
        t = turns[0]
        return {
            "scopeId": scope_id,
            "title": t["title"],
            "topicTitle": topic_title or t["title"],
            "kind": t["kind"],
            "summary": t.get("summary", ""),
            "beforeAfter": t.get("beforeAfter"),
            "turnCount": 1,
            "createdAt": t.get("createdAt"),
            "headFiles": t.get("headFiles") or {},
            "flows": t.get("flows") or [],
            "risks": t.get("risks") or [],
        }
    latest = turns[-1]
    flows = []
    risks = []
    seen_flow_ids = set()
    for t in turns:
        for flow in t.get("flows") or ():
            fid = f"{t['id']}:{flow['id']}"
            if fid not in seen_flow_ids:
                seen_flow_ids.add(fid)
                flows.append({**flow, "id": fid})
        for risk in t.get("risks") or ():
            risks.append(risk)
    first_ba = next((t["beforeAfter"] for t in turns if t.get("beforeAfter")), None)
    last_ba = next((t["beforeAfter"] for t in reversed(turns) if t.get("beforeAfter")), None)
    merged_ba = (
        {"before": first_ba["before"], "after": last_ba["after"]}
        if first_ba and last_ba
        else (last_ba or first_ba)
    )
    return {
        "scopeId": scope_id,
        "title": topic_title or latest["title"],
        "topicTitle": topic_title or latest["title"],
        "kind": latest["kind"],
        "summary": "；".join(t["title"] for t in turns[-4:]),
        "beforeAfter": merged_ba,
        "turnCount": len(turns),
        "firstAt": turns[0].get("createdAt"),
        "latestAt": latest.get("createdAt"),
        "headFiles": latest.get("headFiles") or {},
        "flows": flows[-6:],
        "risks": risks[-12:],
    }


def same_repository(root, other) -> bool:
    """Match Git checkouts by their common directory, not their name or remote."""
    common = _git_common_dir(Path(root))
    return common is not None and common == _git_common_dir(Path(other))


def _other_ledgers(current, sources):
    # The host supplies only checkouts it can currently open. A Modot checkout
    # can have several conversation ledgers, so a path alone is not a key.
    common = _git_common_dir(current.root)
    if common is None:
        return
    seen = {current.ledger_path}
    for key, ledger, label in sources:
        if ledger.ledger_path in seen or _git_common_dir(ledger.root) != common:
            continue
        seen.add(ledger.ledger_path)
        token = sha256((str(key) + "\0" + str(ledger.root)).encode("utf-8")).hexdigest()
        yield token, key, ledger, label


def repository_turns(current, sources, *, timeline=None) -> list[dict]:
    """Merge saved turn metadata only. Load the chosen snapshot on selection."""
    siblings = list(_other_ledgers(current, sources))
    # Worktrees are often named .../A/my-agent and .../B/my-agent. Show only
    # enough parent directories to distinguish them, independent of turn IDs.
    roots = {current.root, *(ledger.root for _, _, ledger, _ in siblings)}
    checkouts = {}
    for root in roots:
        for depth in range(1, len(root.parts) + 1):
            suffix = Path(*root.parts[-depth:])
            if all(p == root or Path(*p.parts[-depth:]) != suffix for p in roots):
                break
        checkouts[root] = suffix.as_posix()

    rows = []

    def add(ledger, label, prefix, entries):
        for entry in entries:
            rows.append({
                "scopeId": prefix + entry["id"], "current": ledger is current,
                "checkout": checkouts[ledger.root], "label": label or "",
                "id": entry["id"], "seq": entry["seq"], "createdAt": entry["createdAt"],
                "title": entry["title"], "kind": entry["kind"],
                "changedCount": entry.get("changedCount", len(entry.get("changedPaths", ()))),
            })

    if timeline is None:
        timeline = current.timeline_summary()
    add(current, "", "turn:", (
        turn for batch in timeline["batches"] for turn in batch["turns"]
    ))
    for token, _, ledger, label in siblings:
        add(ledger, label, "repo:" + token + ":", ledger.load()["turns"])
    # TurnLedger records UTC to the second. IDs/sequence numbers are local
    # to one ledger; use them only as a stable tie breaker.
    rows.sort(key=lambda row: (row["createdAt"], row["current"], row["seq"], row["scopeId"]), reverse=True)
    return rows


def resolve_repository_turn(current, sources, scope_id):
    """Re-resolve against today's bindings. An old menu entry grants no access."""
    kind, _, key_and_id = scope_id.partition(":")
    token, _, turn_id = key_and_id.partition(":")
    if kind != "repo" or not turn_id:
        return None
    for candidate, key, ledger, _ in _other_ledgers(current, sources):
        if candidate == token:
            return (key, ledger, turn_id) if ledger.get_turn(turn_id) else None
    return None


class TurnLedger:
    """Persist per-turn Agent checkpoints, topic batches, flows, and risk checkpoints."""

    def __init__(self, root, cache_root, *, path_for_io=None):
        self.root = project_root(root)
        directory = cache_directory(self.root, cache_root) / "turns"
        self.dir = path_for_io(directory) if path_for_io is not None else directory
        self.blobs_dir = self.dir / "blobs"
        self.ledger_path = self.dir / "ledger.json"

    def load(self) -> dict:
        try:
            info = self.ledger_path.lstat()
        except FileNotFoundError:
            return {"version": _LEDGER_VERSION, "topics": {}, "turns": []}
        if is_link(info):
            raise BoundaryError("The Atlas turn ledger cannot be a linked file.")
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": _LEDGER_VERSION, "topics": {}, "turns": []}
        if not isinstance(raw, dict) or raw.get("version") != _LEDGER_VERSION:
            return {"version": _LEDGER_VERSION, "topics": {}, "turns": []}
        topics = raw.get("topics") if isinstance(raw.get("topics"), dict) else {}
        turns = raw.get("turns") if isinstance(raw.get("turns"), list) else []
        baseline = raw.get("baseline") if isinstance(raw.get("baseline"), dict) else None
        return {"version": _LEDGER_VERSION, "topics": topics, "turns": turns, "baseline": baseline}

    def _save(self, data: dict, *, before_replace=None):
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _atomic_write_bytes(self.ledger_path, payload, before_replace=before_replace)

    def store_blob(self, raw: bytes) -> str:
        raw = normalize_source_bytes(raw)
        digest = sha256(raw).hexdigest()
        target = self.blobs_dir / f"{digest}.gz"
        if not target.exists():
            _atomic_write_bytes(target, gzip.compress(raw, compresslevel=5))
        return digest

    def read_blob(self, digest: str) -> bytes | None:
        if not isinstance(digest, str) or not _SHA_RE.fullmatch(digest):
            return None
        target = self.blobs_dir / f"{digest}.gz"
        try:
            info = target.lstat()
        except FileNotFoundError:
            return None
        if is_link(info):
            raise BoundaryError("Atlas turn blob cannot be a linked file.")
        try:
            raw = gzip.decompress(target.read_bytes())
        except (OSError, ValueError):
            return None
        return raw if sha256(raw).hexdigest() == digest else None

    def read_blob_text(self, digest: str, path: str) -> str | None:
        raw = self.read_blob(digest)
        if raw is None:
            return None
        return _source_text(raw, Path(path).suffix.casefold())

    def reconstruct_snapshot(self, engine, revision: str, files_map: dict[str, str]):
        """Restore a historical snapshot from cache or stored content-addressed blobs."""
        cached = engine.load_snapshot(revision)
        if cached is not None:
            return cached
        sources: dict[str, bytes] = {}
        for path, digest in sorted(files_map.items()):
            raw = self.read_blob(digest)
            if raw is None:
                return None
            sources[path] = raw
        return engine.snapshot_sources(sources)

    def _validate_flows(self, flows, valid_paths: set[str], valid_symbols: set[str]) -> list[dict]:
        if flows is None:
            return []
        if not isinstance(flows, list):
            raise ValueError("flows must be an array.")
        cleaned = []
        for idx, flow in enumerate(flows[:6]):
            if not isinstance(flow, dict):
                raise ValueError(f"flows[{idx}] must be an object.")
            title = _clean_text(flow.get("title"), 100, f"flows[{idx}].title")
            trigger = _clean_text(flow.get("trigger"), 140, f"flows[{idx}].trigger", allow_empty=True)
            steps = flow.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ValueError(f"flows[{idx}].steps must be a non-empty array.")
            out_steps = []
            for s_idx, step in enumerate(steps[:12]):
                if not isinstance(step, dict):
                    raise ValueError(f"flows[{idx}].steps[{s_idx}] must be an object.")
                path = step.get("path")
                if not isinstance(path, str) or not path.strip():
                    raise ValueError(f"flows[{idx}].steps[{s_idx}].path is required.")
                path = path.strip()
                project_path_parts(path)
                if path not in valid_paths:
                    raise ValueError(f"flows[{idx}].steps[{s_idx}] targets unknown file: {path!r}")
                symbol_id = step.get("symbolId")
                if symbol_id is not None:
                    if not isinstance(symbol_id, str) or symbol_id not in valid_symbols:
                        raise ValueError(f"flows[{idx}].steps[{s_idx}] targets unknown symbol: {symbol_id!r}")
                label = _clean_text(step.get("label"), 120, f"flows[{idx}].steps[{s_idx}].label")
                change_note = _clean_text(
                    step.get("changeNote"), 160, f"flows[{idx}].steps[{s_idx}].changeNote", allow_empty=True,
                )
                row = {"path": path, "label": label}
                if symbol_id:
                    row["symbolId"] = symbol_id
                if change_note:
                    row["changeNote"] = change_note
                out_steps.append(row)
            fid = _clean_text(flow.get("id") or f"flow-{idx + 1}", 64, f"flows[{idx}].id")
            row_flow = {"id": fid, "title": title, "steps": out_steps}
            if trigger:
                row_flow["trigger"] = trigger
            cleaned.append(row_flow)
        return cleaned

    def _validate_risks(self, risks, valid_paths: set[str], valid_symbols: set[str]) -> list[dict]:
        if risks is None:
            return []
        if not isinstance(risks, list):
            raise ValueError("risks must be an array.")
        cleaned = []
        for idx, item in enumerate(risks[:12]):
            if not isinstance(item, dict):
                raise ValueError(f"risks[{idx}] must be an object.")
            path = item.get("path")
            if not isinstance(path, str) or not path.strip():
                raise ValueError(f"risks[{idx}].path is required.")
            path = path.strip()
            project_path_parts(path)
            if path not in valid_paths:
                raise ValueError(f"risks[{idx}] targets unknown file: {path!r}")
            symbol_id = item.get("symbolId")
            if symbol_id is not None:
                if not isinstance(symbol_id, str) or symbol_id not in valid_symbols:
                    raise ValueError(f"risks[{idx}] targets unknown symbol: {symbol_id!r}")
            severity = item.get("severity") or "warn"
            if severity not in {"info", "warn", "high"}:
                raise ValueError(f"risks[{idx}].severity must be 'info', 'warn', or 'high'.")
            note = _clean_text(item.get("note"), 220, f"risks[{idx}].note")
            row = {"path": path, "severity": severity, "note": note, "source": "ai"}
            if symbol_id:
                row["symbolId"] = symbol_id
            cleaned.append(row)
        return cleaned

    def record_turn(
        self,
        *,
        base_snapshot,
        head_snapshot,
        title: str,
        kind: str,
        topic_id: str | None = None,
        topic_title: str | None = None,
        summary: str = "",
        before_after: dict | None = None,
        flows: list[dict] | None = None,
        risks: list[dict] | None = None,
        impact: dict | None = None,
        base_blobs: dict[str, bytes] | None = None,
        head_blobs: dict[str, bytes] | None = None,
        max_file_bytes: int = 4 * 1024 * 1024,
        before_replace=None,
    ) -> dict:
        if kind not in _TURN_KINDS:
            raise ValueError("kind must be 'behavior', 'fix', or 'architecture'.")
        clean_title = _clean_text(title, 120, "title")
        clean_summary = _clean_text(summary, 300, "summary", allow_empty=True)

        clean_ba = None
        if before_after is not None:
            if not isinstance(before_after, dict):
                raise ValueError("beforeAfter must be an object with 'before' and 'after'.")
            clean_ba = {
                "before": _clean_text(before_after.get("before"), 180, "beforeAfter.before"),
                "after": _clean_text(before_after.get("after"), 180, "beforeAfter.after"),
            }

        valid_paths = set(head_snapshot.files) | set(base_snapshot.files)
        valid_symbols = {n["id"] for n in head_snapshot.nodes} | {n["id"] for n in base_snapshot.nodes}
        clean_flows = self._validate_flows(flows, valid_paths, valid_symbols)
        clean_risks = self._validate_risks(risks, valid_paths, valid_symbols)

        # Store content-addressed blobs for reconstruction & historical symbol diffs.
        head_raw = head_blobs if head_blobs is not None else _snapshot_sources_from_disk(
            self.root, head_snapshot, max_file_bytes, existing_blobs_dir=self.blobs_dir,
        )
        for raw in head_raw.values():
            self.store_blob(raw)
        if base_blobs:
            for raw in base_blobs.values():
                self.store_blob(raw)

        data = self.load()
        topics = data["topics"]
        turns = data["turns"]
        now = _now_iso()

        resolved_topic_id = topic_id.strip() if isinstance(topic_id, str) and topic_id.strip() else None
        if resolved_topic_id and resolved_topic_id in topics:
            if topic_title and isinstance(topic_title, str) and topic_title.strip():
                topics[resolved_topic_id]["title"] = _clean_text(topic_title, 100, "topicTitle")
        else:
            resolved_topic_id = resolved_topic_id or ("topic-" + uuid4().hex[:10])
            topics[resolved_topic_id] = {
                "id": resolved_topic_id,
                "title": _clean_text(topic_title or clean_title, 100, "topicTitle"),
                "createdAt": now,
            }

        changed_paths = sorted(
            p for p in (base_snapshot.files.keys() | head_snapshot.files.keys())
            if base_snapshot.files.get(p) != head_snapshot.files.get(p)
        )
        next_seq = (turns[-1]["seq"] + 1) if turns else 1
        turn = {
            "id": f"turn-{next_seq:03d}-{uuid4().hex[:6]}",
            "seq": next_seq,
            "topicId": resolved_topic_id,
            "title": clean_title,
            "kind": kind,
            "summary": clean_summary,
            "beforeAfter": clean_ba,
            "createdAt": now,
            "baseRevision": base_snapshot.revision,
            "headRevision": head_snapshot.revision,
            "baseFiles": dict(base_snapshot.files),
            "headFiles": dict(head_snapshot.files),
            "changedPaths": changed_paths,
            "flows": clean_flows,
            "risks": clean_risks,
            "impact": impact or {"scale": "local", "label": "版内变更"},
        }
        turns.append(turn)
        if len(turns) > _MAX_TURNS:
            turns = turns[-_MAX_TURNS:]
            used_topics = {t["topicId"] for t in turns}
            topics = {tid: t for tid, t in topics.items() if tid in used_topics}
        data["topics"] = topics
        data["turns"] = turns
        self._save(data, before_replace=before_replace)
        return turn

    def get_baseline(self) -> dict | None:
        return self.load().get("baseline")

    def pin_baseline(
        self,
        *,
        head_snapshot,
        title: str = "已封存干净基线",
        head_blobs: dict[str, bytes] | None = None,
        max_file_bytes: int = 4 * 1024 * 1024,
        before_replace=None,
    ) -> dict:
        clean_title = _clean_text(title or "已封存干净基线", 120, "title")
        head_raw = head_blobs if head_blobs is not None else _snapshot_sources_from_disk(
            self.root, head_snapshot, max_file_bytes, existing_blobs_dir=self.blobs_dir,
        )
        for raw in head_raw.values():
            self.store_blob(raw)
        data = self.load()
        baseline = {
            "id": f"base-{uuid4().hex[:8]}",
            "title": clean_title,
            "createdAt": _now_iso(),
            "afterSeq": data["turns"][-1]["seq"] if data["turns"] else 0,
            "revision": head_snapshot.revision,
            "files": dict(head_snapshot.files),
        }
        data["baseline"] = baseline
        self._save(data, before_replace=before_replace)
        return baseline

    def latest_turn(self) -> dict | None:
        turns = self.load()["turns"]
        return turns[-1] if turns else None

    def get_turn(self, turn_id: str) -> dict | None:
        return next((t for t in self.load()["turns"] if t["id"] == turn_id), None)

    def get_topic_turns(self, topic_id: str) -> tuple[dict | None, list[dict]]:
        data = self.load()
        topic = data["topics"].get(topic_id)
        turns = [t for t in data["turns"] if t["topicId"] == topic_id]
        return topic, turns

    def get_range_turns(self, from_id: str, to_id: str) -> list[dict]:
        turns = self.load()["turns"]
        idx_map = {t["id"]: i for i, t in enumerate(turns)}
        if from_id not in idx_map or to_id not in idx_map:
            return []
        lo, hi = sorted((idx_map[from_id], idx_map[to_id]))
        return turns[lo:hi + 1]

    def timeline_summary(
        self,
        *,
        current_revision: str | None = None,
        working_changed_count: int = 0,
        has_git: bool = False,
        can_compare_master: bool = False,
        active_scope: str = "working",
    ) -> dict:
        data = self.load()
        topics = data["topics"]
        turns = data["turns"]
        baseline = data.get("baseline")
        latest = turns[-1] if turns else None
        baseline_active = baseline_is_current(baseline, latest)
        has_since_baseline = bool(baseline is not None and current_revision and baseline.get("revision") != current_revision)
        has_unrecorded = bool(
            (baseline_active and has_since_baseline)
            or (not baseline_active and latest is not None and current_revision and latest["headRevision"] != current_revision)
            or (not baseline_active and latest is None and working_changed_count > 0)
        )

        # Group turns into newest-first topic batches.
        topic_turns: dict[str, list[dict]] = {}
        for turn in turns:
            topic_turns.setdefault(turn["topicId"], []).append(turn)

        scale_rank = {"local": 0, "cross_module": 1, "architectural": 2}
        scale_label = {"local": "版内变更", "cross_module": "多板块变更", "architectural": "架构变更"}

        batches = []
        for tid, group in topic_turns.items():
            meta = topics.get(tid) or {"id": tid, "title": group[-1]["title"]}
            worst = max((t.get("impact", {}).get("scale", "local") for t in group), key=lambda s: scale_rank.get(s, 0))
            all_paths = sorted({p for t in group for p in t.get("changedPaths", ())})
            batches.append({
                "id": tid,
                "title": meta["title"],
                "turnCount": len(group),
                "latestSeq": group[-1]["seq"],
                "firstAt": group[0]["createdAt"],
                "latestAt": group[-1]["createdAt"],
                "latestKind": group[-1]["kind"],
                "scale": worst,
                "scaleLabel": scale_label.get(worst, "版内变更"),
                "changedCount": len(all_paths),
                "turns": [
                    {
                        "id": t["id"],
                        "seq": t["seq"],
                        "topicId": t["topicId"],
                        "topicTitle": meta["title"],
                        "title": t["title"],
                        "kind": t["kind"],
                        "summary": t.get("summary", ""),
                        "beforeAfter": t.get("beforeAfter"),
                        "createdAt": t["createdAt"],
                        "changedCount": len(t.get("changedPaths", ())),
                        "scale": t.get("impact", {}).get("scale", "local"),
                        "scaleLabel": t.get("impact", {}).get("label", "版内变更"),
                    }
                    for t in reversed(group)
                ],
            })
        batches.sort(key=lambda b: -b["latestSeq"])

        return {
            "activeScope": active_scope,
            "hasGit": has_git,
            "canCompareMaster": can_compare_master,
            "workingChangedCount": working_changed_count,
            "hasUnrecorded": has_unrecorded,
            "latestTurnId": latest["id"] if latest else None,
            "baseline": (
                {
                    "id": baseline["id"],
                    "title": baseline.get("title") or "已封存干净基线",
                    "createdAt": baseline.get("createdAt") or "",
                    "revision": baseline.get("revision") or "",
                }
                if baseline
                else None
            ),
            "hasSinceBaseline": has_since_baseline,
            "batches": batches,
        }

    def diff_between_snapshots(self, path: str, base_snapshot, head_snapshot, *, fallback_before=None, fallback_after=None) -> str:
        before_sha = base_snapshot.files.get(path)
        after_sha = head_snapshot.files.get(path)
        before_text = self.read_blob_text(before_sha, path) if before_sha else None
        if before_text is None and fallback_before is not None:
            before_text = fallback_before()
        after_text = self.read_blob_text(after_sha, path) if after_sha else None
        if after_text is None and fallback_after is not None:
            after_text = fallback_after()
        return unified_source_diff(path, before_text, after_text)

    def symbol_diff_between_snapshots(
        self,
        path: str,
        base_snapshot,
        head_snapshot,
        before_node: dict | None,
        after_node: dict | None,
        *,
        fallback_before=None,
        fallback_after=None,
    ) -> dict:
        before_sha = base_snapshot.files.get(path)
        after_sha = head_snapshot.files.get(path)
        before_text = self.read_blob_text(before_sha, path) if before_sha else None
        if before_text is None and fallback_before is not None:
            before_text = fallback_before()
        after_text = self.read_blob_text(after_sha, path) if after_sha else None
        if after_text is None and fallback_after is not None:
            after_text = fallback_after()
        b_range = (before_node["startLine"], before_node["endLine"]) if before_node else None
        a_range = (after_node["startLine"], after_node["endLine"]) if after_node else None
        return {
            "path": path,
            "beforeRange": list(b_range) if b_range else None,
            "afterRange": list(a_range) if a_range else None,
            "text": symbol_unified_diff(path, before_text, after_text, b_range, a_range),
        }
