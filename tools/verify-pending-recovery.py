#!/usr/bin/env python3
"""重启恢复验收：待办落盘、活租约等待、执行一次、同名会话防重。"""
from pathlib import Path
import json
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bin.server as SV
from loop.lease import Lease


def main() -> int:
    d = Path(tempfile.mkdtemp(prefix="pending-recover-")) / "app-test"
    d.mkdir(parents=True)
    req = {"text": "重启后接着做", "ctx": 600000, "crew": "l2", "images": [],
           "policy": "readonly", "execution_config": {"crew": "l2", "modelCalls": 12}}
    assert SV._save_pending(d, "interrupt", req)
    assert not SV._save_pending(d, "interrupt", req), "同一句被重复覆盖/排队"
    assert (d / SV.PENDING_NAME).exists()

    # 活租约代表旧 run-task 还在跑：恢复线程不能抢先执行。
    lease = Lease(d, d.name)
    assert lease.acquire()[0]
    calls = []
    finished = threading.Event()
    old_continue = SV._continue

    def fake_continue(path, text, *args, **kwargs):
        calls.append((text, kwargs))
        finished.set()
        return 200, {"session": path.name, "pid": 123}

    SV._continue = fake_continue
    try:
        assert SV._recover_one(d)
        assert not finished.wait(0.2), "活租约期间就执行了待办"
        lease.release()
        assert finished.wait(3), "释放租约后没有恢复待办"
    finally:
        SV._continue = old_continue
        lease.release()

    assert len(calls) == 1 and calls[0][0] == req["text"], calls
    assert calls[0][1].get("ctx") == 600000 and calls[0][1].get("crew") == "l2", calls
    assert calls[0][1].get("policy") == "readonly" and calls[0][1].get("execution_config") == req["execution_config"], calls
    assert not (d / SV.PENDING_NAME).exists()
    assert (d / SV.PENDING_CLAIMED).exists()
    assert (d / "interrupt.json").exists()
    deadline = time.monotonic() + 2
    while not (d / SV.PENDING_RESULT).exists() and time.monotonic() < deadline:
        threading.Event().wait(0.02)
    result = json.loads((d / SV.PENDING_RESULT).read_text(encoding="utf-8"))
    assert result["ok"] and result["code"] == 200, result
    print("PASS 待办落盘，活租约等待，释放后只恢复一次")

    # 同名会话也不能覆盖活租约；旧所有者释放不能删掉新所有者的锁。
    a = Lease(d, d.name)
    b = Lease(d, d.name)
    assert a.acquire()[0]
    assert not b.acquire()[0], "同名会话覆盖了活租约"
    a.release()
    assert b.acquire()[0]
    a.release()
    assert b.alive() is not None, "旧所有者删掉了新所有者的租约"
    b.release()
    print("PASS 同名会话防重与所有者隔离")

    print("等待队列恢复行为验收：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
