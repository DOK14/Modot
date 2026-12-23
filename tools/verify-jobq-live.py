#!/usr/bin/env python3
"""独立复验 demo/job-queue：真起服务、真发 HTTP，不采信工程自带的测试。

用法：python3 tools/verify-jobq-live.py
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = r"C:\Users\Administrator\WorkBuddy\agent-harness\demo\job-queue"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ok_n = 0
bad = []


def chk(name, cond, extra=""):
    global ok_n
    if cond:
        ok_n += 1
        print("PASS", name)
    else:
        bad.append(name)
        print("FAIL", name, "|", str(extra)[:300])


def call(base, method, path, body=None, raw=None):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with OPENER.open(req, timeout=8) as resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(payload) if "application/json" in ctype and payload else None), ctype
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = None
        return e.code, parsed, e.headers.get("Content-Type", "")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="jobq-verify-")
    db = os.path.join(tmp, "jobs.db")
    # base=600：失败一次后 10 分钟内不可再领 —— 不用 sleep 就能验「未到期不可领」
    proc = subprocess.Popen(
        [sys.executable, "-u", "app.py", "--port", "0", "--db", db,
         "--backoff-base", "600", "--backoff-factor", "2", "--backoff-cap", "900"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    base = None
    m = None
    try:
        # 启动会打几行（库路径、监听地址），读到出现地址为止
        for _ in range(12):
            line = proc.stdout.readline()
            if not line:
                break
            print("  ·", line.strip()[:120])
            m = re.search(r"http://([^:/\s]+):(\d+)", line)
            if m:
                break
        if not m:
            print("✗ 拿不到监听地址，放弃")
            return 1
        base = "http://%s:%s" % (m.group(1), m.group(2))

        st, h, _ = call(base, "GET", "/api/health")
        chk("健康检查", st == 200 and (h or {}).get("status") == "ok", (st, h))

        # ── 提交 3 个不同优先级
        ids = {}
        for name, pr in (("low", 1), ("mid", 5), ("high", 9)):
            st, j, _ = call(base, "POST", "/api/jobs", {"name": name, "payload": {"n": pr}, "priority": pr})
            chk("提交 %s" % name, st == 201 and (j or {}).get("name") == name, (st, j))
            ids[name] = (j or {}).get("id")
        chk("三个 id 互不相同", len(set(ids.values())) == 3, ids)

        # ── 领取必须按优先级
        st, c1, _ = call(base, "POST", "/api/jobs/claim")
        chk("领取拿到最高优先级", st == 200 and (c1 or {}).get("id") == ids["high"], (st, c1))
        chk("领取即置 running 且 attempts=1",
            (c1 or {}).get("status") == "running" and (c1 or {}).get("attempts") == 1, c1)

        st, f1, _ = call(base, "POST", "/api/jobs/%s/finish" % ids["high"], {"ok": True})
        chk("完成后是 succeeded", st == 200 and (f1 or {}).get("status") == "succeeded", (st, f1))

        st, c2, _ = call(base, "POST", "/api/jobs/claim")
        chk("第二次领取拿到 mid", st == 200 and (c2 or {}).get("id") == ids["mid"], (st, c2))

        st, f2, _ = call(base, "POST", "/api/jobs/%s/finish" % ids["mid"], {"ok": False, "error": "boom"})
        chk("失败后进入 retrying", st == 200 and (f2 or {}).get("status") == "retrying", (st, f2))
        chk("失败记录到了错误信息", "boom" in str((f2 or {}).get("last_error") or ""), f2)
        avail = (f2 or {}).get("available_at")
        chk("退避后的可用时刻在未来", isinstance(avail, int) and avail > 0, avail)

        st, c3, _ = call(base, "POST", "/api/jobs/claim")
        chk("未到期的 mid 不会被领走", st == 200 and (c3 or {}).get("id") == ids["low"], (st, c3))

        st, f3, _ = call(base, "POST", "/api/jobs/%s/finish" % ids["low"], {"ok": True})
        chk("low 完成", st == 200 and (f3 or {}).get("status") == "succeeded", (st, f3))

        st, c4, _ = call(base, "POST", "/api/jobs/claim")
        chk("空队列时返回 no_job_available，前端据此提示而不是报红",
            st == 404 and (c4 or {}).get("error", {}).get("code") == "no_job_available", (st, c4))

        # ── 统计要和实际对上
        st, s1, _ = call(base, "GET", "/api/stats")
        chk("统计 total=3", st == 200 and (s1 or {}).get("total") == 3, (st, s1))
        by = (s1 or {}).get("by_status") or (s1 or {}).get("statuses") or {}
        chk("统计里 succeeded=2 / retrying=1",
            by.get("succeeded") == 2 and by.get("retrying") == 1, by)

        # ── 单条含尝试记录
        st, one, _ = call(base, "GET", "/api/jobs/%s" % ids["mid"])
        logs = (one or {}).get("attempts_log") or (one or {}).get("attempt_log") or []
        chk("单条带尝试记录且有一次失败",
            st == 200 and isinstance(logs, list) and len(logs) == 1 and logs[0].get("ok") in (0, False),
            (st, one if not logs else logs))

        # ── 人工重试 → 变回 pending 可领
        st, r1, _ = call(base, "POST", "/api/jobs/%s/retry" % ids["mid"])
        chk("人工重试把它放回 pending 且预算清零",
            st == 200 and (r1 or {}).get("status") == "pending" and (r1 or {}).get("attempts") == 0,
            (st, r1))
        st, c5, _ = call(base, "POST", "/api/jobs/claim")
        chk("重试后能再次领到", st == 200 and (c5 or {}).get("id") == ids["mid"], (st, c5))
        chk("清零后再领是 attempts=1（新预算）", (c5 or {}).get("attempts") == 1, c5)

        # ── 死信：max_attempts=1 的任务失败一次就进 dead
        st, d1, _ = call(base, "POST", "/api/jobs", {"name": "doomed", "max_attempts": 1})
        did = (d1 or {}).get("id")
        st, _, _ = call(base, "POST", "/api/jobs/claim")
        st, fd, _ = call(base, "POST", "/api/jobs/%s/finish" % did, {"ok": False, "error": "nope"})
        chk("用尽次数的任务进死信", st == 200 and (fd or {}).get("status") == "dead", (st, fd))

        # ── 死信不能被领取
        st, c6, _ = call(base, "POST", "/api/jobs/claim")
        chk("死信不会被领走（队列空则明确回 no_job_available）",
            (st == 404 and (c6 or {}).get("error", {}).get("code") == "no_job_available")
            or (st == 200 and (c6 or {}).get("id") != did), (st, c6))

        # ── 错误契约
        st, e422, _ = call(base, "POST", "/api/jobs", {"name": "   "})
        chk("空 name → 422 + 错误信封",
            st == 422 and isinstance(e422, dict) and "error" in e422, (st, e422))
        st, e400, _ = call(base, "POST", "/api/jobs", raw=b"{not json")
        chk("坏 JSON → 400", st == 400 and isinstance(e400, dict) and "error" in e400, (st, e400))
        st, e404, _ = call(base, "GET", "/api/jobs/999999")
        chk("不存在的 id → 404", st == 404 and isinstance(e404, dict), (st, e404))
        st, e405, _ = call(base, "GET", "/api/jobs/claim")
        chk("对 claim 用 GET → 405", st == 405, st)
        st, e409, _ = call(base, "POST", "/api/jobs/%s/finish" % ids["low"], {"ok": True})
        chk("已完成的任务再 finish → 409", st == 409, (st, e409))

        # ── 筛选与删除
        st, lst, _ = call(base, "GET", "/api/jobs?status=succeeded&limit=10")
        chk("按状态筛选只返回成功的",
            st == 200 and (lst or {}).get("count") == len((lst or {}).get("jobs") or [])
            and all(j.get("status") == "succeeded" for j in (lst or {}).get("jobs") or []), (st, lst))

        st, _, _ = call(base, "DELETE", "/api/jobs/%s" % ids["low"])
        chk("删除成功", st == 200, st)
        st, _, _ = call(base, "GET", "/api/jobs/%s" % ids["low"])
        chk("删除后 404", st == 404, st)

        # ── 静态资源（路径以 HTML 里写的为准）
        st, _, ct = call(base, "GET", "/")
        chk("首页是 HTML", st == 200 and "text/html" in ct, (st, ct))
        for asset in ("/app.js", "/style.css"):
            st, _, ct = call(base, "GET", asset)
            chk("静态资源 %s" % asset, st == 200, (st, ct))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.communicate(timeout=5)
        if m:
            s = socket.socket()
            s.settimeout(1)
            try:
                s.connect((m.group(1), int(m.group(2))))
                print("FAIL 停服后端口仍开着")
                bad.append("端口残留")
            except OSError:
                print("PASS 停服后端口已释放")
            finally:
                s.close()

    print("\n结果：通过 %d，失败 %d %s" % (ok_n, len(bad), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
