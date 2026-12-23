#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified ACP (Agent Client Protocol) thin stdio transport & IR translator.

任何支持标准 ACP（JSON-RPC 2.0 over newline-delimited stdio）的官方 CLI
（如 Google Antigravity `agy acp`、Gemini CLI、未来的 Claude Code / Codex ACP 适配）
均可通过本模块的 `AcpStdioClient`、`acp_list_sessions` 与 `translate_acp_notification`
复用同一套握手、会话列举与 6 原语 IR 映射逻辑，避免为每家引擎重复手写 JSON-RPC 框架。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from typing import Any, Callable
from urllib.parse import unquote

IS_WINDOWS = sys.platform == "win32"
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


def normalize_acp_cwd(raw_cwd: Any) -> str:
    """规范化 ACP 返回的 cwd（兼容 Windows `/C:/...` 或 `%3A` URI 形态）。"""
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return ""
    text = raw_cwd
    if IS_WINDOWS and re.match(r"^/[A-Za-z](?:%3[Aa]|:)/", text):
        text = unquote(text[1:])
    if "\0" in text:
        return ""
    return text


def _norm_dir_key(path_str: str) -> str:
    p = str(path_str or "").strip().rstrip("\\/")
    return p.lower() if IS_WINDOWS else p


def translate_acp_notification(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """将标准 ACP `session/update` 通知映射为 Modot 6 种通用事件原语（IR）。"""
    if not isinstance(msg, dict) or msg.get("method") != "session/update":
        return []
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    update = params.get("update") if isinstance(params.get("update"), dict) else params
    kind = str(update.get("sessionUpdate") or update.get("type") or "").strip().lower()
    events: list[dict[str, Any]] = []

    if kind in {"agent_thought_chunk", "thought", "reasoning"}:
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else (update.get("text") or "")
        if text:
            ev_t: dict[str, Any] = {"kind": "thought", "text": str(text)}
            if kind == "agent_thought_chunk":
                ev_t["delta"] = True
            events.append(ev_t)
    elif kind in {"agent_message_chunk", "message", "text"}:
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else (update.get("text") or "")
        if text:
            events.append({"kind": "message", "text": str(text), "delta": True})
    elif kind in {"tool_call", "tool_call_update"}:
        tid = str(update.get("toolCallId") or update.get("id") or "")
        title = str(update.get("title") or update.get("name") or "工具调用")
        raw_status = str(update.get("status") or ("running" if kind == "tool_call" else "done")).lower()
        status = "done" if raw_status in {"completed", "done", "success"} else (
            "failed" if raw_status in {"failed", "error", "cancelled"} else "running"
        )
        detail = ""
        if isinstance(update.get("rawOutput"), str):
            detail = update["rawOutput"][:240]
        events.append({
            "kind": "step",
            "id": tid,
            "toolKind": str(update.get("kind") or "tool"),
            "title": title,
            "status": status,
            "detail": detail,
        })
    elif kind in {"usage", "usage_update"}:
        events.append({
            "kind": "usage",
            "inputTokens": int(update.get("inputTokens") or 0),
            "outputTokens": int(update.get("outputTokens") or 0),
            "cachedInputTokens": int(update.get("cachedInputTokens") or 0),
            "reasoningTokens": int(update.get("reasoningTokens") or 0),
        })
    return events


class AcpStdioClient:
    """轻量可复用的 ACP stdio JSON-RPC 2.0 客户端。"""

    def __init__(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        kill_fn: Callable[[subprocess.Popen], None] | None = None,
        client_name: str = "modot-cli-bridge",
    ) -> None:
        self._argv = list(argv)
        self._env = env
        self._kill_fn = kill_fn
        self._client_name = client_name
        self._proc: subprocess.Popen | None = None
        self._next_id = 0

    def start(self) -> None:
        if self._proc is not None:
            return
        self._proc = subprocess.Popen(
            self._argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self._env,
            start_new_session=(not IS_WINDOWS),
            creationflags=_CREATE_NO_WINDOW,
        )

    def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_notification: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        if self._proc is None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._next_id += 1
        req_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        for raw in self._proc.stdout:
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == req_id:
                return msg
            if on_notification is not None and "method" in msg:
                on_notification(msg)
        return None

    def initialize(self) -> dict[str, Any] | None:
        return self.rpc(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": self._client_name, "title": "Modot", "version": "1"},
            },
        )

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if self._kill_fn is not None:
                self._kill_fn(proc)
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def __enter__(self) -> "AcpStdioClient":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def acp_list_sessions(
    argv: list[str],
    *,
    engine_id: str,
    source_tag: str = "acp",
    cwd: str = "",
    limit: int = 40,
    timeout: float = 4.5,
    env: dict[str, str] | None = None,
    kill_fn: Callable[[subprocess.Popen], None] | None = None,
) -> list[dict[str, Any]] | None:
    """通过标准 ACP `initialize` + `session/list` 在超时保护内列举本机会话。"""
    if not argv:
        return None
    client = AcpStdioClient(argv, env=env, kill_fn=kill_fn)
    result_box: list[list[dict[str, Any]] | None] = [None]

    def _worker() -> None:
        try:
            init = client.initialize()
            if not isinstance(init, dict) or not isinstance(init.get("result"), dict):
                return
            caps = (init["result"].get("agentCapabilities") or {}).get("sessionCapabilities") or {}
            if "list" not in caps:
                return
            listed = client.rpc("session/list", {})
            if not isinstance(listed, dict) or not isinstance(listed.get("result"), dict):
                return
            rows: list[dict[str, Any]] = []
            for sess in listed["result"].get("sessions") or []:
                if not isinstance(sess, dict):
                    continue
                sid = str(sess.get("sessionId") or sess.get("id") or "").strip()
                if not sid:
                    continue
                row_cwd = normalize_acp_cwd(sess.get("cwd"))
                if cwd and row_cwd and _norm_dir_key(row_cwd) != _norm_dir_key(cwd):
                    continue
                rows.append({
                    "id": sid,
                    "engine": engine_id,
                    "title": str(sess.get("title") or "未命名聊天")[:120],
                    "cwd": row_cwd,
                    "updatedAt": sess.get("updatedAt") or "",
                    "source": source_tag,
                })
                if len(rows) >= limit:
                    break
            result_box[0] = rows
        except Exception:
            return

    try:
        client.start()
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=timeout)
        return result_box[0]
    except Exception:
        return None
    finally:
        client.close()
