#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工具调用与安全 Shell 参数的人类可读动作摘要（describe）。"""
from __future__ import annotations

import os
import re
from pathlib import Path

_SHELL_SUBCOMMAND_PROGRAMS = frozenset({
    "git", "gh", "npm", "pnpm", "yarn", "npx", "cargo", "uv", "pip", "pip3",
    "docker", "kubectl", "dotnet", "go", "rustup", "conda", "pytest", "node",
    "python", "python3", "py", "rustc", "cmake", "make", "ninja", "winget", "choco",
})
_SAFE_SUBTOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,24}$")
_SAFE_SHELL_FLAGS = frozenset({
    "--short", "--stat", "--cached", "--staged", "--status", "--porcelain",
    "--oneline", "--all", "--amend", "--release", "--debug", "--check",
    "--version", "--help", "--dry-run", "--verbose", "--quiet", "--public", "--private",
    "-a", "-s", "-v", "-q", "-n", "-u",
})
_SENSITIVE_SUBTOKEN_RE = re.compile(
    r"(?i)(?:token|secret|password|passwd|api[_-]?key|authorization|bearer|ghp_|gho_|hf_|sk-[a-z0-9])"
)


def _describe_shell_argv(argv) -> str:
    """从 run_project_shell 的 argv 安全提炼高熵短命令（如 `git status --short` / `git commit`），绝不泄露凭据或长参数。"""
    if not isinstance(argv, list) or not argv:
        return ""
    from ..evidence_redaction import MASK, _safe_command_arguments

    raw = [str(part).strip() for part in argv if part is not None and str(part).strip()]
    if not raw:
        return ""
    tokens = _safe_command_arguments(raw) or raw
    if not tokens:
        return ""

    def _leaf(tok: str) -> str:
        s = tok.replace("\\", "/").rstrip("/")
        return s.split("/")[-1] if s else ""

    head_low = _leaf(tokens[0]).lower()
    if len(tokens) >= 3 and head_low in {"cmd", "cmd.exe"} and re.fullmatch(r"/[ck]", tokens[1], re.I):
        tokens = tokens[2:]
    elif len(tokens) >= 3 and head_low in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
        for idx, tok in enumerate(tokens[1:], start=1):
            if re.fullmatch(r"-(?:c|cmd|command)", tok, re.I) and idx + 1 < len(tokens):
                tokens = tokens[idx + 1 :]
                break
    elif len(tokens) >= 3 and head_low in {"sh", "bash", "bash.exe"} and tokens[1] == "-c":
        tokens = tokens[2:]

    if not tokens:
        return ""
    # 单字符串命令（如 powershell -Command "git status --short"）：只在不含管道/重定向/引号/遮罩时安全拆词。
    if len(tokens) == 1:
        single = re.sub(r"\s+", " ", tokens[0]).strip()
        if not single or MASK in single or any(ch in single for ch in ('"', "'", "|", ";", "&", ">", "<", "$", "`")):
            first = _leaf(single.split()[0]) if single.split() else ""
            return first if re.fullmatch(r"[A-Za-z0-9_.+-]{1,32}", first) else ""
        tokens = single.split()

    prog = _leaf(tokens[0])
    if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,32}", prog):
        return ""
    prog_base = prog[:-4].lower() if prog.lower().endswith(".exe") else prog.lower()
    if prog_base not in _SHELL_SUBCOMMAND_PROGRAMS:
        return prog

    parts = [prog]
    skip_next = False
    for tok in tokens[1:]:
        if len(parts) >= 4:
            break
        if skip_next:
            skip_next = False
            continue
        if not tok or MASK in tok or _SENSITIVE_SUBTOKEN_RE.search(tok):
            break
        # 跳过 git -C <dir> / git -c key=val 前置配置项，直达真正子命令（status / commit / push）
        if prog_base == "git" and tok in {"-C", "-c"}:
            skip_next = True
            continue
        # python -c / node -e 后的内联脚本不外露，只保留解释器名
        if prog_base in {"python", "python3", "py", "node"} and tok in {"-c", "-e", "--eval"}:
            break
        if tok in {"-m", "--message"}:
            # 像 `git commit -m "..."` 保留 commit 语义，不泄露提交正文；`python -m unittest` 保留模块名
            if prog_base in {"python", "python3", "py"}:
                parts.append(tok)
                continue
            break
        if tok.startswith("-"):
            if tok in _SAFE_SHELL_FLAGS:
                parts.append(tok)
            continue
        # 含冒号/斜杠的 URL 或凭据不外露；路径参数取文件名，其余按白名单安全字符放行
        if "://" in tok or "@" in tok:
            break
        candidate = _leaf(tok) if ("/" in tok or "\\" in tok) else tok
        if candidate and _SAFE_SUBTOKEN_RE.fullmatch(candidate) and not _SENSITIVE_SUBTOKEN_RE.search(candidate):
            parts.append(candidate)
        else:
            break
    joined = " ".join(parts).strip()
    return joined[:41] + "…" if len(joined) > 42 else joined


