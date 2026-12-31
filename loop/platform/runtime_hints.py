"""Cross-platform executor prompt hints and tool-group metadata helpers."""
from __future__ import annotations

import os
import sys
from typing import Iterable


def media_group_metadata(media_tools: Iterable[str] | None) -> tuple[str, str]:
    """Build dynamic media tool-group hint and playbook text for advertised tools."""
    tools = set(media_tools or ())
    has_img = "generate_image" in tools
    has_vid = "generate_video" in tools
    has_tx = "transform_image" in tools
    hint_parts: list[str] = []
    if has_img:
        hint_parts.append("生图")
    if has_vid:
        hint_parts.append("生视频")
    if has_tx:
        hint_parts.append("改图（裁剪/缩放/转格式）")
    hint = f'media={"/".join(hint_parts)}；' if hint_parts else ""
    guide_parts: list[str] = []
    if has_img:
        guide_parts.append("生图用 generate_image")
    if has_vid:
        guide_parts.append("生视频用 generate_video（查询进度用 read_video_generation，取消用 cancel_video_generation）")
    if has_tx:
        guide_parts.append("图片变换（裁剪/缩放/转格式，需传入已有附件或已发布成果引用，不直接覆盖本地原文件）用 transform_image")
    missing = [label for flag, label in ((has_img, "生图"), (has_vid, "生视频")) if not flag]
    guide = "；".join(guide_parts) + "。" if guide_parts else ""
    if missing:
        guide += f'当前未配置{"/".join(missing)}模型，故未暴露对应生成工具（在设置中配置支持模型后可用）。'
    guide += "需要将成果落盘到项目目录或对 MP4 抽帧自检时，请按需打开 artifacts 工具组使用 read_artifact / export_artifact_to_project。"
    return hint, guide


def desktop_group_prompt_hint() -> str:
    """Return platform-appropriate prompt text for opening the desktop tool group."""
    if sys.platform == "win32":
        return (
            "\n需要查看、点击、测试 Windows 桌面应用、外部浏览器或 Modot 内置浏览器网页时，"
            '调 use_tool_group(group="desktop") 加载桌面操控工具与操作细则（勿声称无法操作桌面，也勿用终端搜安装目录代替观测）。'
        )
    return (
        "\n需要打开、查看、点击或测试 macOS 应用窗口或 Modot 内置浏览器网页时，"
        '调 use_tool_group(group="desktop") 加载桌面与内置浏览器操控工具（内置浏览器走独立通道不抢键鼠；'
        "外部 macOS 应用优先纯后台 AXUIElement/ScreenCaptureKit/Vision OCR，首次使用需在系统设置授权「辅助功能」与「屏幕录制」）。"
    )


def check_shell_hint() -> str:
    """Return the default shell invocation hint for isolated project checks."""
    return "powershell.exe -Command" if os.name == "nt" else "/bin/sh -c"


def prune_non_project_history_tools(groups: dict[str, set[str]], session_dir_name: str) -> None:
    """Discard project-only history tools for standalone conversations."""
    from .. import project_activity as _PA, projects as _P, workbench as W

    try:
        thread = _P.conversation(session_dir_name)
        if not _PA.project_id(thread):
            groups["history"].discard("read_project_activity")
    except W.Problem:
        pass


__all__ = [
    "check_shell_hint",
    "desktop_group_prompt_hint",
    "media_group_metadata",
    "prune_non_project_history_tools",
]
