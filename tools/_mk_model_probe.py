# -*- coding: utf-8 -*-
"""造一个会话，只为**看**「换模型横幅」长什么样（一次性，跑完可删）。

不写真任务的理由：真造一个 429 要等限流或改 provider，成本高且不可复现；
这里直接把 `run-task.py` 会写的那几条事件按同样字段落到 events.jsonl，
界面看到的就是真实形状。字段口径以 `_wire_fallback` / `fallback._mark` 为准。
"""
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SID = "_probe_mdls"
D = ROOT / "runs" / SID

shutil.rmtree(D, ignore_errors=True)
D.mkdir(parents=True)

(D / "task.md").write_text("把降级链理顺：先退避重试，再换模型\n", encoding="utf-8")
(D / "session.json").write_text(json.dumps({
    "id": SID, "cwd": str(ROOT), "status": "success", "turns": 3,
    "task": "把降级链理顺：先退避重试，再换模型",
}, ensure_ascii=False, indent=2), encoding="utf-8")

rows = [
    {"act": "user", "text": "把降级链理顺：先退避重试，再换模型"},
    {"act": "model", "chain": ["glm-4.6", "glm-4-flash", "gpt-4o-mini"]},
    {"act": "llm", "reasoning": "先看降级链怎么拼的，再确认流式下什么时候不能换。"},
    {"act": "tool", "tool": "read_file",
     "args": {"path": "loop/provider.py"}, "summary": "读取 loop/provider.py"},
    {"act": "model_switch", "from": "glm-4.6", "to": "glm-4-flash",
     "kind": "rate_limit",
     "why": "HTTP 429: rate limit exceeded (model=glm-4.6, retry-after 12s)"},
    {"act": "tool", "tool": "run_check",
     "args": {"cmd": ["python", "bin/accept.py"]}, "summary": "运行 bin/accept.py"},
    {"act": "say", "text": "降级链改成「先退避重试、再换模型」，已经跑过验收。"},
    {"act": "end", "status": "success"},
]
out = []
for i, r in enumerate(rows, 1):
    row = {"seq": i, "t": "11:2%d:%02d" % (i, i * 3), "act": r.pop("act")}
    row.update(r)
    out.append(json.dumps(row, ensure_ascii=False))
(D / "events.jsonl").write_text("\n".join(out) + "\n", encoding="utf-8")
print("造好了：%s（%d 条事件）" % (D, len(out)))
