#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_fake_mcp.py —— 一个最小的 stdio MCP 服务器（只为探针存在）

它做的事：
  · 正常应答 initialize / tools/list / tools/call / resources/list /
    resources/read / prompts/list
  · **主动推两条通知**：
      initialize 之后推一条 `notifications/message`（"有日志给你"）
      第二次 tools/list 之后推一条 `notifications/tools/list_changed`
        （"工具列表变了" —— 真实 server 装完新插件时就这么干）

为什么需要它：推送这条通道以前被 `request()` 直接丢掉，注释还写着"不该出现"。
那种"读代码觉得没问题"的地方，只有真起一个会推消息的 server 才验得出来。
"""
from __future__ import annotations

import json
import sys

PROTO = "2025-06-18"
_tools_listed = 0


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def note(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})


def main():
    global _tools_listed
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid = msg.get("id")
        method = str(msg.get("method") or "")

        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": PROTO,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "fake", "version": "0.1"}}})
            # ★ 握手刚完就推一条：真实 server 常常在这时候报"我起来了"
            note("notifications/message",
                 {"level": "info", "data": "fake server 起来了"})
            continue

        if method == "notifications/initialized":
            continue                      # 通知没有 id，也不回

        if method == "tools/list":
            _tools_listed += 1
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [
                {"name": "echo", "description": "把话原样返回",
                 "inputSchema": {"type": "object",
                                 "properties": {"text": {"type": "string"}}}},
                {"name": "boom", "description": "永远失败",
                 "inputSchema": {"type": "object", "properties": {}}},
            ]}})
            if _tools_listed >= 2:
                note("notifications/tools/list_changed", {})
            continue

        if method == "tools/call":
            name = str((msg.get("params") or {}).get("name") or "")
            if name == "boom":
                send({"jsonrpc": "2.0", "id": mid,
                      "result": {"isError": True,
                                 "content": [{"type": "text", "text": "坏了"}]}})
            else:
                arg = (msg.get("params") or {}).get("arguments") or {}
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text",
                                 "text": "echo:" + str(arg.get("text") or "")}]}})
            continue

        if method == "resources/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"resources": [
                {"uri": "mem://a", "name": "A 号记忆", "mimeType": "text/plain"}]}})
            continue

        if method == "resources/read":
            uri = str((msg.get("params") or {}).get("uri") or "")
            send({"jsonrpc": "2.0", "id": mid, "result": {"contents": [
                {"uri": uri, "mimeType": "text/plain",
                 "text": "RES-BODY:" + uri}]}})
            continue

        if method == "prompts/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"prompts": [
                {"name": "p1", "description": "给人选的模板"}]}})
            continue

        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": "没有这个方法：" + method}})


if __name__ == "__main__":
    main()
