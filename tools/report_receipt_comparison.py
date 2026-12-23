"""Generate factual tables; interpretation stays in the reviewed Markdown report."""
import json
from pathlib import Path
import sys


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def data(root):
    phases = read(root / "phase-and-tokens.json")
    return {(r["group"], r["case"]): r for r in phases["runs"]}


def total(row):
    turns = row["result"].get("turns", [])
    score = [t.get("score", {}) for t in turns]
    extended = next((t.get("extended", {}).get("tests", {}) for t in turns if t.get("extended")), {})
    result = dict(seconds=sum(t["seconds"] for t in turns),
        targets=sum(s.get("targets", 0) for s in score), targetN=sum(s.get("targetExpected", 0) for s in score),
        regressions=sum(s.get("regressions", 0) for s in score), regressionN=sum(s.get("regressionExpected", 0) for s in score),
        hidden=sum(v == "passed" for v in extended.values()), hiddenN=len(extended),
        states=" / ".join(t.get("state", "unknown") for t in turns),
        seal=sum(t.get("candidateSealSeconds", 0) for t in row["turns"]),
        source=sum(t.get("sourcePreparationSeconds", 0) for t in row["turns"]),
        reviewer=sum(t.get("reviewerActiveUnionSeconds", 0) for t in row["turns"]),
        wait=sum(t.get("finalDeliveryWaitSeconds", 0) for t in row["turns"]),
        planner=sum(t.get("plannerJobSeconds", 0) for t in row["turns"]),
        preparationFailures=sum(len(t.get("preparationFailures", [])) for t in row["turns"]))
    if row["group"] == "codex":
        usage = row["codex"]["tokensReported"]
        result.update(input=usage.get("input_tokens", 0), output=usage.get("output_tokens", 0),
                      cached=usage.get("cached_input_tokens"), estimated=False)
        times = [t["toolSeconds"] for t in row["codex"]["turns"]]
    else:
        def helper_total(turn,key):
            estimates=turn["assistantTokensEstimated"]
            actual=turn.get("assistantTokenUsageReported",{})
            return sum(v[key] for v in estimates.values())+sum(v[key] for role,v in actual.items() if role not in estimates)
        result.update(input=sum(t["rootTokenUsageReported"]["input"] + helper_total(t,"input") for t in row["turns"]),
            output=sum(t["rootTokenUsageReported"]["output"] + helper_total(t,"output") for t in row["turns"]),
            estimated=any(t["assistantTokensEstimated"] or t["rootTokenUsageReported"].get("unknownCalls")
                          or any(v.get("unknownCalls") for v in t.get("assistantTokenUsageReported",{}).values()) for t in row["turns"]))
        children = row.get("delegatedTokenUsageReported", [])
        result["input"] += sum(t["input"] for t in children)
        result["output"] += sum(t["output"] for t in children)
        result["delegatedCalls"] = sum(t["calls"] for t in children)
        times = [t["toolSecondsByRole"].get("executor", {}) for t in row["turns"]]
        roles = set(r for t in row["turns"] for r in t["modelCallsByRole"])
        result["callsByRole"] = {r: sum(t["modelCallsByRole"].get(r, 0) for t in row["turns"]) for r in roles}
        result["copy"] = sum(sum(v.get("runtimeCopy", 0) + v.get("workspaceCopy", 0) for v in t["processSecondsByRole"].values()) for t in row["turns"])
        result["command"] = sum(sum(v.get("command", 0) for v in t["processSecondsByRole"].values()) for t in row["turns"])
    result["tools"] = {k: sum(t.get(k, 0) for t in times) for k in ("reading", "editing", "diagnosis", "planning", "handoff", "checking")}
    return result


if __name__ == "__main__":
    old_root, new_root = map(Path, sys.argv[1:])
    sources = [("修前", data(old_root)), ("修后", data(new_root))]
    rows = []
    quality = ["|版本|题目|组别|目标|回归|附加|两轮状态|输入 token|输出 token|总秒数|",
               "|---|---|---|---|---|---|---|---:|---:|---:|"]
    phases = ["|版本|题目|组别|读码工具|改码工具|排障工具|规划工具|交接工具|检查工具|",
              "|---|---|---|---:|---:|---:|---:|---:|---:|"]
    preparation = ["|版本|题目|候选封存|成功源准备|检查副本/运行时复制|命令运行|复核在途并集|最终等待|路径准备失败次数|",
                   "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for version, source in sources:
        for (group, case), row in sorted(source.items()):
            value = total(row)
            short = "Django" if case.startswith("django") else "Sphinx"
            mark = "≈" if value["estimated"] else ""
            quality.append(f'|{version}|{short}|{group}|{value["targets"]}/{value["targetN"]}|{value["regressions"]}/{value["regressionN"]}|{value["hidden"]}/{value["hiddenN"]}|{value["states"]}|{mark}{value["input"]:,}|{mark}{value["output"]:,}|{value["seconds"]:.2f}|')
            phases.append(f'|{version}|{short}|{group}|' + "|".join(f'{value["tools"][k]:.2f}' for k in ("reading", "editing", "diagnosis", "planning", "handoff", "checking")) + "|")
            if group == "l3":
                preparation.append(f'|{version}|{short}|' + "|".join(f'{value[k]:.2f}' for k in ("seal", "source", "copy", "command", "reviewer", "wait")) + f'|{value["preparationFailures"]}|')
            rows.append(dict(version=version, case=case, group=group, **value))
    text = "\n".join(quality) + "\n\n" + "\n".join(phases) + "\n\n" + "\n".join(preparation) + "\n"
    (new_root / "comparison-tables.md").write_text(text, encoding="utf8")
    (new_root / "comparison-summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf8")
    print(text)
