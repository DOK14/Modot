#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot Local MCP Server — 把 Modot 独门能力通过标准 stdio MCP 暴露给外部官方 CLI。

架构边界：
    1. 本模块是极薄的 JSON-RPC 2.0 stdio 协议壳（零第三方依赖），不包含任何私钥或绕过逻辑；
    2. 所有工具调用一律携带当前会话的一次性鉴权 Token（或用户手动开启的本机外部接入 Token）
       回调运行中的 Modot 后端 `/api/v2/cli-engines/mcp-call`，100% 复用 Modot 后端的
       `permissions.authorize()`、人工审批卡、Worktree 隔离、光学眼监看与审计日志；
    3. 采用「精简常驻核心 + 按能力组按需开关」策略，避免向外部 CLI 倾倒几十个冗余 schema
       拖慢思考：第三方已装插件与外部 OAuth MCP 统一通过 `modot_inspect_plugin_tools` +
       `modot_call_plugin_tool` 两枚二级代理工具透传，不复制凭据、不重复起子进程。
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Callable


PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "modot-local-mcp"
SERVER_VERSION = "1.1.6"

WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS = 120_000
WAIT_CONVERSATIONS_MAX_TIMEOUT_MS = 150_000
READ_CONVERSATION_MAX_WAIT_MS = 30_000

# 所有可按需勾选暴露给外部 CLI 的 Modot 能力组（不与 CLI 原生文件读写/终端抢活）
CAPABILITY_GROUPS: dict[str, dict[str, Any]] = {
    "supervision": {
        "label": "跨引擎派单与监督",
        "description": "支持创建隔离一次性子任务或左栏可见监督子会话、只读巡检 Worktree Diff、事件唤醒等待与精准打回返工。",
        "defaultEnabled": True,
    },
    "desktop": {
        "label": "Computer Use 与内置浏览器",
        "description": "单窗抓图、UIA/OCR、协作让路键鼠、剪贴板发前核对、右键菜单原子连招与 Modot 内置浏览器。",
        "defaultEnabled": True,
    },
    "plugins": {
        "label": "Modot 已装插件、技能与第三方 MCP 代理",
        "description": "用轻量工具安全代理 Modot 已连接的插件、本地/插件技能（Skills）与第三方 MCP，复用 Modot 授权且不暴露 Token。",
        "defaultEnabled": True,
    },
    "memory": {
        "label": "Modot 跨引擎共享记忆",
        "description": "读写 Modot 独立维护的项目/会话记忆树，让 AGY、Codex、WorkBuddy 与内置模型共享经验与偏好。",
        "defaultEnabled": True,
    },
    "workroom": {
        "label": "工作间、产物卡与应用预览",
        "description": "在 Modot 右侧栏打开文件、发布内联产物卡、拉起本地应用预览并挂载内置浏览器、复用测试工作间场景。",
        "defaultEnabled": True,
    },
    "atlas": {
        "label": "Atlas 4D 架构图谱",
        "description": "读取与标注 1D-4D 模块架构图、封存基线并记录本轮代码变更，与图谱副核心联动。",
        "defaultEnabled": True,
    },
    "schedules": {
        "label": "定时任务（强制人工审卡）",
        "description": "查看或申请创建/启停/删除 Modot 定时任务，所有写操作依然强制弹出人工审批卡。",
        "defaultEnabled": True,
    },
    "workers": {
        "label": "副核心与 Worker 插件",
        "description": "发现并委派 Modot 内已注册的副核心/专项 Worker 插件。",
        "defaultEnabled": False,
    },
}

DEFAULT_ENABLED_GROUPS: tuple[str, ...] = tuple(
    key for key, meta in CAPABILITY_GROUPS.items() if meta.get("defaultEnabled")
)


def _tool_spec(name: str, group: str, description: str, properties: dict[str, Any],
               required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "group": group,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            **({"required": required} if required else {}),
            "additionalProperties": False,
        },
    }


