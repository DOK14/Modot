#!/usr/bin/env python3
"""行为验收：暂停/插话只在执行步边界生效，不截断当前步，也不多跑一步。"""
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bin import review as RV
from loop import control as CTRL
from loop import loop as LOOP
from loop.provider import Reply
from loop.tools import Registry


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="step-boundary-"))

    # 控制文件：边界请求对轮首可见，对执行步内部不可见；立即停保持原义。
    CTRL.request_stop(root, "步边界", after_turn=True)
    watch = CTRL.StopWatch(CTRL.path(root))
    assert watch() and watch.after_turn() and not watch.immediate()
    CTRL.request_stop(root, "立即停")
    assert watch.immediate() and not watch.after_turn()
    print("PASS 控制层区分立即停与执行步边界")

    # 执行者：第一步里发起插话，当前步的工具结果完整收完，第二步不再调用。
    d1 = root / "executor"
    d1.mkdir()
    w1 = CTRL.StopWatch(CTRL.path(d1))

    class ExecutorProvider:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools, should_stop=None):
            self.calls += 1
            if self.calls != 1:
                raise AssertionError("步边界之后还调用了执行者")
            CTRL.request_stop(d1, "插话", after_turn=True)
            assert should_stop is not None and should_stop() is False
            return Reply(tool_calls=[{"id": "e1", "name": "missing_tool", "args": {}}])

    ep = ExecutorProvider()
    result = LOOP.run("t", ep, Registry(), lambda a: {"ok": True}, max_turns=4,
                      should_stop=w1, should_stop_step=w1.immediate)
    assert result["status"] == "paused", result
    assert ep.calls == 1, ep.calls
    assert any(a.get("act") in ("tool", "tool_missing") for a in result["actions"]), result["actions"]
    print("PASS 执行者收完当前步工具结果，在下一步前暂停")

    # 测试者：与执行者同一边界，不能等到整段角色循环结束。
    d2 = root / "reviewer"
    d2.mkdir()
    w2 = CTRL.StopWatch(CTRL.path(d2))

    class ReviewProvider:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools, should_stop=None):
            self.calls += 1
            if self.calls != 1:
                raise AssertionError("步边界之后还调用了测试者")
            CTRL.request_stop(d2, "暂停", after_turn=True)
            assert should_stop is not None and should_stop() is False
            return Reply(tool_calls=[{"id": "r1", "name": "missing_tool", "args": {}}])

    class Allow:
        def check(self, name, args):
            return True, ""

    rp = ReviewProvider()
    paused = False
    try:
        RV._ask_with_tools(rp, [], Registry(), Allow(), 4,
                           should_stop=w2, should_stop_step=w2.immediate)
    except RV._StepPaused:
        paused = True
    assert paused and rp.calls == 1, (paused, rp.calls)
    print("PASS 测试者收完当前步，在下一步前暂停")

    print("执行步边界行为验收：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
