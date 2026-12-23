"""Read-only delivery-gap and repair wakeup evidence; never inspect credentials."""
from collections import Counter
import json
from pathlib import Path
import sys
from tools.analyze_receipt_comparison import load, records


def analyze(root):
    rows = []
    for folder in sorted((root / "results").glob("l3--*")):
        app = next((folder / "data/runs").glob("app-*"), None)
        if app is None:
            continue
        events = records(app / "events.jsonl")
        starts = [e for e in events if e.get("act") == "action" and e.get("state") == "running"]
        ends = {e.get("action_id"): e for e in events if e.get("act") == "action" and e.get("state") != "running"}
        gaps = []
        for event in events:
            if event.get("act") != "delivery_gaps":
                continue
            later = [e for e in events if e.get("run_id") == event.get("run_id") and e.get("at", 0) > event["at"]]
            actions = [e for e in later if e.get("act") == "action" and e.get("state") == "running" and e.get("role", "executor") == "executor"]
            gaps.append(dict(event=event, subsequentExecutorActions=[dict(at=e["at"], tool=e.get("tool"), actionId=e.get("action_id")) for e in actions],
                             ends=[e for e in later if e.get("act") == "end"]))
        grants = []
        for event in events:
            if event.get("act") != "assistant_repair_authorized":
                continue
            ident = event["grantId"]
            previous = [e for e in events if e.get("act") == "review_candidate" and e.get("at", 0) < event["at"]]
            active = {}
            for e in previous:
                if e.get("candidateId"):
                    active[e["candidateId"]] = e
            workers = [e for e in events if e.get("repairGrantId") == ident]
            jobs = [e for e in events if e.get("act") == "assistant_repair_job" and e.get("grantId") == ident]
            grants.append(dict(event=event, candidatesAtAuthorization=list(active.values()),
                               workerEvents=workers, completionEvents=jobs))
        actions = []
        for e in starts:
            if e.get("tool") not in {"authorize_reviewer_repair", "replace_failed_check_entry", "report_execution_status", "submit_candidate_review", "apply_assistant_patch"}:
                continue
            output = load(app / "evidence-output" / (e["action_id"] + ".json"), {})
            actions.append(dict(start=e, end=ends.get(e["action_id"]), output=output))
        rows.append(dict(case=folder.name, app=app.name, deliveryGaps=gaps, authorizations=grants,
            keyActions=actions, toolCounts=dict(Counter(e.get("tool") for e in starts)),
            stops=[e for e in events if e.get("stopKind")],
            result=load(folder / "result.json", {})))
    result = dict(run=str(root), rows=rows,
        note="Gap return is only a success when the same public run completes with current evidence. Authorization alone does not prove wakeup, patch publication, merge or independent acceptance.")
    (root / "settlement-flow.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    return result


if __name__ == "__main__":
    result = analyze(Path(sys.argv[1]).resolve())
    print(json.dumps([dict(case=r["case"], gaps=len(r["deliveryGaps"]), grants=len(r["authorizations"]),
                          tools=r["toolCounts"], stops=len(r["stops"])) for r in result["rows"]], ensure_ascii=False, indent=2))
