#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一个最小的 MCP server —— **只用来验证客户端能不能接上第三方**。

为什么要有它
    `loop/mcp.py` 有 750 行（stdio + HTTP + 三层审批 + 输出预算 + 断线处理），
    但一条 `mcpServers` 都没真配过。这种情况下"支持 MCP"只是一句自评。
    这个文件的作用就是**当那个第三方**：它不依赖任何 SDK，只用标准输入输出
    讲 JSON-RPC，所以它验证的是"我们能不能按规范说话"，不是"能不能用某个库"。

它有一个工具：`add(a, b)` —— 故意做到最傻，因为验的是接线，不是功能。

四种模式（用环境变量 `DEMO_MCP_MODE` 切，用来验四条硬要求）
    ok    正常。list 能列、call 能算                → 验「能连上」
    hang  `tools/call` 永不回应                     → 验「超时能不能退出来」
    die   `tools/call` 直接退出（退出码 3）         → 验「断线能不能认出来」
    junk  回一段不是 JSON 的东西                    → 验「脏响应会不会把客户端卡死」

传输格式：**一行一个 JSON**（MCP 的 stdio 传输规范）。不是 LSP 那种
`Content-Length` 头 —— 这两种格式差得远，搞错了会表现成"连上但一句话都说不上"。
"""

import json
import os
import sys
import time

MODE = os.environ.get("DEMO_MCP_MODE", "ok").strip() or "ok"
PROTO = "2025-06-18"

TOOLS = [{
    "name": "add",
    "description": "把两个数加起来。",
    "inputSchema": {
        "type": "object",
        "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        "required": ["a", "b"],
    },
}]


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg):
    mid = msg.get("id")
    method = str(msg.get("method") or "")

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTO,
            # ★ 只声明 tools。声明了 resources 却没实现，客户端会去调，
            #   然后失败在一个和"没声明"完全不同的地方 —— 那种坑不该由示例制造。
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "demo-mcp", "version": "0.1"},
        }})
        return

    if method.startswith("notifications/"):
        return                      # 通知没有 id，规范上不回

    if method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        if MODE == "hang":
            # 永不回应。客户端必须靠超时自己退出来 —— 如果它退不出来，
            # 整个任务会挂死在这里，而界面上看不出在等什么。
            time.sleep(300)
            return
        if MODE == "die":
            sys.stderr.write("demo-mcp: 按 die 模式退出\n")
            sys.stderr.flush()
            sys.exit(3)

        params = msg.get("params") or {}
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if name != "add":
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": "没有工具 %s" % name}})
            return
        try:
            s = float(args["a"]) + float(args["b"])
            # 整数就按整数回，免得 `1+2=3.0` 这种让人以为算错了
            txt = str(int(s)) if s == int(s) else str(s)
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": txt}], "isError": False}})
        except Exception as e:
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "参数不对：%s" % e}],
                "isError": True}})
        return

    if mid is not None:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "不认识的方法 %s" % method}})


def main():
    sys.stderr.write("demo-mcp 起来了（mode=%s）\n" % MODE)
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if MODE == "junk":
            # 回一段不是 JSON 的东西。客户端应当把它当成"这条读不懂"，
            # 而不是把整个连接判死或者崩掉。
            sys.stdout.write("这不是 JSON，是一句话\n")
            sys.stdout.flush()
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        handle(msg)


if __name__ == "__main__":
    main()
