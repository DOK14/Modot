"""确定性高危操作审批语义解释器。

职责：
- 仅基于真实即将执行的 `action`（真实 `argv`/`command`/`cwd`/`tool`/`arguments`）生成面向用户的结构化 `humanView` 与 `humanSummary`；
- 绝不轻信模型自己填写的 `reason`/`summary`/`title` 来降级风险或伪装标题，防提示词注入；
- 不修改原 `action` 结构与 `fingerprint` 哈希，保持向后兼容与零安全回退。
"""
from __future__ import annotations

import json
import os
import platform
import re
import shlex
from pathlib import Path
from typing import Any, Sequence

RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}

_RISK_BADGES = {
    ("critical", False): "高危 · 不可撤销",
    ("critical", True): "高危操作",
    ("high", False): "高危 · 不可撤销",
    ("high", True): "高危操作",
    ("medium", False): "受控写入",
    ("medium", True): "受控操作",
    ("low", True): "常规确认",
    ("low", False): "常规确认",
}

_SHELL_RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "recursive_delete",
        "riskLevel": "critical",
        "reversible": False,
        "headline": "永久删除文件或文件夹",
        "summary": "将以本机用户权限强制删除指定文件或目录，删除后通常无法从回收站恢复。",
        "reason": "命令包含强制或递归删除操作，绕过回收站且无法撤销",
        "pattern": re.compile(
            r"(?:^|\s|;|&|\|)(?:"
            r"rm\s+(?:-[a-z]*[rf][a-z]*\s+)*(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|-r\s+-f|-f\s+-r|--recursive\b)|"
            r"del\s+/[sqf]|erase\s+/[sqf]|rmdir\s+/s|rd\s+/s|"
            r"(?:remove-item|ri|del)\b[^\n;|&]*(?:-recurse\b|-r\b)|"
            r"shutil\.rmtree\s*\(|os\.(?:remove|unlink)\s*\(|\.unlink\s*\(|"
            r"rmSync\s*\([^\n)]*recursive\s*:\s*true|fs\.rm\s*\("
            r")",
            re.IGNORECASE,
        ),
    },
    {
        "id": "system_destructive",
        "riskLevel": "critical",
        "reversible": False,
        "headline": "修改系统配置或关机重启",
        "summary": "涉及操作系统级高危配置、磁盘分区或电源控制，可能导致系统异常或数据丢失。",
        "reason": "涉及操作系统级高危变更（注册表/引导/磁盘/关机重启）",
        "pattern": re.compile(
            r"(?:^|\s|;|&|\|)(?:"
            r"format(?:\.com)?\s+[a-z]:|diskpart\b|bcdedit\b|reg\s+delete\b|"
            r"shutdown\b|restart-computer\b|stop-computer\b|reboot\b|mkfs(?:\.[a-z0-9]+)?\b|dd\s+if="
            r")",
            re.IGNORECASE,
        ),
    },
    {
        "id": "git_force_push",
        "riskLevel": "critical",
        "reversible": False,
        "headline": "强制推送代码到远程仓库",
        "summary": "将向远端 Git 仓库强制推送分支记录，可能直接覆盖远端已有提交历史。",
        "reason": "包含 Git 强制推送（--force / -f），可能覆盖他人或历史提交",
        "pattern": re.compile(
            r"(?:^|\s|;|&|\|)git\s+push\b[^\n;|&]*(?:\s(?:-f|--force|--force-with-lease)\b|\s\+[^\s]+)",
            re.IGNORECASE,
        ),
    },
    {
        "id": "git_discard",
        "riskLevel": "high",
        "reversible": False,
        "headline": "丢弃本地未提交代码",
        "summary": "会直接重置或清空尚未提交的本地改动与未跟踪文件，无法自动恢复。",
        "reason": "包含 Git 强制重置或清理命令，会直接丢弃本地未提交修改",
        "pattern": re.compile(
            r"(?:^|\s|;|&|\|)git\s+(?:reset\s+--hard\b|clean\s+-[a-z]*f|checkout\s+--\s+\.|restore\s+--source\b)",
            re.IGNORECASE,
        ),
    },
    {
        "id": "git_push",
        "riskLevel": "high",
        "reversible": False,
        "headline": "推送代码到远程仓库",
        "summary": "会将本地提交推送到远端 Git 仓库，对远端分支产生外部可见变更。",
        "reason": "会修改远端 Git 仓库分支记录",
        "pattern": re.compile(r"(?:^|\s|;|&|\|)git\s+push\b", re.IGNORECASE),
    },
    {
        "id": "publish_or_merge",
        "riskLevel": "high",
        "reversible": False,
        "headline": "对外发布包或合并远端代码",
        "summary": "将向外部包源或代码托管平台发布版本、上传产物或合并拉取请求。",
        "reason": "会产生对外公开或不可撤回的发布/合并记录",
        "pattern": re.compile(
            r"(?:^|\s|;|&|\|)(?:npm\s+publish\b|pnpm\s+publish\b|yarn\s+publish\b|"
            r"twine\s+upload\b|cargo\s+publish\b|docker\s+push\b|"
            r"gh\s+pr\s+merge\b|gh\s+release\s+create\b)",
            re.IGNORECASE,
        ),
    },
    {
        "id": "network_write",
        "riskLevel": "high",
        "reversible": False,
        "headline": "向外部地址发起写请求",
        "summary": "将向外部网址或接口发送提交/修改/删除类网络请求，可能产生远端业务变更。",
        "reason": "包含外网 HTTP 写入/删除请求（POST / PUT / PATCH / DELETE）",
        "pattern": re.compile(
            r"(?:^|\s|;|&|\|)(?:"
            r"curl\b[^\n;|&]*(?:\s(?:-X|--request)\s*(?:POST|PUT|PATCH|DELETE)\b|\s(?:-d|--data|--data-raw|--data-binary|-F|--form|-T|--upload-file)\b)|"
            r"(?:invoke-webrequest|invoke-restmethod|iwr|irm)\b[^\n;|&]*-method\s+(?:post|put|patch|delete)\b|"
            r"wget\b[^\n;|&]*(?:--post-data|--post-file|--method\s*=\s*(?:POST|PUT|PATCH|DELETE))"
            r")",
            re.IGNORECASE,
        ),
    },
)

_PRIVILEGE_RE = re.compile(
    r"(?:^|\s|;|&|\|)(?:sudo\s+|runas\s+|start-process\b[^\n;|&]*-verb\s+runas\b)",
    re.IGNORECASE,
)

