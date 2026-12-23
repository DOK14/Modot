"""Read-only comparable workload and token accounting for the paired runs.

Preparation and role timings overlap. Missing usage is explicitly estimated.
"""
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
from statistics import median
import sys


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return default


def records(path):
    try:
        return [json.loads(s) for s in Path(path).read_text(encoding="utf8").splitlines() if s.strip()]
    except OSError:
        return []


def seconds(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def union(intervals):
    end, total = None, 0
    for a, b in sorted(intervals):
        if b < a:
            continue
        total += max(0, b - max(a, end if end is not None else a))
        end = max(end or b, b)
    return round(total, 3)


def category(name, args):
    if name in {"record_troubleshooting", "read_check_queue", "read_check_output", "read_action_evidence", "read_executor_self_check",
                "replace_failed_check_entry", "read_investigation_evidence", "submit_investigation_report"}:
        return "diagnosis"
    if name in {"run_project_check", "run_scout_probe", "flag_candidate_blocker", "verify_candidate_code_defect"}:
        return "checking"
    if name in {"write_project_file", "edit_project_file", "restore_project_file", "undo_own_project_write", "apply_patch"}:
        return "editing"
    if name in {"publish_review_candidate", "publish_review_fixture", "submit_candidate_review", "read_review_requirements", "record_review_feedback", "report_execution_status"}:
        return "handoff"
    if name in {"normalize_task_requirements", "update_task_blueprint", "request_scout", "read_background_plan"}:
        return "planning"
    return "reading"


def harness_turn(folder, turn):
    events = load(turn / "events.json", [])
    run_ids = {e.get("run_id") for e in events if e.get("run_id")}
    dirs = list((folder / "data/runs").glob("app-*"))
    directory = next((d for d in dirs if (d / "events.jsonl").exists()), None)
    starts, durations, counts = {}, defaultdict(float), Counter()
    outputs, processes = {}, {}
    by_role = defaultdict(lambda: defaultdict(float))
    last_context = {}
    root_usage = dict(input=0, output=0, calls=0)
    root_estimate, helper_input, helper_output = 0, defaultdict(float), defaultdict(float)
    ratios = []
    review_start, review_intervals = {}, []
    planning_s = source_s = seal_s = delivery_s = 0
    troubleshooting = []
    preparation_failures = []
    for event in events:
        act, role, at = event.get("act"), event.get("role", "executor"), event.get("at", 0)
        if act == "context_request" and directory:
            snapshot = load(directory / "context-requests" / (event["snapshot_id"] + ".json"), {})
            cap = snapshot.get("capacity", {})
            estimated = sum(cap.get(k, 0) for k in ("inputTokens", "toolTokens", "protocolTokens"))
            last_context[(event.get("run_id"), role)] = estimated
            if role == "executor":
                root_estimate += estimated
            else:
                helper_input[role] += estimated
        if act == "llm":
            if event.get("prompt_tokens") is not None:
                root_usage["input"] += event["prompt_tokens"]
                root_usage["output"] += event.get("completion_tokens") or 0
                root_usage["calls"] += 1
                estimated = last_context.get((event.get("run_id"), "executor"))
                if estimated:
                    ratios.append(event["prompt_tokens"] / estimated)
        if act in {"agent_message_chunk", "agent_thought_chunk"} and role != "executor":
            helper_output[role] += len(event.get("text", "").encode("utf8")) / 2
        if act == "action":
            key = event.get("action_id")
            name = event.get("tool", "")
            if event.get("state") == "running":
                starts[key] = event
                counts[f"{role}:{name}"] += 1
                if role != "executor":
                    helper_output[role] += len(json.dumps(event.get("args", {}), ensure_ascii=False).encode()) / 2
            elif key in starts:
                start = starts.pop(key)
                elapsed = max(0, at - start["at"])
                stage = category(name, start.get("args", {}))
                durations[stage] += elapsed
                by_role[role][stage] += elapsed
                if directory and (event.get("outputEvidence") or {}).get("state") == "retained":
                    out = load(directory / "evidence-output" / (key + ".json"), {})
                    outputs[key] = out
                    if isinstance(out, dict):
                        error = str(out.get("error", ""))
                        if "WinError 206" in error or "path too long" in error.lower():
                            preparation_failures.append(dict(role=role, tool=name, at=at, error=error[:500]))
                        if name == "record_troubleshooting":
                            troubleshooting.append(dict(at=at, issue=out.get("blockerId"),
                                                        state=out.get("blocker", {}).get("state")))
                        for value in (out, out.get("receipt", {})):
                            if not isinstance(value, dict):
                                continue
                            process = value.get("process") or {}
                            timings = value.get("timingsMs") or out.get("timingsMs") or (
                                {"sandbox": process["timingsMs"]} if process.get("timingsMs") else None)
                            if (process.get("source") or {}).get("runId") not in run_ids | {None}:
                                continue  # A reused historical receipt is not a newly executed check.
                            if process.get("id") and timings:
                                previous = processes.get(process["id"], {})
                                if len(json.dumps(timings)) >= len(json.dumps(previous.get("timings", {}))):
                                    processes[process["id"]] = dict(role=(process.get("source") or {}).get("role", role), timings=timings,
                                        state=process.get("state"), argv=process.get("argv"))
        if act == "review_snapshot_ready":
            source_s += (event.get("elapsedMs") or 0) / 1000
        if act == "review_snapshot":
            seal_s += (event.get("elapsedMs") or 0) / 1000
        if act == "assistant_plan_duration":
            planning_s += (event.get("elapsedMs") or 0) / 1000
        if act == "assistant_wait" and event.get("phase") == "delivery":
            delivery_s += (event.get("elapsedMs") or 0) / 1000
        candidate = event.get("candidateId")
        if act == "role_phase" and role == "reviewer" and candidate and event.get("state") == "running":
            review_start[candidate] = at
        if act == "review_candidate" and event.get("state") in {"completed", "failed", "paused", "timed_out", "superseded"} and candidate in review_start:
            review_intervals.append((review_start.pop(candidate), at))
    if events:
        review_intervals.extend((a, events[-1]["at"]) for a in review_start.values())
    process_roles = defaultdict(lambda: defaultdict(float))
    for value in processes.values():
        timing = value["timings"]
        sandbox = timing.get("sandbox") or {}
        for name in ("runtimeCopy", "workspaceCopy", "command", "profile", "validationAndSpawn", "cleanup"):
            process_roles[value["role"]][name] += (sandbox.get(name) or 0) / 1000
    factor = median(ratios) if ratios else 1.0
    estimated_helpers = {role: dict(input=round(value * factor), output=round(helper_output[role]),
                                    capacityInputRaw=round(value), calibrated=True)
                         for role, value in helper_input.items()}
    actual_helpers = {}
    usage_events = [e for e in events if e.get("act")=="role_usage"]
    for role in {e.get("role") for e in usage_events}:
        rows=[e for e in usage_events if e.get("role")==role]
        known=[e for e in rows if type(e.get("prompt_tokens")) is int and type(e.get("completion_tokens")) is int]
        expected=sum(e.get("act")=="model_call_budget" and e.get("role")==role for e in events)
        unknown=max(len(rows),expected)-len(known)
        actual_helpers[role]=dict(input=sum(e["prompt_tokens"] for e in known),
            output=sum(e["completion_tokens"] for e in known),calls=len(known),unknownCalls=unknown)
        if not unknown:
            estimated_helpers.pop(role,None)
    root_usage["unknownCalls"] = max(0, sum(e.get("act")=="model_call_budget" and e.get("role","executor")=="executor"
                                            for e in events)-root_usage["calls"])
    return dict(toolSeconds={k: round(v, 3) for k, v in durations.items()}, toolCounts=dict(counts),
        toolSecondsByRole={r: {k: round(v, 3) for k, v in values.items()} for r, values in by_role.items()},
        processSecondsByRole={r: {k: round(v, 3) for k, v in values.items()} for r, values in process_roles.items()},
        sourcePreparationSeconds=round(source_s, 3), candidateSealSeconds=round(seal_s, 3),
        plannerJobSeconds=round(planning_s, 3), reviewerActiveUnionSeconds=union(review_intervals),
        finalDeliveryWaitSeconds=round(delivery_s, 3), rootTokenUsageReported=root_usage,
        assistantTokensEstimated=estimated_helpers, assistantTokenUsageReported=actual_helpers, inputCalibrationMedian=round(factor, 4),
        modelCallsByRole=dict(Counter(e.get("role", "executor") for e in events if e.get("act") == "model_call_budget")),
        checkProcessesMeasured=len(processes), troubleshooting=troubleshooting,
        preparationFailures=preparation_failures,
        firstEventAt=events[0].get("at") if events else None, lastEventAt=events[-1].get("at") if events else None)


def codex_stats(folder):
    streams = []
    for file in (folder / "codex-home/sessions").rglob("*.jsonl"):
        streams.extend(records(file))
    spans = []
    current = None
    totals = {}
    last_totals = {}
    starts, tools = {}, []
    token_rows = []
    for event in streams:
        payload = event.get("payload", {})
        stamp = seconds(event.get("timestamp"))
        if event.get("type") == "event_msg" and payload.get("type") == "token_count":
            usage = (payload.get("info") or {}).get("total_token_usage")
            if usage:
                totals = usage
                token_rows.append((stamp, usage))
        if event.get("type") == "response_item" and payload.get("type") in {"function_call", "custom_tool_call"}:
            starts[payload.get("call_id")] = (stamp, payload)
        if event.get("type") == "response_item" and payload.get("type") in {"function_call_output", "custom_tool_call_output"}:
            prior = starts.pop(payload.get("call_id"), None)
            if prior and stamp and prior[0]:
                name = prior[1].get("name", "")
                raw = prior[1].get("arguments", prior[1].get("input", ""))
                if "apply_patch" in name or re.search(r"apply_patch|write_text\(|write_bytes\(|WriteAll(?:Text|Lines)|Set-Content|Out-File", str(raw), re.I):
                    stage = "editing"
                elif "update_plan" in name:
                    stage = "planning"
                elif re.search(r"pytest|runtests|unittest|sphinx-build|assert |compileall|diff --check", str(raw), re.I):
                    stage = "checking"
                elif re.search(r"traceback|stderr|Get-Content[^;\n]*(?:\.log\b|failure)|\btail\b", str(raw), re.I):
                    stage = "diagnosis"
                else:
                    stage = "reading"
                tools.append(dict(start=prior[0], end=stamp, tool=name, stage=stage))
    per_turn = []
    previous_usage = {}
    for turn in sorted(folder.glob("turn-*")):
        execution = load(turn / "execution.json", {})
        # execution.json is initially saved after stop and before external grading.
        end = (turn / "execution.json").stat().st_mtime
        start = end - execution.get("seconds", 0)
        matching = [u for at, u in token_rows if at and at <= end + .1]
        usage = matching[-1] if matching else previous_usage
        delta = {key: max(0, value - previous_usage.get(key, 0)) for key, value in usage.items()}
        previous_usage = usage
        durations = defaultdict(float)
        counts = Counter()
        for item in tools:
            overlap = max(0, min(end, item["end"]) - max(start, item["start"]))
            if overlap:
                durations[item["stage"]] += overlap
                counts[item["stage"]] += 1
        per_turn.append(dict(turn=execution.get("turn"), tokensReported=delta,
            tokenWindowEnd=end, toolSeconds={k: round(v, 3) for k, v in durations.items()}, toolCounts=dict(counts)))
    return dict(tokensReported=totals, turns=per_turn, toolTiming="rollout function call/output intervals; includes waiting/preparation")


def delegated_usage(folder, turns):
    """Child sessions keep separate usage; do not silently count them as free."""
    registry = load(folder / "data/runs/workbench/registry.json", {})
    rows = []
    for ident, thread in registry.get("threads", {}).items():
        binding = thread.get("subtaskOf")
        if not binding:
            continue
        events = records(folder / "data/runs" / ident / "events.jsonl")
        calls = [e for e in events if e.get("act") == "llm"]
        turn = next((int(p.name.split("-")[-1]) for p in turns if binding.get("runId") in
                     {e.get("run_id") for e in load(p / "events.json", [])}), None)
        rows.append(dict(sessionId=ident, parentId=binding.get("parentId"), turn=turn,
            calls=len(calls), input=sum(e.get("prompt_tokens") or 0 for e in calls),
            output=sum(e.get("completion_tokens") or 0 for e in calls),
            missingUsageCalls=sum(e.get("prompt_tokens") is None for e in calls)))
    return rows


def analyze(root):
    result = dict(run=str(root), notes=[
        "All stage workload timings may overlap; they are not an exclusive wall-clock decomposition.",
        "Harness root usage is reported. Assistant input is capacity estimate calibrated on root reported/estimated input; output is UTF-8 bytes/2 of retained text and tool args, not provider billing.",
        "Codex usage is recorded cumulative thread token_count, including cached input. An in-flight interrupted request without usage remains unknown.",
        "Codex preparation internals are not recorded separately; do not substitute zero."])
    rows = []
    for folder in sorted((root / "results").glob("*--*--1")):
        group, case, _ = folder.name.split("--")
        row = dict(group=group, case=case, result=load(folder / "result.json", {}), turns=[])
        for turn in sorted(folder.glob("turn-*")):
            row["turns"].append(dict(execution=load(turn / "execution.json", {}),
                **(harness_turn(folder, turn) if group == "l3" else {})))
        if group == "codex":
            row["codex"] = codex_stats(folder)
        else:
            row["delegatedTokenUsageReported"] = delegated_usage(folder, sorted(folder.glob("turn-*")))
        rows.append(row)
    result["runs"] = rows
    (root / "phase-and-tokens.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    return result


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        result = analyze(Path(arg))
        print(json.dumps(dict(run=result["run"], cases=len(result["runs"])), ensure_ascii=False))