TOOL_CATALOG: list[dict[str, Any]] = [
    # ── 1. 跨引擎派单与监督（方案 B：一次性子任务 + 左栏监督子会话） ──
    _tool_spec(
        "modot_list_engines",
        "supervision",
        "查看当前 Modot 本机可用的执行引擎（AGY / Codex / WorkBuddy / Grok / 已配置 API 模型档案）、用户设定的各引擎岗位分工（roleNote）与成本档位（costTier），以及当前自主派单/建项目策略（dispatchPolicy）。派单前务必先调用本工具参考分工，避免用昂贵主力模型跑低级杂活。",
        {},
    ),
    _tool_spec(
        "modot_create_project",
        "supervision",
        "在 Modot 默认工作总目录创建新项目文件夹并自动绑定为托管项目（默认初始化 Git 仓库与首个提交，创建后可立即向该项目用 modot_fork_conversation(..., project_id=..., worktree=true) 派发多名不同引擎员工并行开发）。受「允许父会话自主创建新项目」设置控制，未开启时会自动弹人工审批卡。",
        {
            "name": {"type": "string", "minLength": 1, "maxLength": 80, "description": "新项目名称（自动安全消毒为工作总目录子文件夹名）"},
            "description": {"type": "string", "maxLength": 400, "description": "可选：项目简介与目标，会写入初始 README.md 并展示在审批卡"},
            "init_git": {"type": "boolean", "description": "是否自动 git init 并生成初始提交（默认 true，强烈推荐开启以支持多员工 Git Worktree 隔离）"},
        },
        required=["name"],
    ),
    _tool_spec(
        "modot_fork_conversation",
        "supervision",
        "【首选多会话协同入口】在左栏当前项目/父会话下新建一条可见的独立协同会话，支持并发多开（单父最多 8 路）、独立生命周期与多轮追问讨论，可指定由其他引擎或 API 模型（如 Codex、Grok、WorkBuddy、DeepSeek、Claude、Gemini 等）执行。既适用于平行开发代码（Git 项目设 worktree=true 自动隔离 Worktree），也适用于纯讨论、方案会诊、创意头脑风暴与多模型意见征集（纯讨论或非 Git 项目请传 worktree=false，非 Git 目录会自动静默跳过 Worktree）。凡用户要求「开几个会话 / 新建会话 / 另开会话 / 多模型讨论 / 内部会诊 / 让其他几家 Agent 或 API 给意见一起讨论」，必须使用本工具新建左栏可见会话，并配合 modot_wait_for_conversations、modot_read_conversation 与 modot_send_to_conversation 完成多轮内部讨论与汇总，切勿改用 modot_create_subtask。",
        {
            "title": {"type": "string", "minLength": 1, "maxLength": 100, "description": "新会话简明标题（将直接显示在左侧栏）"},
            "task": {"type": "string", "minLength": 1, "description": "交给新会话执行的完整任务要求、讨论议题、角色视角或验收口径"},
            "engine": {"type": "string", "description": "可选：执行引擎（api / agy / codex / workbuddy / grok / claude / cursor / gemini / copilot / kimi / qwen / opencode / qoder）"},
            "model": {"type": "string", "description": "可选：模型名或 API 档案名称/ID（例如 deepseek-flash、grok-4.7、claude-fable-5-2）"},
            "effort": {"type": "string", "description": "可选：思考强度（按目标引擎与模型规则，如 off / none / minimal / low / medium / high / xhigh / max / ultra / persistent；留空跟随 CLI 默认）"},
            "project_id": {"type": "string", "description": "可选：跨项目派单时指定目标项目 ID 或名称（省略默认当前项目；跨项目受 dispatchPolicy.allowAutonomousCrossProject 控制）"},
            "mode": {"type": "string", "enum": ["handoff", "fork"], "description": "默认 handoff（干净交接，推荐）；fork=同项目冻结分支"},
            "worktree": {"type": "boolean", "description": "可选：Git 项目并行改码时传 true（默认）自动隔离独立 Git Worktree；纯讨论、方案评审、调研或非 Git 项目请传 false（非 Git 目录会自动静默跳过 Worktree）"},
            "start": {"type": "boolean", "description": "创建后是否立即启动，默认 true"},
        },
        required=["title", "task"],
    ),
    _tool_spec(
        "modot_create_subtask",
        "supervision",
        "【仅限 1~2 个轻量一次性后台辅助任务】派发不占左栏的隐藏隔离子 Agent（适合极少数单次只读排查或独立单点补丁）。重要限制：① 不显示在左侧项目会话栏；② 仅限一次性执行，无法通过 modot_send_to_conversation 追问或多轮讨论；③ 单父并发硬上限仅 2 项（超出自动排队阻塞）；④ 与父轮次生命周期强绑定，父轮次结束或中断会立即终止/取消。凡用户要求「开几个会话 / 新建会话 / 多模型讨论 / 内部会诊 / 让其他引擎提意见」或需要 >2 路并行顾问时，请务必改用 modot_fork_conversation，切勿使用本工具。",
        {
            "goal": {"type": "string", "minLength": 1, "description": "一次性子任务清晰目标与完成标准"},
            "kind": {"type": "string", "enum": ["report", "code"], "description": "report=轻量只读排查，code=Git 快照隔离改码"},
            "engine": {"type": "string", "description": "可选：目标引擎（api / agy / codex / workbuddy / grok / claude / cursor / gemini / copilot / kimi / qwen / opencode / qoder），默认继承当前主引擎"},
            "model": {"type": "string", "description": "可选：模型名或 API 档案 ID/名称（如 deepseek、grok-4.7、gemini-4-neon）"},
            "effort": {"type": "string", "description": "可选：思考强度（按目标引擎与模型规则，如 off / none / minimal / low / medium / high / xhigh / max / ultra / persistent；留空跟随 CLI 默认）"},
            "resource_ids": {"type": "array", "items": {"type": "string"}, "description": "可选：允许访问的资源 ID 列表"},
        },
        required=["goal"],
    ),
    _tool_spec(
        "modot_send_to_conversation",
        "supervision",
        "向指定子会话/协同会话发送跟进消息或返工纠偏指令（rework=true 时在左栏递增返工计数并高亮提醒）。",
        {
            "conversation_id": {"type": "string", "minLength": 1},
            "message": {"type": "string", "minLength": 1, "description": "精准的纠偏或补充指令"},
            "rework": {"type": "boolean", "description": "是否标记为监督返工指令，默认 false"},
            "mode": {"type": "string", "enum": ["queued", "steer"], "description": "queued=排队，steer=步边界即时纠偏"},
            "cross_project": {"type": "boolean", "description": "目标是否属于另一项目，默认 false"},
        },
        required=["conversation_id", "message"],
    ),
    _tool_spec(
        "modot_list_conversations",
        "supervision",
        "列出当前项目或全局可访问的会话、引擎归属、实时状态与监督父子关系（始终附带 currentConversationId，支持 include_self=true 包含当前自身会话）。",
        {
            "query": {"type": "string"},
            "scope": {"type": "string", "enum": ["project", "all"]},
            "project_id": {"type": "string"},
            "include_self": {"type": "boolean", "description": "是否把当前自身会话也包含在列表中（带 isCurrent: true），默认 false"},
        },
    ),
    _tool_spec(
        "modot_read_conversation",
        "supervision",
        "读取指定会话的最新进度摘要、回复正文与实时运行态。传 conversation_id='self'（或留空）可直接读取当前自身会话的完整历史；翻页传 generation + before；续读截断长回复传 generation + position + offset。",
        {
            "conversation_id": {"type": "string", "description": "目标会话 ID，传 'self' 或留空即可读取当前自身会话历史"},
            "generation": {"type": "string", "description": "翻页或续读截断回复时传入上次返回的 generation"},
            "before": {"type": "integer", "minimum": 0, "description": "向更早历史翻页时传入上次返回的 nextBefore（需配 generation）"},
            "position": {"type": "integer", "minimum": 0, "description": "续读单条截断长回复时传入该条消息的 position（需配 generation 与 offset）"},
            "offset": {"type": "integer", "minimum": 0, "description": "续读单条截断长回复的字符偏移量（传上次返回的 nextOffset，需配 position + generation）"},
            "cross_project": {"type": "boolean", "description": "目标会话是否属于其他项目"},
            "wait_ms": {"type": "integer", "minimum": 0, "maximum": READ_CONVERSATION_MAX_WAIT_MS, "description": "可选：若对方正在运行则最多等待的毫秒数（0~30000）"},
        },
    ),
    _tool_spec(
        "modot_inspect_conversation_diff",
        "supervision",
        "只读巡检目标子会话的 Worktree Git 变更摘要（diff --stat）、关键代码补丁、最新回复结论与最近检查状态，避免把冗长聊天记录全吞进上下文。",
        {
            "conversation_id": {"type": "string", "minLength": 1},
            "max_patch_chars": {"type": "integer", "minimum": 500, "maximum": 32000, "description": "最多返回的补丁字符数，默认 8000"},
            "include_untracked": {"type": "boolean", "description": "是否列出新增未追踪文件，默认 true"},
        },
        required=["conversation_id"],
    ),
    _tool_spec(
        "modot_wait_for_conversations",
        "supervision",
        "事件驱动挂起等待一个或多个子会话完成一轮运行、失败或进入待审批态（0 Token 空转，避免手动轮询）。单次等待上限 150 秒（默认 120 秒），以避开外部 CLI MCP 客户端的 3 分钟硬超时；若返回 timedOut=true 且仍有会话在运行，直接再次调用本工具继续等待即可。",
        {
            "conversation_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8},
            "timeout_ms": {
                "type": "integer",
                "minimum": 1000,
                "maximum": WAIT_CONVERSATIONS_MAX_TIMEOUT_MS,
                "description": "最长等待毫秒数，默认 120000，硬上限 150000（若仍未全部完成，再次调用本工具续等即可）",
            },
            "wait_all": {"type": "boolean", "description": "false=任意一个进入终态/待审批即唤醒（默认）；true=全部完成后返回"},
        },
        required=["conversation_ids"],
    ),

    # ── 2. Computer Use 与内置浏览器 ──
    _tool_spec(
        "desktop_list_targets",
        "desktop",
        "列出当前桌面窗口与 Modot 内置浏览器标签页。建议传 query 按应用名或标题筛选。",
        {
            "query": {"type": "string"},
            "include_browser_tabs": {"type": "boolean"},
            "include_minimized": {"type": "boolean"},
        },
    ),
    _tool_spec(
        "desktop_open_page",
        "desktop",
        "在 Modot 内置浏览器新建隔离标签页并打开网址（不抢主桌面键鼠）。",
        {
            "url": {"type": "string", "minLength": 1},
            "highlight_label": {"type": "string"},
        },
        required=["url"],
    ),
    _tool_spec(
        "desktop_observe",
        "desktop",
        "观测桌面窗口或内置浏览器标签页的控件树、正文、单窗截图与本地 OCR；支持 coordinate_grid 叠加 0-1000 网格及 zoom_norm 局部高清放大精校。",
        {
            "target_id": {"type": "string", "minLength": 1},
            "capture": {"type": "string", "enum": ["none", "region", "window"]},
            "crop_bounds": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
            "element_id": {"type": "string"},
            "max_nodes": {"type": "integer", "minimum": 10, "maximum": 400},
            "ocr": {"type": "string", "enum": ["auto", "always", "off"]},
            "zoom_scale": {"type": "number", "minimum": 1.0, "maximum": 3.0},
            "coordinate_grid": {"type": "boolean", "description": "是否在原图叠加 0-1000 归一化坐标网格"},
            "zoom_norm": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 3, "description": "局部高清放大精校 [norm_x, norm_y]（可选第 3 项半径 40-450），网格仍显示原整窗真实 0-1000 坐标"},
            "auto_restore": {"type": "boolean", "description": "若目标桌面窗口处于最小化状态，观测前是否自动还原显示"},
        },
        required=["target_id"],
    ),
    _tool_spec(
        "desktop_act",
        "desktop",
        "对桌面窗口或内置浏览器执行动作（支持 Skydive 宏链、局部 Diff 回传、无侵入标注、最小化还原与动鼠标/Esc 秒让接管）。常用 action：click / double_click / right_click / click_text / right_click_text / context_menu(原子右键+menu_item) / type_text / paste_text(剪贴板防吃字) / set_value / press_key / keypress / hotkey / scroll / scroll_read / scroll_until(本地0-Token翻页至目标时间/文本) / drag(支持 from_norm/to_norm) / restore(还原最小化窗口) / sequence / batch(配 input_steps，支持 assert_changed 变化断言与 paste_text) / annotate(无侵入屏幕高亮框指路，不抢键鼠)。强烈推荐配合 observe_after='diff' 仅回传变化 ROI 省 70%+ 视觉 Token。",
        {
            "target_id": {"type": "string", "minLength": 1},
            "action": {"type": "string"},
            "snapshot_version": {"type": "string"},
            "element_id": {"type": "string"},
            "name": {"type": "string"},
            "value": {"type": "string"},
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "norm_x": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "0-1000 归一化横坐标"},
            "norm_y": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "0-1000 归一化纵坐标"},
            "from_xy": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "drag 起点坐标 [x, y]"},
            "to_xy": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "drag 终点坐标 [x, y]"},
            "from_norm": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "drag 起点归一化坐标 [norm_x, norm_y]"},
            "to_norm": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "drag 终点归一化坐标 [norm_x, norm_y]"},
            "from_x": {"type": "integer", "description": "drag 起点 x（兼容别名）"},
            "from_y": {"type": "integer", "description": "drag 起点 y（兼容别名）"},
            "to_x": {"type": "integer", "description": "drag 终点 x（兼容别名）"},
            "to_y": {"type": "integer", "description": "drag 终点 y（兼容别名）"},
            "text": {"type": "string"},
            "type_text": {"type": "string"},
            "press_enter": {"type": "boolean"},
            "draft_only": {"type": "boolean", "description": "仅粘贴并读回核对输入框草稿，强制禁止按回车发送"},
            "select_all": {"type": "boolean"},
            "verify_before_enter": {"type": "boolean"},
            "input_method": {"type": "string", "enum": ["auto", "paste", "keys"]},
            "menu_item": {"type": "string"},
            "observe_after": {"type": "string", "enum": ["none", "diff", "region", "window"], "description": "动作后观测模式；推荐 diff 仅回传变化局部图（无变化不传图）"},
            "anchor_text": {"type": "string"},
            "occurrence": {"type": "integer", "minimum": 0},
            "exact": {"type": "boolean"},
            "key": {"type": "string"},
            "delta": {"type": "integer"},
            "direction": {"type": "string", "enum": ["up", "down"]},
            "pages": {"type": "integer", "minimum": 1, "maximum": 20},
            "stop_text": {"type": "string"},
            "stop_regex": {"type": "string"},
            "duration_ms": {"type": "integer", "minimum": 0, "maximum": 60000, "description": "action=annotate 屏幕引导标注时长（毫秒，0=清除）"},
            "auto_restore": {"type": "boolean", "description": "若目标桌面窗口处于最小化状态，操作前是否自动还原显示"},
            "region_bounds": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
            "input_steps": {"type": "array", "items": {"type": "object"}},
            "highlight_label": {"type": "string"},
            "may_write_disk": {"type": "boolean"},
            "save_destination": {"type": "string"},
        },
        required=["target_id"],
    ),
    _tool_spec(
        "desktop_wait",
        "desktop",
        "等待桌面文件就绪、弹窗关闭、控件变化或用户交回控制权。",
        {
            "target_id": {"type": "string", "minLength": 1},
            "until": {"type": "string", "enum": ["file_ready", "dialog_closed", "control_changed", "user_resumed"]},
            "watch_path": {"type": "string"},
            "element_id": {"type": "string"},
            "timeout_ms": {"type": "integer", "minimum": 500, "maximum": 300000},
        },
        required=["target_id", "until"],
    ),
    _tool_spec(
        "desktop_request_input",
        "desktop",
        "暂停并请用户亲自完成当前桌面/登录步骤，或经用户同意通过 UAC 临时提权。",
        {
            "target_id": {"type": "string", "minLength": 1},
            "reason": {"type": "string", "minLength": 1},
            "mode": {"type": "string", "enum": ["human_step", "elevated_uac"]},
            "resume_hint": {"type": "string"},
        },
        required=["target_id", "reason"],
    ),

    # ── 3. Modot 已装插件与第三方 MCP 二级代理 ──
    _tool_spec(
        "modot_inspect_plugin_tools",
        "plugins",
        "列出当前会话在 Modot 中已安装并授权的插件与第三方 MCP 工具（如 GitHub、Notion 等）。不传 plugin_id 时列出所有可用插件及 server 名称；传入 plugin_id（可选 server）时列出该服务下的工具与 schema_hash。",
        {
            "plugin_id": {"type": "string", "description": "可选：查看指定插件 ID 的工具列表；留空则枚举全部已装插件"},
            "server": {"type": "string", "description": "可选：插件内的 MCP 服务名（留空时自动选首个服务）"},
            "query": {"type": "string", "description": "可选：按名称或说明筛选插件/工具"},
        },
    ),
    _tool_spec(
        "modot_call_plugin_tool",
        "plugins",
        "经由 Modot 后端安全代理调用已授权的插件或第三方 MCP 工具，保留 Modot 审批与审计记录。server 与 schema_hash 留空时由 Modot 自动从该插件查询补全。",
        {
            "plugin_id": {"type": "string", "minLength": 1},
            "tool": {"type": "string", "minLength": 1},
            "server": {"type": "string", "description": "可选：MCP 服务名（留空自动匹配）"},
            "schema_hash": {"type": "string", "description": "可选：工具声明指纹（留空自动核对）"},
            "arguments": {"type": "object"},
        },
        required=["plugin_id", "tool"],
    ),
    _tool_spec(
        "modot_list_skills",
        "plugins",
        "列出当前会话在 Modot 中可用的本地技能（~/.harness/skills 与当前授权项目 .harness/skills）以及本轮已启用插件提供的技能（仅返回允许模型调用且兼容的技能清单，不含正文；需读正文请调 modot_read_skill）。",
        {
            "query": {"type": "string", "description": "可选：按技能名称、说明或插件名关键词筛选"},
        },
    ),
    _tool_spec(
        "modot_read_skill",
        "plugins",
        "按名称读取 Modot 本地技能或本轮已启用插件技能的完整 SKILL.md 正文（只读，严格遵守本轮插件授权与 disable-model-invocation 策略；超长正文可按 offset 分页续读，本地技能续页请一并传入上一页返回的 source_token）。",
        {
            "name": {"type": "string", "minLength": 1, "description": "技能名称（由 modot_list_skills 返回）"},
            "plugin_id": {"type": "string", "description": "可选：读取插件技能时传入该技能所属的 plugin_id；留空则读取本地技能"},
            "offset": {"type": "integer", "minimum": 0, "description": "可选：字符偏移量（分页续读时传入上次返回的 nextOffset，默认 0）"},
            "source_token": {"type": "string", "description": "可选：本地技能分页续读（offset > 0）时传入上一页返回的 source_token 以校验版本一致性"},
        },
        required=["name"],
    ),

    # ── 4. Modot 跨引擎共享记忆 ──
    _tool_spec(
        "modot_read_memory",
        "memory",
        "读取当前项目与会话在 Modot 中维护的共享记忆树（跨引擎共享：AGY/Codex/WorkBuddy/内置模型互通；子会话与一次性子任务自动只读继承父会话记忆）。",
        {
            "query": {"type": "string", "description": "可选：按关键词过滤记忆节点"},
            "scope": {"type": "string", "enum": ["all", "project", "session"]},
            "include_retired": {"type": "boolean", "description": "可选：是否包含已停用/删除（retired）的记忆节点，默认 false"},
        },
    ),
    _tool_spec(
        "modot_write_memory",
        "memory",
        "向 Modot 跨引擎共享记忆树写入或更新一条长期有效的经验/约定/项目背景。",
        {
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "body": {"type": "string", "minLength": 1, "maxLength": 8000},
            "scope": {"type": "string", "enum": ["session", "project"], "description": "默认 project（无项目时回退 session）"},
            "node_id": {"type": "string", "description": "可选：更新已有记忆节点时传入"},
        },
        required=["title", "body"],
    ),
    _tool_spec(
        "modot_delete_memory",
        "memory",
        "停用/删除当前会话内的一条会话共享记忆节点（标记为 retired，不再出现在默认读取中，保留审计版本）。",
        {
            "node_id": {"type": "string", "minLength": 1, "description": "要停用/删除的会话记忆节点 ID"},
        },
        required=["node_id"],
    ),

    # ── 5. 工作间、产物卡与应用预览 ──
    _tool_spec(
        "modot_publish_artifact",
        "workroom",
        "将报告、文档、代码或图表发布为 Modot 正文内联产物卡并支持右侧栏即时预览。",
        {
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "content": {"type": "string", "minLength": 1},
            "mime_type": {"type": "string", "description": "如 text/markdown、text/html、application/json，默认 text/markdown"},
            "filename": {"type": "string", "description": "可选：建议文件名"},
        },
        required=["title", "content"],
    ),
    _tool_spec(
        "modot_open_workroom_file",
        "workroom",
        "在 Modot 右侧标签页直接打开指定文件供用户查看或审阅。",
        {
            "path": {"type": "string", "minLength": 1},
            "line": {"type": "integer", "minimum": 1},
        },
        required=["path"],
    ),
    _tool_spec(
        "modot_start_application",
        "workroom",
        "通过 Modot 应用托管拉起本地开发/预览服务并可选一键在右侧内置浏览器打开（需在托管 Git 项目的功能分支或 Worktree 会话内调用；受保护主分支如 main/master 请先派发 Worktree 会话；argv 首项为 python 时自动解析至内置 Python）。",
        {
            "argv": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "description": "启动命令数组，参数中必须包含 {port} 占位符（例如 [\"python\", \"-m\", \"http.server\", \"{port}\", \"--bind\", \"127.0.0.1\"]）",
            },
            "resource_id": {"type": "string", "description": "可选：目标代码资料 ID（留空自动取当前会话主目录）"},
            "directory": {"type": "string"},
            "env": {"type": "object"},
            "open_in_browser": {"type": "boolean"},
            "requested_port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "ready_path": {"type": "string"},
            "entry_path": {"type": "string"},
            "name": {"type": "string"},
        },
        required=["argv"],
    ),
    _tool_spec(
        "modot_test_workroom",
        "workroom",
        "列出、读取、保存或删除 Modot 测试工作间里的测试场景模板（项目内自定义场景默认在同项目会话间共享，且父会话可只读读取子会话保存的场景）。新建场景时 scenario_id 请留空由系统生成。",
        {
            "operation": {"type": "string", "enum": ["list", "read", "save", "delete"]},
            "scenario_id": {"type": "string"},
            "definition": {"type": "object"},
            "expected_version": {"type": "string", "description": "更新/删除已有场景时传入上次读取到的 version 哈希字符串"},
        },
        required=["operation"],
    ),

    # ── 6. Atlas 4D 架构图谱 ──
    _tool_spec(
        "modot_atlas_show_graph",
        "atlas",
        "查询当前项目的 Modot Atlas 4D 架构图谱摘要、模块关系与待标注状态。",
        {
            "focus": {"type": "string", "description": "可选：聚焦的模块或路径"},
        },
    ),
    _tool_spec(
        "modot_atlas_record_turn",
        "atlas",
        "仅在绑定 Git 的代码仓库完成实质性源码修改收尾时顺手调用一次，向 Modot Atlas 写入人类可读的改动标题与前后行为摘要；纯运行、只读排查或非 Git 目录请勿调用，也无需每次微调重复调用。",
        {
            "title": {"type": "string", "minLength": 1},
            "summary": {"type": "string", "minLength": 1},
            "kind": {"type": "string", "enum": ["behavior", "fix", "architecture"]},
            "before_after": {"type": "string"},
            "flows": {"type": "array", "items": {"type": "string"}, "description": "关键调用链路摘要（后端自动映射为 Atlas 结构化链路）"},
            "risks": {"type": "array", "items": {"type": "string"}, "description": "潜在风险说明（后端自动映射为 Atlas 结构化风险条目）"},
        },
        required=["title", "summary", "kind"],
    ),

    # ── 7. 定时任务（保留强制人工审卡） ──
    _tool_spec(
        "modot_list_scheduled_tasks",
        "schedules",
        "查看 Modot 中已配置的定时任务计划与最近执行记录。",
        {},
    ),
    _tool_spec(
        "modot_create_scheduled_task",
        "schedules",
        "申请创建一条 Modot 定时任务（强制弹出 Modot 人工审卡确认，即使在完全访问权限下也必须经人工点击批准；可选指定更经济的模型档案或外部 CLI 引擎）。支持直接传 instructions/frequency/time，或传 prompt + schedule 对象。",
        {
            "title": {"type": "string", "minLength": 1, "description": "1~100 字计划标题"},
            "instructions": {"type": "string", "minLength": 1, "description": "每次定时触发执行的任务说明（也可传 prompt）"},
            "prompt": {"type": "string", "description": "instructions 的兼容别名"},
            "frequency": {"type": "string", "enum": ["once", "daily", "weekly", "event"], "description": "执行频率：once / daily / weekly / event（外部事件触发）"},
            "time": {"type": "string", "description": "触发时间 HH:MM（24 小时制，如 09:30；frequency=event 时可省略）"},
            "event_topic": {"type": "string", "description": "frequency=event 时可选：订阅的事件主题名（如 build.finished，留空则仅按 planId 触发）"},
            "date": {"type": "string", "description": "frequency=once 时的日期 YYYY-MM-DD"},
            "weekday": {"type": "integer", "minimum": 0, "maximum": 6, "description": "frequency=weekly 时的星期整数：0=周日, 1=周一, 2=周二, 3=周三, 4=周四, 5=周五, 6=周六"},
            "timezone": {"type": "string", "description": "可选：IANA 时区（如 Asia/Shanghai）"},
            "schedule": {"type": "object", "description": "兼容别名对象，可含 frequency/kind、time、date、weekday、timezone"},
            "model_profile_id": {"type": "string", "description": "可选：API 档案 ID 或 cli:<engine>:<model>"},
            "engine": {"type": "string", "description": "可选：指定外部 CLI 引擎（agy / codex / workbuddy）"},
            "project_id": {"type": "string"},
            "enabled": {"type": "boolean"},
        },
        required=["title"],
    ),
    _tool_spec(
        "modot_delete_scheduled_task",
        "schedules",
        "申请永久删除一条 Modot 定时任务（强制弹出 Modot 人工审卡确认，并可由用户决定是否一并删除关联定时会话）。",
        {
            "plan_id": {"type": "string", "minLength": 1, "description": "要删除的定时任务计划 ID（由 modot_list_scheduled_tasks 返回）"},
            "delete_conversation": {"type": "boolean", "description": "是否默认勾选同时删除关联定时会话，默认 true（用户可在审卡里改选）"},
            "expected_revision": {"type": "integer", "description": "可选：计划修订版本号"},
        },
        required=["plan_id"],
    ),

    # ── 8. 副核心与 Worker 插件 ──
    _tool_spec(
        "modot_inspect_worker_plugins",
        "workers",
        "列出 Modot 中可用的副核心/专项 Worker 插件及其委派契约。",
        {},
    ),
    _tool_spec(
        "modot_delegate_plugin_worker",
        "workers",
        "把专项任务委派给 Modot 中已启用的副核心/Worker 插件。",
        {
            "worker_id": {"type": "string", "minLength": 1},
            "goal": {"type": "string", "minLength": 1},
            "arguments": {"type": "object"},
        },
        required=["worker_id", "goal"],
    ),
]


