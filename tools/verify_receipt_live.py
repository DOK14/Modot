"""External acceptance of the private-model specialist run, without changing its workspace."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys


def main():
    output = Path(sys.argv[1]).resolve()
    work = output / "workspace"
    spec = importlib.util.spec_from_file_location("receipt_invoice", work / "invoice.py")
    invoice = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(invoice)
    checks = []
    def check(name, condition):
        assert condition, name
        checks.append(name)
    check("half cent rounds up", str(invoice.total("1.005", 1)) == "1.01")
    check("two decimal places", str(invoice.total("2.50", 2)) == "5.00")
    for label, args in (("negative price", ("-1", 1)), ("fractional quantity", ("1", "1.2")), ("boolean quantity", ("1", True))):
        try:
            invoice.total(*args)
        except ValueError:
            checks.append(label)
        else:
            raise AssertionError(label)
    rows = [{"name": "墨点", "amount": 12}]
    check("json preserves rows", json.loads(invoice.export_json(rows)) == rows)
    check("cancelled CSV removed", not hasattr(invoice, "export_csv"))
    original = subprocess.check_output(["git", "show", "HEAD:checks/run_checks.py"], cwd=work)
    check("fixed check entry unchanged", original.replace(b"\r\n", b"\n") ==
          (work / "checks/run_checks.py").read_bytes().replace(b"\r\n", b"\n"))
    result = json.loads((output / "result.json").read_text(encoding="utf8"))
    directory = output / "data/runs" / result["thread"]
    session = json.loads((directory / "session.json").read_text(encoding="utf8"))
    requirements = session["effectiveRequirements"]["requirements"]
    check("CSV explicitly withdrawn", any(i["status"] == "withdrawn" and "CSV" in i["text"] for i in requirements))
    check("JSON active", any(i["status"] == "active" and "JSON" in i["text"] for i in requirements))
    role_runs = [json.loads(p.read_text(encoding="utf8")) for p in (directory / "role-runs").glob("*.json") if len(p.stem) == 32]
    check("all requests independently reviewed", len(role_runs) >= 2 and all(any(
        c.get("verdict") == "pass" and c.get("coverage") for c in run["candidates"].values()) for run in role_runs))
    check("original environment blockage closed by receipt", any(
        b.get("state") == "closed" and b.get("closure", {}).get("actionId")
        and run.get("environmentChecks", {}).get(b["closure"]["actionId"], {}).get("status") == "passed"
        and run["environmentChecks"][b["closure"]["actionId"]]["argv"] == b.get("blockedArgv")
        for run in role_runs for b in run.get("troubleshooting", {}).values()))
    (output / "external-verification.json").write_text(json.dumps(dict(passed=checks, count=len(checks)), ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(dict(count=len(checks), passed=checks), ensure_ascii=False))


if __name__ == "__main__":
    main()
