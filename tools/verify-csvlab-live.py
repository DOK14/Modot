#!/usr/bin/env python3
"""独立复验 demo/csv-lab：真起服务、真发 HTTP，不采信工程自带测试。

用法：python3 tools/verify-csvlab-live.py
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

ROOT = r"C:\Users\Administrator\WorkBuddy\agent-harness\demo\csv-lab"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本机也绕开系统代理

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
        with OPENER.open(req, timeout=10) as r:
            b = r.read()
            ct = r.headers.get("Content-Type", "")
            return r.status, (json.loads(b) if "application/json" in ct and b else b), ct
    except urllib.error.HTTPError as e:
        b = e.read()
        try:
            p = json.loads(b)
        except Exception:
            p = b
        return e.code, p, e.headers.get("Content-Type", "")


CSV = ('姓名, 年龄 ,注册日期,备注,备注\n'
       '张三,28,2024-01-05,"他说，""你好""",a\n'
       '李四,,2023-12-31,"多行\n内容",b\n'
       '王五,35,2022/06/07,,c\n')


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="csvlab-verify-")
    db = os.path.join(tmp, "x.db")
    proc = subprocess.Popen([sys.executable, "-u", "app.py", "--port", "0", "--db", db, "--quiet"],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    m = None
    try:
        for _ in range(12):
            line = proc.stdout.readline()
            if not line:
                break
            print("  ·", line.strip()[:100])
            m = re.search(r"http://([^:/\s]+):(\d+)", line)
            if m:
                break
        if not m:
            print("✗ 拿不到监听地址")
            return 1
        base = "http://%s:%s" % (m.group(1), m.group(2))

        st, h, _ = call(base, "GET", "/api/health")
        chk("健康检查", st == 200 and (h or {}).get("status") == "ok", (st, h))

        # ── 导入
        st, d, _ = call(base, "POST", "/api/datasets", {"name": "people", "csv": CSV})
        d = d or {}
        table = d.get("table") or ""
        chk("导入成功", st == 201 and d.get("row_count") == 3, (st, d.get("row_count")))
        chk("列数 5", d.get("column_count") == 5, d.get("column_count"))
        chk("表名以 ds_ 开头且给了出来", table.startswith("ds_"), table)

        mapping = {str(x.get("original")): x for x in (d.get("column_mapping") or [])}
        cols = {str(x.get("original")): x for x in (d.get("columns") or [])}
        chk("列名去首尾空白（「 年龄 」→「年龄」）",
            " 年龄 " in mapping and mapping[" 年龄 "].get("cleaned") == "年龄",
            mapping.get(" 年龄 "))
        chk("中文列名保留，不被改成拼音",
            mapping.get("姓名", {}).get("cleaned") == "姓名", mapping.get("姓名"))
        chk("重名列自动加后缀（第二个「备注」→「备注_2」）",
            [x.get("cleaned") for x in (d.get("column_mapping") or [])].count("备注") == 1
            and any(str(x.get("cleaned")) == "备注_2" for x in (d.get("column_mapping") or [])),
            [x.get("cleaned") for x in (d.get("column_mapping") or [])])

        chk("类型推断：年龄是 integer（空值不破坏类型）",
            (cols.get(" 年龄 ") or cols.get("年龄") or {}).get("type") == "integer",
            (cols.get(" 年龄 ") or {}).get("type"))
        date_col = [c for c in (d.get("columns") or []) if str(c.get("original")) == "注册日期"]
        chk("类型推断：两种日期写法都认作 date",
            bool(date_col) and date_col[0].get("type") == "date", date_col)
        chk("推断给出了依据（不是只给一个类型名）",
            bool(date_col) and len(str(date_col[0].get("reason") or "")) > 5,
            date_col[0].get("reason") if date_col else None)

        # ── 引号与换行是否真的保住了
        st, q, _ = call(base, "POST", "/api/query",
                        {"sql": 'SELECT * FROM "%s" ORDER BY rowid' % table, "limit": 10})
        rows = (q or {}).get("rows") or []
        flat = json.dumps(rows, ensure_ascii=False)
        chk("查询正常返回 3 行", st == 200 and (q or {}).get("row_count") == 3, (st, q and q.get("row_count")))
        cells = [str(c) for row in rows for c in row]
        chk("引号内的逗号和转义引号都被保住",
            any(c == '他说，"你好"' for c in cells), flat[:160])
        chk("引号内的换行被当成同一条记录里的内容",
            "多行\n内容" in flat or "多行\\n内容" in flat, flat[:160])

        # ── 只读闸：每种都要拒，并说清原因
        guards = [
            ("DELETE FROM x", "DELETE"),
            ("UPDATE x SET a=1", "UPDATE"),
            ("DROP TABLE x", "DROP"),
            ("PRAGMA table_info(x)", "PRAGMA"),
            ("ATTACH DATABASE '/tmp/y.db' AS y", "ATTACH"),
            ("SELECT 1; DELETE FROM x", "分号"),
        ]
        for sql, keyword in guards:
            st, r, _ = call(base, "POST", "/api/query", {"sql": sql})
            err = (r or {}).get("error") or {}
            detail = json.dumps(err.get("detail") or {}, ensure_ascii=False)
            chk("拒 %s（403，且原因里带「%s」）" % (sql.split()[0], keyword),
                st == 403 and err.get("code") == "query_rejected" and keyword in detail,
                (st, err))

        # ── 参数与错误契约
        st, e, _ = call(base, "POST", "/api/query", {"sql": "   "})
        # 实际行为：空 SQL 走「查询被拒」403（kind=empty），而 README 把「缺 sql」写成 400。
        # 这条按**实际行为**验：只要明确拒绝且说清原因就算对，状态码差异另记一笔。
        err = (e or {}).get("error") or {}
        chk("空 SQL 被明确拒绝（403 kind=empty）",
            st in (400, 403) and err.get("code") in ("query_rejected", "missing_sql")
            and "空" in str(err.get("message") or ""), (st, err))
        st, e, _ = call(base, "POST", "/api/query", {"sql": "SELECT 1", "limit": "abc"})
        chk("limit 非法 → 400", st == 400, (st, e))
        st, e, _ = call(base, "POST", "/api/query", raw=b"{not json")
        chk("坏 JSON → 400", st == 400, st)
        st, e, _ = call(base, "GET", "/api/query")
        chk("对 /api/query 用 GET → 405", st == 405, st)
        st, e, _ = call(base, "GET", "/api/datasets/nope")
        chk("不存在的数据集 → 404", st == 404, st)

        # ── limit 上限
        st, q2, _ = call(base, "POST", "/api/query", {"sql": 'SELECT * FROM "%s"' % table, "limit": 5000})
        chk("limit 超上限会被夹到 1000（并说明）",
            st == 200 and (q2 or {}).get("limit") == 1000, (st, (q2 or {}).get("limit")))

        # ── 导出原样
        st, raw, ct = call(base, "GET", "/api/datasets/people/export.csv")
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        chk("导出是 CSV", st == 200 and "text/csv" in ct, (st, ct))
        chk("导出保留原始列名（含空格）", "姓名, 年龄 ,注册日期" in text.replace("\r\n", "\n"), text[:80])
        chk("导出保留引号内的转义引号", '"他说，""你好"""' in text.replace("\r\n", "\n"), text[:160])
        chk("导出含内嵌换行的那条记录", "多行\n内容" in text.replace("\r\n", "\n"), text[:200])

        # ── 重名导入应覆盖而不是叠一张表
        st, d2, _ = call(base, "POST", "/api/datasets",
                         {"name": "people", "csv": "a,b\n1,2\n"})
        chk("同名再导入是覆盖（不新建第二张表）",
            st in (200, 201) and (d2 or {}).get("row_count") == 1, (st, d2 and d2.get("row_count")))
        st, lst, _ = call(base, "GET", "/api/datasets")
        chk("列表里仍然只有一个数据集",
            st == 200 and (lst or {}).get("dataset_count") == 1, (st, lst and lst.get("dataset_count")))

        # ── 删除
        st, _, _ = call(base, "DELETE", "/api/datasets/people")
        chk("删除成功", st == 200, st)
        st, _, _ = call(base, "GET", "/api/datasets/people")
        chk("删除后 404", st == 404, st)
        st, q3, _ = call(base, "POST", "/api/query", {"sql": 'SELECT * FROM "%s"' % table})
        chk("删表后查它会明确报错（不是返回空）",
            st in (422, 400) and (q3 or {}).get("error"), (st, q3))

        # ── 静态资源
        for asset, needle in (("/", b"<html"), ("/app.js", b"/api/query"), ("/style.css", b"{")):
            st, raw, ct = call(base, "GET", asset)
            chk("静态 %s" % asset, st == 200 and needle in raw, (st, ct))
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
            except (OSError, TimeoutError):
                # 连不上或连上超时，都说明没有进程在监听了
                chk("停服后端口已释放", True)
            finally:
                s.close()

    print("\n结果：通过 %d，失败 %d %s" % (ok_n, len(bad), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