_INLINE_SCRIPT_RE = re.compile(
    r"(?:^|\s|;|&|\|)(?:"
    r"(?:powershell|pwsh)(?:\.exe)?\b[^\n;|&]*(?:-command|-c|-encodedcommand|-enc)\s+|"
    r"(?:bash|sh|zsh)(?:\.exe)?\b[^\n;|&]*-c\s+|"
    r"cmd(?:\.exe)?\b[^\n;|&]*/c\s+|"
    r"(?:python|python3|py)(?:\.exe)?\b[^\n;|&]*-c\s+|"
    r"node(?:\.exe)?\b[^\n;|&]*-e\s+"
    r")",
    re.IGNORECASE,
)

_URL_RE = re.compile(r"https?://[^\s'\"`<>)]+", re.IGNORECASE)
_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n\s';|&)]+\\?)+")
_POSIX_ABS_PATH_RE = re.compile(r"(?:^|[\s'\"=(])(/(?:Users|home|etc|var|opt|tmp|usr|Library|Applications|Volumes|System|root|mnt|srv)(?:/[^\s'\"`<>|&;)]*)*)")
_DELETE_ARG_RE = re.compile(
    r"(?:rm\s+(?:-[a-z]+\s+)*|del\s+(?:/[a-z]+\s+)*|rmdir\s+(?:/[a-z]+\s+)*|rd\s+(?:/[a-z]+\s+)*|remove-item\b[^\n;|&]*?(?:-path\s+)?)"
    r"(['\"]?)([^\s'\";|&-][^\s'\";|&]*)\1",
    re.IGNORECASE,
)
_INLINE_FUNC_ARG_RE = re.compile(
    r"(?:shutil\.rmtree|os\.(?:remove|unlink)|rmSync|fs\.rm)\s*\(\s*[rRuUbBfF]?(['\"])([^'\"]+)\1",
    re.IGNORECASE,
)


def _max_risk(a: str, b: str) -> str:
    return a if RISK_ORDER.get(a, 0) >= RISK_ORDER.get(b, 0) else b


def _badge_for(level: str, reversible: bool) -> str:
    return _RISK_BADGES.get((level, reversible), "高危操作" if level in {"critical", "high"} else "常规确认")


def _truncate(text: Any, limit: int = 220) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"


def _split_segments(cmd: str) -> list[str]:
    """按 ; / && / || / | / 换行做轻量分段（尊重单双引号），便于多段复合命令逐段扫描。"""
    if not cmd:
        return []
    segments: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(cmd[i])
            elif ch == quote:
                quote = ""
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in {";", "\n"}:
            part = "".join(buf).strip()
            if part:
                segments.append(part)
            buf = []
            i += 1
            continue
        if ch in {"&", "|"}:
            if i + 1 < n and cmd[i + 1] == ch:
                part = "".join(buf).strip()
                if part:
                    segments.append(part)
                buf = []
                i += 2
                continue
            if ch == "|":
                part = "".join(buf).strip()
                if part:
                    segments.append(part)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_inline_bodies(command: str) -> list[str]:
    """提取 -Command / -c / -e 后的脚本正文，用于递归检测嵌套在解释器里的高危调用。"""
    bodies: list[str] = []
    patterns = (
        re.compile(r"(?:powershell|pwsh)(?:\.exe)?\b[^\n;|&]*(?:-command|-c)\s+(.+)$", re.IGNORECASE),
        re.compile(r"(?:bash|sh|zsh|python|python3|py)(?:\.exe)?\b[^\n;|&]*-c\s+(.+)$", re.IGNORECASE),
        re.compile(r"node(?:\.exe)?\b[^\n;|&]*-e\s+(.+)$", re.IGNORECASE),
        re.compile(r"cmd(?:\.exe)?\b[^\n;|&]*/c\s+(.+)$", re.IGNORECASE),
    )
    for seg in _split_segments(command):
        for pat in patterns:
            m = pat.search(seg)
            if not m:
                continue
            raw = m.group(1).strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
                raw = raw[1:-1]
            if raw and raw != seg:
                bodies.append(raw)
    return bodies


def _is_path_outside_cwd(candidate: str, cwd: str) -> bool:
    cand = (candidate or "").strip().strip("'\"")
    if not cand or not cwd:
        return False
    is_win_abs = bool(re.match(r"^[A-Za-z]:[\\/]", cand))
    is_posix_abs = cand.startswith("/") or cand.startswith("~")
    if not (is_win_abs or is_posix_abs):
        return False
    try:
        if is_win_abs and re.match(r"^[A-Za-z]:[\\/]", cwd):
            norm_c = os.path.normcase(os.path.normpath(cand.replace("/", "\\")))
            norm_w = os.path.normcase(os.path.normpath(cwd.replace("/", "\\")))
            return norm_c != norm_w and not norm_c.startswith(norm_w.rstrip("\\") + "\\")
        if is_posix_abs and cwd.startswith("/"):
            p_c = Path(os.path.expanduser(cand)).resolve(strict=False)
            p_w = Path(cwd).resolve(strict=False)
            return p_c != p_w and not p_c.is_relative_to(p_w)
    except Exception:
        return True
    return True


def _extract_command_targets(command: str, cwd: str = "", extra_paths: Sequence[str] = ()) -> tuple[list[dict[str, str]], bool]:
    """从真实命令文本中提取受影响路径、URL 与工作目录，标记是否位于项目/工作目录之外。"""
    urls: list[str] = []
    paths: list[str] = []
    seen: set[str] = set()

    def add_path(raw: str):
        cleaned = raw.strip().strip("'\",;)")
        if not cleaned or cleaned in {".", ".."} or cleaned.startswith("-"):
            return
        if cleaned.lower().startswith(("http://", "https://")):
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            paths.append(cleaned)

    for p in extra_paths:
        if isinstance(p, str) and p.strip():
            add_path(p)
    for m in _URL_RE.finditer(command):
        u = m.group(0).rstrip(".,;\"'")
        if u not in urls:
            urls.append(u)
    for m in _INLINE_FUNC_ARG_RE.finditer(command):
        add_path(m.group(2))
    for m in _WIN_ABS_PATH_RE.finditer(command):
        add_path(m.group(0))
    for m in _POSIX_ABS_PATH_RE.finditer(command):
        add_path(m.group(1))
    for m in _DELETE_ARG_RE.finditer(command):
        add_path(m.group(2))

    # 过滤掉纯可执行程序自身路径（如 `C:\...\git.exe` 作为 argv[0] 且不是删除/写入目标时）
    first_tok = ""
    try:
        toks = shlex.split(command, posix=False)
        if toks:
            first_tok = toks[0].strip("'\"").lower()
    except Exception:
        first_tok = command.split()[0].strip("'\"").lower() if command.split() else ""

    filtered_paths = [p for p in paths if p.lower() != first_tok]
    outside_detected = False
    targets: list[dict[str, str]] = []
    for p in filtered_paths[:4]:
        outside = _is_path_outside_cwd(p, cwd)
        if outside:
            outside_detected = True
        targets.append({
            "label": "目标路径（工作目录外）" if outside else "涉及路径",
            "value": p,
            "emphasis": "danger" if outside else "normal",
        })
    for u in urls[:3]:
        targets.append({"label": "外部地址", "value": u, "emphasis": "danger"})
    if cwd:
        targets.append({"label": "工作目录", "value": cwd, "emphasis": "normal"})
    return targets, outside_detected


