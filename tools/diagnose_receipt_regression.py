"""Read-only progress audit; never runs or modifies benchmark candidates."""
from collections import Counter
import json
import os
import sys
from pathlib import Path

ROOT = (Path(sys.argv[1]) if len(sys.argv) > 1 else
        Path(os.environ["LOCALAPPDATA"]) / "harness-public-benchmark/expanded-paired-v1/run-g51rgjas")


def main():
    report = {}
    for folder in (ROOT / "results").glob("l3--*"):
        directory = next((folder / "data/runs").glob("app-*"))
        for turn in sorted(folder.glob("turn-*")):
            events = json.loads((turn / "events.json").read_text(encoding="utf8"))
            actions = [e for e in events if e.get("act") == "action" and e.get("state") == "running"
                       and e.get("role", "executor") == "executor"]
            counts = Counter(e["tool"] for e in actions)
            revision, seen, duplicate, failures, edits = "initial", {}, [], [], []
            completed = {e.get("action_id"): e for e in events if e.get("act") == "action" and e.get("state") != "running"}
            for e in actions:
                args = e.get("args", {})
                name = e["tool"]
                path = directory / "evidence-output" / (e["action_id"] + ".json")
                output = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
                if name in {"read_project_resource", "search_project_code", "inspect_code"}:
                    sig = json.dumps([revision, name, args], sort_keys=True)
                    if sig in seen:
                        duplicate.append(dict(tool=name, args=args, previous=seen[sig], action=e["action_id"]))
                    seen[sig] = e["action_id"]
                if name in {"edit_project_file", "write_project_file"}:
                    if output.get("ok"):
                        revision = output.get("projectRevision", revision)
                    if "test" in str(args.get("relative_path", "")):
                        edits.append(dict(action=e["action_id"], path=args.get("relative_path"),
                                          old=args.get("old_text", "")[:1800], new=args.get("new_text", "")[:1800]))
                if name == "run_project_check":
                    failures.append(dict(action=e["action_id"], argv=args.get("argv"),
                        status=output.get("verification"), diagnostics=output.get("diagnostics"),
                        error=output.get("error")))
            report[folder.name + "/" + turn.name] = dict(counts=counts, exactUnchangedRepeatCount=len(duplicate),
                exactUnchangedRepeats=duplicate, checks=failures, testEdits=edits)
    (ROOT / "progress-diagnosis.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    for name, value in report.items():
        print(name, json.dumps({k: v for k, v in value.items() if k not in {"exactUnchangedRepeats", "testEdits", "checks"}}))
        print("CHECKS", json.dumps(value["checks"], ensure_ascii=False)[:11000])
        print("REPEAT EXAMPLES", json.dumps(value["exactUnchangedRepeats"][:5], ensure_ascii=False))
        if "django" in name and "turn-2" in name:
            print("TEST EDITS", json.dumps(value["testEdits"], ensure_ascii=False)[-14000:])


if __name__ == "__main__":
    main()
