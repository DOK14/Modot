"""Read-only execution/receipt counts; do not interpret static coverage as tests."""
from collections import Counter
import json
from pathlib import Path
import re
import sys

from tools.analyze_receipt_comparison import load, records


def codex(folder):
    tests, quality = [], []
    for turn in sorted(folder.glob("turn-*")):
        for stream in sorted(turn.glob("codex-*.jsonl")):
            commands = {}
            for event in records(stream):
                item = event.get("item", {})
                if event.get("type") not in {"item.started", "item.completed"} or item.get("type") != "command_execution":
                    continue
                commands[item["id"]] = item
            for item in commands.values():
                cmd = item.get("command", "")
                output = item.get("aggregated_output", "")
                # Inspectable classification: keep every selected command for manual QA.
                if re.search(r"apply_patch|write_text\(|write_bytes\(|Set-Content", cmd, re.I):
                    continue
                python = bool(re.search(r"(?:python(?:\.exe)?[\"']?|\bpy)\s", cmd, re.I))
                suite = bool(re.search(r"python(?:\.exe)?[\"']?\s+(?:-B\s+)?(?:-m\s+(?:pytest|unittest|sphinx|django\s+test)|tests[/\\]runtests\.py)", cmd, re.I))
                script = bool(re.search(r"python(?:\.exe)?[\"']?\s+(?:-B\s+)?[\w./\\-]*(?:verify|probe|check|test)[\w./\\-]*\.py", cmd, re.I))
                assertions = python and "assert " in cmd and not re.search(r"shutil\.rmtree|\.write_(?:text|bytes)\(", cmd)
                row = dict(turn=turn.name, stream=stream.name, id=item.get("id"), command=cmd,
                           exit=item.get("exit_code"), result=output[-600:])
                if suite or script or assertions:
                    tests.append(row)
                elif "diff --check" in cmd or python and "compileall" in cmd:
                    quality.append(row)
    return dict(testCommandInvocations=len(tests), qualityCommandInvocations=len(quality),
                selectedTestCommands=tests, selectedQualityCommands=quality,
                note="Codex shell invocations containing test/build/probe execution; manually audit composites and exclude cleanup. Not test-case count or all native processes.")


def harness(folder):
    app = next((folder / "data/runs").glob("app-*"), None)
    if app is None:
        return {}
    events = records(app / "events.jsonl")
    starts = {e["action_id"]: e for e in events if e.get("act") == "action" and e.get("state") == "running"}
    requests, reused, historical = [], [], []
    for aid, start in starts.items():
        if start.get("tool") not in {"run_project_check", "run_scout_probe"}:
            continue
        out = load(app / "evidence-output" / (aid + ".json"), {})
        if not isinstance(out, dict):
            out = {}
        receipt = out.get("receipt") or {}
        process = out.get("process") or {}
        source_run = receipt.get("runId") or process.get("source", {}).get("runId")
        item = dict(actionId=aid, runId=start.get("run_id"), role=start.get("role", "executor"),
                    tool=start["tool"], reused=bool(out.get("reused") or out.get("idempotentReplay")),
                    sourceRunId=source_run, processId=process.get("id") or receipt.get("processId"),
                    ok=out.get("ok"), code=out.get("code"))
        requests.append(item)
        if item["reused"]:
            reused.append(item)
            if source_run and source_run != start.get("run_id"):
                historical.append(item)
    processes = []
    for file in (folder / "data/runs/workbench/processes").glob("*.json"):
        p = load(file, {})
        if not p.get("id") or p.get("kind") != "check" or p.get("conversationId") != app.name:
            continue
        src = p.get("source") or {}
        action = starts.get(src.get("actionId"), {})
        kind = "preparation" if action.get("preparationId") else src.get("role", "executor")
        processes.append(dict(id=p["id"], kind=kind, role=src.get("role"), runId=src.get("runId"),
                              state=p.get("state"), exit=p.get("exitCode"), argv=p.get("argv"),
                              timings=p.get("timingsMs", {})))
    states = [load(file, {}) for file in (app / "role-runs").glob("*.json")]
    states = [s for s in states if s.get("runId") and "candidates" in s]
    candidates = {}
    completions = []
    for state in states:
        completions.append(dict(runId=state["runId"], task=state.get("logicalTaskId"), demand=state.get("demandRevision"),
                                state=state.get("state"), completion=state.get("completion")))
        for row in state["candidates"].values():
            candidates[row["id"]] = dict(id=row["id"], revision=row["revision"], state=row["state"],
                verdict=row.get("verdict"), attempts=row["attempts"], comparison=row.get("comparison"),
                coverage=row.get("coverage"), invalidatedReport=row.get("invalidatedReport"),
                checks=row.get("checks", {}))
    kinds = Counter(item.get("evidenceKind", "legacy_execution") for c in candidates.values() for item in c.get("coverage") or [])
    return dict(checkInvocations=len(requests), actualCheckProcesses=len(processes),
                processesByRole=dict(Counter(p["kind"] for p in processes)), reusedReceipts=len(reused),
                historicalReceiptReuses=len(historical), coverageKinds=dict(kinds),
                incrementalCandidates=sum((c.get("comparison") or {}).get("kind") == "previous_candidate" for c in candidates.values()),
                checkRequests=requests, processes=processes, candidates=list(candidates.values()), completions=completions)


def main():
    root = Path(sys.argv[1]).resolve()
    baseline = Path(sys.argv[2]).resolve()
    report = dict(run=str(root), baseline=str(baseline), rows=[])
    for label, source in (("before", baseline), ("after", root)):
        for folder in sorted((source / "results").glob("*--*--1")):
            group, case, _ = folder.name.split("--")
            report["rows"].append(dict(version=label, group=group, case=case,
                **(codex(folder) if group == "codex" else harness(folder))))
    (root / "lean-review-evidence.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    for row in report["rows"]:
        print(json.dumps({k: v for k, v in row.items() if k in {"version", "group", "case", "checkInvocations", "actualCheckProcesses",
              "processesByRole", "reusedReceipts", "historicalReceiptReuses", "coverageKinds", "incrementalCandidates", "testCommandInvocations", "qualityCommandInvocations"}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