def describe(name: str, args: dict) -> str:
    """把一次工具调用写成**一句人话**（给界面和执行流用）。

    例：`修改 index.html` / `运行 accept.py --slow` / `跑全部验收`

    ★★ 为什么规则放在这一层，而不是前端（2026-10-26）：
      界面拿到的其实是**同一份 args**，看起来两边都能算。
      但两边各写一套规则，就是这个项目踩过 6 次的"第二套规则悄悄生效"——
      改了前端忘了后端（或者反过来），不报错，只是两处显示不一样。
      放这里只有一份：新工具加分支，前端不用动。

    ★ 能"读出来"的绝不猜：`path` 是结构化字段，取文件名就是事实。
      只有 `run_check` 的 `cmd` 是一整条任意命令，语义在字符串里 —— 那一段仍是启发式，
      但**宁可写粗也不把整串命令当标题**（"python 脚本" / "运行命令"），原文点开都在。
    """
    a = args or {}
    if name == 'test_workroom':
        return '保存测试场景' if a.get('operation') == 'save' else '查看测试场景'

    if name in {"update_task_blueprint", "read_check_queue", "record_troubleshooting", "read_task_requirements", "read_review_requirements", "normalize_task_requirements",
                "search_plan_files", "run_scout_probe"}:
        return {"update_task_blueprint": "更新任务蓝图", "read_check_queue": "核对检查待办",
                "record_troubleshooting": "记录排障进展", "search_plan_files": "搜索调查资料",
                "run_scout_probe": "运行隔离探测", "read_task_requirements": "核对当前需求",
                "normalize_task_requirements": "整理有效验收要求", "read_review_requirements": "核对候选验收要求"}[name]

    def leaf(p) -> str:
        s = str(p or "").replace("\\", "/").rstrip("/")
        return s.split("/")[-1] if s else ""

    if name == "read_project_resource":
        return "读取项目资料" + ("：" + leaf(a["path"]) if a.get("path") else "")
    if name == "read_local_file":
        return "查看本机路径：" + leaf(a.get("local_path"))
    if name == "get_account_balance":
        return "查询 DeepSeek 账户余额"
    if name == "download_project_file":
        return "下载项目文件：" + leaf(a.get("relative_path"))
    if name in {"write_project_file", "edit_project_file"}:
        return ("新建 " if a.get("create") else "修改 ") + leaf(a.get("relative_path"))
    if name in {"read_repair_file", "edit_repair_file"}:
        return ("查看修复副本：" if name == "read_repair_file" else "修改修复副本：") + leaf(a.get("relative_path"))
    if name == "run_project_check":
        if a.get('scenario'):return '运行测试场景'
        argv = a.get("argv")
        program = leaf(argv[0]) if isinstance(argv, list) and argv else ""
        return "执行项目命令" + ("：" + program if program else "")
    if name in {"prepare_project_branch", "prepare_code_branch"}:
        return "创建开发分支：" + str(a.get("branch") or "")[:80]
    if name == "run_project_shell":
        cmd_label = _describe_shell_argv(a.get("argv"))
        if cmd_label:
            return "运行命令：" + cmd_label
        return "运行终端命令"
    if name == "open_workroom_file":
        return "在工作间打开 " + leaf(a.get("path"))
    if name == "desktop_list_targets":
        return "查看桌面窗口与内置浏览器标签" + ("：" + str(a["query"])[:30] if a.get("query") else "")
    if name == "desktop_open_page":
        return str(a.get("highlight_label") or ("在内置浏览器打开：" + str(a.get("url") or "")[:48]))[:60]
    if name == "desktop_observe":
        cap = a.get("capture") or "none"
        cap_txt = "（含单窗画面）" if cap == "window" else ("（含局部截图）" if cap == "region" else "")
        return "观测目标界面" + cap_txt
    if name == "desktop_act":
        if a.get("highlight_label"):
            return str(a["highlight_label"])[:60]
        return "操作界面：" + str(a.get("action") or "批量键鼠步骤")[:32]
    if name == "desktop_wait":
        return "等待桌面状态：" + str(a.get("until") or "")[:32]
    if name == "desktop_request_input":
        return "申请管理员提权助手" if a.get("mode") == "elevated_uac" else "等待用户接手当前步骤"
    if name == "read_current_github_pr":
        return "核对当前 PR 的检查"
    if name == "navigate_github_pr":
        return "打开 PR 的变更文件" if a.get("section") == "files" else "定位 PR 的检查"
    if name == "inspect_git_repository":
        return {"status": "查看仓库状态", "diff": "查看代码差异", "staged": "查看暂存差异",
                "log": "查看提交记录", "show": "查看提交改动", "branches": "查看本地分支"}.get(a.get("operation", "status"), "查看 Git 仓库")
    if name == "inspect_code":
        return "查看代码：" + (leaf(a.get("relative_path")) or "项目结构")
    if name == "search_project_code":
        return "搜索项目代码"
    if name == "fork_conversation":
        title = str(a.get("title") or "").strip()[:48]
        prefix = "创建分支会话：" if a.get("mode") == "fork" else "新建协同会话："
        return (prefix + title) if title else ("创建分支会话并派发任务" if a.get("mode") == "fork" else "新建协同会话并交接任务")
    if name == "send_to_conversation":
        return "向协同会话发送消息"
    if name == "create_scheduled_task":
        title = str(a.get("title") or "").strip()[:48]
        return ("申请创建定时任务：" + title) if title else "申请创建定时任务"
    if name == "toggle_scheduled_task":
        return "申请启用定时任务" if a.get("enabled") is True else "申请暂停定时任务"
    if name == "delete_scheduled_task":
        return "申请删除定时任务与会话" if a.get("delete_conversation", True) else "申请删除定时任务"
    descriptions = {
        "create_subtask": "派发隔离子任务", "inspect_subtasks": "核对子任务进展",
        "read_project_activity": "查看项目动态",
        "fork_conversation": "新建协同会话并交接任务",
        "send_to_conversation": "向协同会话发送消息",
        "inspect_conversation_diff": "巡检子会话代码改动 Diff",
        "wait_for_conversations": "等待子会话阶段推进或完成",
        "list_available_engines": "查看可用外部 CLI 引擎与模型档案",
        "list_scheduled_tasks": "查看定时任务计划与记录",
        "create_scheduled_task": "申请创建定时任务",
        "run_scheduled_task_now": "申请立即运行定时任务",
        "toggle_scheduled_task": "申请切换定时任务状态",
        "delete_scheduled_task": "申请删除定时任务",
        "list_project_conversations": "查看相关会话进度",
        "read_shared_conversation": "读取相关会话公开问答",
        "cancel_subtask": "请求停止子任务", "read_correction_evidence": "读取纠正意见的历史证据",
        "read_action_evidence": "只读回取历史动作证据",
        "read_context_history": "核对先前保留的具体记录",
        "read_conversation_dialogue": "回看本会话的公开对话",
        "search_conversation_history": "查找历史操作和答复",
        "record_delegation_progress": "登记任务进展与证据", "publish_artifact": "发布成果版本",
        "record_delivery_review": "记录需求与检查依据",
        "record_delivery_evidence": "记录需求与检查依据", "inspect_delivery": "核对交付要求与证据",
        "read_check_output": "读取检查命令输出", "read_artifact": "读取成果版本",
        "export_artifact_to_project": "导出成果到项目", "cancel_video_generation": "取消视频生成任务",
        "read_session_usage": "读取会话用量拆解",
        "prepare_file_restoration": "预览文件恢复影响", "restore_project_file": "按已授权计划恢复文件",
        "undo_own_project_write": "撤销本轮自己的写入",
        "prepare_subtask_integration": "预览子任务代码整合", "inspect_subtask_integration": "核对子任务整合记录",
        "apply_subtask_integration": "应用已核对的子任务改动", "read_subtask_integration_file": "读取子任务整合差异",
        "transform_image": "处理图片并生成成果", "propose_delegation": "起草持续委托约定",
        "generate_image": "生成图片", "generate_video": "提交后台视频生成", "read_video_generation": "查看视频生成进度",
        "harness_join_subtasks": "收取子任务结果与证据",
    }
    if name in descriptions:
        return descriptions[name]

    p = a.get("path") or a.get("written") or a.get("edited") or a.get("file")
    nm = leaf(p)
    if name == "read_file":
        return "查看 " + nm
    if name == "write_file":
        return "新建 " + nm
    if name == "edit_file":
        return "修改 " + nm
    if name == "list_dir":
        return "列出 " + (nm or "目录")
    if name == "run_acceptance":
        return "跑全部验收"
    if name == "run_script":
        args_tail = a.get("args") or []
        tail = " " + " ".join(str(x) for x in args_tail) if args_tail else ""
        return "运行 " + (nm or "脚本") + tail
    if name == "ask_human":
        return "等你拍板"
    if name == "task":
        lb = str(a.get("label") or "").strip()
        return "派子任务：" + (lb[:24] if lb else "查一件事")
    if name == "list_skills":
        return "看有哪些技能"
    if name == "load_skill":
        return "读技能 " + str(a.get("name") or "")
    if name == "recent_runs":
        return "查看最近几轮"
    if name in ("read_url", "web_fetch"):
        return "读网页 " + leaf(a.get("url"))
    if name == "run_check":
        cmd = a.get("cmd")
        parts = ([str(x) for x in cmd] if isinstance(cmd, (list, tuple))
                 else [str(cmd or "")])
        # ① 参数里有脚本路径 ⇒ 那是事实，直接用（"运行 accept.py"）
        for x in parts:
            b = leaf(x)
            if re.search(r"\.(py|sh|bat|cmd|ps1|js|cjs|mjs)$", b, re.I):
                return "运行 " + b
        # ② 没有脚本 ⇒ 按命令在做的事说一句（这一层是启发式，别当真名）
        flat = " ".join(parts)
        if re.search(r"\bgrep\b|\brg\b|findstr", flat):
            return "搜索内容"
        if re.search(r"\bfind\b", flat):
            return "查找文件"
        if re.search(r"os\.walk", flat):
            return "遍历目录"
        if re.search(r"os\.listdir|\bls\b|\bdir\b", flat):
            return "列出目录"
        if re.search(r"-c\s", flat):
            return "运行内联脚本"
        return "运行命令"
    return ""