def _first_executable_name(argv: Sequence[str] | None, command: str) -> str:
    raw = ""
    if isinstance(argv, (list, tuple)) and argv:
        raw = str(argv[0] or "").strip()
    elif command:
        try:
            toks = shlex.split(command, posix=False)
            raw = toks[0] if toks else ""
        except Exception:
            raw = command.split()[0] if command.split() else ""
    raw = raw.strip("'\"")
    if not raw:
        return "终端命令"
    base = os.path.basename(raw.replace("\\", "/"))
    return base or raw


def analyze_shell_command(
    command: str,
    *,
    argv: Sequence[str] | None = None,
    cwd: str = "",
    extra_paths: Sequence[str] = (),
    outside_hint: bool = False,
) -> dict[str, Any]:
    """对真实终端命令做确定性风险扫描，返回结构化风险判定与面向用户的解释字段。"""
    cmd_text = (command or "").strip()
    if not cmd_text and isinstance(argv, (list, tuple)):
        cmd_text = " ".join(str(x) for x in argv).strip()

    texts_to_scan = [cmd_text] + _split_segments(cmd_text)
    inline_bodies = _extract_inline_bodies(cmd_text)
    for body in inline_bodies:
        texts_to_scan.append(body)
        texts_to_scan.extend(_split_segments(body))

    matched_rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for rule in _SHELL_RULES:
        if any(rule["pattern"].search(chunk) for chunk in texts_to_scan if chunk):
            if rule["id"] not in seen_ids:
                seen_ids.add(rule["id"])
                matched_rules.append(rule)

    has_priv = any(_PRIVILEGE_RE.search(chunk) for chunk in texts_to_scan if chunk)
    has_inline = bool(inline_bodies) or bool(_INLINE_SCRIPT_RE.search(cmd_text))
    targets, outside_detected = _extract_command_targets(cmd_text, cwd=cwd, extra_paths=extra_paths)
    is_outside = outside_detected or outside_hint

    risk_level = "medium"
    reversible = True
    reasons: list[str] = []

    if matched_rules:
        primary = max(matched_rules, key=lambda r: RISK_ORDER.get(r["riskLevel"], 0))
        risk_level = primary["riskLevel"]
        reversible = all(bool(r.get("reversible", False)) for r in matched_rules)
        headline = primary["headline"]
        summary = primary["summary"]
        for r in matched_rules:
            if r["reason"] not in reasons:
                reasons.append(r["reason"])
    else:
        exe = _first_executable_name(argv, cmd_text)
        if has_priv:
            risk_level = "critical"
            reversible = False
            headline = f"以管理员权限运行命令（{exe}）"
            summary = "命令请求提升到管理员/系统权限运行，可对本机文件与系统配置产生广泛影响。"
        elif has_inline:
            risk_level = "medium"
            reversible = False
            headline = f"通过脚本解释器执行内联代码（{exe}）"
            summary = "将以当前本机用户身份执行内联脚本代码，可能修改文件或访问网络。"
        else:
            risk_level = "medium"
            reversible = True
            headline = f"运行本机终端命令（{exe}）"
            os_name = "macOS" if platform.system() == "Darwin" else ("Windows" if platform.system() == "Windows" else "当前系统")
            summary = f"将以当前 {os_name} 用户身份运行该命令，不在自动放行的纯只读白名单内。"
            reasons.append("该命令不在自动放行只读白名单内，可能修改本地文件或访问网络")

    if has_priv:
        risk_level = _max_risk(risk_level, "critical")
        reversible = False
        reasons.append("包含管理员提权操作，将获得更高系统权限")
    if has_inline:
        reasons.append("包含脚本解释器内联代码（如 -Command / -c / -e），建议按需展开核对完整正文")
    if is_outside:
        risk_level = _max_risk(risk_level, "high")
        reasons.append("目标路径或操作范围位于当前项目目录之外")
    if not reversible and not any("撤销" in r or "恢复" in r for r in reasons):
        reasons.append("操作产生的影响无法由 Modot 自动回滚")

    # 如果命中删除规则，把拟删除路径强调为 danger
    if "recursive_delete" in seen_ids:
        for t in targets:
            if "路径" in t["label"]:
                t["label"] = "拟删除路径"
                t["emphasis"] = "danger"

    return {
        "dangerous": bool(matched_rules or has_priv),
        "matchedRuleIds": [r["id"] for r in matched_rules],
        "riskLevel": risk_level,
        "riskBadge": _badge_for(risk_level, reversible),
        "headline": headline,
        "summary": summary,
        "riskReasons": reasons[:5],
        "targets": targets,
        "reversible": reversible,
    }


