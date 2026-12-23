#!/usr/bin/env python3
"""L4 流程验收：真建 job，但不调用模型；未锁不能跑，锁后进入多轮。"""
from pathlib import Path
import json
import os
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bin.server as SV


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="l4-flow-"))
    old = (SV.ROOT, SV.RUNS, SV.JOBS, SV.POLICY, os.environ.get("HARNESS_DATA"))
    old_spawn = SV._job_spawn
    SV.ROOT = tmp
    SV.RUNS = tmp / "runs"
    SV.JOBS = SV.RUNS / "jobs"
    SV.POLICY = "workspace"
    SV.RUNS.mkdir(parents=True, exist_ok=True)
    os.environ["HARNESS_DATA"] = str(tmp)
    spawned = []

    def fake_spawn(jid, phase, args, log_name):
        spawned.append((jid, phase, args, log_name))
        return 200, {"job": jid, "phase": phase, "pid": 999}

    SV._job_spawn = fake_spawn
    try:
        code, out = SV._start_l4_job("实现一个可验证的小工具", str(ROOT), ctx=600000)
        assert code == 200 and out.get("job"), (code, out)
        jid = out["job"]
        assert spawned and spawned[0][1] == "drafting", spawned
        meta = json.loads((SV.JOBS / jid / "job.json").read_text(encoding="utf-8"))
        assert meta["crew"] == "l4" and meta["ctx"] == 600000, meta
        listed = SV._jobs_index()["jobs"]
        assert any(j["id"] == jid and j["phase"] == "awaiting_lock" or j["id"] == jid for j in listed), listed
        print("PASS L4 真建委托并立即进入任务列表，创建后先起草")

        # 没锁契约：自动多轮必须被拒绝。
        code, out = SV._run_l4_job(jid)
        assert code == 409 and "先由人锁契约" in out["error"], (code, out)
        print("PASS 未锁契约不会启动自动多轮")

        # 锁文件出现后才允许进入 running（本测试不实际调用模型）。
        contract = SV.JOBS / jid / "contract"
        contract.mkdir(exist_ok=True)
        (contract / "done.json").write_text('{"intent":"完成小工具"}', encoding="utf-8")
        (contract / "done.lock").write_text('{"locked":true}', encoding="utf-8")
        code, out = SV._run_l4_job(jid)
        assert code == 200 and out["phase"] == "running", (code, out)
        assert spawned[-1][1] == "running" and "bin/job.py" in spawned[-1][2], spawned[-1]
        print("PASS 人锁契约后才进入自动多轮")

        assert SV._crew_args("l2") == ["--plan-first"]
        assert SV._crew_args("l4") == [], "L4 仍被静默降级成 L2"
        print("PASS 普通会话档位与 L4 委托不再混用")
    finally:
        SV._job_spawn = old_spawn
        SV.ROOT, SV.RUNS, SV.JOBS, SV.POLICY = old[:4]
        if old[4] is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = old[4]
    print("L4 流程行为验收：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
