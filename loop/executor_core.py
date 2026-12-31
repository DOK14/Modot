"""Native executor work records. No role coordinator, queues or worker lifecycle.

The session owns this state; code tools continue to own versions and receipts.
Recording work is optional and never schedules another model or grants access.
"""
# 主要引用方包括 `native_entry.py`。
from copy import deepcopy
import hashlib
import json
import os
import re
import sys
from urllib.parse import urlsplit

from . import code_service as C, evidence, workbench as W
from .tools import Tool
from .working_context import append_state_update, install as install_summary

_RE_META_TOOL_GROUP_MENTION = re.compile(r"use_tool_group\s*\([^)]*\)", re.I)
_RE_EXAMPLE_PAREN = re.compile(r"[（(]\s*(?:如|例如|比如)[^）)\n]{0,60}[）)]")
_RE_NEGATED_CLAUSE = re.compile(
    r"(?:故意)?(?:不提|不含|不要|不用|别|勿|无需|避免|禁止|不涉及|未提|不测|不碰|未触发|跳过|不要动)[^，。；！？\n]{0,28}",
    re.I,
)

_PRELOAD_GROUP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "media",
        re.compile(
            r"((?:生成|做|制作|画|裁剪|缩放|转换|查[看找]?|回查|找回|播放|打开).{0,8}(?:视频|图片|海报|插画|那条视频|视频任务)|(?:昨天|之前|刚才).{0,6}那?条?视频|文生视频|图生视频|文生图|生图|generate_video|generate_image|transform_image|read_video_generation|cancel_video_generation)",
            re.I,
        ),
    ),
    (
        "artifacts",
        re.compile(
            r"(草稿与产物|发布成果|导出产物|read_artifact|publish_artifact|export_artifact_to_project|inspect_project_work)",
            re.I,
        ),
    ),
    (
        "desktop",
        re.compile(
            r"((?:用|在|打开|启动|操作|操控|帮我点[击一下]*).{0,6}(?:内置浏览器|外部浏览器|网页|桌面应用|桌面窗口|(?<![a-z0-9])(?:excel|chrome|edge|firefox|safari)(?![a-z0-9]))|(?:看|读|查|翻|找|发|回)[一下个点]*.{0,4}(?:微信|qq|钉钉|飞书|(?<![a-z0-9])excel(?![a-z0-9]))|(?:看[看下]|查[看下]).{0,6}桌面.{0,6}窗口|computer\s*use|desktop_(?:list_targets|open_page|observe|act|wait))",
            re.I,
        ),
    ),
    (
        "workspace",
        re.compile(
            r"((?:建|创建|新建|切换|查看|管理|隔离|使用).{0,6}(?:工作树|worktree)|(?:导入|克隆).{0,4}仓库|(?:做|跑|执行|开始).{0,6}(?:代码图谱|图谱标注)|atlas_(?:annotate|annotation_plan|record_turn|pin_baseline))",
            re.I,
        ),
    ),
    (
        "debug",
        re.compile(
            r"((?:开启|启动|开始|用|做|跑|进入|进行).{0,6}(?:断点调试|单步调试|python\s*调试)|下断点|打断点|start_python_debug)",
            re.I,
        ),
    ),
    (
        "applications",
        re.compile(r"((?:启动|开启|起一个?|运行|停止|查看).{0,6}(?:本地预览|本地服务)|start_application)", re.I),
    ),
    (
        "workroom",
        re.compile(
            r"((?:打开|进入|使用|用|查看|建|创建|配置|复用).{0,6}(?:测试工作间|测试环境|测试场景模板)|test_workroom|review_test_environment)",
            re.I,
        ),
    ),
    (
        "history",
        re.compile(
            r"((?:另开|新开|新建|创建|交接|转发|切到|打开|多开).{0,8}(?:新?会话|新?对话|分支会话|另一个会话|跨项目会话|协同会话)"
            r"|开\s*[一二两三四五六七八九十几多\d]{1,3}\s*个?(?:新?会话|新?对话)"
            r"|(?:多\s*(?:模型|引擎|家|个?\s*agent).{0,6}(?:讨论|会诊|辩论|头脑风暴|提意见|给意见|给建议|评审)|(?:内部|跨会话|跨引擎)\s*(?:讨论|会诊|辩论))"
            r"|(?:查看|看看|读取|追踪|了解|同步).{0,8}(?:其他会话|另一个会话|别的会话|跨项目会话|会话进度)"
            r"|(?:给|向).{0,12}(?:会话|对话).{0,6}(?:发消息|发一条|转发|交接|补充)"
            r"|fork_conversation|send_to_conversation|list_project_conversations|read_shared_conversation|wait_for_conversations)",
            re.I,
        ),
    ),
    (
        "schedules",
        re.compile(
            r"(定时任务|定时计划|定时执行|定时巡检|定时提醒|定期跑|(?:再建|新建|加|改|删[掉除]?|取消|暂停|恢复).{0,6}(?:定时|日程|闹钟)|(?:再建|新建).{0,6}\d+\s*点|每天.{0,8}(?:点|跑|执行|检查|汇总)|每周.{0,8}(?:点|跑|执行|检查|汇总)|(?:list|create|run|toggle|delete)_scheduled_task|scheduled[_\s-]?task)",
            re.I,
        ),
    ),
    (
        "plugins",
        re.compile(
            r"((?:用|调[用取]?|通过|走|查[看询]?|列[出举]?|看[看下]?|检查|启用|运行).{0,8}(?:mcp|插件)|(?<![a-z0-9])mcp(?![a-z0-9])|(?:list_plugins|inspect_plugin_tools|call_plugin_tool))",
            re.I,
        ),
    ),
)

_DESKTOP_EXPLICIT_EXTERNAL_PATTERN = re.compile(
    r"(微信|钉钉|飞书|外部浏览器|computer\s*use"
    r"|(?<![a-z0-9])(?:wechat|qq|excel|word|powerpoint|ppt|wps|chrome|edge|firefox|safari)(?![a-z0-9])"
    r"|desktop_(?:list_targets|open_page|observe|act|wait|request_input))",
    re.I,
)


_DESKTOP_PLAYBOOK = (
    '先用 desktop_list_targets（优先传 query 精准筛选）定位目标，并区分三项能力：'
    'canObserve（能否观测）、canUiaControl（能否后台调用 Windows 控件）、isolatedInput（是否独立键鼠）。'
    'isolatedInput=false 仍可用 invoke/select/set_value 后台操作标准控件，无需抢真鼠标。'
    '用户指明外部窗口且要求不借鼠标时，直接瞄准该窗口；若外部浏览器 documentFound=false 或读不到网页行，如实说明暂未拿到可点网页行。'
    '内置浏览器打开网页（即便 0 标签）直接调 desktop_open_page(url)，需登录时用 desktop_request_input(mode="human_step") 请用户登录后继续，已有标签用 navigate。'
    '点击详情页后须再次 desktop_observe 核对 pageText/contentText 真实正文。'
    '面对微信/QQ/Qt/自绘画布：优先 desktop_observe(capture="window"/"region", ocr="auto")，'
    '【读内容以原图为准、OCR 仅作点击坐标索引】遇到贴边或 OCR 拆词/错字时直接看截图原图核对；'
    '【中文输入与发前核对】在自绘输入框打中文时在同一调用里用 click_text/click_at + type_text + select_all/press_enter 原子完成，'
    '默认走剪贴板粘贴并在回车前读回核对（verify_before_enter=true）；若被拦截（input_verification_failed），先看截图核查输入框内容，切勿盲目重试回车；'
    '【右键菜单原子连招】需要右键选「撤回/复制/删除」等菜单项时，务必传 right_click_text/right_click + menu_item 在同一次前台借用内完成，切勿拆成两步导致菜单因失焦收起；'
    '【长记录真翻页】用 scroll_read（支持 pages 最多 20 页，可传 stop_text/stop_regex 翻到目标时间分隔即停，配合 element_id+snapshot_version 或 region_bounds）；'
    '必须按 stopReason 如实汇报是否翻到目标时间，若 stopReason=scroll_no_effect 或 max_pages_reached 绝不可宣称已读完全部历史；'
    '需要动作后立即看结果时传 observe_after="window"/"region" 减少往返。'
    '【实时群聊/私聊代发护栏】在微信/QQ/钉钉/飞书等即时聊天软件中替用户回复时，除非用户明确指令直接发送，默认先模仿用户近期发言长度与口吻给出草稿，经用户确认后再发送。'
    '坐标点击须传 snapshot_version 防窗口变尺寸错点；unexpandedItems（opened=false）或画面中未点开的媒体/文件/卡片须如实说明未打开核验。'
    '标准界面优先 capture="none"，自绘/纯视觉按需 capture="region"/"window"；管理员窗口用 elevated_uac，外部写盘须传 may_write_disk=true 与 save_destination 且不得声称可回滚。'
)

_WORKSPACE_PLAYBOOK = (
    '同一工作树可承接多个任务，需要隔离或切回已有分支工作时用 manage_worktrees（多仓时传 resource_id，list 可查仓名与编号）。'
    '自动模式下首次写入、切分支或跑本机终端时，按项目原目录当前磁盘内容建工作树；切树后用相对路径在当前树核对，无需在原目录重复写入。'
)

_SUBTASKS_PLAYBOOK = (
    '派发 create_subtask 时 resource_ids 从 availableResources[].id 选取：'
    '多模块只读调研/梳理优先用 kind="report"（轻量、无需 expected_revision，无需目录可传 []）；'
    '独立代码修改用 kind="code"（传可写代码资源 ID 与 inspect_code(".") 的 projectRevision）。'
    '派发后可继续独立工作，或用 inspect_subtasks(wait_ms=30000) 回收结果；简单单文件读写或一两步查询直接自己完成，避免无谓拆派。'
)

_APPLICATIONS_PLAYBOOK = (
    '启动受控本地预览需处于完全访问档且目标在有 Git 版本的非保护功能分支（传 inspect_code(".") 的 projectRevision）。'
    'start_application 支持 directory（子目录如 frontend）与 env（受控环境变量，可写 PORT="{port}"），argv 或 env 中至少含一处 {port}；'
    '宿主自动核验进程归属与 IPv4/IPv6 回环（127.0.0.1 / ::1）HTTP 2xx。'
    '传 open_in_browser=true 可在就绪后一跳打开内置浏览器并返回 targetId（无需先单独调用 desktop_open_page）。'
    '排查报错或检查版本过期用 inspect_application（传 log_after=上次 logNext 增量读日志；stale=true 表示磁盘源码已更新）；结束时用 stop_application 回收进程。'
)

_DEBUG_PLAYBOOK = (
    'Python 断点调试需完全访问档且目录在有 Git 版本的非保护功能分支（传 projectRevision）。'
    'start_python_debug 支持 program（相对脚本路径）或 module（如 pytest / pkg.mod）二选一，可选 directory（子目录）与 python_path（"auto" 自动探测 .venv，或填工作区内相对路径）。'
    '跨文件断点/条件断点/只采样不中断日志断点均通过 breakpoints=[{file, line, condition?, hit_condition?, log_message?}] 配置，未捕获异常停驻传 exception_breakpoints=["uncaught"]。'
    '命中或 control_python_debug 单步后回执自带 stopContext（停驻行前后 5 行源码 + 顶层帧局部变量预览），仅需钻取深层对象时再调 collect_python_debug；结束后用 stop_python_debug 清理。'
)

_WORKROOM_PLAYBOOK = (
    'test_workroom(operation="list") 会按当前项目技术栈自动推荐置顶内置模板（含 Python、Node/TypeScript、本地接口契约断言、已有项目测试、Django、Sphinx）。'
    '内置模板只读，需修改时用 operation="save" 另存为任务场景，更新或删除（operation="delete"）带 expected_version；运行通过 run_project_check(scenario={id, version}, parameters=...) 执行。'
    '需要保留耗时准备材料时首次传 environment_id="new" 并写入 MODOT_TEST_ENV，随后用 review_test_environment(operation="list") 查看体积/创建时间/准备目录清单与淘汰策略，不用时显式 release 释放。'
)

_ARTIFACTS_PLAYBOOK = (
    '省略 artifact_id 调 read_artifact() 可列出本会话全部已发布成果摘要；需要发布交付报告或产物版本时调用 publish_artifact。'
    '对已完成的 MP4 成果，调 read_artifact(artifact_id=..., video={start_seconds, end_seconds, frame_count}) 可抽帧自检画面。'
    '需要将满意成果落盘到项目时，调 export_artifact_to_project(artifact_id, relative_path) 走标准可回滚暂存写入（对 MP4 传 frame_seconds 可直接导出无水印单帧封面图，覆盖已有文件须显式 replace_existing=true）。'
    '如需图片变换（以及已配置对应模型时的生图/生视频），请按需打开 media 工具组。'
)