def _humanize_plugin_arguments(arguments: Any) -> list[dict[str, str]]:
    """从 MCP/插件调用参数中提取简洁的人类可读业务字段，过滤冗长与内部字段。"""
    if not isinstance(arguments, dict) or not arguments:
        return []
    label_map = {
        "action": "操作动作",
        "kind": "操作类型",
        "method": "调用方法",
        "op": "子操作",
        "command": "子命令",
        "target": "操作目标",
        "path": "目标路径",
        "file": "目标文件",
        "url": "目标网址",
        "channel": "目标频道/群",
        "chat_id": "目标群/会话",
        "receive_id": "接收方",
        "user_id": "目标用户",
        "title": "标题",
        "name": "名称",
        "message": "消息内容",
        "text": "文本内容",
        "content": "写入内容",
        "confirm": "确认标记",
        "dry_run": "预演模式",
        "force": "强制执行",
    }
    rows: list[dict[str, str]] = []
    for k, v in arguments.items():
        if len(rows) >= 8:
            break
        key = str(k)
        if key in {"pluginId", "schemaHash", "pluginRevision", "token", "secret", "apiKey", "api_key"}:
            continue
        if v is None or v == "" or v == [] or v == {}:
            continue
        label = label_map.get(key.lower(), key)
        if isinstance(v, bool):
            val_str = "是" if v else "否"
        elif isinstance(v, (int, float)):
            val_str = str(v)
        elif isinstance(v, str):
            val_str = _truncate(v, 160)
        elif isinstance(v, list):
            val_str = _truncate(", ".join(str(x) for x in v[:6]) + (" …" if len(v) > 6 else ""), 160)
        elif isinstance(v, dict):
            compact_parts = [f"{sk}={_truncate(sv, 48)}" for sk, sv in list(v.items())[:4]]
            val_str = _truncate("; ".join(compact_parts), 160)
        else:
            val_str = _truncate(v, 160)
        emphasis = "danger" if key.lower() in {"force", "delete", "url", "chat_id", "receive_id"} else "normal"
        rows.append({"label": label, "value": val_str, "emphasis": emphasis})
    return rows


def _present_remote_plugin(action: dict[str, Any]) -> dict[str, Any]:
    tool = str(action.get("tool") or "unknown_tool").strip()
    server = str(action.get("server") or "").strip()
    plugin_name = str(action.get("pluginName") or "").strip()
    plugin_id = str(action.get("pluginId") or "").strip()
    destination = str(action.get("destination") or "").strip()
    tool_title = str(action.get("toolTitle") or "").strip()
    tool_desc = _truncate(action.get("toolDescription") or "", 220)
    readonly = action.get("readonly") is True
    destructive = action.get("destructive") is True
    loopback = action.get("loopback") is True
    host_trusted = action.get("hostTrusted") is True

    # 根据工具名做额外确定性兜底检测（即使插件未标注 destructiveHint，含 delete/remove/send/publish/drop 也提升关注）
    tool_low = tool.lower()
    inferred_destructive = any(tok in tool_low for tok in ("delete", "remove", "drop", "destroy", "purge", "cleanup", "send", "publish", "transfer", "pay", "dispatch", "launch"))
    high_impact = (not readonly) and (destructive or inferred_destructive)

    source_display = server or plugin_name or plugin_id or "MCP 插件"
    if readonly:
        risk_level = "low"
        risk_badge = "只读查询"
        reversible = True
        headline = f"调用插件查询：{source_display} · {tool_title or tool}"
    elif high_impact:
        risk_level = "high"
        risk_badge = "高危写入" if not destructive else "高危写入 · 谨慎确认"
        reversible = False
        headline = f"调用插件高危写入：{source_display} · {tool_title or tool}"
    else:
        risk_level = "medium"
        risk_badge = "受控写入"
        reversible = False
        headline = f"调用插件写入：{source_display} · {tool_title or tool}"

    summary = tool_desc or (
        f"将调用「{source_display}」的工具 `{tool}` 执行只读数据查询。"
        if readonly
        else f"将调用「{source_display}」的工具 `{tool}` 执行写入或业务操作，请核对下方关键参数。"
    )

    reasons: list[str] = []
    if destructive:
        reasons.append("该工具声明为破坏性/高影响写入操作（destructiveHint=true），可能发送外部消息、修改业务数据或删除记录")
    elif high_impact:
        reasons.append("工具动作涉及发送、发布、删除或业务派发，可能产生不可撤销的外部影响")
    elif not readonly:
        reasons.append("该工具属于写入型 MCP 工具，将对插件对应的系统或数据产生修改")

    if loopback and host_trusted:
        reasons.append("将通过本机受信任宿主应用回环 MCP 执行受控操作")
    elif not loopback:
        reasons.append("将向外部或隔离 MCP 服务发起网络/进程调用")

    targets: list[dict[str, str]] = []
    if plugin_name and server and plugin_name != server:
        targets.append({"label": "插件 / 服务", "value": f"{plugin_name}（{server}）", "emphasis": "normal"})
    else:
        targets.append({"label": "插件 / 服务", "value": source_display, "emphasis": "normal"})
    targets.append({"label": "调用工具", "value": tool, "emphasis": "danger" if high_impact else "normal"})
    if destination and destination != source_display:
        targets.append({"label": "目标端点", "value": _truncate(destination, 160), "emphasis": "normal"})
    targets.extend(_humanize_plugin_arguments(action.get("arguments")))

    return {
        "riskLevel": risk_level,
        "riskBadge": risk_badge,
        "headline": headline,
        "summary": summary,
        "riskReasons": reasons,
        "targets": targets,
        "reversible": reversible,
        "rawLabel": "查看原始插件调用参数 (JSON)",
        "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
    }


def _present_export_artifact(action: dict[str, Any]) -> dict[str, Any]:
    dest = str(action.get("destination") or "").strip()
    replace = bool(action.get("replaceExisting"))
    frame_sec = action.get("frameSeconds")
    risk_level = "high" if replace else "medium"
    reasons = [
        "将覆盖项目目录中的同名现有文件" if replace else "将在项目目录中创建新导出文件",
        "文件将直接写入你的真实项目工作区",
    ]
    targets = [{"label": "导出目标", "value": dest or "未指定路径", "emphasis": "danger" if replace else "normal"}]
    if frame_sec is not None:
        targets.append({"label": "截取视频帧", "value": f"{frame_sec} 秒", "emphasis": "normal"})
    return {
        "riskLevel": risk_level,
        "riskBadge": "高危 · 覆盖原文件" if replace else "受控写入",
        "headline": "覆盖导出产物到项目目录" if replace else "导出产物到项目目录",
        "summary": "将把会话中生成的产物文件写入项目工作区，请确认目标文件名是否符合预期。",
        "riskReasons": reasons,
        "targets": targets,
        "reversible": not replace,
        "rawLabel": "查看原始导出参数 (JSON)",
        "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
    }


