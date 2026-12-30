#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tencent WorkBuddy / CodeBuddy CLI 薄适配器。"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from .acp_base import AcpEngineAdapter, AcpEngineSpec, EngineCapabilities
from .common import (
    CRASH_EXIT_CODES, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _PROBE_CACHE, _PROBE_CACHE_LOCK,
    _ce_attr, _classify_tool_kind, _human_tool_title, _norm_dir,
    _wrap_windows_argv, failure_rule, ir_attention, ir_message, ir_session,
    ir_step, ir_thought, ir_usage,
)

_WB_AUTH_LOCK = threading.Lock()
_WB_LAST_AUTH_FAILURE: dict[str, Any] = {}
_WB_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WB_LOG_TS_RE = re.compile(r"^\[(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?\]")
_WB_AUTH_401_RE = re.compile(
    r"(?:^|\b)401\b.*(?:unauthorized|authentication\s+required|authentication\s+failed)|please\s+use\s+/login",
    re.I,
)

WORKBUDDY_AUTH_EXPIRED_MESSAGE = (
    "WorkBuddy / CodeBuddy CLI 登录态已过期或失效（HTTP 401）。"
    "由于 CodeBuddy CLI 在会话失效时可能保留旧凭证而不自动提示登录，"
    "请在 Modot 左下角或「设置 → 外部 CLI 与 MCP」点击 WorkBuddy 的「登录」，"
    "在弹出的终端中先输入 `/logout` 再输入 `/login` 重新授权，完成后重试。"
)


def _workbuddy_auth_file_path() -> Path:
    """定位 CodeBuddy CLI 官方会话文件路径（仅用于存在性与 mtime 检查，绝不读取文件内容或 Token）。"""
    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share"))
    return base / "CodeBuddyExtension" / "Data" / "Public" / "auth" / "Tencent-Cloud.coding-copilot.info"


def _workbuddy_auth_mtime(auth_path: Path | None = None) -> float:
    p = auth_path or _workbuddy_auth_file_path()
    try:
        return float(p.stat().st_mtime) if p.is_file() else 0.0
    except OSError:
        return 0.0


def _has_workbuddy_env_auth() -> bool:
    return bool(
        (os.environ.get("CODEBUDDY_API_KEY") or "").strip()
        or (os.environ.get("CODEBUDDY_AUTH_TOKEN") or "").strip()
    )


def _invalidate_workbuddy_probe_cache() -> None:
    with _PROBE_CACHE_LOCK:
        for k in [key for key in _PROBE_CACHE if key == "workbuddy" or key.startswith("workbuddy:")]:
            _PROBE_CACHE.pop(k, None)


def record_workbuddy_auth_failure(detail: str = "") -> None:
    """记录运行期观测到的 WorkBuddy 401 鉴权失效（绑定当前会话文件 mtime，重新 /login 后自动失效）。"""
    cur_mtime = _workbuddy_auth_mtime()
    with _WB_AUTH_LOCK:
        _WB_LAST_AUTH_FAILURE.clear()
        _WB_LAST_AUTH_FAILURE.update(
            auth_mtime=cur_mtime,
            ts=time.time(),
            detail=str(detail or "").strip()[:240],
        )
    _invalidate_workbuddy_probe_cache()


def clear_workbuddy_auth_failure() -> None:
    """在 WorkBuddy 成功完成一轮响应或触发官方登录流程后清理运行期 401 标记。"""
    changed = False
    with _WB_AUTH_LOCK:
        if _WB_LAST_AUTH_FAILURE:
            _WB_LAST_AUTH_FAILURE.clear()
            changed = True
    if changed:
        _invalidate_workbuddy_probe_cache()


def _parse_cb_log_timestamp(line: str) -> float | None:
    m = _WB_LOG_TS_RE.match(line)
    if not m:
        return None
    try:
        base_ts = datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S").timestamp()
    except ValueError:
        return None
    frac = m.group(2)
    if frac:
        base_ts += int(frac.ljust(6, "0")[:6]) / 1_000_000.0
    return base_ts


