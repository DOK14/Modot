"""一次性探针：Ctrl+C 到底多久才生效？

问的问题
    我们对外说"能暂停"。但 `should_stop` 只在**每轮开头**检查，
    而一轮里最长的阻塞是模型调用。如果信号到达时正卡在 HTTP 读上，
    要等那次调用返回才能停 —— 那"能暂停"就只是"能等"。

怎么测（不靠猜，也不花钱）
    起一个**故意慢 6 秒**的本地假接口（OpenAI 兼容格式），
    让真 `OpenAICompatProvider` 去调它；跑 2 秒后给自己发一个"Ctrl+C"。
    然后量：**从发信号到真正停下，隔了多久。**

为什么用 `_thread.interrupt_main()`
    Windows 上没法可靠地把 SIGINT 投给另一个进程组（`send_signal(SIGINT)`
    在 Windows 上不等价于 Ctrl+C）。`interrupt_main()` 在主线程触发
    KeyboardInterrupt，效果和用户按 Ctrl+C 一样，而且跨平台。

判据
    延迟 < 1 秒 = 暂停是真的立即可用。
    延迟 ≈ 慢接口的剩余时间 = **暂停只是"能等"**，这个承诺不成立。
"""
import json
import threading
import time
import _thread
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DELAY = 6.0          # 假接口每次慢多少秒
SIGNAL_AT = 2.0      # 第几秒发"Ctrl+C"


def start_slow_server(delay: float):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            time.sleep(delay)
            body = json.dumps({
                "choices": [{"message": {"content": "完"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main() -> int:
    srv = start_slow_server(DELAY)
    port = srv.server_address[1]
    import os
    os.environ["PROBE_BASE_URL"] = "http://127.0.0.1:%d" % port
    os.environ["PROBE_API_KEY"] = "x"
    os.environ["PROBE_MODEL"] = "slow"
    os.environ["PROBE_RETRIES"] = "0"
    os.environ["PROBE_TIMEOUT"] = "60"

    from loop.provider import OpenAICompatProvider
    from loop.tools import Registry
    from loop import loop as LOOP

    prov = OpenAICompatProvider(profile="PROBE")
    stop = {"v": False}
    # ★ 三个时刻要分开记。第一版把"信号发出"和"handler 执行"记在同一个变量里，
    #   于是量出来的是"handler 执行到结束"——0.26 秒，看着很好，其实什么都没测到。
    marks = {"sent": None, "handled": None}

    import signal

    def _on_int(signum, frame):
        stop["v"] = True
        marks["handled"] = time.time()

    signal.signal(signal.SIGINT, _on_int)

    def bomb():
        time.sleep(SIGNAL_AT)
        marks["sent"] = time.time()
        _thread.interrupt_main()

    threading.Thread(target=bomb, daemon=True).start()

    t0 = time.time()
    r = LOOP.run("随便", prov, Registry(), lambda a: {"ok": True},
                 max_turns=3, should_stop=lambda: stop["v"])
    t1 = time.time()

    sent = marks["sent"] or t0
    handled = marks["handled"]
    print()
    print("假接口每次慢：%.1f 秒 ／ 信号在 %.1f 秒发出" % (DELAY, SIGNAL_AT))
    print("状态：%s" % r["status"])
    if handled:
        print("★ 信号从发出到**被处理**：**%.2f 秒**（这就是按了 Ctrl+C 之后没反应的那段）"
              % (handled - sent))
    else:
        print("★ 信号从头到尾**没被处理过**（说明它被当前阻塞吞掉了或没触发 handler）")
    print("从信号发出到整轮结束：%.2f 秒" % (t1 - sent))
    print("整轮耗时：%.2f 秒" % (t1 - t0))
    print()
    delay = (handled - sent) if handled else 999
    if delay < 1.0 and r["status"] == "paused":
        print("⇒ 暂停是立即可用、而且真的停成 paused。")
    elif delay < 1.0:
        print("⇒ 信号处理得很快，但**没停成 paused**（状态是 %s）—— "
              "说明这一轮跑完就直接结束了，压根没走到检查点。" % r["status"])
    else:
        print("⇒ **暂停只是「能等」**：信号要等当前那次模型调用返回才被处理。"
              "卡在 HTTP 读上时，按 Ctrl+C 什么都不会马上发生。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