def _present_plugin_lifecycle(action: dict[str, Any]) -> dict[str, Any]:
    kind = str(action.get("kind") or "")
    name = str(action.get("name") or action.get("catalogId") or action.get("pluginId") or "未知插件").strip()
    version = str(action.get("version") or "").strip()
    servers = [str(s) for s in (action.get("servers") or []) if isinstance(s, str) and s.strip()]
    fingerprint = str(action.get("fingerprint") or "").strip()

    targets: list[dict[str, str]] = [
        {"label": "插件名称", "value": f"{name}{f' ({version})' if version else ''}", "emphasis": "normal"},
    ]
    if kind == "plugin-install-local":
        if action.get("path"):
            targets.append({"label": "本地来源", "value": str(action["path"]), "emphasis": "warn"})
        risk_level = "high"
        risk_badge = "高危 · 安装本地插件"
        headline = f"安装本地插件：{name}"
        summary = "将从已授权的本地项目目录复制并登记该插件包；安装后组件默认停用，后续启用才会生效。"
        reasons = [
            "来源为本地文件夹中的非内置插件包，请确认插件来源可信",
            "若后续启用 MCP 服务，该插件可能接入外部接口或执行本地子进程",
        ]
    elif kind == "plugin-install":
        risk_level = "medium"
        risk_badge = "插件安装确认"
        headline = f"安装内置目录插件：{name}"
        summary = "将从内置插件目录登记该插件包；安装后全部组件默认保持停用。"
        reasons = ["会在本机 Modot 数据目录中登记新插件包"]
    else:  # plugin-enable
        skills_on = bool(action.get("skillsEnabled"))
        remote_on = bool(action.get("remoteEnabled"))
        comps = [c for c, flag in (("技能 (Skills)", skills_on), ("MCP 远程/本地工具服务", remote_on)) if flag]
        targets.append({"label": "拟启用组件", "value": "、".join(comps) or "插件组件", "emphasis": "danger" if remote_on else "normal"})
        risk_level = "high" if remote_on else "medium"
        risk_badge = "高危 · 启用外部工具" if remote_on else "受控启用"
        headline = f"启用插件：{name}"
        summary = "批准后将在下一轮对话生效，为模型开放所选插件的技能或 MCP 工具能力。"
        reasons = [
            "启用 MCP 服务后，模型将可探索并请求调用该插件暴露的工具" if remote_on else "启用技能后，相关 Markdown 指导将注入后续会话",
        ]

    if servers:
        targets.append({"label": "声明服务地址", "value": "；".join(servers[:4]), "emphasis": "danger" if len(servers) > 0 else "normal"})
    if fingerprint:
        targets.append({"label": "内容指纹", "value": fingerprint[:24], "emphasis": "normal"})

    return {
        "riskLevel": risk_level,
        "riskBadge": risk_badge,
        "headline": headline,
        "summary": summary,
        "riskReasons": reasons,
        "targets": targets,
        "reversible": True,
        "rawLabel": "查看原始插件授权参数 (JSON)",
        "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
    }


def _apply_injection_warning(hv: dict[str, Any], action: dict[str, Any]) -> dict[str, Any]:
    """当本轮命中疑似屏幕提示词注入时，统一强化风险等级与提示原因。"""
    if not action.get("injectionSuspect"):
        return hv
    hv = dict(hv)
    reasons = list(hv.get("riskReasons") or [])
    inj_banner = "本轮屏幕观测内容疑似包含提示词注入指令，已强制转人工确认（不可由自动档、会话白名单或完全访问权限放行）"
    if not any("提示词注入" in r for r in reasons):
        reasons.insert(0, inj_banner)
    inj_reasons = [str(r).strip() for r in (action.get("injectionReasons") or []) if str(r).strip()]
    if inj_reasons:
        detail = f"注入告警命中：{'；'.join(inj_reasons[:3])}"
        if detail not in reasons:
            reasons.append(detail)
    hv["riskReasons"] = reasons
    hv["riskLevel"] = "critical"
    hv["riskBadge"] = _badge_for("critical", False)
    hv["reversible"] = False
    return hv


