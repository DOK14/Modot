# -*- coding: utf-8 -*-
"""造一个会话，只为**看**派工单长什么样（一次性，跑完挪进 _trash）。

真跑一趟要花模型调用；这里按 `_run_sub` / `subagent.run` 会写的同样字段落盘，
界面看到的就是真实形状。
"""
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SID = "_probe_sub"
D = ROOT / "runs" / SID
shutil.rmtree(D, ignore_errors=True)
(D / "sub" / "1").mkdir(parents=True)

(D / "task.md").write_text("查一下降级链在流式下什么时候会换模型\n", encoding="utf-8")
(D / "session.json").write_text(json.dumps({
    "id": SID, "cwd": str(ROOT), "status": "success", "turns": 4,
    "task": "查一下降级链在流式下什么时候会换模型",
}, ensure_ascii=False, indent=2), encoding="utf-8")

SUB = D / "sub" / "1"
(SUB / "meta.json").write_text(json.dumps({
    "kind": "explorer", "label": "查降级分支",
    "prompt": "在 loop/provider.py 里找出「流式下什么时候允许换模型」的判断写在哪一行，"
              "把行号和条件原文抄回来。",
    "status": "success", "turns": 3, "chars": 212, "model": "glm-4.6（HARNESS）",
    "usage": {"prompt_tokens": 6120, "completion_tokens": 2300,
              "total_tokens": 8420, "calls": 3},
    "change": {"added": 0, "modified": 1, "removed": 0, "plus": 12, "minus": 3},
}, ensure_ascii=False, indent=1), encoding="utf-8")
(SUB / "change.diff").write_text(
    "--- a/loop/provider.py\n"
    "+++ b/loop/provider.py\n"
    "@@ -614,7 +614,7 @@\n"
    "                 # ★ 已经出过字 ⇒ **不能再换模型**（can_fallback=False）：\n"
    "                 raise ProviderError(last, kind=_k, status=e.code,\n"
    "-                                    can_fallback=_can,\n"
    "+                                    can_fallback=(_can and acc.empty()),\n"
    "                                     detail=detail) from None\n", encoding="utf-8")
(SUB / "result.md").write_text(
    "在 loop/provider.py 的 chat_stream 里。条件是 `got or not e.can_fallback` 两个之一成立就不换：\n"
    "① `got` = 这一段已经吐过字（人已经看到了，换模型会把两段开头拼在一起）；\n"
    "② `e.can_fallback` = False（凭据错 / 请求格式错 / 认不出的异常）。\n"
    "另外 can_fallback 本身在抛错时是 `( _can and acc.empty() )` —— 也就是流式下"
    "“出过字”会把本来可切的 429 变成不可切。", encoding="utf-8")
sub_rows = [
    {"act": "tool", "tool": "read_file", "args": {"path": "loop/provider.py"},
     "summary": "读取 loop/provider.py"},
    {"act": "tool", "tool": "list_dir", "args": {"path": "loop"},
     "summary": "列出 loop"},
    {"act": "tool", "tool": "run_check", "args": {"cmd": ["python", "-c", "grep can_fallback"]},
     "summary": "运行 python -c grep can_fallback"},
    {"act": "say", "text": "找到了，在 chat_stream 的判断里。"},
]
(SUB / "events.jsonl").write_text("\n".join(
    json.dumps(dict({"seq": i, "t": "11:3%d:0%d" % (i, i), "act": r.pop("act")},
                    **r), ensure_ascii=False)
    for i, r in enumerate(sub_rows, 1)) + "\n", encoding="utf-8")

rows = [
    {"act": "user", "text": "查一下降级链在流式下什么时候会换模型"},
    {"act": "model", "chain": ["glm-4.6", "glm-4-flash"]},
    {"act": "llm", "reasoning": "这个要看代码，派个 explorer 去查，别把 provider.py 拉进主上下文。"},
    {"act": "spawn", "sub": 1, "kind": "explorer", "label": "查降级分支",
     "prompt": "在 loop/provider.py 里找出「流式下什么时候允许换模型」的判断写在哪一行"},
    {"act": "sub_end", "sub": 1, "ok": True, "turns": 3, "chars": 212,
     "tokens": 8420, "calls": 3, "ms": 12400, "why": "",
     "change": {"added": 0, "modified": 1, "removed": 0, "plus": 12, "minus": 3}},
    {"act": "say", "text": "流式下只在还没出字时换：一旦 `acc.empty()` 为假，"
                            "429 也会被当成不可切，直接抛给上层。"},
    {"act": "end", "status": "success"},
]
(D / "events.jsonl").write_text("\n".join(
    json.dumps(dict({"seq": i, "t": "11:2%d:0%d" % (i, i), "act": r.pop("act")},
                    **r), ensure_ascii=False)
    for i, r in enumerate(rows, 1)) + "\n", encoding="utf-8")
print("造好了：%s（父 %d 条 / 子 %d 条）" % (D, len(rows), len(sub_rows)))