def _latest_codebuddy_log_shows_auth_expired(
    auth_mtime: float,
    *,
    logs_root: Path | None = None,
) -> bool:
    """只读检查 ~/.codebuddy/logs 最近日志尾部：判断在当前本地凭证写入之后是否持续触发 401 失效。"""
    root = logs_root or (Path.home() / ".codebuddy" / "logs")
    if not root.is_dir():
        return False
    try:
        date_dirs = sorted(
            (d for d in root.iterdir() if d.is_dir() and _WB_DATE_DIR_RE.match(d.name)),
            key=lambda p: p.name,
            reverse=True,
        )[:2]
    except OSError:
        return False

    candidates: list[tuple[float, Path]] = []
    cutoff = float(auth_mtime) + 1.0
    for ddir in date_dirs:
        try:
            for f in ddir.iterdir():
                if not f.is_file() or f.suffix.lower() != ".log":
                    continue
                try:
                    st_m = float(f.stat().st_mtime)
                except OSError:
                    continue
                if st_m > cutoff:
                    candidates.append((st_m, f))
        except OSError:
            continue
    if not candidates:
        return False
    candidates.sort(key=lambda pair: pair[0], reverse=True)

    latest_ts = 0.0
    latest_kind = ""
    for _, log_path in candidates[:3]:
        try:
            size = log_path.stat().st_size
            with log_path.open("rb") as fh:
                if size > 65536:
                    fh.seek(size - 65536)
                chunk = fh.read().decode("utf-8", errors="ignore")
        except OSError:
            continue
        for line in chunk.splitlines():
            ts = _parse_cb_log_timestamp(line)
            if ts is None or ts <= cutoff:
                continue
            is_ok = (
                "[AuthRefresh] succeeded" in line
                or ('"event_name":"agent.turn.completed"' in line and '"result":"success"' in line)
                or ('"event_name":"agent.model_call.completed"' in line and '"result":"success"' in line)
            )
            if is_ok:
                if ts >= latest_ts:
                    latest_ts = ts
                    latest_kind = "ok"
                continue
            is_expired = (
                "401 Authentication required" in line
                or "Failed to refresh token (session site mismatch)" in line
                or '"error_subcategory":"auth_expired"' in line
                or "Error response: status=401" in line
                or "[AuthInterceptor] business API 401" in line
            )
            if is_expired and ts >= latest_ts:
                latest_ts = ts
                latest_kind = "expired"
    return latest_kind == "expired"


def is_workbuddy_auth_error_text(text: str, errors_info: Any = None) -> bool:
    if isinstance(errors_info, list):
        for item in errors_info:
            if not isinstance(item, dict):
                continue
            status = item.get("status") or item.get("code")
            category = str(item.get("category") or "").strip().lower()
            details = str(item.get("details") or item.get("message") or "")
            if status in (401, "401") or (category == "auth" and ("401" in details or "/login" in details.lower())):
                return True
    s = str(text or "").strip()
    if not s:
        return False
    low = s.lower()
    if low in {"401 unauthorized", "http 401", "401"}:
        return True
    return bool(_WB_AUTH_401_RE.search(s))


def format_workbuddy_error(raw_text: str, errors_info: Any = None) -> tuple[str, bool]:
    if is_workbuddy_auth_error_text(raw_text, errors_info):
        return WORKBUDDY_AUTH_EXPIRED_MESSAGE, True
    cleaned = str(raw_text or "").strip()
    return (cleaned or "WorkBuddy 执行失败"), False