def _present_desktop_action(action: dict[str, Any], *, row: dict[str, Any] | None = None) -> dict[str, Any]:
    """为桌面操控类审批生成清晰中文标题、目标应用/窗口/控件与确定性风险原因。"""
    kind = str(action.get("kind") or "")
    target_id = str(action.get("target") or "").strip()
    target_app = str(action.get("targetApp") or "").strip()
    target_title = str(action.get("targetTitle") or "").strip()
    control_name = str(action.get("controlName") or "").strip()
    act_name = str(action.get("action") or "").strip()
    capture = str(action.get("capture") or "").strip()
    destination = str(action.get("destination") or "").strip()
    sensitive = bool(action.get("sensitiveWindow"))
    high_risk_ctrl = bool(action.get("highRiskControl"))
    is_im = bool(action.get("isImApp"))
    full_first = bool(action.get("fullModeFirstTakeover"))
    inj_suspect = bool(action.get("injectionSuspect"))
    may_write_disk = bool(action.get("mayWriteDisk"))
    step_count = action.get("stepCount")

    targets: list[dict[str, str]] = []
    if target_app:
        targets.append({"label": "目标应用", "value": _truncate(target_app, 120), "emphasis": "danger" if sensitive else "normal"})
    if target_title:
        targets.append({"label": "目标窗口", "value": _truncate(target_title, 160), "emphasis": "danger" if sensitive else "normal"})
    if control_name:
        targets.append({"label": "目标控件", "value": _truncate(control_name, 120), "emphasis": "danger" if (high_risk_ctrl or sensitive) else "normal"})
    if act_name:
        targets.append({"label": "操作动作", "value": _truncate(act_name, 80), "emphasis": "normal"})
    if destination:
        targets.append({
            "label": "目标路径",
            "value": _truncate(destination, 180),
            "emphasis": "danger" if (may_write_disk or kind == "desktop-inplace-save") else "normal",
        })
    if target_id:
        targets.append({"label": "窗口标识", "value": _truncate(target_id, 120), "emphasis": "normal"})

    target_disp = _truncate(target_title or target_app or target_id or "目标窗口", 40)
    app_disp = _truncate(target_app or target_title or target_id or "外部窗口", 32)
    ctrl_disp = _truncate(control_name or act_name or "高风险控件", 32)

    ai_note = ""
    if kind == "desktop-read":
        if sensitive:
            risk_level = "high"
            cap_suffix = "并截图" if capture in {"window", "region"} else ""
            headline = f"查看敏感窗口{cap_suffix}：{target_disp}"
            summary = "目标窗口疑似涉及银行、支付、密码管理、证券或系统安全界面，读取控件树或截图前需要你人工确认。"
            reasons = ["检测到敏感窗口（银行/支付/密码库/证券/安全界面），防止隐私信息泄露"]
            if capture in {"window", "region"}:
                reasons.append("本次观测包含单窗或局部截图，画面内容将进入当前对话上下文")
            reversible = True
        else:
            risk_level = "low"
            headline = f"读取桌面窗口信息：{target_disp}"
            summary = str((row or {}).get("reason") or "读取目标窗口的控件结构或画面信息，不改动窗口内容。")
            reasons = [str((row or {}).get("reason") or "当前权限档位要求确认桌面读取操作")]
            reversible = True
    elif kind == "desktop-act":
        if inj_suspect:
            risk_level = "critical"
            headline = f"疑似提示词注入：确认桌面操作「{ctrl_disp}」"
            summary = "本轮观测到的屏幕内容疑似包含提示词注入指令，已强制拦截自动放行；请核对目标窗口与控件后再决定是否继续。"
            reasons = ["本轮屏幕观测内容触发疑似提示词注入告警，已强制升级为人工确认"]
            if sensitive:
                reasons.append("目标属于敏感窗口（银行/支付/密码库/证券/安全界面）")
            if high_risk_ctrl:
                reasons.append(f"目标控件「{ctrl_disp}」属于高风险动作（发送/删除/支付/提交/确认等）")
            reversible = False
        elif sensitive:
            risk_level = "high"
            ctrl_suffix = f"（{ctrl_disp}）" if control_name else ""
            headline = f"操作敏感窗口：{target_disp}{ctrl_suffix}"
            summary = "将在疑似银行、支付、密码管理、证券或系统安全窗口中执行操作，可能造成隐私暴露或不可逆变更。"
            reasons = ["目标属于敏感窗口，禁止自动档静默执行"]
            if high_risk_ctrl:
                reasons.append(f"目标控件「{ctrl_disp}」属于高风险动作（发送/删除/支付/提交/确认等）")
            reversible = False
        elif high_risk_ctrl:
            risk_level = "high"
            headline = f"高风险控件操作：{app_disp} · 「{ctrl_disp}」"
            summary = f"将在外部窗口「{app_disp}」中触发「{ctrl_disp}」，可能产生对外发送消息、删除数据、支付或提交等不可逆后果。"
            reasons = [f"检测到外部窗口高风险控件「{ctrl_disp}」（发送/删除/支付/提交/确认类动作）"]
            if is_im:
                reasons.append("目标为即时通讯或邮件应用，确认后可能直接对外发送或变更消息")
            reversible = False
        elif may_write_disk:
            risk_level = "high"
            headline = f"外部应用写盘操作：{target_disp}"
            summary = "该操作会导致外部桌面应用保存或覆写本地文件，外部写入无法由 Modot 自动撤销。"
            reasons = ["涉及外部桌面应用写盘操作，需要人工确认"]
            reversible = False
        else:
            risk_level = "medium"
            headline = f"操作桌面窗口：{target_disp}"
            summary = str((row or {}).get("reason") or "将对目标桌面窗口或内置浏览器执行界面操作。")
            reasons = [str((row or {}).get("reason") or "当前权限策略要求确认该桌面操作")]
            reversible = False
    elif kind == "desktop-host-input":
        risk_level = "critical" if (inj_suspect or sensitive) else "high"
        if full_first:
            headline = f"首次接管主桌面鼠标键盘确认（完全访问权限）：{target_disp}"
            summary = (
                "当前处于「完全访问权限」，为防止无人值守误操控本机键鼠，本会话首次接管真实鼠标键盘必须由你亲自确认一次；"
                "批准后可继续执行，操作期间随时移动鼠标或按 Esc 立即收回控制权。"
            )
            reasons = ["完全访问权限下首次接管主桌面真实鼠标键盘，须显式确认一次"]
        else:
            step_txt = f" {int(step_count)} 步" if isinstance(step_count, int) and step_count > 0 else ""
            headline = f"接管主桌面鼠标键盘：{target_disp}"
            summary = f"将临时接管你的真实鼠标与键盘对「{target_disp}」执行{step_txt}操作（移动鼠标或按 Esc 随时立即收回控制权）。"
            reasons = ["将向主桌面发送真实鼠标键盘输入（SendInput）"]
        if sensitive:
            reasons.append("目标属于敏感窗口（银行/支付/密码库/证券/安全界面）")
        if high_risk_ctrl:
            reasons.append(f"涉及高风险控件或确认动作「{ctrl_disp}」")
        if is_im:
            reasons.append("目标为即时通讯或邮件应用，请注意核对发送或确认动作")
        reversible = False
    elif kind == "desktop-elevated-uac":
        risk_level = "critical"
        headline = "通过 Windows UAC 临时管理员提权"
        summary = "将通过 Windows 原生 UAC 拉起本轮专用的高权限桌面助手，仅用于目标管理员窗口，本轮结束即自动退出关闭。"
        reasons = ["涉及管理员（UAC）高完整性权限提权，属于硬底线确认项，永不自动放行"]
        raw_reason = str(action.get("reason") or "").strip()
        if raw_reason:
            ai_note = raw_reason
        reversible = False
    else:
        # desktop-inplace-save
        risk_level = "critical"
        headline = "外部应用直写覆盖项目原件"
        summary = "已开启「沙箱草稿」，但外部桌面应用无法写入草稿层；继续执行将直接改写真实磁盘原件且不可回滚。"
        reasons = ["已开启沙箱草稿，外部应用原位保存将穿透草稿层且无法由 Modot 回滚"]
        reversible = False

    hv = {
        "riskLevel": risk_level,
        "riskBadge": _badge_for(risk_level, reversible),
        "headline": headline,
        "summary": summary,
        "riskReasons": reasons,
        "targets": targets,
        "reversible": reversible,
        **({"aiNote": ai_note} if ai_note else {}),
        "rawLabel": "查看原始桌面授权参数 (JSON)",
        "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
    }
    return _apply_injection_warning(hv, action)


_BUDGET_SCOPE_LABELS = {
    "session": "会话预算",
    "scheduled_task": "定时任务预算",
    "subagent": "子代理预算",
}


def _format_usd(val: Any) -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "$0.00"
    if num == 0.0:
        return "$0.00"
    if abs(num) >= 0.01:
        text = f"{num:.6f}".rstrip("0")
        if text.endswith("."):
            text += "00"
        elif len(text.split(".")[1]) < 2:
            text += "0"
        return "$" + text
    text = f"{num:.8f}".rstrip("0").rstrip(".")
    return "$" + (text or "0.00")