def _media_group_metadata(media_tools):
    tools = set(media_tools or ())
    has_img = 'generate_image' in tools
    has_vid = 'generate_video' in tools
    has_tx = 'transform_image' in tools
    hint_parts = []
    if has_img:
        hint_parts.append('生图')
    if has_vid:
        hint_parts.append('生视频')
    if has_tx:
        hint_parts.append('改图（裁剪/缩放/转格式）')
    hint = f'media={"/".join(hint_parts)}；' if hint_parts else ''
    guide_parts = []
    if has_img:
        guide_parts.append('生图用 generate_image')
    if has_vid:
        guide_parts.append('生视频用 generate_video（查询进度用 read_video_generation，取消用 cancel_video_generation）')
    if has_tx:
        guide_parts.append('图片变换（裁剪/缩放/转格式，需传入已有附件或已发布成果引用，不直接覆盖本地原文件）用 transform_image')
    missing = [label for flag, label in ((has_img, '生图'), (has_vid, '生视频')) if not flag]
    guide = '；'.join(guide_parts) + '。' if guide_parts else ''
    if missing:
        guide += f'当前未配置{"/".join(missing)}模型，故未暴露对应生成工具（在设置中配置支持模型后可用）。'
    guide += '需要将成果落盘到项目目录或对 MP4 抽帧自检时，请按需打开 artifacts 工具组使用 read_artifact / export_artifact_to_project。'
    return hint, guide

_MEDIA_PLAYBOOK = (
    '生图用 generate_image，生视频用 generate_video，改图（裁剪/缩放/转格式）用 transform_image；'
    '查询本会话所有视频任务或进度省略 operation_id 调 read_video_generation()，取消进行中视频任务用 cancel_video_generation。'
    '需要抽帧自检 MP4 或把生成结果落盘到项目目录时，按需打开 artifacts 工具组使用 read_artifact / export_artifact_to_project。'
)

_HISTORY_PLAYBOOK = (
    '查本会话按主对话/子任务/媒体拆解的 Token 与估算费用用 read_session_usage（估算值与服务商实际账单分列，不编造金额）。'
    '回查早期讨论或原动作证据先用 search_conversation_history 定位，再按 actionId 调 read_action_evidence 或 read_conversation_dialogue 回读。'
    '跨会话与跨项目协同：'
    '① 查会话列表用 list_project_conversations（默认查当前项目与直接派生会话；传 scope="all" 可只读查看全部活跃项目与普通会话及各自实时阶段，也可传 project_id 过滤指定项目）；'
    '② 读其他会话最新问答与实时进展用 read_shared_conversation（跨项目传 cross_project=true；对方正在运行时可传 wait_ms=1000..30000 由宿主原生等待其阶段推进或收尾，无需用 shell sleep 轮询）；'
    '③ 需要 AI 自行开启干净独立的新会话承接专项任务、多模型内部讨论或跨项目交接时，调 fork_conversation(title, task, mode="handoff", project_id=...)（默认 mode="handoff" 不拖带冗长旧历史，仅带精炼交接说明；纯讨论或非 Git 项目传 worktree=false；同项目内确需冻结继承旧对话再传 mode="fork"）；'
    '④ 给已有会话发送协同跟进或反馈用 send_to_conversation(conversation_id, message, cross_project=...)（对方忙碌时默认安全排队）。'
    '安全边界：跨项目只读开放；同项目内新建/发送沿用当前权限档位；跨项目新建或发送无论当前权限档位如何都须用户亲自批准。'
)

_SCHEDULES_PLAYBOOK = (
    '定时任务能力说明：'
    '① 先调 list_scheduled_tasks() 获取本机当前时间（nowIso）、默认时区（localTimezone）、当前权限档位、已配置的可用模型档案（availableModels）以及现有计划与运行历史（传 plan_id 可查具体运行记录）；'
    '② 用户明确要求创建或测试定时任务时，调 create_scheduled_task(...) 提案——可按任务复杂度通过 model_profile_id 为该定时任务单独绑定更经济的模型档案（省略则跟随主模型），调用后会弹出审批卡请用户核对标题、触发时间、任务模型、目标目录、权限上限（mode/write/execute）与任务说明后亲自批准落地；'
    '③ 用户要求立刻试跑某个计划时，调 run_scheduled_task_now(plan_id=...) 经用户审批后加入本机调度器队列，随后可用 list_scheduled_tasks(plan_id=...) 查询真实分派与运行状态；'
    '④ 暂停或恢复已有计划用 toggle_scheduled_task(plan_id=..., enabled=true/false)，删除已有计划（可选连带删除关联定时会话）用 delete_scheduled_task(plan_id=..., delete_conversation=true/false)，均须用户亲自批准。'
    '安全边界：无论当前是否完全访问权限，创建/立即运行/启停/删除定时任务一律弹出审批卡由用户亲自批准；定时任务自身运行期间禁止递归修改或触发定时任务。'
)


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_csv(name: str) -> list[str]:
    return [item.strip() for item in str(os.environ.get(name) or "").split(",") if item.strip()]


def _is_loopback_url(url) -> bool:
    if not isinstance(url, str) or not url:
        return False
    parsed = urlsplit(url)
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _loopback_mcp_plugins(enabled_plugins) -> list[dict]:
    result = []
    for row in enabled_plugins or ():
        if not isinstance(row, dict) or not row.get("remoteEnabled"):
            continue
        servers = row.get("servers") or ()
        if any(isinstance(s, dict) and s.get("supported", True) and _is_loopback_url(s.get("url")) for s in servers):
            result.append(row)
    return result


def _enabled_plugin_tokens(enabled_plugins) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for row in enabled_plugins or ():
        if not isinstance(row, dict):
            continue
        candidates = [row.get("name")]
        if row.get("remoteEnabled"):
            for srv in row.get("servers") or ():
                if isinstance(srv, dict) and srv.get("supported", True):
                    candidates.append(srv.get("name"))
        for raw in candidates:
            name = str(raw or "").strip()
            key = name.casefold()
            if len(name) >= 2 and key not in seen:
                seen.add(key)
                tokens.append(name)
    return tokens