class WorkBuddyAdapter(AcpEngineAdapter):
    """Tencent WorkBuddy 官方底层 CLI（基于统一 ACP-First 适配器 + stream-json 兼容回退）。"""

    engine_id = "workbuddy"
    ALIASES: tuple[str, ...] = ("codebuddy", "cbc")
    ACP_SPEC: AcpEngineSpec = AcpEngineSpec(
        acp_args=("--acp", "--permission-mode", "default"),
        list_sessions_source_tag="workbuddy_acp",
        step_title_prefix="WorkBuddy · ",
        model_selection_mode="session_set_model",
        auth_probe_mode="local_state",
        mcp_injection_mode="temp_mcp_config",
        mcp_temp_file_prefix="modot-wb-acp-mcp-",
        mcp_allowed_tools_arg="mcp__modot__*",
        add_dir_flag="--add-dir",
        add_worktree_common_git_dir=False,
        supports_warm_pool=True,
        supports_approval_turn=True,
        supports_session_list=False,
        legacy_fallback_supported=True,
    )
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="acp",
        supports_acp=True,
        acp_fallback_to_legacy=True,
        supports_acp_approval_turn=True,
        acp_turn_permission_modes=("ask",),
        warm_pool_kind="stream_json",
        warm_pool_env_prefix="MODOT_WORKBUDDY_WARM",
        warm_pool_mcp_fingerprint=True,
        warm_pool_refresh_mcp_token=False,
        supports_quota_probe=False,
        supports_account_switch=True,
        prompt_delivery_style="acp",
        terminal_event_style="stream_json_result",
        check_auth_error_on_stream_line=True,
        has_session_mcp_overlay=False,
        supports_permission_mode_sync=True,
        refresh_auth_on_cache_hit=True,
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 2, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "workbuddy_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+(?:workbuddy|codebuddy)\s+(?:cli\s+)?version\b",
            r"\bunknown\s+option\s+['\"`]?(?:--include-partial-messages|--strict-mcp-config)['\"`]?",
            r"\bcodebuddy\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="WorkBuddy / CodeBuddy CLI 版本过低，请升级到最新官方版本",
        ),
        failure_rule(
            "workbuddy_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"(?:^|\b)401\b.{0,48}(?:unauthorized|authentication\s+required|authentication\s+failed)",
            r"\bplease\s+use\s+/login\b",
            r"\bsession\s+site\s+mismatch\b",
            r"\b12153\b.*refresh\s+token",
            r"\brefresh\s+token\s+revoked\b",
            r"\berror_subcategory[\"']?\s*[:=]\s*[\"']?auth_expired\b",
            r"登录态已过期或失效|/logout.{0,24}/login",
            reason=WORKBUDDY_AUTH_EXPIRED_MESSAGE,
        ),
        failure_rule(
            "workbuddy_quota_exhausted",
            FailureCategory.QUOTA,
            r"\binsufficient_quota\b|\bquota\s+exceeded\b",
            r"套餐额度已用尽|额度已耗尽|\bbilling\b",
            reason="WorkBuddy / CodeBuddy 账户额度已用尽",
        ),
        failure_rule(
            "workbuddy_crash",
            FailureCategory.CRASH,
            r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="WorkBuddy / CodeBuddy CLI 进程异常崩溃",
        ),
        failure_rule(
            "workbuddy_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\btoo\s+many\s+requests\b|\brate\s+limit\b|请求过于频繁",
            reason="WorkBuddy 上游触发速率限制（429）",
        ),
        failure_rule(
            "workbuddy_transient",
            FailureCategory.TRANSIENT,
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\bservice\s+unavailable\b|\bbad\s+gateway\b",
            r"\beconnreset\b|\bsocket\s+hang\s+up\b|\bunexpected\s+eof\b",
            reason="WorkBuddy 上游服务或网络连接瞬态波动",
        ),
    )

    def _extra_failure_fragments(
        self,
        *,
        exit_code: int | None,
        stdout: str,
        stderr: str,
        events: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    ) -> list[str]:
        """兼容未先经 parse_line 解析、直接传入 WorkBuddy 零输出 401 assistant 帧的场景。"""
        out: list[str] = []
        if not stdout:
            return out
        for raw in str(stdout).splitlines():
            s = raw.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if not isinstance(obj, dict) or str(obj.get("type") or "").lower() != "assistant":
                continue
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            if int(usage.get("output_tokens") or 0) == 0 and msg.get("stop_reason") is None:
                for blk in (msg.get("content") or ()):
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "text":
                        txt = str(blk.get("text") or "").strip()
                        if is_workbuddy_auth_error_text(txt):
                            out.append(txt)
        return out

    def __init__(self) -> None:
        self._streamed_thinking = False
        self._streamed_text = False
        self._current_message_id = ""

    def build_command(
        self,
        exe_path: str,
        *,
        prompt: str,
        cwd: str,
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        resume_session_id: str = "",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
        temp_files: list[Path] | None = None,
        cleanup_hooks: list[Callable[[], None]] | None = None,
        extra_read_dirs: list[str] | None = None,
    ) -> tuple[list[str], str | None]:
        self._streamed_thinking = False
        self._streamed_text = False
        self._current_message_id = ""
        # 启用 --verbose --include-partial-messages 以实时流出 thinking_delta / text_delta（光学眼可读思考过程）
        argv = [exe_path, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in {"minimal", "low", "medium", "high", "xhigh", "max"}:
            argv.extend(["--effort", ef_clean])
        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--permission-mode", "plan"])
        elif pm == "ask":
            argv.extend(["--permission-mode", "default"])
        elif pm in {"workspace", "auto"}:
            # 「帮我批准」映射为官方 `--permission-mode auto`，避免无头模式直接拒绝 PowerShell/Bash 命令
            argv.extend(["--permission-mode", "auto"])
        elif pm == "full":
            argv.extend(["--permission-mode", "bypassPermissions", "-y"])
        if mcp_bridge_cmd:
            mcp_cfg = {
                "mcpServers": {
                    "modot": {
                        "command": mcp_bridge_cmd[0],
                        "args": list(mcp_bridge_cmd[1:]),
                        "env": dict(mcp_bridge_env or {}),
                    }
                }
            }
            tf = Path(tempfile.gettempdir()) / f"modot-wb-mcp-{uuid.uuid4().hex[:12]}.json"
            tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
            if temp_files is not None:
                temp_files.append(tf)
            # 使用官方 --strict-mcp-config，仅挂载本次 Modot MCP，避免冷启时扫描加载耗时的全局 ~/.codebuddy 插件
            argv.extend(["--mcp-config", str(tf), "--strict-mcp-config"])
            if pm != "full":
                # 仅放行 Modot 自身本地 MCP 工具（后端继续由 Modot 权限审批把关），避免无头模式下直接拒绝 MCP
                argv.extend(["--allowedTools", "mcp__modot__*"])
        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--add-dir", str(ed_path)])
            except OSError:
                pass
        # 通过 stdin 传入 prompt，彻底避免 Windows cmd.exe 包装 codebuddy.cmd 时在首个换行处截断多行提示词
        return _wrap_windows_argv(argv), prompt

    def is_auth_error_text(self, text: str, errors_info: Any = None) -> bool:
        return is_workbuddy_auth_error_text(text, errors_info)

    def format_auth_failure_message(self, err_msg: str, errors_info: Any = None) -> str | None:
        return WORKBUDDY_AUTH_EXPIRED_MESSAGE if is_workbuddy_auth_error_text(err_msg, errors_info) else None

    def record_auth_failure(self, err_msg: str) -> None:
        record_workbuddy_auth_failure(err_msg)

    def clear_auth_failure(self) -> None:
        clear_workbuddy_auth_failure()

    def auth_launch_banner(self, action: str) -> list[str]:
        if action == "logout":
            return [
                "=== Modot · WorkBuddy / CodeBuddy CLI 官方退出指引 ===",
                "进入交互界面后，请直接输入 /logout 并回车完成退出。",
                "完成后关闭此窗口回到 Modot 即可。",
            ]
        return [
            "=== Modot · WorkBuddy / CodeBuddy CLI 官方登录指引 ===",
            "CodeBuddy CLI 使用交互式斜杠命令登录：",
            "  1) 若此前提示 401 登录过期：请先输入 /logout 并回车，再输入 /login 并回车；",
            "  2) 若首次登录：进入界面后直接输入 /login 并回车并在浏览器完成授权。",
            "完成后关闭此窗口回到 Modot，状态将自动同步为「已登录」。",
        ]

    def auth_launch_notice(self, action: str) -> str:
        return (
            "已在独立终端打开 WorkBuddy / CodeBuddy CLI；请在终端输入 /logout 并回车退出。"
            if action == "logout"
            else "已在独立终端打开 WorkBuddy / CodeBuddy CLI；若此前遇 401 失效，请先输入 /logout 再输入 /login 完成重新授权。"
        )

    def _parse_legacy_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        # CodeBuddy stream-json 与 Claude Code 流式格式兼容；普通文本行在基类已作为 message 处理
        etype = str(obj.get("type") or obj.get("event") or "").lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId")
        if sid:
            events.append(ir_session(str(sid)))
        if etype == "system":
            # system init / status / usage_update 仅提取 session_id，不污染工具步骤列表
            return events
        if etype == "stream_event" and isinstance(obj.get("event"), dict):
            se = obj["event"]
            se_type = str(se.get("type") or "").lower()
            if se_type == "message_start":
                se_msg = se.get("message") if isinstance(se.get("message"), dict) else {}
                mid = str(se_msg.get("id") or obj.get("message_id") or obj.get("messageId") or "").strip()
                if mid:
                    self._current_message_id = mid
                return events
            if se_type == "message_stop":
                mid = str(se.get("message_id") or obj.get("message_id") or self._current_message_id or "").strip()
                if mid:
                    events.append(ir_message("", delta=False, message_id=mid, mode="final", completed=True, stage="message_stop"))
                self._current_message_id = ""
                return events
            if se_type == "content_block_delta" and isinstance(se.get("delta"), dict):
                delta_obj = se["delta"]
                d_type = str(delta_obj.get("type") or "").lower()
                if d_type == "thinking_delta" and delta_obj.get("thinking"):
                    self._streamed_thinking = True
                    events.append(ir_thought(str(delta_obj["thinking"]), delta=True))
                elif d_type == "text_delta" and delta_obj.get("text"):
                    self._streamed_text = True
                    mid = str(se.get("message_id") or obj.get("message_id") or self._current_message_id or "").strip()
                    seq_v = se.get("seq") if se.get("seq") is not None else obj.get("seq")
                    events.append(ir_message(
                        str(delta_obj["text"]),
                        delta=True,
                        message_id=mid,
                        mode="delta",
                        completed=False,
                        stage="stream_delta",
                        seq=seq_v,
                    ))
            return events
        if etype == "assistant" and isinstance(obj.get("message"), dict):
            msg_obj = obj["message"]
            mid = str(msg_obj.get("id") or obj.get("message_id") or obj.get("messageId") or self._current_message_id or "").strip()
            sub_low = str(obj.get("subtype") or "").strip().lower()
            mode_hint = str(obj.get("mode") or "").strip().lower()
            is_snap = bool(obj.get("partial") is True or sub_low in {"partial", "snapshot"} or mode_hint == "snapshot")
            msg_mode = "snapshot" if is_snap else "final"
            msg_completed = not is_snap
            seq_v = obj.get("seq")
            content = msg_obj.get("content")
            msg_usage = msg_obj.get("usage") if isinstance(msg_obj.get("usage"), dict) else {}
            zero_out = int(msg_usage.get("output_tokens") or 0) == 0 and msg_obj.get("stop_reason") is None
            if isinstance(content, list):
                # 同一帧的 text 块共同组成一份快照，不能逐块替换同一个 messageId。
                text_parts: list[str] = []
                text_pos = 0
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt == "thinking" and blk.get("thinking"):
                        if not self._streamed_thinking:
                            events.append(ir_thought(str(blk["thinking"])))
                    elif bt == "text" and blk.get("text"):
                        txt_val = str(blk["text"])
                        if zero_out and is_workbuddy_auth_error_text(txt_val):
                            friendly, _ = format_workbuddy_error(txt_val)
                            record_workbuddy_auth_failure(txt_val)
                            events.append(ir_attention(friendly, level="error"))
                        else:
                            if not text_parts:
                                text_pos = len(events)
                            text_parts.append(txt_val)
                    elif bt == "tool_use":
                        self._current_message_id = ""
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp, prefix="WorkBuddy · "),
                            kind=_classify_tool_kind(tname),
                            state="running",
                            detail=json.dumps(blk.get("input") or "", ensure_ascii=False)[:1200],
                            step_id=str(blk.get("id") or ""),
                            tool=tname,
                            args=inp,
                        ))
                if text_parts:
                    events.insert(text_pos, ir_message(
                        "".join(text_parts), delta=False, message_id=mid, mode=msg_mode,
                        completed=msg_completed, stage="assistant", seq=seq_v,
                    ))
                if events:
                    return events
        if etype == "user" and isinstance(obj.get("message"), dict):
            self._streamed_thinking = False
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "tool_result":
                        out_c = blk.get("content")
                        out_txt = json.dumps(out_c, ensure_ascii=False)[:4000] if isinstance(out_c, (dict, list)) else str(out_c or "")[:4000]
                        events.append(ir_step(
                            "WorkBuddy · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
                if events:
                    return events
        if etype in {"thinking", "thought", "reasoning"}:
            txt = obj.get("delta")
            if txt is None:
                txt = obj.get("text")
            if txt is None:
                txt = obj.get("content")
            if txt is not None and str(txt) != "":
                is_delta = ("delta" in obj) or str(obj.get("subtype") or "").lower() == "delta"
                events.append(ir_thought(str(txt), delta=is_delta))
            return events
        if etype in {"tool_use", "tool_call", "tool_result"}:
            subtype = str(obj.get("subtype") or "").strip().lower()
            status_low = str(obj.get("status") or "").strip().lower()
            tname = str(obj.get("name") or obj.get("tool") or etype)
            raw_inp = obj.get("input") if "input" in obj else obj.get("arguments")
            if isinstance(raw_inp, str):
                try:
                    raw_inp = json.loads(raw_inp)
                except ValueError:
                    pass
            inp = raw_inp if isinstance(raw_inp, dict) else None
            done = (
                etype == "tool_result"
                or subtype in {"completed", "failed", "done", "error"}
                or status_low in {"completed", "failed", "done", "error"}
            )
            ok_flag = not bool(
                obj.get("is_error")
                or obj.get("error")
                or subtype in {"failed", "error"}
                or status_low in {"failed", "error"}
            )
            if done:
                self._streamed_thinking = False
            detail_raw = (
                obj.get("output") or obj.get("result") or obj.get("error") or raw_inp or ""
                if done
                else (raw_inp or obj.get("output") or "")
            )
            detail_txt = (
                json.dumps(detail_raw, ensure_ascii=False)[:2000]
                if isinstance(detail_raw, (dict, list))
                else str(detail_raw)[:2000]
            )
            events.append(ir_step(
                _human_tool_title(tname, inp, prefix="WorkBuddy · "),
                kind=_classify_tool_kind(tname),
                state=("completed" if ok_flag else "failed") if done else "running",
                detail=detail_txt,
                step_id=str(obj.get("id") or obj.get("call_id") or obj.get("tool_call_id") or obj.get("tool_use_id") or ""),
                ok=ok_flag,
                tool=tname,
                args=inp,
            ))
            return events
        if etype in {"assistant", "message", "result", "text"}:
            sub_low = str(obj.get("subtype") or "").strip().lower()
            is_result_err = etype == "result" and (
                bool(obj.get("is_error"))
                or bool(obj.get("error"))
                or sub_low.startswith("error")
            )
            if is_result_err:
                raw_errs: list[str] = []
                if isinstance(obj.get("errors"), list):
                    raw_errs.extend(str(x).strip() for x in obj["errors"] if str(x or "").strip())
                errors_info = obj.get("errors_info") if isinstance(obj.get("errors_info"), list) else None
                if not raw_errs and isinstance(errors_info, list):
                    for ei in errors_info:
                        if isinstance(ei, dict):
                            det = str(ei.get("details") or ei.get("message") or "").strip()
                            if det:
                                raw_errs.append(det)
                if not raw_errs:
                    fallback = str(obj.get("error") or obj.get("result") or obj.get("message") or "").strip()
                    if fallback:
                        raw_errs.append(fallback)
                joined = "; ".join(raw_errs)
                friendly, is_auth_err = format_workbuddy_error(joined, errors_info)
                if is_auth_err:
                    record_workbuddy_auth_failure(joined)
                events.append(ir_attention(friendly, level="error"))
                return events
            if etype == "result":
                clear_workbuddy_auth_failure()
            mid = str(obj.get("message_id") or obj.get("messageId") or obj.get("id") or "").strip()
            mode_hint = str(obj.get("mode") or "").strip().lower()
            is_delta = (etype == "text") or ("delta" in obj) or (sub_low == "delta") or (mode_hint == "delta")
            is_snap = (not is_delta) and (obj.get("partial") is True or sub_low in {"partial", "snapshot"} or mode_hint == "snapshot")
            txt = obj.get("delta") if ("delta" in obj and obj.get("delta") is not None) else (obj.get("text") or obj.get("result") or obj.get("content") or "")
            if txt:
                if is_delta:
                    self._streamed_text = True
                events.append(ir_message(
                    str(txt),
                    delta=is_delta,
                    message_id=mid,
                    mode=("delta" if is_delta else ("snapshot" if is_snap else "final")),
                    completed=(False if (is_delta or is_snap) else True),
                    stage=("turn_result" if etype == "result" else etype),
                    seq=obj.get("seq"),
                ))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else None
            mu_entry: dict[str, Any] = {}
            mu_model = ""
            if model_usage:
                for mk, mv in model_usage.items():
                    if isinstance(mv, dict):
                        mu_model = str(mk)
                        mu_entry = mv
                        break
            if usage or mu_entry:
                in_tok = int((usage or {}).get("input_tokens") or mu_entry.get("inputTokens") or 0)
                cache_create = int((usage or {}).get("cache_creation_input_tokens") or mu_entry.get("cacheCreationInputTokens") or 0)
                cache_read = int((usage or {}).get("cache_read_input_tokens") or mu_entry.get("cacheReadInputTokens") or 0)
                out_tok = int((usage or {}).get("output_tokens") or mu_entry.get("outputTokens") or 0)
                ctx_win = int(mu_entry.get("contextWindow") or mu_entry.get("context_window") or 0)
                max_out = int(mu_entry.get("maxOutputTokens") or mu_entry.get("max_output_tokens") or 0)
                events.append(ir_usage(
                    input_tokens=in_tok + cache_create,
                    output_tokens=out_tok,
                    cached_tokens=cache_read,
                    context_window=ctx_win,
                    max_output_tokens=max_out,
                    model_id=mu_model or str(obj.get("model") or ""),
                    prompt_includes_cached=False,
                ))
            return events
        if etype == "error":
            raw_err = str(obj.get("error") or obj.get("message") or "WorkBuddy 执行失败")
            friendly, is_auth_err = format_workbuddy_error(raw_err)
            if is_auth_err:
                record_workbuddy_auth_failure(raw_err)
            events.append(ir_attention(friendly, level="error"))
            return events
        if not events:
            events.append(ir_step(f"WorkBuddy · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def _models_files(self) -> list[Path]:
        home = Path.home()
        return [home / ".codebuddy" / "models.json", home / ".workbuddy" / "models.json"]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        target = str(model or "").strip().lower()
        for mfile in self._models_files():
            if not mfile.is_file():
                continue
            try:
                raw = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
                for row in (raw.get("models") or []) if isinstance(raw, dict) else []:
                    if not isinstance(row, dict):
                        continue
                    mid = str(row.get("id") or "").strip().lower()
                    cw = int(row.get("contextWindow") or row.get("maxContextTokens") or row.get("context_window") or 0)
                    if cw > 0 and (not target or mid == target):
                        return cw, "models_cache"
            except (OSError, ValueError, TypeError):
                pass
        return 0, "unknown"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        out = [dict(m) for m in _DEFAULT_MODELS["workbuddy"]]
        seen = {m["id"] for m in out}
        for mfile in self._models_files():
            if not mfile.is_file():
                continue
            try:
                raw = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
                for row in (raw.get("models") or []) if isinstance(raw, dict) else []:
                    if isinstance(row, dict) and row.get("id"):
                        mid = str(row["id"]).strip()
                        if mid and mid not in seen:
                            seen.add(mid)
                            entry: dict[str, Any] = {"id": mid, "label": str(row.get("name") or mid)}
                            rs = row.get("reasoning") if isinstance(row.get("reasoning"), dict) else {}
                            supp = rs.get("supportedEfforts")
                            if isinstance(supp, list) and supp:
                                entry["efforts"] = [str(x).strip().lower() for x in supp if str(x).strip()]
                            out.append(entry)
            except (OSError, ValueError):
                pass
        # 严禁在探测阶段执行 `codebuddy --help`：官方入口仅对 `--version` 有快路径，
        # `--help` 会拉起完整 headless 容器并触发立即 `AuthRefresh`（向服务端发送一次性轮换
        # Refresh Token）后在数百毫秒内 `process.exit(0)`，极易在未落盘或并发时引发
        # `12153: refresh token revoked` 会话吊销。内置模型清单 + 本地 `models.json` 已完整覆盖。
        return out

    def _local_session_files(self) -> list[Path]:
        """只读扫描 ~/.codebuddy/projects 与 ~/.workbuddy/projects 下的 JSONL 会话文件（绝不触碰凭据）。"""
        home = Path.home()
        found: list[Path] = []
        for base in (home / ".codebuddy" / "projects", home / ".workbuddy" / "projects"):
            if not base.is_dir():
                continue
            try:
                for jf in base.rglob("*.jsonl"):
                    if jf.is_file():
                        found.append(jf)
            except OSError:
                continue
        found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
        return found

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        want_cwd = _norm_dir(cwd) if cwd and cwd.strip() else ""
        for jf in self._local_session_files()[: max(limit * 3, 60)]:
            sid = jf.stem.strip()
            if not sid or sid in seen:
                continue
            title = ""
            sess_cwd = ""
            try:
                with jf.open("rb") as fp:
                    head = fp.read(64 * 1024).decode("utf-8", errors="replace")
                for idx, raw in enumerate(head.splitlines()):
                    if idx > 40:
                        break
                    if not raw.strip() or not raw.lstrip().startswith("{"):
                        continue
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if not sess_cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                        sess_cwd = obj["cwd"].strip()
                    if not title:
                        msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                        role = str(msg_obj.get("role") or obj.get("type") or "").lower()
                        if role == "user":
                            c = msg_obj.get("content")
                            txt = ""
                            if isinstance(c, str):
                                txt = c
                            elif isinstance(c, list):
                                txt = "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("text"))
                            txt = txt.strip()
                            if txt.startswith("[Modot 宿主协作环境说明]"):
                                parts = re.split(r"\r?\n\s*\r?\n", txt, maxsplit=1)
                                txt = parts[1].strip() if len(parts) > 1 else ""
                            first_ln = next((ln.strip() for ln in txt.splitlines() if ln.strip()), "")
                            if first_ln:
                                title = first_ln[:100]
            except OSError:
                continue
            if want_cwd and sess_cwd and _norm_dir(sess_cwd) != want_cwd:
                continue
            seen.add(sid)
            try:
                mtime = jf.stat().st_mtime
            except OSError:
                mtime = 0.0
            out.append({
                "id": sid,
                "engine": "workbuddy",
                "title": title or sid[:80],
                "cwd": sess_cwd,
                "updatedAt": mtime,
                "sessionFile": str(jf),
                "source": "codebuddy_jsonl",
            })
            if len(out) >= limit:
                break
        return out

    def read_local_session_preview(self, session_id: str, *, limit: int = 24) -> dict[str, Any]:
        target_id = str(session_id or "").strip()
        if not target_id:
            return {"ok": False, "error": "缺少 session_id"}
        hit = next((p for p in self._local_session_files() if p.stem == target_id), None)
        if hit is None or not hit.is_file():
            return {"ok": False, "error": "未在本机 .codebuddy/projects 目录找到该会话记录文件"}
        messages: list[dict[str, str]] = []
        sess_cwd = ""
        try:
            raw_bytes = hit.read_bytes()[-1024 * 1024 :]
            for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or not s.startswith("{") or len(s) > 256_000:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if not sess_cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    sess_cwd = obj["cwd"].strip()
                msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                role = str(msg_obj.get("role") or obj.get("type") or "").lower()
                if role not in {"user", "assistant"}:
                    continue
                c = msg_obj.get("content")
                txt = ""
                if isinstance(c, str):
                    txt = c
                elif isinstance(c, list):
                    txt = "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("text"))
                txt = txt.strip()
                if role == "user" and txt.startswith("[Modot 宿主协作环境说明]"):
                    parts = re.split(r"\r?\n\s*\r?\n", txt, maxsplit=1)
                    txt = parts[1].strip() if len(parts) > 1 else ""
                if txt:
                    messages.append({"role": role, "text": txt[:1200]})
        except OSError as exc:
            return {"ok": False, "error": f"读取会话记录失败：{exc}"}
        first_user = next((m["text"].splitlines()[0].strip()[:90] for m in messages if m["role"] == "user" and m["text"].strip()), "")
        return {
            "ok": True,
            "engine": "workbuddy",
            "sessionId": target_id,
            "title": first_user or target_id,
            "cwd": sess_cwd,
            "messageCount": len(messages),
            "messages": messages[-limit:],
        }

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        # CodeBuddy CLI (@tencent-ai/codebuddy-code) 没有独立的 `auth status` 子命令；
        # 绝不发送 `codebuddy auth status`（会被当成对话消息白耗额度），也绝不读取任何 Token 内容。
        # 仅通过零网络/零密钥读取方式检查：环境变量存在性 + 会话文件/登出标记存在性与 mtime + 运行期/日志 401 状态。
        if not exe_path:
            return None
        if _has_workbuddy_env_auth():
            return {
                "authenticated": True,
                "source": "workbuddy_env",
                "detail": "已检测到环境变量鉴权（CODEBUDDY_API_KEY / AUTH_TOKEN）",
            }
        auth_file = _workbuddy_auth_file_path()
        logout_marker = Path(f"{auth_file}.logged-out")
        if logout_marker.is_file() or not auth_file.is_file():
            return {
                "authenticated": False,
                "source": "workbuddy_local_state",
                "detail": "本机尚未登录 WorkBuddy / CodeBuddy CLI，请点击「登录」在终端中输入 /login 完成授权",
            }
        cur_mtime = _workbuddy_auth_mtime(auth_file)
        with _WB_AUTH_LOCK:
            last_fail = dict(_WB_LAST_AUTH_FAILURE)
        if last_fail and abs(float(last_fail.get("auth_mtime") or 0.0) - cur_mtime) < 1.5:
            return {
                "authenticated": False,
                "source": "workbuddy_runtime_401",
                "detail": "WorkBuddy / CodeBuddy CLI 登录态已失效（401），请点击「登录」在终端先输入 /logout 再输入 /login 重新授权",
            }
        if _latest_codebuddy_log_shows_auth_expired(cur_mtime):
            return {
                "authenticated": False,
                "source": "workbuddy_log_401",
                "detail": "检测到 CodeBuddy CLI 最近请求返回 401（本地会话已失效但未自动清除），请点击「登录」在终端先输入 /logout 再输入 /login 重新授权",
            }
        return {
            "authenticated": True,
            "source": "workbuddy_local_state",
            "detail": "已检测到本机 CodeBuddy CLI 登录态",
        }

    def query_quota(self, exe_path: str) -> dict[str, Any]:
        return {
            "available": False,
            "source": "portal_only",
            "note": "WorkBuddy / CodeBuddy CLI 未暴露公开 JSON 余量接口，余量请在腾讯云/WorkBuddy 控制台查看（触限时 Modot 会自动高亮提示）。",
        }