def _desktop_tools_disabled() -> bool:
    return str(os.environ.get("MODOT_DISABLE_DESKTOP_TOOLS") or "").strip().lower() in {"1", "true", "yes", "on"}


def enabled_tools(groups: list[str] | set[str] | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """按启用的能力组筛选 MCP 工具清单，返回标准 MCP tools/list 条目（不含内部 group 字段）。"""
    allowed = set(groups) if groups is not None else set(DEFAULT_ENABLED_GROUPS)
    if _desktop_tools_disabled():
        allowed.discard("desktop")
    out = []
    for item in TOOL_CATALOG:
        if item["group"] in allowed:
            out.append({
                "name": item["name"],
                "description": item["description"],
                "inputSchema": item["inputSchema"],
            })
    return out


def parse_groups_env(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        groups = list(DEFAULT_ENABLED_GROUPS)
    else:
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        valid = [p for p in parts if p in CAPABILITY_GROUPS]
        groups = valid or list(DEFAULT_ENABLED_GROUPS)
    if _desktop_tools_disabled():
        groups = [g for g in groups if g != "desktop"]
    return groups


_DEFAULT_MCP_IMAGE_TARGET_B64 = 32_000
_DEFAULT_MCP_IMAGE_HARD_CAP_B64 = 96_000


def _split_data_url(raw: str) -> tuple[str, str] | None:
    s = str(raw or "")
    if not s.startswith("data:image/") or "," not in s:
        return None
    header, b64 = s.split(",", 1)
    mime = "image/png"
    if ";" in header:
        mime = header[5:header.index(";")] or "image/png"
    else:
        mime = header[5:] or "image/png"
    return (b64.strip(), mime) if b64.strip() else None


def _compact_mcp_image(
    b64: str,
    mime: str,
    *,
    target_b64: int | None = None,
    hard_cap_b64: int | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """压缩超大 MCP 截图块（避免 macOS Retina PNG / 大窗截图在外部 CLI 如 Codex 引发回执过载）。"""
    env_cap = os.environ.get("MODOT_MCP_MAX_IMAGE_B64", "").strip()
    eff_target = int(target_b64 if target_b64 is not None else _DEFAULT_MCP_IMAGE_TARGET_B64)
    eff_cap = int(hard_cap_b64 if hard_cap_b64 is not None else _DEFAULT_MCP_IMAGE_HARD_CAP_B64)
    if env_cap.isdigit() and int(env_cap) >= 4096:
        eff_cap = int(env_cap)
        eff_target = min(eff_target, eff_cap)

    if len(b64) <= eff_target:
        return b64, mime, {}

    best_b64 = b64
    best_mime = mime
    best_meta: dict[str, Any] = {}
    try:
        from PIL import Image

        raw_bytes = base64.b64decode(b64, validate=False)
        with Image.open(io.BytesIO(raw_bytes)) as src:
            if src.mode in {"RGBA", "LA"} or (src.mode == "P" and "transparency" in src.info):
                rgba = src.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (25, 24, 23))
                bg.paste(rgba, mask=rgba.split()[-1])
                base_rgb = bg
            else:
                base_rgb = src.convert("RGB")
            for max_edge, quality in ((960, 78), (720, 70), (560, 62), (440, 56)):
                img = base_rgb
                w, h = img.size
                if max(w, h) > max_edge:
                    scale = max_edge / float(max(w, h))
                    nw = max(1, int(round(w * scale)))
                    nh = max(1, int(round(h * scale)))
                    img = img.resize((nw, nh), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                cand_bytes = buf.getvalue()
                cand_b64 = base64.b64encode(cand_bytes).decode("ascii")
                if len(cand_b64) < len(best_b64):
                    best_b64 = cand_b64
                    best_mime = "image/jpeg"
                    best_meta = {
                        "mime": "image/jpeg",
                        "format": "JPEG",
                        "bytes": len(cand_bytes),
                        "width": img.size[0],
                        "height": img.size[1],
                        "mcpCompacted": True,
                    }
                if len(best_b64) <= eff_target:
                    break
    except Exception:
        pass

    if len(best_b64) > eff_cap:
        return "", best_mime, {
            "imageOmitted": True,
            "imageOmittedReason": "payload_too_large_for_mcp",
            "originalBase64Chars": len(b64),
        }
    return best_b64, best_mime, best_meta


def _sanitize_and_extract_mcp_images(outcome: Any) -> tuple[Any, list[dict[str, Any]]]:
    """递归剥离所有嵌套 `data_url`/`dataUrl`/`imageBase64` 字段，并转为压缩后的标准 MCP image 块。"""
    extracted: list[tuple[str, str, dict[str, Any] | None]] = []

    def _walk(node: Any) -> Any:
        if isinstance(node, list):
            return [_walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        out_d: dict[str, Any] = {}
        node_mime = str(node.get("mimeType") or node.get("mime") or "image/png")
        for k, v in node.items():
            if k in {"data_url", "dataUrl"} and isinstance(v, str):
                sp = _split_data_url(v)
                if sp is not None:
                    extracted.append((sp[0], sp[1], out_d))
                    continue
            if k == "imageBase64" and isinstance(v, str) and v.strip():
                extracted.append((v.strip(), node_mime, out_d))
                continue
            out_d[k] = _walk(v)
        return out_d

    sanitized = _walk(outcome)
    image_blocks: list[dict[str, Any]] = []
    for raw_b64, raw_mime, holder in extracted[:2]:
        c_b64, c_mime, meta = _compact_mcp_image(raw_b64, raw_mime)
        if holder is not None and meta:
            holder.update(meta)
        if c_b64:
            image_blocks.append({"type": "image", "data": c_b64, "mimeType": c_mime})
    return sanitized, image_blocks


class ModotMcpServer:
    """无状态 JSON-RPC 2.0 MCP 服务端（支持远程 HTTP 回调 Modot 后端或本地注入 handler 单测）。"""

    def __init__(
        self,
        *,
        groups: list[str] | None = None,
        call_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        endpoint: str = "",
        token: str = "",
        conversation_id: str = "",
        run_id: str = "",
        timeout_sec: float = 290.0,
    ) -> None:
        raw_groups = list(groups) if groups is not None else parse_groups_env(os.environ.get("MODOT_MCP_GROUPS"))
        if _desktop_tools_disabled():
            raw_groups = [g for g in raw_groups if g != "desktop"]
        self.groups = raw_groups
        self.endpoint = endpoint or os.environ.get("MODOT_MCP_URL", "")
        self.token = token or os.environ.get("MODOT_MCP_TOKEN", "")
        self.conversation_id = conversation_id or os.environ.get("MODOT_CONVERSATION_ID", "")
        self.run_id = run_id or os.environ.get("MODOT_RUN_ID", "")
        self.timeout_sec = float(timeout_sec)
        self._call_handler = call_handler
        self._allowed_names = {t["name"] for t in enabled_tools(self.groups)}

    def _invoke_remote(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self.endpoint or not self.token:
            return {
                "ok": False,
                "error": "Modot Local MCP 尚未配置运行后端地址或鉴权 Token，请从 Modot 桌面端启动或复制最新外部接入配置。",
            }
        payload = {
            "tool": tool_name,
            "arguments": arguments if isinstance(arguments, dict) else {},
            "conversationId": self.conversation_id or None,
            "runId": self.run_id or None,
        }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Mcp-Token": self.token,
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout_sec) as resp:
                raw = resp.read(4 * 1024 * 1024)
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                return parsed if isinstance(parsed, dict) else {"ok": True, "result": parsed}
        except urllib.error.HTTPError as err:
            try:
                body = json.loads(err.read(32768).decode("utf-8", errors="replace"))
                if isinstance(body, dict):
                    return dict(body, ok=False, httpStatus=err.code)
            except Exception:
                pass
            return {"ok": False, "httpStatus": err.code, "error": f"Modot 后端拒绝调用（HTTP {err.code}）"}
        except Exception as exc:
            return {"ok": False, "error": f"连接运行中的 Modot 后端失败：{exc}"}

    def invoke_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name not in self._allowed_names:
            return {
                "ok": False,
                "code": "tool_not_enabled",
                "error": f"工具「{tool_name}」未在当前 Modot Local MCP 能力组中启用（已启用组：{', '.join(self.groups)}）。",
            }
        clean_args = dict(arguments) if isinstance(arguments, dict) else {}
        if tool_name == "modot_wait_for_conversations":
            raw_timeout = clean_args.get("timeout_ms")
            if raw_timeout is None:
                clean_args["timeout_ms"] = WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS
            else:
                try:
                    t_ms = int(raw_timeout)
                except (TypeError, ValueError):
                    t_ms = WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS
                if t_ms <= 0:
                    t_ms = WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS
                clean_args["timeout_ms"] = max(1000, min(t_ms, WAIT_CONVERSATIONS_MAX_TIMEOUT_MS))
        if tool_name == "modot_read_conversation" and clean_args.get("wait_ms") is not None:
            try:
                w_ms = int(clean_args["wait_ms"])
            except (TypeError, ValueError):
                w_ms = 0
            clean_args["wait_ms"] = max(0, min(w_ms, READ_CONVERSATION_MAX_WAIT_MS))
        if self._call_handler is not None:
            return self._call_handler(tool_name, clean_args)
        return self._invoke_remote(tool_name, clean_args)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 JSON-RPC 2.0 消息；通知类消息返回 None。"""
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if not isinstance(method, str):
            if req_id is None:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Missing method"}}

        # 通知类消息无需响应
        if req_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto if client_proto else PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": enabled_tools(self.groups)},
            }
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments")
            if not isinstance(args, dict):
                args = {}
            outcome = self.invoke_tool(name, args)
            is_err = not bool(outcome.get("ok", True))
            # 递归剥离所有嵌套截图 base64（image / diffImage / postObserve.image / imageBase64），
            # 对大图做自动压缩后以标准 MCP image 内容块回传，防止外部 CLI 遭遇回执过载。
            sanitized, image_blocks = _sanitize_and_extract_mcp_images(outcome)
            content: list[dict[str, Any]] = [
                {"type": "text", "text": json.dumps(sanitized, ensure_ascii=False)},
                *image_blocks,
            ]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": content,
                    "isError": is_err,
                },
            }
        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(server: ModotMcpServer | None = None) -> int:
    """运行标准 stdio 行分隔 JSON-RPC MCP 服务循环（兼容 Windows UTF-8 管道）。"""
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    srv = server or ModotMcpServer()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = srv.handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