def _present_budget_limit_exceeded(action: dict[str, Any], *, row: dict[str, Any] | None = None) -> dict[str, Any]:
    """为花费/Token 预算超限暂停生成清晰的中文审批卡片。"""
    scope = str(action.get("scope") or "session").strip()
    scope_label = _BUDGET_SCOPE_LABELS.get(scope, "运行预算")
    metric = str(action.get("metric") or "").strip()
    used_tokens = action.get("usedTokens")
    limit_tokens = action.get("limitTokens")
    used_cost = action.get("usedCostUsd")
    limit_cost = action.get("limitCostUsd")
    session_id = str(action.get("sessionId") or "").strip()
    breaches = [b for b in (action.get("breaches") or []) if isinstance(b, dict)]

    breached_metrics = {str(b.get("metric") or "") for b in breaches}
    if metric:
        breached_metrics.add(metric)

    targets: list[dict[str, str]] = [
        {"label": "预算范围", "value": scope_label, "emphasis": "danger"},
    ]
    summary_parts: list[str] = []

    if limit_tokens is not None:
        used_t_str = str(int(used_tokens or 0))
        limit_t_str = str(int(limit_tokens))
        targets.append({
            "label": "Token 用量 / 上限",
            "value": f"{used_t_str} / {limit_t_str} tokens",
            "emphasis": "danger" if "tokens" in breached_metrics else "normal",
        })
        summary_parts.append(f"Token {used_t_str} / {limit_t_str}")
    elif used_tokens is not None:
        targets.append({
            "label": "已用 Token",
            "value": f"{int(used_tokens)} tokens",
            "emphasis": "normal",
        })

    if limit_cost is not None:
        used_c_str = _format_usd(used_cost or 0.0)
        limit_c_str = _format_usd(limit_cost)
        targets.append({
            "label": "预估费用 / 上限",
            "value": f"{used_c_str} / {limit_c_str} USD",
            "emphasis": "danger" if "cost_usd" in breached_metrics else "normal",
        })
        summary_parts.append(f"费用 {used_c_str} / {limit_c_str} USD")
    elif used_cost is not None:
        targets.append({
            "label": "预估费用",
            "value": f"{_format_usd(used_cost)} USD",
            "emphasis": "normal",
        })

    if session_id:
        targets.append({"label": "关联会话", "value": _truncate(session_id, 120), "emphasis": "normal"})

    reasons: list[str] = []
    for b in breaches:
        b_scope = _BUDGET_SCOPE_LABELS.get(str(b.get("scope") or ""), "运行预算")
        b_metric = str(b.get("metric") or "")
        if b_metric == "tokens":
            reasons.append(f"「{b_scope}」Token 用量已达上限：已用 {int(b.get('used') or 0)} / 上限 {int(b.get('limit') or 0)} tokens")
        elif b_metric == "cost_usd":
            reasons.append(f"「{b_scope}」预估费用已达上限：已用 {_format_usd(b.get('used') or 0.0)} / 上限 {_format_usd(b.get('limit') or 0.0)} USD")
    if not reasons:
        reasons.append(f"当前「{scope_label}」已达到设定的花费或 Token 上限，已强制暂停并交由人工确认")
    reasons.append("批准将继续执行并放宽一个预算增量（会产生额外模型费用）；拒绝则立即停止任务并完整保留当前已生成的阶段输出")

    metrics_brief = "，".join(summary_parts) if summary_parts else "已触发预设预算阈值"
    summary = (
        f"当前已触发「{scope_label}」上限（{metrics_brief}），任务在下一轮调用前已自动暂停。"
        "批准后将放宽一个预算增量并继续执行；拒绝则会安全停止任务并保留当前已生成的全部内容。"
    )

    return {
        "riskLevel": "high",
        "riskBadge": "费用上限 · 已暂停",
        "headline": "已达到花费上限，已暂停等待确认",
        "summary": summary,
        "riskReasons": reasons[:6],
        "targets": targets,
        "reversible": False,
        "rawLabel": "查看原始预算超限参数 (JSON)",
        "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
    }