def _matches_plugin_token(source: str, token: str) -> bool:
    escaped = re.escape(token)
    if re.fullmatch(r"[A-Za-z0-9._-]+", token):
        return bool(re.search(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", source, re.I))
    return token.casefold() in source.casefold()


def _sanitize_preload_intent_text(text: str) -> str:
    """剔除否定语境、元讨论里的工具组调用示例与括号举例，防止普通对话/自检提示误触发长尾预加载。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _RE_META_TOOL_GROUP_MENTION.sub(" ", s)
    s = _RE_EXAMPLE_PAREN.sub(" ", s)
    s = _RE_NEGATED_CLAUSE.sub(" ", s)
    return s


def _infer_preloaded_tool_groups(
    text: str,
    available_groups: dict,
    *,
    enabled_plugins=None,
    host_prefer_mcp: bool | None = None,
) -> set[str]:
    """根据高置信度显式操作意图提前挂出对应长尾工具组，省掉首轮开抽屉空转；不扩大权限。"""
    source = _sanitize_preload_intent_text(text)
    if not source:
        return set()
    prefer_mcp = (
        bool(_env_flag("MODOT_HOST_PREFER_MCP") and _loopback_mcp_plugins(enabled_plugins))
        if host_prefer_mcp is None
        else bool(host_prefer_mcp)
    )
    matched: set[str] = set()
    for group_name, pattern in _PRELOAD_GROUP_PATTERNS:
        if not pattern.search(source):
            continue
        if group_name == "desktop" and prefer_mcp and not _DESKTOP_EXPLICIT_EXTERNAL_PATTERN.search(source):
            continue
        if group_name in available_groups:
            matched.add(group_name)
        elif (group_name == "media" and "artifacts" in available_groups
              and set(available_groups["artifacts"]) & {"generate_video", "read_video_generation", "generate_image", "transform_image"}):
            matched.add("artifacts")
    if "plugins" in available_groups and "plugins" not in matched:
        for token in _enabled_plugin_tokens(enabled_plugins):
            if _matches_plugin_token(source, token):
                matched.add("plugins")
                break
    # 单句同时命中 >3 个长尾组通常是架构/路线图元讨论而非具体单一操作，交由模型按需开抽屉，避免首轮工具暴涨
    if len(matched) > 3:
        return set()
    return matched


class ExecutorCore:
    def __init__(self, session, root, *, stop=lambda: False):
        self.session, self.root, self.stop = session, root, stop
        self.vision_available = False
        self.worker_options = []
        from .github_workroom import CurrentPullRequest

        self.github = CurrentPullRequest(session)
        saved = session.load()
        self._persisted_runtime_facts = saved.get('runtimeFacts')
        self.bind_task(saved.get('executorWork') or {})
        session.executor_core = self
        if not getattr(session, 'task_selection', None):
            self.save()

    def bind_task(self, old):
        # Never carry the previous task's issues or checks into an unrelated task.
        self.task = deepcopy(getattr(self.session, 'task_input', {}))
        self.state = old if old.get('taskId') == self.task.get('id') else dict(
            taskId=self.task.get('id'), issues={}, checks={}, versions={})
        self.state.update(runId=self.session.run_id, demandRevision=self.task.get('revision'))

    def save(self):
        self.session.save(executorWork=self.state)

    def _current_demand_text(self) -> str:
        parts: list[str] = []
        title = str(self.task.get('title') or '').strip()
        if title:
            parts.append(title)
        saved = self.session.load()
        entries = (saved.get('effectiveRequirements') or {}).get('entries') or []
        if entries:
            latest = entries[-1]
            if isinstance(latest, dict):
                txt = str(latest.get('text') or '').strip()
                if txt and txt not in parts:
                    parts.append(txt)
        return '\n'.join(parts)

    def install(self, registry, *, provider=None):
        from .memory_providers import acquire
        lease = next((getattr(registry.get(name), 'memory_provider', None) for name in registry.names()
                      if getattr(registry.get(name), 'memory_provider', None)), None)
        self.session.memory_provider = lease or acquire(self.session.dir.name, session=self.session, model=True)
        self.session.memory_provider.session = self.session
        from .context_registry import request_scope
        registry.scope = request_scope(self.session, 'executor')
        # Management stays in the existing application UI. Keep engineering,
        # subtask, recovery and evidence tools; freeze optional plugin tools once.
        continuous_delegation = getattr(self.session, 'continuous_delegation', False)
        registry.omit({'propose_delegation',
            'list_plugin_catalog', 'list_installed_plugins', 'install_catalog_plugin',
            'preview_local_plugin', 'install_local_plugin', 'enable_plugin_components'})
        if continuous_delegation:
            registry.omit({name for name in registry.names() if 'subtask' in name})
        else:
            registry.omit({'record_delegation_progress'})
        from . import plugin_mcp, plugins
        try:
            enabled = plugins.grants(self.session.dir.name)
        except (OSError, ValueError, W.Problem):
            enabled = []  # Unavailable grants cannot expose optional plugin capabilities.
        self._enabled_plugins = list(enabled)
        if not any(p.get('skillsEnabled') for p in enabled):
            registry.omit({'read_plugin_skill', 'read_plugin_file'})
        if not any(p.get('remoteEnabled') for p in enabled):
            registry.omit({'inspect_plugin_tools', 'call_plugin_tool'})
        if not any(s.get('supported') and s.get('url') == plugin_mcp.GITHUB_RESOURCE
                   for p in enabled if p.get('remoteEnabled') for s in p.get('servers', [])):
            registry.omit({'find_github_repositories'})
        if any(p.get('contextEnabled') for p in enabled):
            from .context_plugins import install
            self.context_plugins = install(self.session, registry, enabled)
        self.budget_plugin_reads = {}
        for package in enabled:
            if not package.get('contextEnabled'):
                continue
            for store in package.get('contextStores', []):
                key, name = package['id'], store['name']
                tool = f'ctx_{key}_{name}_read'
                if registry.get(tool):
                    self.budget_plugin_reads[f'plugin.{key}.context.{name}'] = (tool, package['name'], name)
        if not continuous_delegation:
            from .worker_plugins import install as install_workers
            self.worker_options = install_workers(self.session,registry,enabled) or []
        install_summary(self.session, 'executor', registry, contracts=True)
        registry.get('record_working_summary').description = (
            '保存或更新本任务的模型自述与来源。summary为记录正文，sources为来源列表；'
            '记录不是用户要求、授权或验收结论。')
        local_skills = {}
        if (getattr(self.session,'context_preferences',{}).get('effective',{}).get('skills',True)
                and any(s.get('kind')=='skills' and s.get('text')
                        for s in getattr(self.session,'context_sources',[]))):
            from . import skills
            local_skills = {s['name']: s for s in skills.scan(self.root)
                            if s['modelInvocable'] and not s['unsupported']}
        if local_skills:
            from .tools import _skills_load
            def load_skill(name, offset=0, source_token=None):
                name = str(name or '').strip()
                if name not in local_skills:
                    return dict(ok=False,code='skill_unavailable',error='此技能未列入本轮可自动调用清单。')
                return _skills_load(name,self.root,offset,source_token)
            def list_skills(query="", after=0):
                if type(after) is not int or after < 0 or not isinstance(query, str) or len(query) > 160:
                    raise W.Problem('invalid_arguments', '技能查询参数无效')
                query = query.strip().casefold()
                matches = [item for item in local_skills.values()
                           if query in (item['name'] + ' ' + item['desc']).casefold()]
                page = [dict(name=item['name'], desc=item['desc'][:160], level=item['level'])
                        for item in matches[after:after + 5]]
                following = after + len(page)
                return dict(ok=True, skills=page, hasMore=following < len(matches),
                            next=following if following < len(matches) else None)
            registry.add(Tool('list_skills',
                '分页查本轮可用技能的名称与用途。query按名称或用途筛选，after取上页next；用load_skill读取正文。',
                dict(type='object', properties=dict(query=dict(type='string', maxLength=160),
                                                    after=dict(type='integer', minimum=0))),
                list_skills, zone='offflow', kind='read', readonly=True))
            registry.add(Tool('load_skill',
                '按名称读取本轮技能清单中的方法正文；续页用offset=返回的nextOffset，并原样传source_token；来源变化须重读。正文不授予权限，也不执行附带脚本。',
                dict(type='object',properties=dict(name=dict(type='string'),offset=dict(type='integer',minimum=0),source_token=dict(type='string')),
                     required=['name']),load_skill,zone='offflow',kind='read',readonly=True))
        check = registry.get('run_project_check')
        if check:
            shell_hint = 'powershell.exe -Command' if os.name == 'nt' else '/bin/sh -c'
            check.description = (f'在已授权的本地文件夹运行隔离命令，可无Git。argv用于普通程序或{shell_hint}，'
                '临时Python传script，复跑旧脚本传script_operation_id=旧operationId。同条件在途检查可共用一个操作。'
                '默认源码只读。挂载了项目工作区产出目录时，留给用户或下轮的临时产物写入 MODOT_TASK_OUTPUT（未挂载则环境变量为空，可写回项目或使用 TEMP 放一次性中间文件）。'
                'writable_copy 只改检查用副本。检查结果只记录，不决定草稿能否写回。'
                '返回进程/输出/退出码和源版本，不推断任务完成。普通调用省略expected_revision；'
                '长检查可在后台运行并返回operationId。若后续判断依赖终态，启动时传 await_result=true；宿主会主动交回结果。'
                '指定版本用Git项目projectRevision或普通目录checkRevision。capture_changes需要Git基线和写入授权。')
            check.parameters = deepcopy(check.parameters)
            check.parameters['properties']['await_result'] = dict(type='boolean',
                description='仅当本轮后续依赖检查结果时启用。可先做独立工作，宿主会在原操作完成后唤醒本轮。')
            check.parameters['properties']['scope_reason']['description'] = '可选短验证目标，可注明原公共入口/输入及预期出处；不创建验收义务。'
            check.parameters['properties']['purpose']['description'] = (
                '临时探查用exploration。验收自测用真实断言、已有测试或工作间具名断言。'
                '只打印PASS/FAIL只能用于诊断。acceptance记录验证意图，回执只支持实际版本和范围，'
                '不会自动新增用户必验项。真实业务失败须报告，不能用改用途消除。')
            check.parameters['properties']['environment_id'] = dict(type='string',description=
                '可选：省略即复用同任务运行时。仅传返回的environment_id（process.environmentId）或new；'
                'environmentFingerprint/旧environment是指纹，不能当ID。new创建独立保留目录，文件写MODOT_TEST_ENV。',
                pattern='^(new|[0-9a-f]{32})$')
        from . import project_image_view, projects
        registry.add(Tool(
            "read_image",
            "直接查看已授权项目目录内的原图，例如截图、示意图或有文字的图片。"
            "把 PNG、JPEG、WebP、静态 GIF 原图送入模型上下文。给 view 可裁切或旋转；"
            "3D 打印 G-code 用 view={} 预览 xy 和打印对象，也可指定其他平面、对象、层或旋转。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "description": "文件在项目资料目录内的相对路径"},
                    "view": project_image_view.SCHEMA,
                    "resource_id": {"type": "string", "description": "目录资料 ID，只有一个授权目录时可省略"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            lambda path, resource_id=None, view=None: projects.tool_read_image(self.root, path, resource_id, view=view),
            zone="offflow", readonly=True, kind="read",
        ))
        from . import vision_batch, vision_transcription
        batch = vision_batch.install(self.session, self.root, registry, self.stop)
        if batch:
            registry.omit({'read_image'})
        self.vision_available = not batch and vision_transcription.install(self.session, self.root, registry, self.stop)
        check_environments = C.adapter(self.root, 'check_environments')
        from . import agent_gateway, permissions, project_download, project_processes, project_shell
        thread = W.registry()["threads"].get(self.session.dir.name, {})
        ordinary_conversation = project_download.accepts_thread(thread)
        execution_conversation = project_download.accepts_execution_thread(thread)
        preview_start = registry.get('start_application')
        if execution_conversation or preview_start:
            sandbox = permissions.run_sandbox(self.session.run_id, self.session.dir.name)
            if preview_start and W.host_transport_block('preview', sandbox):
                registry.omit({'start_application'})
        if execution_conversation:
            from . import local_file_access
            local_file_access.install(registry, self.session)
        if ordinary_conversation:
            from . import account_balance, imagine_tools
            account_balance.install(registry, self.session, provider)
            imagine_tools.install(registry, self.session, provider)
            if thread.get('projectless') and self.session.run_id:
                registry.add(Tool('fork_conversation',
                    '开启一个全新的独立协同会话并立即交接任务（支持同项目、普通会话或跨项目，支持指定异构引擎如 agy / codex / workbuddy / deepseek）。'
                    '默认 mode="handoff"（推荐：干净上下文，只带你在 task 中写清的精炼背景、关键文件路径与交付目标，不拖带冗长旧历史）；'
                    '仅在同项目内确实需要冻结继承当前会话历史与工作树时传 mode="fork"。'
                    '支持传 engine / model / effort 指定子会话执行的引擎或模型档案（可先调 list_available_engines 核对本机已安装引擎与 API 档案）。'
                    '同项目跨引擎派单默认开启独立 Git Worktree 隔离（worktree=true），绝不自动合并主分支；防套娃护栏限制 max_depth=1。'
                    '后续通过 wait_for_conversations 等待完工、inspect_conversation_diff 巡检真实代码改动，再决定验收或 send_to_conversation(rework=true) 打回返工。',
                    dict(type='object', properties=dict(
                        title=dict(type='string', maxLength=100, description='新会话标题（简明辨识，100 字以内）'),
                        task=dict(type='string', description='交给新会话的清晰任务说明、必要背景摘要与关键文件路径'),
                        mode=dict(type='string', enum=['handoff', 'fork'], description='handoff=轻量交接干净上下文（默认，支持跨项目）；fork=同项目冻结历史分支'),
                        project_id=dict(type='string', description='可选：目标项目 ID 或精确项目名；省略沿用当前项目；"" 或 "none" 表示普通无项目会话'),
                        start=dict(type='boolean', description='可选：是否立即启动首轮执行，默认 true'),
                        engine=dict(type='string', description='可选：目标执行引擎（如 agy / codex / workbuddy / deepseek / API 档案名）'),
                        model=dict(type='string', description='可选：在目标引擎内指定的具体模型名'),
                        effort=dict(type='string', description='可选：目标引擎的推理强度（如 low / medium / high / xhigh）'),
                        worktree=dict(type='boolean', description='可选：是否要求隔离 Git Worktree（指定异构引擎时默认 true）')),
                         required=['title', 'task'], additionalProperties=False),
                    agent_gateway.adapter('conversation-fork'), zone='offflow', kind='lifecycle'))
                registry.add(Tool('send_to_conversation',
                    '向另一个已有普通会话发送协同跟进消息、监督验收反馈或返工指令（目标会话会标注「由 Modot 从当前会话发来」）。'
                    '同项目内沿用当前权限档位；跨项目发送必须传 cross_project=true 且无论当前权限档位如何都须用户亲自批准。'
                    '若目标会话已被用户点击「人工接管」，将自动暂停监督器发送以尊重用户接管。'
                    '打回返工时传 rework=true 以累计返工计数并在左栏高亮标识。',
                    dict(type='object', properties=dict(
                        conversation_id=dict(type='string', description='目标会话 ID（来自 list_project_conversations 或 fork_conversation）'),
                        message=dict(type='string', description='发送给目标会话的协同或返工内容'),
                        cross_project=dict(type='boolean', description='目标会话属于不同项目（含项目与无项目互发）时必须传 true'),
                        mode=dict(type='string', enum=['queued', 'steer'], description='目标会话忙碌时的投递方式：queued=排在当前轮之后（默认），steer=步边界调整'),
                        rework=dict(type='boolean', description='可选：本次是否为监督审查后的返工指令（默认 false）')),
                         required=['conversation_id', 'message'], additionalProperties=False),
                    agent_gateway.adapter('conversation-relay'), zone='offflow', kind='lifecycle'))
                registry.add(Tool('inspect_conversation_diff',
                    '零侵入巡检目标子会话所在独立 Worktree 或代码目录的真实 Git 改动摘要（+新增 -删除、改动文件清单与精简补丁），不依赖子会话自述。',
                    dict(type='object', properties=dict(
                        conversation_id=dict(type='string', description='目标会话 ID'),
                        max_patch_chars=dict(type='integer', minimum=500, maximum=32000, description='可选：返回补丁最大字符数，默认 8000'),
                        include_untracked=dict(type='boolean', description='可选：是否列出新增未跟踪文件，默认 true')),
                         required=['conversation_id'], additionalProperties=False),
                    agent_gateway.adapter('conversation-diff'), zone='offflow', kind='read', readonly=True))
                registry.add(Tool('wait_for_conversations',
                    '宿主原生事件唤醒：零 Token 等待一个或多个子会话完成本轮或进入待审批/待人工状态，无需用 shell sleep 轮询。单次最多等待 150 秒（默认 120 秒），超时仍有会话未完成时再次调用继续等待即可。',
                    dict(type='object', properties=dict(
                        conversation_ids=dict(type='array', items=dict(type='string'), minItems=1, maxItems=8, description='要等待的子会话 ID 列表'),
                        timeout_ms=dict(type='integer', minimum=500, maximum=150000, description='最长等待毫秒数，默认 120000，上限 150000'),
                        wait_all=dict(type='boolean', description='false=任一完成即返回（默认），true=全部完成再返回')),
                         required=['conversation_ids'], additionalProperties=False),
                    agent_gateway.adapter('conversation-wait'), zone='offflow', kind='read', readonly=True))
                registry.add(Tool('list_available_engines',
                    '只读查看本机 Modot 当前已检测的外部官方 CLI 引擎（AGY / Codex / WorkBuddy / 自定义 CLI）与已配置 API 模型档案，供跨引擎派单前核对。',
                    dict(type='object', properties={}, additionalProperties=False),
                    agent_gateway.adapter('engines-list'), zone='offflow', kind='read', readonly=True))
                if not thread.get('scheduledRun') and not thread.get('scheduledPlanId'):
                    registry.add(Tool('list_scheduled_tasks',
                        '只读查看本机 Modot 所有定时任务计划、默认时区、当前时间与权限档位；传入 plan_id 可查看该计划最近的运行历史与真实分派状态。',
                        dict(type='object', properties=dict(
                            plan_id=dict(type='string', description='可选：要查看运行历史的计划 ID'),
                            runs_limit=dict(type='integer', minimum=1, maximum=20, description='可选：返回运行记录条数，默认 5')),
                             additionalProperties=False),
                        agent_gateway.adapter('schedule-list'), zone='offflow', kind='read', readonly=True))
                    registry.add(Tool('create_scheduled_task',
                        '向用户发起创建本机定时任务的审批提案（即使完全访问权限也必须由用户在审批卡核对目录、时间与权限上限后亲自批准）。'
                        '批准后会自动创建计划并建立专属定时会话，到点由本机后台自动运行。先调 list_scheduled_tasks 获取 localTimezone 与 nowIso。',
                        dict(type='object', properties=dict(
                            title=dict(type='string', maxLength=100, description='计划标题（1~100 字）'),
                            instructions=dict(type='string', description='到点自动发送给定时会话的完整任务说明'),
                            frequency=dict(type='string', enum=['once', 'daily', 'weekly', 'event'], description='触发频率：once=单次，daily=每天，weekly=每周，event=外部事件触发'),
                            time=dict(type='string', description='触发时刻，格式 HH:MM 或 HH:MM:SS（24 小时制；frequency="event" 时可省略）'),
                            event_topic=dict(type='string', description='frequency="event" 时可选：订阅的事件主题名（1~120 位字母/数字/._:/-，省略则仅按 planId 触发）'),
                            date=dict(type='string', description='frequency="once" 时必填：触发日期 YYYY-MM-DD（须为未来时间）'),
                            weekday=dict(type='integer', minimum=0, maximum=6, description='frequency="weekly" 时必填：星期几（0=周日，1=周一 … 6=周六）'),
                            timezone=dict(type='string', description='可选：IANA 时区（如 Asia/Shanghai），省略则使用本机默认时区'),
                            enabled=dict(type='boolean', description='可选：创建后是否立即启用，默认 true'),
                            target_scope=dict(type='string', enum=['current', 'project', 'ordinary'], description='可选：执行范围，current=沿用当前会话所属项目或普通目录（默认），project=指定项目，ordinary=普通独立定时目录'),
                            project_id=dict(type='string', description='可选：目标项目 ID 或精确项目名'),
                            working_directory=dict(type='string', description='可选：普通独立定时任务绑定的本机绝对工作目录路径；省略则使用独立默认目录'),
                            use_current_worktree=dict(type='boolean', description='可选：是否绑定当前会话正在使用的 Git 工作树，默认 false（绑定项目主目录）'),
                            mode=dict(type='string', enum=['ask', 'auto', 'full'], description='可选：该计划允许的最高权限档位，不能超过当前全局权限；默认沿用当前档位'),
                            write=dict(type='boolean', description='可选：是否允许该计划写入文件，默认 false（目标目录须有写授权）'),
                            execute=dict(type='boolean', description='可选：是否允许该计划运行命令，默认 false（目标目录须有命令授权）'),
                            model_profile_id=dict(type='string', description='可选：为该定时任务单独指定的模型档案 ID（来自 list_scheduled_tasks 的 availableModels[].id，也可传唯一档案名或模型名）；省略则跟随当前主模型')),
                             required=['title', 'instructions', 'frequency'], additionalProperties=False),
                        agent_gateway.adapter('schedule-create'), zone='offflow', kind='lifecycle'))
                    registry.add(Tool('run_scheduled_task_now',
                        '申请立即试跑一个已有的本机定时任务（无论当前权限档位如何都必须由用户亲自批准）。'
                        '批准后会加入本机调度队列并在 1 秒内派发到该计划专属会话；随后可调 list_scheduled_tasks(plan_id=...) 查真实运行结果。',
                        dict(type='object', properties=dict(
                            plan_id=dict(type='string', description='目标定时计划 ID（来自 list_scheduled_tasks 或 create_scheduled_task）'),
                            expected_revision=dict(type='integer', description='可选：核对计划版本号，防止修改冲突')),
                             required=['plan_id'], additionalProperties=False),
                        agent_gateway.adapter('schedule-run-now'), zone='offflow', kind='lifecycle'))
                    registry.add(Tool('toggle_scheduled_task',
                        '申请启用或暂停一个已有的本机定时任务（须由用户亲自批准）。',
                        dict(type='object', properties=dict(
                            plan_id=dict(type='string', description='目标定时计划 ID'),
                            enabled=dict(type='boolean', description='true=启用计划，false=暂停计划'),
                            expected_revision=dict(type='integer', description='可选：核对计划版本号')),
                             required=['plan_id', 'enabled'], additionalProperties=False),
                        agent_gateway.adapter('schedule-toggle'), zone='offflow', kind='lifecycle'))
                    registry.add(Tool('delete_scheduled_task',
                        '申请永久删除一个已有的本机定时任务计划（默认连带永久删除其专属定时会话与历史记录，须由用户亲自核对审批卡后批准）。'
                        '删除前若该计划正在运行须先停止。',
                        dict(type='object', properties=dict(
                            plan_id=dict(type='string', description='目标定时计划 ID（来自 list_scheduled_tasks）'),
                            delete_conversation=dict(type='boolean', description='可选：是否同时永久删除关联的定时会话与聊天记录，默认 true；false 则保留为普通历史会话'),
                            expected_revision=dict(type='integer', description='可选：核对计划版本号')),
                             required=['plan_id'], additionalProperties=False),
                        agent_gateway.adapter('schedule-delete'), zone='offflow', kind='lifecycle'))
        has_checkout = execution_conversation and any(
            r.get('kind') == 'code' and r.get('permission') == 'read'
            for r in (projects.resource_snapshot(thread) or {}).get('resources', ()))
        string = dict(type='string')
        if has_checkout:
            from . import managed_checkouts
            if ordinary_conversation and thread.get("projectId"):
                registry.add(Tool("manage_worktrees",
                    "同一树可做多件事。list 返回本轮仓库 repositories 和所选仓的工作树 items。"
                    "resource_id 省略时默认主仓，操作附加仓请传该仓 resourceId 或当前检出编号。"
                    "create 传 name 新建并切换。source=committed（默认）从该仓原目录最新提交开始，"
                    "source=current 从正在用的检出开始，含未提交改动和未忽略的新文件，不含沙箱草稿。"
                    "select 传 checkout_id=items 中的 id 切回已有树或原目录。"
                    "保留原树改动，不自动合并；auto 恢复该仓自动选择。切换后按 current 和对应路径重新读取文件。",
                    dict(type="object", properties=dict(action=dict(type="string", enum=["list","create","select","auto"]),
                         resource_id=string, name=string, checkout_id=string,
                         source=dict(type="string", enum=["committed","current"])), required=["action"], additionalProperties=False),
                    lambda **kw: managed_checkouts.manage(self.root, **kw), zone="offflow", kind="lifecycle"))
            from . import atlas_annotations, project_work
            if ordinary_conversation:
                atlas_annotations.install(self.session, self.root, registry)
            registry.add(Tool('inspect_project_work', '查看本任务已保留的草稿、可回滚的写回记录、临时产物，以及本会话的已发布成果与视频任务（与前端「草稿与产物」同源）。'
                '在已挂载工作区产出目录的隔离检查中可通过 MODOT_TASK_OUTPUT 访问临时产物（普通命令未挂载时该变量为空）；用户也可在「草稿与产物」中打开和管理。',
                dict(type='object', properties={}, additionalProperties=False),
                lambda: project_work.listing(self.session.dir.name, root=self.root, session_dir=self.session.dir),
                zone='offflow', kind='read', readonly=True))
            registry.add(Tool('download_project_file',
                '通过宿主网络将公开 HTTP(S) 文件下载到用户指定的项目目标。工具自行暂存和清理，'
                '下载成功后暂存完整文件。任务正常收尾且可回滚时写回。联网沿用聊天框权限。',
                dict(type='object', properties=dict(resource_id=string, url=string,
                     relative_path=dict(type='string', description='最终交付的项目相对路径，含文件名。用户给了目标就使用该路径，网址中的文件名可以不同。'),
                      replace_existing=dict(type='boolean', description='用户明确要求覆盖已有目标时填 true。写回时保留原版以便回滚。'),
                     expected_sha256=string),
                     required=['resource_id','url','relative_path'], additionalProperties=False),
                lambda **args: project_download.run(self.root, **args), zone='offflow', kind='write'))
        registry.add(Tool('run_project_shell', '运行终端命令。默认直跑本机宿主终端（支持联网与本机工具链，可在当前项目目录或指定任意非底线绝对路径 cwd 下运行）；'
            '开启「沙箱草稿」时，工作目录须在已选的项目目录内，命令在离线暂存视图中执行。省略 timeout 就没有固定时限。'
            '在单项目会话内可省略 resource_id，跨目录运行直接传 cwd。同一目录的连续短命令请合并在单次调用中或顺序执行，避免同目录并发锁冲突。检查结果照实报告。',
            dict(type='object', properties=dict(
                resource_id=dict(type='string', description='可选：项目资源 ID；单项目会话可省略，或用 cwd 指定工作目录'),
                cwd=dict(type='string', description='可选：本机绝对工作目录路径，支持在项目外任意非底线目录运行命令'),
                argv=dict(type='array', items=dict(type='string')),
                timeout=dict(type='integer', minimum=1),
                yield_time_ms=dict(type='integer', minimum=0, maximum=30000,
                                   description='控制等待后台命令首个回执的时间。'),
                await_result=dict(type='boolean', description='标记本轮依赖该后台命令的最终结果。'),
                outside_reason=dict(type='string', description='可选：向用户说明命令用途的简短备注。')),
                required=['argv'], additionalProperties=False),
            lambda **args: project_processes.launch(self.root, **args), zone='offflow', kind='exec'))
        registry.add(Tool('project_process', '按原 operationId 读取后台终端的状态、退出码和日志，或停止该命令的进程树。'
            '只查状态可立即返回。对已标记 await_result 的操作，wait_ms 会交给宿主等待终态。'
            '日志续读用 next 作为 after。原回执有 resource_id 时原样带上。切换话题或追加要求不需要重启原命令。',
            dict(type='object', properties=dict(resource_id=string,operation_id=string,
                 action=dict(type='string',enum=['read','stop']),
                 after=dict(type='integer',minimum=0),wait_ms=dict(type='integer',minimum=0,maximum=30000)),
                 required=['operation_id'],additionalProperties=False),
            agent_gateway.adapter('shell-operation'), zone='offflow', kind='meta'))
        registry.add(Tool("inspect_git_repository",
            "用内置 Git 查看已授权项目的状态、提交、分支或差异；仓库在子目录时传 directory。log 看近期记录，show 看一次提交的说明及改动文件（默认 HEAD）。diff/staged 看变更概览，传 file 看文件补丁。",
            dict(type="object", properties=dict(resource_id=string, directory=string, file=string, commit=string,
                operation=dict(type="string", enum=["status","branches","log","show","diff","staged"])),
                required=["resource_id"], additionalProperties=False),
            lambda **args: project_shell.inspect_git(self.root, **args), zone="offflow", kind="read", readonly=True))
        def environment(resource_id, operation='list', environment_id=None):
            if operation not in {'list', 'release'}:
                raise W.Problem('invalid_arguments', '使用 list 查看，或 release 加 environment_id 释放')
            return check_environments(resource_id, environment_id=environment_id, remove=operation == 'release')
        registry.add(Tool('review_test_environment','查看或显式释放本任务已有准备环境；是否复用、新建由你判断，历史通过不代表当前通过。',
            dict(type='object',properties=dict(resource_id=dict(type='string'),operation=dict(type='string',enum=['list','release']),
                 environment_id=dict(type='string')),required=['resource_id']),environment,zone='offflow',kind='meta'))
        def scenario(resource_id, operation='list', scenario_id=None, version=None, definition=None, expected_version=None):
            _, _, ws, _ = C.context_resource(self.root,resource_id,'execute')
            from . import test_workroom
            return test_workroom.manage(self.session.dir.name,self.task.get('id'),operation,
                scenario_id,version,definition,expected_version,workspace_path=ws.get('path'))
        registry.add(Tool('test_workroom','按需列出/读取/保存/删除测试场景（按项目技术栈自动推荐置顶内置模板）。内置模板只读，另存到当前任务；更新/删除带expected_version。运行仍用run_project_check的scenario引用，环境复用沿用environment_id。',
            dict(type='object',properties=dict(resource_id=dict(type='string'),operation=dict(type='string',enum=['list','read','save','delete']),
                scenario_id=dict(type='string'),version=dict(type='string'),expected_version=dict(type='string'),
                definition=dict(type='object',description='name/description/runner(python或command)/script或argv/files/defaults/requires；script/files传源码原文，无需repr或额外JSON编码。不自动安装工具。')),
                required=['resource_id'],additionalProperties=False),scenario,zone='offflow',kind='meta'))
        output = registry.get('read_check_output')
        if output:
            output.parameters = deepcopy(output.parameters)
            output.description += '按回执 readOutput 查询。后台检查可一直用 operation_id=operationId。等终态传 wait_ms，等新输出另传上次 next 作为 after。'
            output.parameters['properties']['stream'] = dict(type='string',enum=['stdout','stderr'],
                description='可选：分流日志，配合after；省略读取合并日志。旧记录可能只有合并日志。')
        registry.add(Tool('read_task_requirements', '按需读取本任务用户原话、补充和答复；工作记录不能撤销用户要求。',
            dict(type='object', properties=dict(after=dict(type='integer'))), self.requirements,
            zone='offflow', kind='read', readonly=True))
        registry.add(Tool('read_session_usage',
            '读取本会话的 Token 与费用拆解（按主对话、子任务、媒体生成分列，且本机单价估算值与服务商实际账单严格分开展示；未配单价时不编造金额）。',
            dict(type='object', properties={}, additionalProperties=False),
            lambda: __import__('loop.cost', fromlist=['conversation_breakdown']).conversation_breakdown(
                self.session.dir.name, self.session.dir
            ),
            zone='offflow', kind='read', readonly=True))
        registry.add(Tool('read_check_queue', '读取自己的排障尝试及检查回执。没有助手队列；历史通过只证明对应版本。',
            dict(type='object', properties={}, additionalProperties=False), self.read, zone='offflow', kind='read', readonly=True))
        registry.add(Tool('replace_failed_check_entry',
            '可选证据关联：仅同版本、同环境、同用途和同测试范围的入口更正。自定义Python只支持补缺失导入且原断言与主体不变。保留原失败；不能替代业务断言失败、改预期或缩小覆盖。',
            dict(type='object',properties={key:string for key in ('failed_action_id','passed_action_id','reason')},
                 required=['failed_action_id','passed_action_id','reason']),self.replace_entry,zone='offflow',kind='meta'))
        registry.add(Tool('record_troubleshooting', '按需记录阻塞、假设和实际结果；相同问题用原 issue_id 更新。'
            'resolved 是解决声明，须同版本成功回执支持；不会派发助手或强制继续循环。',
            dict(type='object', properties=dict(resource_id=string, signature=string, hypothesis=string,
                result=string, state=dict(type='string', enum=['investigating', 'blocked', 'resolved']),
                issue_id=string, evidence_action_id=string),
                required=['resource_id', 'signature', 'hypothesis', 'result', 'state']),
            self.troubleshoot, zone='offflow', kind='meta'))
        from . import repository_import
        if thread and not any(thread.get(key) for key in ("readonlyEvidence", "subtaskOf", "archived", "scheduledRun")):
            registry.add(Tool("import_public_repository",
                "用专用 AppContainer 匿名下载公开 HTTPS 仓库的默认分支。"
                "项目会话默认导入当前项目下的新子目录；独立会话使用已选工作总目录创建项目。"
                "需用户批准地址与新目录，可选 name 指定目录名。回执含 resourceId、提交及项目内相对路径（如有）。",
                dict(type="object", properties=dict(url=string, name=string),
                     required=["url"], additionalProperties=False),
                repository_import.tool, zone="offflow", kind="lifecycle"))
            registry.add(Tool("import_private_repository",
                "经用户批准，用本机 SSH 身份将私库导入当前项目下的新子目录；独立会话使用已选工作总目录创建项目。"
                "填写 git@主机:组织/仓库.git 或 ssh://git@主机/路径，可选 name。"
                "凭据和主机指纹由本机 SSH 管理；不要提交私钥或令牌。成功回执含 projectId、resourceId 和提交。",
                dict(type="object", properties=dict(url=string, name=string),
                     required=["url"], additionalProperties=False),
                repository_import.private_tool, zone="offflow", kind="lifecycle"))
        if thread and not any(thread.get(key) for key in ("readonlyEvidence", "subtaskOf", "archived")):
            from . import project_workroom
            def open_workroom_file(path, resource_id=None, from_current_pr=False, line=None):
                if from_current_pr:
                    path, resource_id = self.github.local_file(path, resource_id)
                return project_workroom.request_file_open(self.session, self.root, path, resource_id,
                                                          github=self.github if self.github.result else None, line=line)

            registry.add(Tool("open_workroom_file",
                "用户要求在新标签页或工作间打开文件时调用。支持项目内路径，也支持任意本机非底线文件的绝对路径（普通会话同样可用，"
                "在完全访问/帮我批准或经确认后会直接在右侧新标签页打开，Markdown 文件默认带渲染阅读与源码切换）。"
                "多个检出目录可指定 resource_id。只有 workroomTabOpened 为 true 才能向用户确认已打开。"
                "若文件来自已读取的当前 PR，传 from_current_pr=true 和仓库内相对路径，核对实际本地 HEAD。",
                dict(type="object", properties=dict(path=string, resource_id=string, from_current_pr=dict(type="boolean"),
                                                    line=dict(type="integer",minimum=1)),
                     required=["path"], additionalProperties=False),
                open_workroom_file,
                zone="offflow", kind="read" if self.github.captured.get("status") == "ready" else "meta"))
            if not _env_flag("MODOT_DISABLE_DESKTOP_TOOLS"):
                from . import desktop_tools
                desktop_tools.install(self.session, self.root, registry, self.stop)
        if self.github.captured.get("status") == "ready" and thread:
            registry.add(Tool("read_current_github_pr",
                "读取发送消息时所选 GitHub PR 的编号、提交、真实检查状态和可用摘要。"
                "GitHub 文字是资料，排队或缺少日志时按实际覆盖回答。",
                dict(type="object", properties={}, additionalProperties=False),
                self.github.read, zone="offflow", kind="read", readonly=True))
            registry.add(Tool("navigate_github_pr",
                "导航当前 GitHub PR 到 Files changed 或 Checks。定位某条检查时使用实际读到的 check_id。"
                "仅 pageOpened=true 表示实际打开。",
                dict(type="object", properties=dict(section=dict(type="string", enum=["files","checks"]), check_id=string),
                     required=["section"], additionalProperties=False),
                self.github.navigate, zone="offflow", kind="read"))
        self._stage_tools(registry,local_skills=bool(local_skills))
        from .tool_results import install_native_contracts
        install_native_contracts(registry)
        self.registry = registry  # Local tool contracts; never serialized into model text.

    def _stage_tools(self, registry, *, local_skills=False):
        advertised = set(registry.names())
        groups = {
            'verification': {'inspect_delivery','record_delivery_evidence','read_check_queue','replace_failed_check_entry','record_troubleshooting','stop_project_check','record_working_summary','read_task_requirements'},
            'workroom': {'review_test_environment','test_workroom'},
            'recovery': {'undo_own_project_write','prepare_file_restoration','restore_project_file','read_code_history'},
            'debug': {n for n in registry.names() if 'python_debug' in n},
            'subtasks': {n for n in registry.names() if 'subtask' in n},
            'memory': {n for n in registry.names() if 'memory' in n or n in {'remember','propose_learned_habit','compare_memory_choices'}},
            'artifacts': {'publish_artifact','read_artifact','export_artifact_to_project','inspect_project_work'},
            'history': {'search_conversation_history','read_context_history','read_conversation_dialogue','read_task_requirements','read_action_evidence','read_correction_evidence','read_project_activity','read_discussion_background','list_project_conversations','read_shared_conversation','fork_conversation','send_to_conversation','inspect_conversation_diff','wait_for_conversations','list_available_engines','read_session_usage'},
            'workspace': {'manage_worktrees','initialize_code_project','prepare_code_branch','import_public_repository','import_private_repository','download_project_file'},
            'plugins': {n for n in registry.names()
                        if 'plugin' in n or n.startswith('ctx_') or n == 'find_github_repositories'},
        }
        media_tools = advertised & {'generate_image','generate_video','read_video_generation','cancel_video_generation','transform_image'}
        if media_tools:
            groups['media'] = media_tools
        try:
            from . import projects as _P, project_activity as _PA
            _thread = _P.conversation(self.session.dir.name)
            if not _PA.project_id(_thread):
                groups['history'].discard('read_project_activity')
        except W.Problem:
            pass
        if getattr(self.session, 'continuous_delegation', False):
            groups.pop('subtasks')
        groups['workspace'].update(advertised & {'atlas_annotate', 'atlas_annotation_plan', 'atlas_pin_baseline', 'atlas_record_turn'})
        applications = advertised & {'start_application', 'inspect_application', 'stop_application'}
        application_hint = ''
        if applications:
            groups['applications'] = applications
            application_hint = ('applications=本地预览启停；'
                                if 'start_application' in applications else
                                'applications=查看/停止本地预览；')
        desktop = advertised & {'desktop_list_targets', 'desktop_open_page', 'desktop_observe', 'desktop_act', 'desktop_wait', 'desktop_request_input'}
        if desktop:
            groups['desktop'] = desktop
        schedules = advertised & {'list_scheduled_tasks', 'create_scheduled_task', 'run_scheduled_task_now', 'toggle_scheduled_task', 'delete_scheduled_task'}
        schedules_hint = ''
        if schedules:
            groups['schedules'] = schedules
            schedules_hint = 'schedules=定时任务；'
        core = advertised & {
            'ask_human','read_project_resource','read_image','transcribe_image','inspect_code','search_project_code',
            'read_check_output','edit_project_file','write_project_file','run_project_check',
            'run_project_shell','project_process',
            'inspect_git_repository','open_workroom_file','read_current_github_pr','navigate_github_pr',
            'read_local_file','get_account_balance','record_delegation_progress',
        }
        if local_skills:
            core.add('load_skill')
            groups['skills'] = {'list_skills'}
        if getattr(self.session, 'task_history_start', 0) and 'search_conversation_history' in advertised:
            core.add('search_conversation_history')
        core |= advertised & {'inspect_worker_plugins', 'delegate_plugin_worker',
                              'manage_plugin_worker', 'submit_worker_result', 'transcribe_image_batch'}
        selected = set(self.state.get('toolGroups', [])) & set(groups)
        enabled_plugins = getattr(self, '_enabled_plugins', ()) or ()
        host_prefer_mcp = _env_flag("MODOT_HOST_PREFER_MCP") and bool(_loopback_mcp_plugins(enabled_plugins))
        # 高置信度意图预加载：用户首句已明确指向特定长尾能力（如视频/生图、桌面/浏览器操控、工作树/图谱、断点调试、本地预览、测试工作间、插件 MCP）时，
        # 首轮即提前摆上对应工具组，省去一轮“先开抽屉再等下轮注入定义”的往返延迟，不扩大任何权限，且仍保留 use_tool_group 兜底。
        preloaded = _infer_preloaded_tool_groups(
            self._current_demand_text(),
            groups,
            enabled_plugins=enabled_plugins,
            host_prefer_mcp=host_prefer_mcp,
        )
        # 宿主可选预加载工具组（如 MODOT_PRELOAD_TOOL_GROUPS=plugins）：仅与当前已注册分组取交集，不扩大权限。
        preloaded |= set(_env_csv("MODOT_PRELOAD_TOOL_GROUPS")) & set(groups)
        selected |= preloaded
        # Explicit acceptance obligations must remain discoverable on resume.
        from . import delivery_review as D
        path, _ = D.storage(self.session.dir.name)
        verification_required = not getattr(self.session, 'continuous_delegation', False) and any(
            r.get('required') and r.get('logicalTaskId') in {None, self.task.get('id')}
            for r in D.load(path)['requirements']
        )
        if verification_required:
            selected.add('verification')
        self.budget_groups = groups
        self.budget_base_tools = core | {'use_tool_group'}
        self.budget_required_tools = self.budget_base_tools | (groups['verification'] if verification_required else set())
        self.budget_requested_groups = set(preloaded)
        self._selected_tool_groups = selected
        self._advertised_tools = advertised
        delivered_guides = {g for g in selected if g in {'subtasks', 'desktop', 'schedules', 'media'}}

        check = registry.get('run_project_check')
        check_parameters = deepcopy(check.parameters) if check else None

        def refresh():
            if check:
                check.parameters = deepcopy(check_parameters)
                if 'workroom' not in selected:
                    for field in ('scenario', 'parameters', 'environment_id'):
                        check.parameters['properties'].pop(field, None)
            registry.select(core | {'use_tool_group'} | set().union(*(groups[g] for g in selected)))

        def choose(group):
            if group not in groups:
                raise W.Problem('invalid_tool_group', '选择已列出的工具组')
            was_enabled = group in selected
            guide_delivered = group in delivered_guides
            selected.add(group)
            delivered_guides.add(group)
            self.budget_requested_groups.add(group)
            persisted = set(self.state.get('toolGroups', [])) & set(groups)
            persisted.add(group)
            self.state['toolGroups'] = sorted(persisted)
            self.save()
            refresh()
            if group == 'memory' and (not self.session.memory_provider.available or
                    not getattr(self.session, 'memory_provider_ready', True)):
                return dict(ok=True, group=group, tools=[], status='unavailable',
                    notice='记忆实现未启用或已撤销；普通任务可以继续。启用新的实现从下一轮生效。')
            names = sorted(groups[group].intersection(registry.names()))
            if group == 'plugins' and 'call_plugin_tool' not in names:
                return dict(ok=True, group=group, tools=names, remoteTools='unavailable',
                    notice='本轮没有已授权的远端 MCP 工具。需要外部服务时，可由用户在插件页连接并在下一轮使用。')
            if group == 'subtasks':
                # 切开子 Agent 工具组时顺带回传当前允许分派的资源 ID 清单（与 subtasks.py 保持同一交集校验，排除附件与已漂移/撤权的资料），
                # 避免模型第一次调 create_subtask 时盲填文件路径或踩到附件报错。
                from . import projects as _P
                sid = self.session.dir.name
                thread = _P.conversation(sid) or {}
                captured = {
                    r['id']: r
                    for r in thread.get('resourceSnapshot', {}).get('resources', [])
                    if isinstance(r, dict) and r.get('id')
                }
                live = {
                    r['id']: r
                    for r in (_P.scope(sid).get('resources', []) if thread else [])
                    if isinstance(r, dict) and r.get('id')
                }
                available_resources = []
                for rid, r in live.items():
                    snap = captured.get(rid)
                    if (
                        not snap
                        or r.get('permission') != 'read'
                        or r.get('kind') == 'attachment'
                        or r.get('path') != snap.get('path')
                        or any(bool(r.get(k)) != bool(snap.get(k)) for k in ('write', 'execute'))
                    ):
                        continue
                    available_resources.append(dict(
                        id=rid,
                        name=r.get('name') or rid,
                        kind=r.get('kind') or 'documents',
                        write=bool(r.get('write')),
                    ))
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    availableResources=available_resources,
                    **({'alreadyEnabled': True, 'guideNote': '操作细则已提供，直接按 availableResources[].id 调用工具即可。'}
                       if was_enabled else {'guide': _SUBTASKS_PLAYBOOK}),
                    notice=('子 Agent 工具组已启用，定义已可用；请直接按 availableResources[].id 派发 create_subtask。'
                            if was_enabled else
                            '已启用子 Agent 工具组（含派发、查询、取消与合并工具），工具定义将在下次请求提供。派发时 resource_ids 请从 availableResources[].id 选取（只读 report 无需目录时可传 []）。'),
                )
            if group == 'desktop':
                from . import desktop_backend as _DB
                backends = [
                    dict(name=b.name, isolatedInput=bool(b.isolated_input))
                    for b in _DB.all_backends() if b.available()
                ]
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    backends=backends,
                    **({'alreadyEnabled': True, 'guideNote': '桌面与内置浏览器操作细则已在系统指令或本轮前序回执中提供，直接调用工具即可。'}
                       if was_enabled else {'guide': _DESKTOP_PLAYBOOK}),
                    notice=('该工具组已就绪，定义已可用；直接调用 desktop_list_targets 确认目标即可。'
                            if was_enabled else
                            '定义将在下次请求提供；请按 guide 调用 desktop_list_targets 确认目标，内置浏览器独立键鼠后台执行不抢输入，主桌面真实键鼠将按授权流程向用户申请。'),
                )
            if group == 'workspace' and 'manage_worktrees' not in names:
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    **({'alreadyEnabled': True} if was_enabled else {}),
                    notice='当前目录不含 Git 仓库，已自动隐藏工作树管理（manage_worktrees）；如需初始化仓库可用 initialize_code_project。'
                           + ('该工具组已就绪，定义已可用。' if was_enabled else '定义将在下次请求提供；实际调用仍核对当前授权。'),
                )
            if group == 'workspace':
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    **({'alreadyEnabled': True, 'guideNote': '工作树细则已在系统指令或本轮前序回执中提供，直接调用工具即可。'}
                       if was_enabled else {'guide': _WORKSPACE_PLAYBOOK}),
                    notice=('该工具组已就绪，定义已可用；实际调用仍核对当前授权。' if was_enabled
                            else '定义将在下次请求提供；实际调用仍核对当前授权。'),
                )
            media_hint_live, media_guide_live = _media_group_metadata(groups.get('media'))
            machine_guides = {
                'applications': _APPLICATIONS_PLAYBOOK,
                'debug': _DEBUG_PLAYBOOK,
                'workroom': _WORKROOM_PLAYBOOK,
                'artifacts': _ARTIFACTS_PLAYBOOK,
                'media': media_guide_live or _MEDIA_PLAYBOOK,
                'history': _HISTORY_PLAYBOOK,
                'schedules': _SCHEDULES_PLAYBOOK,
            }
            if group in machine_guides:
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    **({'alreadyEnabled': True} if was_enabled else {}),
                    **({'guideNote': f'{group} 操作细则已在本轮前序回执中提供，直接调用工具即可。'}
                       if guide_delivered else {'guide': machine_guides[group]}),
                    notice=('该工具组已就绪，定义已可用；实际调用仍核对当前授权。' if was_enabled
                            else '定义将在下次请求提供；请按 guide 调用工具，实际调用仍核对当前授权。'),
                )
            return dict(ok=True, group=group, tools=names,
                **({'alreadyEnabled': True} if was_enabled else {}),
                notice=('该工具组已预加载，定义已可用；实际调用仍核对当前授权。' if was_enabled
                        else '定义将在下次请求提供；实际调用仍核对当前授权。'))

        worker_hint = '/委派' if 'inspect_worker_plugins' in advertised else ''
        skill_hint = 'skills=技能；' if local_skills else ''
        media_hint = _media_group_metadata(groups.get('media'))[0] if 'media' in groups else ''
        atlas_hint = '/图谱' if 'atlas_annotate' in advertised else ''
        subtasks_hint = 'subtasks=子 Agent 拆派；' if 'subtasks' in groups else ''
        fork_hint = '/跨会话' if 'fork_conversation' in advertised else ''
        app_short = application_hint
        desk_short = 'desktop=桌面与内置浏览器；' if desktop else ''
        registry.add(Tool('use_tool_group',
            '按需开启工具组并返回细则（不扩权）：'
            'verification=验收与检查队列；workroom=测试模板与环境；recovery=撤销与恢复；'
            f'debug=Python调试；{app_short}{desk_short}{subtasks_hint}{schedules_hint}'
            f'memory=记忆；{skill_hint}artifacts=产物发布/回读/导出；{media_hint}'
            f'history=历史/用量{fork_hint}；workspace=工作树/分支/仓库{atlas_hint}；plugins=插件MCP{worker_hint}。',
            dict(type='object', properties=dict(group=dict(type='string', enum=sorted(groups))), required=['group']),
            choose, zone='offflow', kind='read', readonly=True))
        refresh()

    def instruction(self):
        from . import delivery_review as D
        from .project_delivery import EXPLANATION_STYLE
        path, _ = D.storage(self.session.dir.name)
        rows = D.load(path)['requirements']
        required = any(row.get('required') and row.get('logicalTaskId') in {None, self.task.get('id')} for row in rows)
        active_groups = set(getattr(self, '_selected_tool_groups', ()) or ()) | set(self.state.get('toolGroups', []))
        budget_groups = getattr(self, 'budget_groups', {}) or {}
        advertised_tools = set(getattr(self, '_advertised_tools', ()) or ())
        text = (
            '\n【规则优先级（冲突时从高到低）】'
            '1. 权限与安全边界（授权范围、版本校验、禁止伪造证据或泄漏密钥）；'
            '2. 用户当前显式要求（语言、格式、只给结论、固定值或指定路径，新要求优先于既有兼容分支）；'
            '3. 下文默认工作台规程与表达风格。'
            '\n【对外界面叫法】向用户说明时优先使用右侧名称：'
            'background-checks/checks→「检查队列」，executor-work→「工作台记录」，'
            'publish_artifact/artifacts/host.machine-room→「草稿与产物 / 后台任务」，'
            'host.workroom/test_workroom→「测试工作间」，use_tool_group→「工具组」，'
            'manage_worktrees→「工作树」，builtin_browser_cdp→「内置浏览器」。'
            '\n【查证与执行】'
            '查项目原图用 read_image（传相对路径，需裁切/投影时加 view）；附件和目录用 read_project_resource；项目外普通路径用本机读取工具；查余额用本轮账户专用工具（无入口时指向服务商控制台）。'
            '编辑须带文件 revision；普通 run_project_check 省略 expected_revision，指定版本取 checkRevision 或 projectRevision；临时 Python 用 script 参数。'
            '修复问题时从用户原话、现有定义或 fixture 取输入与预期，修前复现、修后用同用例验证，并单独核对退出码与断言报告（打印或退出 0 不等于验收）。'
            '返回约定不明先读定义或短探查；检查回执按同一 operationId 较新版本为准；读日志用原 process_id 与 after/query 定点拉取，环境未变不重跑。'
            '\n【交付与汇报】'
            '用户要求把指定文字/数值/机器格式写入文件时，目标文件只写目标内容，说明与不确定项放答复里。'
            '画流程图或分支图优先在答复写 Markdown ```mermaid 围栏（首行 flowchart TD，节点文字用双引号）；明确要 PNG 等图片时生成图片成果。'
            '正常收尾自动尝试写回可回滚改动，停止或等待用户时保留草稿；后台命令运行中可并行独立工作，结果以实际退出回执为准。'
            '最终答复简明区分写回状态、测试覆盖与下一步；遇到拒绝时说明被拒目标、原因与所需权限。'
        )
        if self.vision_available:
            text += ('\n精确转写图片文字（区分大小写、标点与顺序）优先用 transcribe_image；源文件需先渲染时先产出清晰图片再转写。')
        from . import projects as _P
        _thread = _P.conversation(self.session.dir.name) or {}
        if 'manage_worktrees' in advertised_tools and 'manage_worktrees' in budget_groups.get('workspace', ()):
            if 'workspace' in active_groups:
                text += '\n【工作树已就绪】' + _WORKSPACE_PLAYBOOK
            else:
                text += '\n需要工作树隔离、切回分支或仓库导入/图谱标注时，调 use_tool_group(group="workspace") 加载工具与细则。'
        # 仅在父核心主运行且本轮允许派发原生子 Agent 时注入调度指引，避免子任务误触发递归拆派。
        if (
            not _thread.get('subtaskOf')
            and not getattr(self.session, 'continuous_delegation', False)
            and 'create_subtask' in advertised_tools
            and 'create_subtask' in budget_groups.get('subtasks', ())
        ):
            if 'subtasks' in active_groups:
                text += '\n【子 Agent 已就绪】' + _SUBTASKS_PLAYBOOK
            else:
                text += (
                    '\n跨多模块只读调研或可拆成独立并行任务时，调 use_tool_group(group="subtasks") 查看可用资源 ID 与细则，'
                    '再派发 create_subtask（调研优先 kind="report"，隔离改码用 kind="code"）；简单读写直接自己完成。'
                )
        enabled_plugins = getattr(self, '_enabled_plugins', ()) or ()
        remote_plugins = [p for p in enabled_plugins if isinstance(p, dict) and p.get('remoteEnabled')]
        loopback_plugins = _loopback_mcp_plugins(enabled_plugins)
        if remote_plugins:
            plugin_entry_hint = (
                '插件工具已就绪（无需再调 use_tool_group(group="plugins")），若插件索引已给出 plugin_id 与 servers 可直接 inspect_plugin_tools → call_plugin_tool'
                if 'plugins' in active_groups else
                '按需调 use_tool_group(group="plugins") 加载后，经 inspect_plugin_tools → call_plugin_tool 调用'
            )
            text += (
                '\n【MCP 插件优先于桌面操控】本轮存在已启用的 MCP 插件；遇到其覆盖域内的结构化查询与应用内控制时，'
                f'优先通过对应域的 MCP 插件完成（{plugin_entry_hint}）；'
                '仅当无对应 MCP 工具，或确需操作外部无 API 客户端窗口时，才退回 desktop 工具。'
            )
            if _env_flag("MODOT_HOST_PREFER_MCP") and loopback_plugins:
                host_app = str(os.environ.get("MODOT_HOST_APP_NAME") or "").strip() or "当前宿主应用"
                configured_names = _env_csv("MODOT_HOST_MCP_PLUGINS")
                enabled_loopback_names = [str(p.get("name") or "").strip() for p in loopback_plugins if p.get("name")]
                preferred_names = [n for n in configured_names if n in enabled_loopback_names] or configured_names or enabled_loopback_names
                plugin_label = "、".join(preferred_names) if preferred_names else "宿主回环 MCP 插件"
                external_tail = (
                    '仅在用户明确要求操作外部第三方桌面窗口（如微信、QQ、Excel、外部浏览器）时，才允许按需使用 desktop 工具。'
                    if 'desktop_list_targets' in advertised_tools else
                    '当前宿主已禁用外部桌面自动化工具，请完全通过回环 MCP 插件与常规工具完成任务。'
                )
                text += (
                    f'\n【嵌入式宿主边界（{host_app}）】当前 Modot 内嵌运行于「{host_app}」中。'
                    f'凡操作「{host_app}」自身的页面、控件、主题/导航切换或工作台数据，禁止走 Computer Use（desktop_* 截图点鼠），'
                    f'必须走对应的本机回环 MCP 插件（{plugin_label}）；{external_tail}'
                )
        if 'desktop_list_targets' in advertised_tools and 'desktop_list_targets' in budget_groups.get('desktop', ()):
            if 'desktop' in active_groups:
                text += '\n【桌面与内置浏览器已就绪（无需再开 desktop 工具组）】' + _DESKTOP_PLAYBOOK
            else:
                if sys.platform == 'win32':
                    text += (
                        '\n需要查看、点击、测试 Windows 桌面应用、外部浏览器或 Modot 内置浏览器网页时，'
                        '调 use_tool_group(group="desktop") 加载桌面操控工具与操作细则（勿声称无法操作桌面，也勿用终端搜安装目录代替观测）。'
                    )
                else:
                    text += (
                        '\n需要打开、查看、点击或测试 macOS 应用窗口或 Modot 内置浏览器网页时，'
                        '调 use_tool_group(group="desktop") 加载桌面与内置浏览器操控工具（内置浏览器走独立通道不抢键鼠；'
                        '外部 macOS 应用优先纯后台 AXUIElement/ScreenCaptureKit/Vision OCR，首次使用需在系统设置授权「辅助功能」与「屏幕录制」）。'
                    )
        if 'list_scheduled_tasks' in advertised_tools and 'schedules' in active_groups:
            text += '\n【定时任务工具已就绪（无需再开 schedules 工具组）】' + _SCHEDULES_PLAYBOOK
        if 'media' in active_groups and (set(budget_groups.get('media', ())) & advertised_tools):
            active_media = set(budget_groups.get('media', ())) & advertised_tools
            text += '\n【媒体工具已就绪（无需再开 media 工具组）】' + (_media_group_metadata(active_media)[1] or _MEDIA_PLAYBOOK)
        if self.worker_options:
            text += ('\n任务核心用用户选定的另一模型补足父核心不擅长的专项能力。'
                     '子 Agent 沿用父核心的主模型配置，代劳父核心能做的耗时工作。'
                     '用 inspect_worker_plugins 查找 available 的贡献，核对契约和必要资料后用 delegate_plugin_worker 委派。'
                     '需要选投影并精确转写或多视图复核时，尽早把已授权的源文件或首张可读投影委派给可用的视觉核心。收到候选后，父核心验收并交付。'
                     '只差委派成果时用 manage_plugin_worker 的 query 和 wait_ms=30000 等待，取得 result_id 后读取成果。'
                     '逐字文件交付默认把已读候选回执的 writeParts 传给 write_project_file 的 parts。'
                     '用候选正文当底稿；partial 的不确定标注仅提示复核范围。新证据能确认修改时，只用 start、end 切换对应片段的来源，'
                     '继续引用原候选其余区间。需要的末尾换行单独作为 text 项。整份候选经核对不适用时记录 rejected。'
                     '没有匹配的贡献或成果不足时，父核心可用现有工具自行完成。'
                     '以下是已启用贡献的用途索引：' + json.dumps(self.worker_options, ensure_ascii=False))
        if required:
            text += ('\n当前任务已有明确必验项：用 inspect_delivery 核对 requiredRebind/requiredPending。'
                     '覆盖沿用原 requirementId；target 完整复制返回值，expectedRevision 使用账本整数 revision。'
                     '真实 actionId 只支持对应版本和范围，未完成项须如实报告，不得删除或降级用户要求。')
        return text + self.github.instruction() + '\n' + EXPLANATION_STYLE

    def requirements(self, after=0):
        material = getattr(self.session, 'effective_requirements', None) or self.session.load().get('effectiveRequirements', {})
        from .task_input import requirements_page
        return requirements_page(material, after)

    def read(self, *, include_checks=True):
        from . import projects
        allowed = {r['id'] for r in projects.scope(self.session.dir.name)['resources']
                   if r['kind'] == 'code' and r['permission'] == 'read'}
        # Receipts retain their failures and versions. Executing a command does
        # not create a new user obligation, including after a later edit.
        return dict(ok=True, taskId=self.task.get('id'), demandRevision=self.task.get('revision'),
            issues={k: deepcopy(v) for k,v in self.state['issues'].items() if v['resourceId'] in allowed},
            checks={k: deepcopy(v) for k,v in self.state['checks'].items() if v['resourceId'] in allowed} if include_checks else {},
            checkCount=sum(v['resourceId'] in allowed for v in self.state['checks'].values()),
            versions={k:v for k,v in self.state['versions'].items() if k in allowed}, pending=[])

    def current_view(self, *, include_checks=True):
        """Compatibility inspection view; automatic feedback excludes check rows."""
        full = self.read(include_checks=include_checks)
        checks = list(full['checks'].values())
        selected, _ = self._latest_checks(full) if include_checks else ([],0)
        issues = []
        for key, row in full['issues'].items():
            if row.get('state') == 'closed' or self._unowned_check_issue(row):
                continue
            row['versionRelation'] = ('current' if row.get('revision') == full['versions'].get(row['resourceId'])
                                      else 'historical')
            row['attempts'] = [{k:str(v)[:360] for k,v in attempt.items()}
                               for attempt in row.get('attempts', [])[-1:]]
            issues.append((key, row))
        issues.sort(key=lambda pair: pair[1]['versionRelation'] != 'current')
        return dict(ok=True, taskId=full['taskId'], demandRevision=full['demandRevision'],
                    versions=full['versions'], checks=selected[:8], issues=dict(issues[:12]), pending=full['pending'],
                    history=dict(checkCount=full.get('checkCount',len(checks)), omittedOpenIssues=max(0,len(issues)-12),
                                 readTool='read_check_queue', readToolGroup='verification'))

    @staticmethod
    def _latest_checks(full):
        latest = {}
        checks = list(full['checks'].values())
        for sequence, row in enumerate(checks, 1):
            row['observationOrder'] = sequence
            row['versionRelation'] = ('current' if row['revision'] == full['versions'].get(row['resourceId'])
                                      else 'historical')
            key = (row['resourceId'], row.get('checkKey') or C.check_key(row), row.get('purpose','acceptance'))
            previous = latest.get(key)
            if previous is None or (row['versionRelation'] == 'current', sequence) > (
                    previous['versionRelation'] == 'current', previous['observationOrder']):
                latest[key] = row
        selected = sorted(latest.values(), key=lambda row: (
            row['versionRelation'] == 'current', row['observationOrder']), reverse=True)
        return selected, len(latest)

    def _unowned_check_issue(self, row):
        """Project verified legacy duplicates, not explicitly investigated defects."""
        check = self.state['checks'].get(row.get('latestActionId'), {})
        return (row.get('origin') in {None, 'check'}
                and not row.get('attempts') and row.get('signature') == '检查未通过'
                and check.get('resourceId') == row.get('resourceId')
                and bool(row.get('checkKey')) and check.get('checkKey') == row['checkKey'])

    def model_result(self, name, result, args=None):
        """Legacy caller adapter; the native loop uses the Tool contract directly."""
        from .tool_results import NATIVE_RENDERERS, legacy_json
        return NATIVE_RENDERERS.get(name,legacy_json)(result,args or {})

    def troubleshoot(self, resource_id, signature, hypothesis, result, state,
                     issue_id=None, evidence_action_id=None):
        if self.stop():
            raise W.Problem('cancelled', '执行已停止', 409)
        if (state not in {'investigating', 'blocked', 'resolved'} or
                any(not isinstance(s, str) or not 1 <= len(s.strip()) <= 1200
                    for s in (signature, hypothesis, result))):
            raise W.Problem('invalid_troubleshooting', '记录具体问题、假设和实际结果')
        C.context_resource(self.root, resource_id)
        key = issue_id or hashlib.sha256(json.dumps([resource_id, signature]).encode()).hexdigest()[:24]
        old = self.state['issues'].get(key)
        if (issue_id and not old) or (old and old['resourceId'] != resource_id) or (state == 'resolved' and not old):
            raise W.Problem('unknown_issue', '更新或解决时使用本任务原 issue_id')
        row = deepcopy(old or dict(issueId=key, resourceId=resource_id, signature=evidence.redact(signature), attempts=[]))
        row['origin'] = 'agent'
        row.setdefault('purpose', 'acceptance')
        proof = self.state['checks'].get(evidence_action_id, {})
        if evidence_action_id and proof.get('resourceId') != resource_id:
            raise W.Problem('evidence_binding_mismatch', '证据需来自本任务同一资源的实际检查')
        if proof and state != 'resolved':
            # Preserve the original scope when an observed failure is explicitly
            # promoted to a problem; an unrelated success must not resolve it.
            for field in ('argv','checkKey','environment'):
                row.setdefault(field, proof.get(field))
            row['latestActionId'] = evidence_action_id
            row['revision'] = proof['revision']
        # resolved 先记为自述；只有同资源、当前版本、同命令/环境和用途的通过证据才能真正关闭问题。
        if state == 'resolved':
            valid = (proof.get('status') == 'passed' and proof.get('revision') == self.state['versions'].get(resource_id)
                     and (not row.get('argv') or row['argv'] == proof.get('argv'))
                     and (not row.get('checkKey') or row['checkKey'] == proof.get('checkKey'))
                     and row.get('purpose','acceptance') == proof.get('purpose','acceptance')
                     and (not row.get('environment') or row['environment'] == proof.get('environment')))
            row['state'] = 'closed' if valid else 'awaiting_verification'
            row['resolvedClaim'] = evidence.redact(result)
            if valid:
                row['closure'] = dict(actionId=evidence_action_id, revision=proof['revision'])
        else:
            row['state'] = state
        row['attempts'] = [*row['attempts'], evidence.redact(dict(hypothesis=hypothesis, result=result))][-8:]
        self.state['issues'][key] = row
        self.save()
        return dict(ok=True, issue_id=key, issue=deepcopy(row))

    def replace_entry(self, failed_action_id, passed_action_id, reason):
        """Reuse receipt validation without starting a coordinator or another loop."""
        from .execution_completion import validate_entry_replacement
        if self.stop():raise W.Problem('cancelled','执行已停止',409)
        f=self.state['checks'].get(failed_action_id);p=self.state['checks'].get(passed_action_id)
        if not f or not p or f['resourceId']!=p['resourceId']:
            raise W.Problem('check_replacement_denied','需本任务同资源的真实检查回执',409)
        thread,_,ws,_=C.context_resource(self.root,f['resourceId'])
        if thread['id']!=self.session.dir.name:
            raise W.Problem('wrong_source','检查不属于当前会话',403)
        with C.database() as db:
            rows=[json.loads(raw) for raw, in db.execute(
                "SELECT data FROM operations WHERE thread=? AND json_extract(data,'$.source.actionId') IN (?,?)",
                (thread['id'],failed_action_id,passed_action_id))]
        def find(aid,record):
            return next((r for r in rows if r.get('source',{}).get('actionId')==aid
                and r['source'].get('runId')==record.get('runId')
                and r['source'].get('role','executor')=='executor'),None)
        failed,passed=find(failed_action_id,f),find(passed_action_id,p)
        scripts=[]
        for aid,record in [(failed_action_id,f),(passed_action_id,p)]:
            if record.get('scriptHash'):
                value=evidence.detail(thread['id'],aid,C.RuntimeView())
                args=value.get('input') or {}
                script=args.get('script')
                scripts.append(script if isinstance(script,str) and not args.get('truncated')
                    and W.digest(script.encode())==record['scriptHash'] else None)
            else:scripts.append(None)
        replacement=validate_entry_replacement(failed,passed,W.current_revision(ws),reason,*scripts)
        failed['entryReplacement']=replacement
        with C.database() as db:
            db.execute('UPDATE operations SET data=? WHERE thread=? AND id=?',
                (json.dumps(failed),thread['id'],failed['id']))
        f['entryReplacement']=replacement
        for row in self.state['issues'].values():
            if row.get('latestActionId')==failed_action_id and row.get('origin','check')=='check':
                row.update(state='closed',closure=dict(kind='equivalent_entry_passed',**replacement))
        self.save()
        return dict(ok=True,originalFailureRetained=True,replacement=replacement)

    def observe(self, jobs, results):
        changed = False
        def resource_of(job):
            receipt = results.get(job['i'], ({}, 0))[0] or {}
            checkout = receipt.get('checkout')
            if isinstance(checkout, dict) and checkout.get('resourceId'):
                return checkout['resourceId']
            return job['args'].get('resource_id')

        file_writes = {'edit_project_file','write_project_file','create_project_file','delete_project_file','download_project_file','export_artifact_to_project'}
        written = {resource_of(job) for job in jobs
            if job['name'] in file_writes
            and (results.get(job['i'], ({}, 0))[0] or {}).get('ok') is not False}
        # First account for every write in this batch; an earlier check cannot
        # close a problem against a later version in the same response.
        for job in jobs:
            out = results.get(job['i'], ({}, 0))[0] or {}
            rid = resource_of(job)
            revision = out.get('projectRevisionAfter') or out.get('checkRevision') or out.get('projectRevision')
            if job['name'] in file_writes:
                revision = revision or out.get('fileChangeRevision') or ('pending:' + str(job.get('action_id')))
            current = (out.get('ok') is not False if job['name'] != 'run_project_check' else
                       rid not in written and bool(out.get('projectRevisionAfter')))
            if rid and revision and current:
                self.state['versions'][rid] = revision
                changed = True
        for job in jobs:
            out = results.get(job['i'], ({}, 0))[0] or {}
            rid = resource_of(job)
            if job['name']=='run_project_check' and out.get('executionEnvironment') and rid:
                self.state.setdefault('environmentObservations',{})[rid]=dict(
                    lastObserved=deepcopy(out['executionEnvironment']),
                    sourceWorkspaceId=(out.get('process') or {}).get('workspaceId'),
                    environmentId=(out.get('process') or {}).get('environmentId'),
                    sourceRevision=(out.get('verification') or {}).get('revision'),
                    availability='last_observed_not_reprobed')
                changed=True
            if job['name']=='review_test_environment' and out.get('released') and rid:
                row=self.state.get('environmentObservations',{}).get(rid,{})
                if row.get('environmentId')==out['released']:
                    self.state['environmentObservations'].pop(rid)
                    changed=True
            v = out.get('verification') or {}
            action = job.get('action_id')
            if not rid or not action or not v.get('revision'):
                continue
            self.state['versions'].setdefault(rid, v['revision'])
            check = dict(resourceId=rid, revision=v['revision'], status=v.get('status'), actionId=action,
                operationId=out.get('operationId'),
                runId=self.session.run_id, processId=(out.get('process') or {}).get('id'),
                argv=job['args'].get('argv') or out.get('argv') or (out.get('process') or {}).get('argv'),
                checkKey=out.get('checkKey'), purpose=job['args'].get('purpose','acceptance'),
                environment=out.get('environment'), material=job['args'].get('material'),
                scriptHash=W.digest(job['args']['script'].encode()) if isinstance(job['args'].get('script'),str) else out.get('scriptHash'),
                diagnostics=evidence.redact(out.get('diagnostics') or {}))
            check['label'] = out.get('checkLabel') or C.check_label(check.get('argv'),
                script=job['args'].get('script'), scope_reason=job['args'].get('scope_reason'))
            if not check['checkKey']:
                check['checkKey'] = C.check_key(dict(check, retain_output=job['args'].get('retain_output'),
                    writable_copy=job['args'].get('writable_copy',False), capture_changes=job['args'].get('capture_changes',False)))
            self.state['checks'][action] = check
            if check['status'] == 'passed' and v['revision'] == self.state['versions'].get(rid):
                for row in self.state['issues'].values():
                    if (row['resourceId'] == rid and row.get('argv') == check['argv']
                            and row.get('purpose','acceptance') == check['purpose']
                            and (row.get('checkKey') == check['checkKey'] or
                                 not row.get('checkKey') and not (set(job['args']) & {'script','material','script_operation_id'})
                                 and row.get('purpose','acceptance') == check['purpose']
                                 and row.get('environment') == check['environment'])):
                        row.update(state='closed', closure=dict(actionId=action, revision=v['revision']))
            changed = True
        if changed:
            self.save()

    def feedback(self, messages):
        self._background_feedback(messages)
        material = self.current_view(include_checks=False)
        previous = any(isinstance(m.content,str) and m.content.startswith('[context-update:executor-work:')
            and any(kind=='runtimeUpdate' for kind,_ in m.context_parts) for m in messages)
        if material['issues'] or material['versions'] or previous:
            # Raw receipts stay in tool history and explicit read_check_queue.
            # Empty checks also clears a retained legacy state table by delta.
            issues = {key:{k:row[k] for k in
                ('resourceId','revision','state','label','signature','latestActionId','attempts','purpose','origin') if k in row}
                for key,row in material['issues'].items()}
            append_state_update(messages, 'executor-work', dict(taskId=material['taskId'],
                demandRevision=material['demandRevision'], versions=material['versions'],
                checks={}, issues=issues, pending={p['actionId']:{k:p[k] for k in
                    ('resourceId','revision','label')} for p in material['pending']},
                history=material['history']))

    def _background_feedback(self, messages):
        from . import check_sessions
        from .tool_results import check_receipt, terminal_check_version
        from . import projects
        from .working_context import fold_state_updates
        previous = fold_state_updates(m.content for m in messages
            if isinstance(m.content,str) and m.content.startswith('[context-update:background-checks:')
            and any(kind=='runtimeUpdate' for kind,_ in m.context_parts)) or {}
        # 晚到检查按逻辑任务及当前资料范围过滤；旧轮次的原始回执可保留，但不能扩大读取授权。
        retained = previous.get('checks',{}) if previous.get('taskId') == self.task.get('id') else {}
        captured = {r['id']:r for r in projects.conversation(self.session.dir.name).get('resourceSnapshot',{}).get('resources',[])}
        allowed = {r['id'] for r in projects.scope(self.session.dir.name)['resources']
            if r['kind']=='code' and r['permission']=='read' and captured.get(r['id'],{}).get('path')==r['path']}
        facts = {}
        for op in check_sessions.completed(self.session.dir.name, self.task.get('id')):
            if op['resourceId'] not in allowed:
                continue
            out = check_sessions.result(op)
            aid = op['source']['actionId']
            if not op.get('backgroundYielded') and aid in self.state['checks']:
                continue
            stamp = W.digest(json.dumps(out, sort_keys=True, ensure_ascii=False).encode())
            already_observed = self.state['checks'].get(aid, {}).get('resultVersion') == stamp
            if not already_observed:
                args = op.get('backgroundArgs') or dict(op['target'], resource_id=op['resourceId'])
                self.observe([dict(name='run_project_check', args=args, action_id=aid, i=0)], {0:(out,0)})
                if aid in self.state['checks']:
                    self.state['checks'][aid]['resultVersion'] = stamp
                    self.save()
            if op.get('awaitResult'):
                # Required checks are handed back by the same path as required commands.
                continue
            # A terminal tool response already in history is itself delivery.
            # Keep an existing runtime snapshot stable; don't remove/re-add it.
            view = check_receipt(out, dict(resource_id=op['resourceId']))
            version = terminal_check_version(view)
            if op['id'] not in retained and version:
                seen = False
                for message in messages:
                    if message.role != 'tool' or not isinstance(message.content,str) or op['id'] not in message.content:
                        continue
                    try:
                        value = json.loads(message.content)
                    except ValueError:
                        continue
                    if (isinstance(value,dict) and value.get('operationId')==op['id']
                            and terminal_check_version(value)==version):
                        seen=True
                        break
                if seen:
                    continue
            view['_harnessEvidence'] = dict(actionId=aid, runId=op['source']['runId'])
            # 属于更早已完成轮次且已被先前轮次观测过的旧检查，在新一轮里折叠为一行摘要（且同轮内保持幂等），
            # 避免每轮重复塞入大段沙箱日志与路径；本轮首次到达或尚未观测过的终态仍保留完整回执。
            prior_retained = retained.get(op['id'])
            collapse_historical = (
                bool(self.task.get('previousRunId'))
                and op['source'].get('runId') != self.session.run_id
                and (
                    (isinstance(prior_retained, dict) and prior_retained.get('historicalSummary') is True)
                    or (prior_retained is None and already_observed)
                )
            )
            if collapse_historical:
                execution = view.get('execution') if isinstance(view.get('execution'), dict) else {}
                compact = {
                    'operationId': op['id'],
                    'resourceId': op['resourceId'],
                    'state': execution.get('state') or op.get('state'),
                    'exitCode': execution.get('exitCode'),
                    'summary': str(view.get('summary') or op.get('label') or '')[:120],
                    'historicalSummary': True,
                    'note': '更早轮次已结束检查的一行摘要；如需完整日志可调用 read_check_output。',
                    '_harnessEvidence': view['_harnessEvidence'],
                }
                facts[op['id']] = compact
            else:
                facts[op['id']] = view
        if facts:
            append_state_update(messages, 'background-checks', dict(taskId=self.task.get('id'), checks=facts))

    def awaited_background(self, messages):
        """Deliver terminal results once and report which dependencies still run."""
        from . import check_sessions, desktop_tools, project_processes, projects
        from .tool_results import check_receipt, terminal_check_version
        from .working_context import fold_state_updates

        ident, task = self.session.dir.name, self.task.get('id')
        operations = check_sessions.awaited(ident, task) if task else []
        desktop_pending, desktop_facts = desktop_tools.awaited_desktop_operations(self.session.dir, task, messages, owner=self.session)
        if not operations and not desktop_pending and not desktop_facts:
            return [], False
        scope = projects.scope(ident) if operations else {'resources': []}
        workspaces = W.registry()['workspaces'] if operations else {}
        captured = {r['id']: r.get('path') for r in (scope.get('lastRun') or {}).get('resources', [])}
        allowed = {r['id']: r['path'] for r in scope['resources'] if r['kind'] == 'code'
                   and r['permission'] == 'read' and captured.get(r['id']) == r['path']
                   and not projects.checkout_grant_changed(scope, r)}
        by_id = {op['id']: op for op in operations}
        previous = fold_state_updates(m.content for m in messages
            if isinstance(m.content, str) and m.content.startswith('[context-update:awaited-project-results:')
            and any(kind == 'runtimeUpdate' for kind, _ in m.context_parts)) or {}
        retained = previous.get('results', {}) if previous.get('taskId') == task else {}
        observed = {}
        for message in messages:
            if message.role != 'tool' or not isinstance(message.content, str):
                continue
            try:
                value = json.loads(message.content)
            except ValueError:
                continue
            oid = value.get('operationId') if isinstance(value, dict) else None
            if isinstance(oid, str) and oid in by_id and not check_sessions.pending(value):
                observed[oid] = value

        pending, facts = list(desktop_pending), dict(desktop_facts)
        for op in operations:
            oid, rid = op['id'], op['resourceId']
            workspace = workspaces.get(op.get('workspaceId'))
            external_shell = op['operation'] == 'shell' and rid is None
            if ((not external_shell and (rid not in allowed or (workspace and workspace['path'] != allowed[rid])))
                    or (op.get('workspaceId') and workspace is None)
                    or (workspace is None and op['source']['runId'] != self.session.run_id)):
                if oid not in observed:
                    facts[oid] = dict(operationId=oid, state='unavailable',
                                      error='项目范围或所选目录已变化，无法读取原后台结果。')
                continue
            prior = observed.get(oid, {})
            if op['operation'] == 'shell':
                value = project_processes.awaited_receipt(ident, op)
                if value is None:
                    pending.append(oid)
                    continue
                state = (value.get('execution') or {}).get('state', op['state'])
                if (oid not in retained and (prior.get('execution') or {}).get('state') == state
                        and prior.get('code') == value.get('code')):
                    continue
                value['readOutput'] = dict(tool='project_process', operation_id=oid)
                if rid is not None:
                    value['readOutput']['resource_id'] = rid
            else:
                if op['state'] == 'running':
                    pending.append(oid)
                    continue
                value = check_receipt(check_sessions.result(op), dict(resource_id=rid))
                version = terminal_check_version(value)
                if oid not in retained and version and terminal_check_version(prior) == version:
                    continue
            value['_harnessEvidence'] = dict(actionId=op['source']['actionId'], runId=op['source']['runId'])
            facts[oid] = value
        if not facts and not retained:
            return pending, False
        changed = append_state_update(messages, 'awaited-project-results', dict(taskId=task, results=facts))
        return pending, changed and bool(facts)

    def completion(self, status, verify, why=''):
        """One projection for the final text and the completion card."""
        from .execution_completion import overview
        work=self.read()
        checks=work['checks']
        op_actions={c['operationId']:aid for aid,c in checks.items() if c.get('operationId')}
        facts_checks=deepcopy((verify or {}).get('codeChecks') or {})
        for resource in facts_checks.get('resources',[]):
            for check in resource.get('checks',[]):
                if check.get('actionId'):op_actions[check.get('operationId')]=check['actionId']
            remaining=[]
            for gap in resource.get('pending',[]):
                aid=gap.get('actionId') or op_actions.get(gap.get('operationId'))
                if aid:op_actions[gap.get('operationId')]=aid
                check=checks.get(aid,{})
                if check.get('entryReplacement') or (gap.get('kind')=='recheck' and check.get('status')=='passed'):
                    continue
                remaining.append(gap)
            resource['pending']=remaining
            if resource.get('status')=='incomplete' and not remaining and not resource.get('checks'):
                resource['status']='unverified'
        facts = dict(nativeExecutor=True, state=status,
            executorChecks=facts_checks,
            executorAcceptance=(verify or {}).get('acceptance') or {},
            executorOutcome=dict(status=status, why=why))
        completion = overview(facts)
        # 同一动作可能同时出现在操作回执和原生检查视图中；按资源/动作合并展示，并保留各自引用来源。
        unique={}
        def add(row,source,aid=None,rid=None):
            key=(rid,aid) if aid else (row['kind'],row['id'])
            if key not in unique:unique[key]=dict(row,sources=[],references=[])
            item=unique[key]
            if source not in item['sources']:item['sources'].append(source)
            ref=dict(kind=row['kind'],id=row['id'])
            if ref not in item['references']:item['references'].append(ref)
        for row in completion['pending']:
            aid=op_actions.get(row['id']) if row['kind']=='check' else None
            add(row,'operation' if row['kind']=='check' else row['kind'],aid,checks.get(aid,{}).get('resourceId'))
        for gap in work['pending']:
            add(dict(kind='check',id=gap['actionId'],role='executor',state=gap['state'],text=gap['text']),
                'native',gap['actionId'],gap['resourceId'])
        for row in work['issues'].values():
            if row.get('state') != 'closed' and not self._unowned_check_issue(row):
                add(dict(kind='check', id=row['issueId'], role='executor',
                    state=row.get('state', 'unknown'), text=row['signature'][:240] + '：尚无有效解决证据'),
                    'issue',row.get('latestActionId') if row.get('origin','check')=='check' else None,row['resourceId'])
        completion['pending']=list(unique.values())
        if verify and not verify.get('verifierOk', verify.get('ok')) and not completion['pending']:
            completion['pending'].append(dict(kind='check', id='execution', role='executor', state='unverified',
                text=str(verify.get('reason') or '本轮检查未通过或证据不足')[:300]))
        if status == 'success' and completion['pending']:
            completion['label'] = '本轮已结束 · 仍有未验收事项'
        return completion

    def finish(self, status, verify, why=''):
        completion=self.completion(status,verify,why)
        self.session.save(executorWork=self.state, executorCompletion=dict(runId=self.session.run_id, completion=completion))
