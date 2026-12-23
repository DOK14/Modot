"""Read-only patch adoption and delivery evidence for the retained paired runs."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from tools.analyze_receipt_comparison import load, records
from tools.report_lean_review_comparison import codex, harness


PATCH_TOOLS = {
    "authorize_reviewer_repair", "revoke_reviewer_repair", "read_assistant_patch",
    "apply_assistant_patch", "record_assistant_patch_decision", "read_repair_assignment",
    "read_repair_file", "edit_repair_file", "run_repair_check", "publish_repair_patch",
}
EDITS = {"edit_project_file", "write_project_file", "edit_repair_file", "apply_assistant_patch"}
CHECKS = {"run_project_check", "run_scout_probe", "run_repair_check"}


def detail(folder):
    app = next((folder / "data/runs").glob("app-*"), None)
    if app is None:
        return {}
    events = records(app / "events.jsonl")
    starts = [e for e in events if e.get("act") == "action" and e.get("state") == "running"]
    ends = {e["action_id"]: e for e in events if e.get("act") == "action" and e.get("state") != "running"}
    requests = [e for e in events if e.get("act") == "context_request"]
    snapshots = {e["snapshot_id"]: load(app / "context-requests" / (e["snapshot_id"] + ".json"), {}) for e in requests}
    outputs = {e["action_id"]: load(app / "evidence-output" / (e["action_id"] + ".json"), {}) for e in starts}
    outputs = {k: v if isinstance(v, dict) else {} for k, v in outputs.items()}
    patches, grants = {}, {}
    for state_file in sorted((app / "role-runs").glob("*.json"), key=lambda p: p.stat().st_mtime):
        state = load(state_file, {})
        repairs = state.get("assistantRepairs", {})
        grants.update(repairs.get("grants", {}))
        patches.update(repairs.get("patches", {}))
    ready = {e["patchId"]: e for e in events if e.get("act") == "assistant_patch_ready"}
    flows = []
    for ident, patch in patches.items():
        event = ready.get(ident, {})
        at = event.get("at", patch["created"])
        run = event.get("run_id")
        contexts = [e for e in requests if e.get("role") == "executor" and e["at"] >= at and (not run or e.get("run_id") == run)]
        refs = [e for e in starts if e.get("role", "executor") == "executor" and e.get("args", {}).get("patch_id") == ident]
        applications = [e for e in refs if outputs[e["action_id"]].get("application", {}).get("state") == "applied"]
        paths = {f["path"] for f in patch["files"]}
        manual = [e for e in starts if e.get("role", "executor") == "executor" and e.get("tool") in {"edit_project_file", "write_project_file"}
                  and e["at"] >= at and e.get("args", {}).get("relative_path") in paths]
        flows.append(dict(patchId=ident, runId=run, readyAt=at, paths=sorted(paths),
            nextExecutorRequestAfterReady=(contexts[0]["at"] - at) if contexts else None,
            firstExplicitPatchReference=(refs[0]["at"] - at) if refs else None,
            appliedSeconds=(ends.get(applications[0]["action_id"], applications[0])["at"] - at) if applications else None,
            decision=patch.get("decision"), application=patch.get("application"),
            originalCheckCount=len(patch.get("originalChecks", {})), selfCheckCount=len(patch.get("checks", {})),
            subsequentExecutorEdits=[dict(actionId=e["action_id"], at=e["at"], path=e["args"]["relative_path"],
                ok=outputs[e["action_id"]].get("ok")) for e in manual]))
    operations = [dict(actionId=e["action_id"], runId=e.get("run_id"), role=e.get("role", "executor"), tool=e["tool"],
        at=e["at"], args=e.get("args"), ok=outputs[e["action_id"]].get("ok"), code=outputs[e["action_id"]].get("code"))
        for e in starts if e.get("tool") in PATCH_TOOLS]
    check_requests = [e for e in starts if e.get("tool") in CHECKS]
    return dict(app=app.name, grantCount=len(grants), patchCount=len(patches), flows=flows, patchOperations=operations,
        checkInvocations=len(check_requests), patchToolCounts=dict(Counter(e["tool"] for e in starts if e.get("tool") in PATCH_TOOLS)),
        editCounts=dict(Counter(e.get("role", "executor") + ":" + e["tool"] for e in starts if e.get("tool") in EDITS)),
        models=dict(Counter(e.get("role", "executor") + ":" + e.get("model", {}).get("name", "unknown") for e in requests)),
        executorRequestsWithGrantTool=sum(e.get("role") == "executor" and "authorize_reviewer_repair" in snapshots[e["snapshot_id"]].get("toolNames", []) for e in requests),
        reviewerRequestsWithRepairTool=sum(e.get("role") == "reviewer" and "edit_repair_file" in snapshots[e["snapshot_id"]].get("toolNames", []) for e in requests),
        failedChecks=[dict(actionId=e["action_id"], role=e.get("role", "executor"), tool=e["tool"],
            code=outputs[e["action_id"]].get("code"), status=outputs[e["action_id"]].get("verification", {}).get("status"))
            for e in check_requests if outputs[e["action_id"]].get("ok") is not True])


def main():
    root = Path(sys.argv[1]).resolve()
    baseline = Path(sys.argv[2]).resolve()
    result = dict(run=str(root), baseline=str(baseline), rows=[], notes=[
        "Request snapshots retain metadata, not full request bodies. A request after readiness is a boundary timestamp, not proof of first delivery; explicit patch_id references prove receipt by that action.",
        "Subsequent executor edits in the same file are candidates for manual inspection, not automatically redundant repairs.",
        "Tool checks include rejected requests and run_repair_check. Native process count is separate. No automatic efficiency attribution when patchCount is zero.",
    ])
    for label, source in (("before", baseline), ("after", root)):
        for folder in sorted((source / "results").glob("*--*--1")):
            group, case, _ = folder.name.split("--")
            value = codex(folder) if group == "codex" else dict(harness(folder), **detail(folder))
            if group == "codex":
                cleanup = [c for c in value["selectedTestCommands"]
                    if re.search(r"\.unlink\(|Remove-Item|shutil\.rmtree", c["command"], re.I)
                    and not re.search(r"runtests\.py|python(?:\.exe)?[\"']?\s+-m\s+(?:pytest|unittest|sphinx)", c["command"], re.I)]
                value["excludedCleanupCommands"] = cleanup
                value["selectedTestCommands"] = [c for c in value["selectedTestCommands"] if c not in cleanup]
                value["testCommandInvocations"] = len(value["selectedTestCommands"])
            result["rows"].append(dict(version=label, group=group, case=case, **value))
    (root / "assistant-patch-flow.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    protocol = load(root / "protocol.json", {})
    source = Path(__file__).resolve().parents[1]
    frozen = protocol.get("productSources", {})
    changed = []
    for name, expected in frozen.items():
        for label, base in (("source", source), ("benchmark", root / "benchmark-core")):
            file = base / name
            if not file.is_file() or sha256(file.read_bytes()).hexdigest() != expected:
                changed.append(dict(location=label, path=name))
    observed = []
    for directory in ("bin", "loop"):
        for file in (root / "benchmark-core" / directory).rglob("*.py"):
            name = file.relative_to(root / "benchmark-core").as_posix()
            original = source / name
            if not original.is_file() or sha256(original.read_bytes()).digest() != sha256(file.read_bytes()).digest():
                observed.append(name)
    audit = dict(frozenCount=len(frozen), changed=changed, sourceVsBenchmarkDifferences=sorted(observed),
        expectedBenchmarkDifferences=["bin/run-task.py", "loop/execution_policy.py", "loop/parallel_budget.py"])
    (root / "source-audit-finish.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps([{k: v for k, v in r.items() if k in {"version", "group", "case", "grantCount", "patchCount", "checkInvocations",
        "actualCheckProcesses", "testCommandInvocations", "editCounts", "patchToolCounts", "models", "executorRequestsWithGrantTool", "reviewerRequestsWithRepairTool"}}
        for r in result["rows"]], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