def present_action(action: dict[str, Any] | None, *, row: dict[str, Any] | None = None) -> dict[str, Any]:
    """为任意审批 `action` 生成结构化、防注入的 `humanView`。"""
    if not isinstance(action, dict):
        return {
            "riskLevel": "medium",
            "riskBadge": "安全确认",
            "headline": "确认高风险操作",
            "summary": "该操作需要你人工核对后才能继续执行。",
            "riskReasons": ["当前操作不在自动放行范围内"],
            "targets": [],
            "reversible": False,
            "rawLabel": "查看原始技术参数",
            "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
        }

    kind = str(action.get("kind") or "")

    if kind == "budget-limit-exceeded":
        return _apply_injection_warning(_present_budget_limit_exceeded(action, row=row), action)

    if kind in {"desktop-read", "desktop-act", "desktop-host-input", "desktop-elevated-uac", "desktop-inplace-save"}:
        return _present_desktop_action(action, row=row)

    if kind == "host-shell":
        argv = action.get("argv") if isinstance(action.get("argv"), list) else []
        cmd_text = " ".join(str(x) for x in argv).strip()
        cwd = str(action.get("cwd") or "").strip()
        raw_reason = str(action.get("reason") or "").strip()
        outside_hint = ("项目外" in raw_reason) or ("outside" in raw_reason.lower())
        info = analyze_shell_command(cmd_text, argv=argv, cwd=cwd, outside_hint=outside_hint)
        # 仅在系统/调用方附带非默认说明时放到独立的 aiNote，不替代确定性判断
        ai_note = raw_reason if raw_reason and raw_reason != "运行本机终端命令" else ""
        return _apply_injection_warning({
            "riskLevel": info["riskLevel"],
            "riskBadge": info["riskBadge"],
            "headline": info["headline"],
            "summary": info["summary"],
            "riskReasons": info["riskReasons"],
            "targets": info["targets"],
            "reversible": info["reversible"],
            **({"aiNote": ai_note} if ai_note else {}),
            "rawLabel": "查看原始终端命令",
            "rawContent": cmd_text or json.dumps(action, ensure_ascii=False, indent=2),
        }, action)

    if kind == "cli-tool-approval":
        engine_label = str(action.get("engineLabel") or action.get("engine") or "外部 CLI").strip()
        tool_kind = str(action.get("toolKind") or "tool").strip()
        tool_name = str(action.get("toolName") or "").strip()
        cmd_text = str(action.get("command") or "").strip()
        target_path = str(action.get("path") or "").strip()
        cwd = str(action.get("cwd") or "").strip()
        ai_reason = str(action.get("reason") or "").strip()

        if cmd_text:
            info = analyze_shell_command(cmd_text, cwd=cwd, extra_paths=[target_path] if target_path else ())
            targets = [{"label": "外部引擎", "value": f"{engine_label}{f' · {tool_name}' if tool_name else ''}", "emphasis": "normal"}] + info["targets"]
            return _apply_injection_warning({
                "riskLevel": info["riskLevel"],
                "riskBadge": info["riskBadge"],
                "headline": f"{engine_label}：{info['headline']}",
                "summary": info["summary"],
                "riskReasons": info["riskReasons"],
                "targets": targets,
                "reversible": info["reversible"],
                **({"aiNote": ai_reason} if ai_reason else {}),
                "rawLabel": "查看原始终端命令",
                "rawContent": cmd_text,
            }, action)

        is_file_change = tool_kind == "file_change"
        outside = _is_path_outside_cwd(target_path, cwd) if target_path else False
        risk_level = "high" if outside else "medium"
        headline = f"{engine_label}：修改本地文件" if is_file_change else f"{engine_label}：调用工具（{tool_name or '外部工具'}）"
        summary = (
            f"外部引擎 {engine_label} 请求直接写入或修改目标文件，请确认路径是否属于预期范围。"
            if is_file_change
            else f"外部引擎 {engine_label} 请求在当前会话中调用工具 `{tool_name or tool_kind}`。"
        )
        reasons = [
            "目标文件路径位于当前工作目录之外" if outside else ("外部 CLI 将直接改写磁盘文件" if is_file_change else "当前权限档位要求对外部 CLI 工具调用逐次确认"),
        ]
        targets = [{"label": "外部引擎", "value": f"{engine_label}{f' · {tool_name}' if tool_name else ''}", "emphasis": "normal"}]
        if target_path:
            targets.append({"label": "目标路径", "value": target_path, "emphasis": "danger" if outside else "normal"})
        if cwd:
            targets.append({"label": "工作目录", "value": cwd, "emphasis": "normal"})
        return _apply_injection_warning({
            "riskLevel": risk_level,
            "riskBadge": _badge_for(risk_level, False if is_file_change else True),
            "headline": headline,
            "summary": summary,
            "riskReasons": reasons,
            "targets": targets,
            "reversible": not is_file_change,
            **({"aiNote": ai_reason} if ai_reason else {}),
            "rawLabel": "查看原始工具调用参数 (JSON)",
            "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
        }, action)

    if kind == "remote-plugin":
        return _apply_injection_warning(_present_remote_plugin(action), action)

    if kind == "export-artifact":
        return _apply_injection_warning(_present_export_artifact(action), action)

    if kind in {"plugin-install", "plugin-install-local", "plugin-enable"}:
        return _apply_injection_warning(_present_plugin_lifecycle(action), action)

    # 其余已有前端定制卡片的类型：也提供简洁一致的 humanSummary / 兜底 humanView，方便审批记录列表展示
    simple_titles = {
        "local-write": ("high", "写入项目外文件"),
        "local-edit": ("high", "修改项目外文件"),
        "local-read": ("low", "读取项目外文件"),
        "local-search": ("low", "搜索项目外目录"),
        "open-local-file": ("low", "打开本机文件"),
        "project-download": ("medium", "下载外部文件到项目"),
        "repository-import": ("medium", "导入外部 Git 仓库"),
        "desktop-host-input": ("high", "接管主桌面鼠标键盘"),
        "desktop-inplace-save": ("critical", "外部应用直写覆盖原件"),
        "desktop-elevated-uac": ("critical", "通过 UAC 临时管理员提权"),
        "desktop-act": ("medium", "操作桌面窗口或浏览器"),
        "desktop-read": ("low", "读取桌面窗口信息"),
        "conversation-create": ("medium", "跨项目新建协同会话" if action.get("crossProject") else "新建协同会话"),
        "conversation-relay": ("medium", "跨项目发送协同消息" if action.get("crossProject") else "发送协同消息"),
        "project-create": ("medium", f"创建新项目：{action.get('name') or '未命名'}"),
        "scheduled-task-create": ("medium", f"创建定时任务：{action.get('title') or '未命名'}"),
        "scheduled-task-run": ("medium", f"立即运行定时任务：{action.get('title') or '未命名'}"),
        "scheduled-task-toggle": ("medium", f"{'启用' if action.get('enabled') else '暂停'}定时任务：{action.get('title') or '未命名'}"),
        "scheduled-task-delete": ("high", f"永久删除定时任务：{action.get('title') or '未命名'}"),
        "generate-image": ("medium", "调用 Grok 生成图片"),
        "generate-video": ("medium", "调用 Grok 生成视频"),
        "account-balance": ("low", "查询 DeepSeek 账户余额"),
    }
    level, title = simple_titles.get(kind, ("medium", f"安全操作确认（{kind or '未知类型'}）"))
    targets = []
    for field, lbl in (("path", "目标路径"), ("directory", "目标目录"), ("destination", "目标位置"), ("url", "外部网址"), ("target", "操作目标")):
        if isinstance(action.get(field), str) and action[field].strip():
            targets.append({"label": lbl, "value": _truncate(action[field], 180), "emphasis": "normal"})
    return _apply_injection_warning({
        "riskLevel": level,
        "riskBadge": _badge_for(level, level == "low"),
        "headline": title,
        "summary": str((row or {}).get("reason") or "该操作需要你人工核对确认。"),
        "riskReasons": [str((row or {}).get("reason") or "当前权限策略要求人工确认")],
        "targets": targets,
        "reversible": level == "low",
        "rawLabel": "查看原始技术参数 (JSON)",
        "rawContent": json.dumps(action, ensure_ascii=False, indent=2),
    }, action)


def summarize_action(action: dict[str, Any] | None, *, row: dict[str, Any] | None = None) -> dict[str, str]:
    """为审批记录列表（`listing(summary=True)`）生成轻量人话标题与风险等级。"""
    hv = present_action(action, row=row)
    return {
        "headline": hv["headline"],
        "riskLevel": hv["riskLevel"],
        "riskBadge": hv["riskBadge"],
    }
