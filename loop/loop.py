#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""循环 —— 想 → 做 → 看，直到**验证器**说完成

核心规则只有一条，其余都是它的附加条款：

    ★ "我做完了"不是终止条件，验证器绿了才是。

四条出口（规格 §6）
    success      验证器绿了
    budget       轮数用完（防死循环）
    stuck        同工具同参数连续太多次（防原地打转）
    needs_human  碰到不可逆工具 / 判据缺失

为什么要自己写而不是套框架
    循环本身几百行；难点在"在哪停"和"谁有权判完成"。
    这两件事我们已经有判据了（`bin/accept.py` 就是现成的验证器）。
"""
from __future__ import annotations

import concurrent.futures as cf
from contextlib import nullcontext
from functools import partial
import datetime as dt
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

from .provider import Msg, Interrupted, ProviderError, assistant_tool_calls
from . import compact as CP
from . import context as CTX
from . import hooks as _HOOKS
from . import snapshot as _SNAP
from .policy import Policy
from .workbench import Problem

# 软拒绝（approval_denied）把用户拒绝原因交回模型调整方案；仅超时、撤销或达到连续拒绝上限（security_stopped）时停轮。
APPROVAL_STOPS = {"approval_expired", "approval_revoked", "security_stopped"}
TOOL_PRELUDE_INSTRUCTION = (
    "\n进入新工作阶段或获得关键发现时，用用户语言简短交代对象、目的或结论（省略工具名与内部推理）；"
    "同一步中的连续读写或状态查询无需重复播报，不提前宣称未返回的工具结果。"
)


def tool_prelude(text, calls):
    if text and text.strip():
        return text.strip()
    names = {call["name"] for call in calls if isinstance(call.get("name"), str)}
    operations = []
    if names & {"write_project_file", "edit_project_file", "restore_project_file", "undo_own_project_write", "write_file", "apply_patch", "edit_file"}:
        operations.append("处理文件改动")
    if names & {"run_project_check", "run_project_shell", "run_shell", "shell", "bash"}:
        operations.append("运行命令并核对输出")
    if names & {"inspect_code", "search_project_code", "read_project_resource", "read_file", "search_files"}:
        operations.append("读取相关资料")
    if "ask_human" in names:
        operations.append("请你确认下一步")
    return "接下来会" + ("、".join(operations) or f"执行这批工具操作（{len(calls)} 项）") + "。"


def _record_tool_prelude(reply, turn, *, audit_enabled, record, continuing=False, model=""):
    """Record public text before a batch and suppress generated text on status-only polls."""
    only_status = all(
        call["name"] == "read_check_output"
        or (call["name"] == "project_process" and (call.get("args") or {}).get("action") != "stop")
        for call in reply.tool_calls
    )
    # 续写中的正文会在完整答复中出现，工具卡只展示操作本身。
    prelude = "" if continuing else (reply.text or "").strip()
    if prelude or audit_enabled and not only_status:
        text = tool_prelude(prelude, reply.tool_calls)
        extra = {"model": model} if model else {}
        # 事件保留原始长度，便于区分模型输出与展示截断。
        record(
            "say", role="executor", turn=turn, text=text[:20000], toolPrelude=True,
            toolPreludeFallback=not bool(prelude),
            truncated=len(text) > 20000, full_len=len(text), **extra,
        )


_LIST_ITEM = re.compile(r"^ {0,3}(\d+[.)、])(?=\s|$)")
_RESTART_NOTICE = re.compile(
    r"从?第[ \t]*(\d+)[ \t]*行(?:从这里)?开始(?:完整)?重写"
    r"(?:[，,][ \t]*(?:之后)?继续到第[ \t]*\d+[ \t]*行)?[。.:：]?"
)
_DEDUPE_NOISE_RE = re.compile(
    r"[\s`*_~#>|\[\](){}.,!?;:'\"，。！？；：、（）【】《》“”‘’\-—…·•/\\]+"
)
_COMPLETE_END_CHARS = frozenset("。！？.!?…」』”\")】]>|")


def _has_unclosed_code_fence(text: str) -> bool:
    fence = None
    for marker in re.finditer(r"^ {0,3}(`{3,}|~{3,})(.*)$", text, re.M):
        token, rest = marker.groups()
        if fence is None:
            fence = token
        elif token.startswith(fence) and not rest.strip():
            fence = None
    return fence is not None


def _looks_complete_reply(text: str) -> bool:
    """判断首段回复在结构上是否已完整收尾（无未闭合代码块，且以句末标点/闭合围栏/表格行结束）。"""
    stripped = (text or "").rstrip()
    if not stripped or _has_unclosed_code_fence(stripped):
        return False
    last_line = stripped.rsplit("\n", 1)[-1].strip()
    if re.fullmatch(r"(`{3,}|~{3,})", last_line):
        return True
    return stripped[-1] in _COMPLETE_END_CHARS


def _normalize_for_dedupe(text: str) -> str:
    return _DEDUPE_NOISE_RE.sub("", (text or "").lower())


def _char_bigrams(norm: str) -> set[str]:
    return {norm[i:i + 2] for i in range(len(norm) - 1)} if len(norm) >= 2 else set()


def _dedupe_continuation_rewrite(prefix: str, tail: str, *, confirmation_mode: bool = False) -> str | None:
    """识别断流/续写时模型无视确认码、从头重答整篇内容的情况，避免同一气泡重复两遍。"""
    p_clean = (prefix or "").strip()
    t_clean = (tail or "").strip()
    if not p_clean or not t_clean:
        return None
    np = _normalize_for_dedupe(p_clean)
    nt = _normalize_for_dedupe(t_clean)
    min_len = 40 if confirmation_mode else 60
    if len(np) < min_len or len(nt) < min_len:
        return None

    def _pick_best() -> str:
        p_ok = _looks_complete_reply(p_clean)
        t_ok = _looks_complete_reply(t_clean)
        if t_ok and not p_ok:
            return t_clean
        if t_ok and len(t_clean) >= len(p_clean):
            return t_clean
        return prefix

    # 1. 精确或前缀重合（含模型全文重写后末尾补充少量新句）
    if np == nt or nt.startswith(np) or np.startswith(nt):
        return _pick_best()

    bp = _char_bigrams(np)
    bt = _char_bigrams(nt)
    if not bp or not bt:
        return None
    inter = len(bp & bt)
    union = len(bp | bt)
    jaccard = inter / union
    containment = inter / min(len(bp), len(bt))
    ratio = len(nt) / len(np)

    # 2. 极高字面重合的整篇重答（不依赖 confirmation_mode）
    if len(np) >= 60 and len(nt) >= 60 and jaccard >= 0.55 and 0.55 <= ratio <= 1.8:
        return _pick_best()

    # 3. 断流确认续写（incomplete_stream）且首稿已完整收尾：识别措辞改写的整篇重答
    if confirmation_mode and _looks_complete_reply(p_clean):
        head_len = min(120, len(np), len(nt))
        hbp = _char_bigrams(np[:head_len])
        hbt = _char_bigrams(nt[:head_len])
        head_containment = (
            len(hbp & hbt) / min(len(hbp), len(hbt))
            if hbp and hbt else 0.0
        )
        if (
            jaccard >= 0.28
            or (containment >= 0.40 and 0.45 <= ratio <= 2.2)
            or (head_containment >= 0.28 and containment >= 0.28 and 0.45 <= ratio <= 2.2)
        ):
            return _pick_best()

    return None


def _cut_list_item(prefix: str) -> re.Match[str] | None:
    """只对正文列表请求重写末行。代码里的编号和缩进要原样拼接。"""
    item = _LIST_ITEM.match(prefix.rsplit('\n', 1)[-1])
    if not item:
        return None
    return None if _has_unclosed_code_fence(prefix) else item


def _continuation_prompt(prefix: str, *, confirmation='') -> str:
    if confirmation:
        prompt = (
            '上次传输在结尾处中断，上一段是用户已收到的正文（严禁从头重答或复述任何已有段落）。'
            f'请先核对上一段是否已完整回答原任务：若已完整，请只输出确认码 {confirmation}（前后不要加任何解释、标点或重复正文）；'
            '只有确实缺漏未说完时，才严格从断点紧接着补写缺失的后半段，不要输出确认码。保留换行和代码缩进。'
        )
    else:
        prompt = '上一段回复因达到单次输出长度上限而截断。请紧接刚才未完之处继续输出剩余内容，不要重复前文。'
    item = _cut_list_item(prefix)
    if item:
        prompt += f'末行从编号 {item[1]} 开始。请直接从这个编号开始完整重写末行，保留已有文字，再继续后面的内容。编号前不要加说明或过渡句。'
    elif not (confirmation and _looks_complete_reply(prefix)):
        prompt += '新内容会直接拼在上一段末尾，请先补完截断的那一行，再按原格式换行。'
    return prompt + '如果中途调用工具，拿到结果后继续接着正文写。'


def _stitch_continuation(prefix: str, text: str, *, confirmation_mode: bool = False) -> str:
    """只消除断点处逐字重复的编号行前缀；若续写实际为整篇重答则去重择优保留一份。若模型已换项，保留原文并分行。"""
    if not text:
        return prefix
    deduped = _dedupe_continuation_rewrite(prefix, text, confirmation_mode=confirmation_mode)
    if deduped is not None:
        return deduped
    last = prefix.rsplit("\n", 1)[-1]
    item = _cut_list_item(prefix)
    if item:
        # 有些回复在重写编号行前另起一句报进度。只有编号和整个断点
        # 都能对上才去掉这句，不能在后文里搜索重复片段并丢掉中间的正文。
        lead, _, rest = text.lstrip('\r\n').partition('\n')
        notice = _RESTART_NOTICE.fullmatch(lead.strip())
        if notice and notice[1] == item[1][:-1]:
            restart = rest.lstrip('\r\n')
            if restart.startswith(last) and _LIST_ITEM.match(restart):
                return prefix + restart[len(last):]
        if text.startswith(last):
            text = text[len(last):]
        elif last == item[0] and text.startswith(last[-1] + " "):
            text = text[1:]
        elif (following := _LIST_ITEM.match(text)) and following[1] != item[1]:
            text = '\n' + text
    return prefix + text


def verification_boundary(calls):
    """Return the version of a check-only batch that cannot advance verification."""
    if not calls or any(name not in {"run_project_check", "read_check_output", "inspect_code", "read_action_evidence"}
                        for name, _ in calls):
        return None
    checks = [result for name, result in calls if name == "run_project_check"]
    if not checks or not all(isinstance(result, dict) and result.get("code") == "verification_closed" for result in checks):
        return None
    return tuple(sorted({r["verification"]["revision"] for r in checks}))


def tool_waits(result):
    return isinstance(result, dict) and (
        result.get("needs_human") or (isinstance(result.get("code"), str)
                                      and result["code"] in APPROVAL_STOPS)
    )


def handoff_operation(name, result):
    """A user handoff suspends this step. A background job can run alongside it."""
    if (name in {"desktop_request_input", "desktop_wait"} and isinstance(result, dict)
            and result.get("background") and result.get("until") == "user_resumed"):
        return result.get("operationId")
    return None


def emit_tool_wait(emit, result, *, role, action_id, tool, **fields):
    why = str(result.get("error") or result.get("question") or "需要用户决定")[:400]
    if result.get("question"):
        emit("ask_human", role=role, action_id=action_id, tool=tool,
             question=result["question"], options=result.get("options"),
             memoryConflictId=result.get("memoryConflictId"))
    emit("needs_human", role=role, action_id=action_id, tool=tool,
         why=why, code=result.get("code"), blocked_by=result.get("blocked_by") or "",
         sig=result.get("grant_sig") or "", gkind=result.get("grant_kind") or "",
         gscope=result.get("grant_scope"), label=result.get("label") or "",
         hint=str(result.get("hint") or "")[:300],
         approvalRefs=[result["grant_sig"]] if result.get("grant_sig") else [],
         **fields)
    return why


def pairing_errors(msgs: list) -> list:
    """检查 tool_calls ↔ tool 的配对是否**连续且完整**。返回问题列表，空 = 没问题。

    为什么要有这个函数
        这条规则靠人眼看不出来，而违反了就是 400，且报错说的是"工具消息不够"，
        听起来像"少了一条结果"，实际往往是"中间被插了一条 user"。
        会插消息的地方有两个：**总纲注入** 和（将来的）压缩/摘要。
        每个动 msgs 的地方，都该在动手之后跑一次这个。

    规则（接口就是这么要求的）
        一条 assistant 带 N 个 tool_calls ⇒ 它**紧接着**必须有 N 条 tool 消息，
        id 一一对应、顺序一致。中间夹任何别的角色都算断。
    """
    errs = []
    i = 0
    while i < len(msgs):
        m = msgs[i]
        if getattr(m, "role", "") == "assistant" and getattr(m, "tool_calls", None):
            want = [tc.get("id") for tc in m.tool_calls]
            j, got = i + 1, []
            while j < len(msgs) and getattr(msgs[j], "role", "") == "tool":
                got.append(msgs[j].tool_call_id)
                j += 1
            if got != want:
                errs.append("第 %d 条 assistant 要了 %s，紧接着的 tool 是 %s"
                            % (i, want, got))
        i += 1
    return errs


def repair_msgs(msgs: list) -> list:
    """Repair legacy/incomplete tool groups without guessing whether a tool ran."""
    repaired = []
    i = 0
    while i < len(msgs):
        message = msgs[i]
        repaired.append(message)
        i += 1
        if message.role != "assistant" or not message.tool_calls:
            continue
        results = {}
        images = []
        while i < len(msgs):
            item = msgs[i]
            if item.role == "tool":
                results[item.tool_call_id] = item
            elif item.role == "user" and isinstance(item.content, list) and any(
                    isinstance(part, dict) and part.get("type") == "image_url" for part in item.content):
                images.append(item)
            else:
                break
            i += 1
        for call in message.tool_calls:
            cid = call["id"]
            repaired.append(results.get(cid) or Msg("tool", json.dumps({
                "ok": False, "execution_state": "unknown",
                "error": "旧存档缺少结果，执行状态未知。先核对动作证据，禁止直接重做。",
            }, ensure_ascii=False), tool_call_id=cid))
        repaired.extend(images)
    return repaired


def _take_notices(session, limit: int = 4) -> list[str]:
    """取走会话目录里待投的旁路通知。取走即移入 `notices/read/`，同一句不会重复投。

    ★ 为什么用"移动文件"而不是"记一个已读计数"：
      计数是第二份状态。一旦和目录不同步（崩在中间、人手工删了一个），
      要么重复投、要么永远不投 —— 两种都不会报错。移动文件没有这个问题：
      移动是原子的，移动失败就是没投，下次还会投。

    ★ 为什么限 4 条：通知是**打断注意力**的东西，攒一堆等于逼它读第二份任务书。
      多的留在目录里，下一个执行步再投 —— 一条一条来。
    """
    d = Path(getattr(session, "dir", "") or "")
    box = d / "notices"
    if not box.is_dir():
        return []
    out = []
    try:
        done = box / "read"
        done.mkdir(parents=True, exist_ok=True)
    except OSError:
        return []
    for f in sorted(box.glob("*.json")):
        t = ""
        try:
            t = str(json.loads(f.read_text(encoding="utf-8")).get("text") or "").strip()
        except Exception:
            t = ""
        try:
            f.replace(done / f.name)
        except OSError:
            continue
        if t:
            out.append(t)
        if len(out) >= limit:
            break
    return out


# `messages` 是要留给会话续跑的消息。工作状态先追加到这份列表，再为本次请求组装子任务回执和附件。
# `submission_message` 指向本次发送的用户消息，`submission_attachments` 来自这条发送记录。`origins` 把替换后的请求消息连回原对象。
def _prepare_model_messages(session, messages, *,
                            attachment_send, submission_message, attached_images, submission_attachments,
                            origins):
    """更新会话消息，再按当前授权组装本次模型请求的消息。"""
    if getattr(session, "dir", None) and any(getattr(message, "image_action", None) for message in messages):
        from .image_evidence import drop_revoked_images

        drop_revoked_images(Path(session.dir).name, messages)
    if session is not None:
        from .working_context import append_updates

        append_updates(session, "executor", messages)

    from .subtasks import result_messages_for_request
    from .video_inputs import for_run
    from .desktop_tools import prune_request_messages

    if previous := getattr(session, "handoff_history", None):
        # Restore the interrupted tool exchanges without copying them into the
        # new checkpoint or adding the intervening task's private messages.
        from .image_evidence import drop_revoked_images

        drop_revoked_images(Path(session.dir).name, previous)
        boundary = int(bool(messages and messages[0].role == "system"))
        messages = messages[:boundary] + [m for m in previous if m.role != "system"] + messages[boundary:]
    request_messages = result_messages_for_request(session, messages)
    if session is not None:
        request_messages = for_run(request_messages, session.run_id, origins=origins)
    request_messages = prune_request_messages(request_messages, keep_uia=1, keep_images=2, origins=origins)
    if not attachment_send:
        return request_messages

    from .image_evidence import drop_revoked_images, for_submission

    allowed_images = list(attached_images)
    if allowed_images:
        drop_revoked_images(Path(session.dir).name, allowed_images)
    if len(allowed_images) != len(attached_images):
        from .context_manager import ContextBlocked

        raise ContextBlocked("本次发送的图片读取权限已变化。请移除不可读的附件后重新发送。")
    submission = for_submission(request_messages, submission_message, allowed_images, submission_attachments)
    for previous, projected in zip(request_messages, submission):
        if projected is not previous:
            origins[id(projected)] = origins.get(id(previous), previous)
    return submission


def _switches_checkout(job):
    return job['name'] == 'manage_worktrees' and job['args'].get('action') in ('create', 'select', 'auto')


# `_jobs` 来自同一条模型回复。`job['i']` 是调用在回复里的位置，`_exec` 返回 `(回执, 耗时毫秒)`。
# 回退快照另按调用位置登记。后续仍按模型提交顺序记回执，即使只读工具先执行或提前完成。
def _dispatch_tool_batch(_jobs, _exec, *, parallel_tools, tool_timeout,
                         _stop_step, review, _tool_cancel, _batch_wait, rec, turn):
    """只读工具可提前并发，但不能越过决定其读取位置的切树操作。"""
    _par = []
    for job in _jobs:
        if _switches_checkout(job):
            break
        if getattr(job["tool"], "readonly", False):
            _par.append(job)
    _par_i = {_j["i"] for _j in _par}
    _seq = [_j for _j in _jobs if _j["i"] not in _par_i]
    _results: dict = {}
    _t_batch = time.time()
    _stopped_mid_tools = False

    def _await(_f, _deadline):
        """等一个工具，但**每 0.1 秒看一眼是不是有人叫停**。

        返回 (好了吗, 结果, 是被叫停了吗)。
        ★ 这是"按了暂停很久才停"的第二半修复（第一半在 run_check 内部
          杀进程树）：原来这里是 `_exec(_j)` 直接阻塞，主线程闷在里面，
          control.json 一次都没被读。
        """
        nonlocal _stopped_mid_tools
        while True:
            try:
                return True, _f.result(timeout=0.1), False
            except cf.TimeoutError as error:
                # A settled worker can itself raise TimeoutError.
                if _f.done() and not _f.cancelled() and _f.exception() is error:
                    return True, ({"ok": False, "execution_state": "unknown",
                                   "error": "工具回执超时，请核对动作证据"}, 0), False
                stopping = bool(_stop_step and _stop_step())
                expired = bool(_deadline and time.time() > _deadline or review and review.timed_out())
                if stopping or expired:
                    if not _tool_cancel.is_set():
                        rec("tool_cancelling", turn=turn,
                            reason="timeout" if expired else "requested",
                            note="已请求停止，等待正在执行的工具确认结束；尚未停止")
                    _tool_cancel.set()
                    _stopped_mid_tools = True
                    # Python cannot kill running threads. Preserve ownership
                    # until the tool settles; never publish a false terminal state.
            except cf.CancelledError:
                return True, ({"ok": False, "error": "因暂停未执行",
                               "execution_state": "cancelled_before_start"}, 0), False
            except Exception as _e:
                return True, ({"ok": False,
                               "execution_state": "unknown",
                               "error": "工具回执缺失，请核对动作证据：%s" % _e}, 0), False

    # ★ 批次等待也可以不设（None / 0 = 一直等）。
    #   留这个口是因为单条命令已经由"静默才杀"管着了，
    #   再压一层总时长只会把"慢但活着"的工具又杀掉一次。
    _deadline = (_t_batch + float(tool_timeout)) if tool_timeout else 0.0

    if _par:
        _ex = cf.ThreadPoolExecutor(max_workers=min(8, len(_par)) if parallel_tools else 1)
        try:
            _futs = {_ex.submit(_exec, _j): _j for _j in _par}
            for _f, _j in list(_futs.items()):
                _fin, _val, _stop = _await(_f, _deadline)
                if _fin:
                    _results[_j["i"]] = _val
                    if _stopped_mid_tools:
                        for pending in _futs:
                            pending.cancel()
                elif _stop:
                    _stopped_mid_tools = True
                    break
                else:
                    # Defensive fallback; _await normally waits for settlement.
                    _results[_j["i"]] = (
                        {"ok": False,
                         "error": "并发执行超时（%ds）" % tool_timeout}, 0)
            for _f, _j in _futs.items():
                if _j["i"] not in _results:
                    _results[_j["i"]] = (
                        {"ok": False, "error": "因暂停未执行"}, 0)
        finally:
            _ex.shutdown(wait=True, cancel_futures=True)
    else:
        for _j in _par:
            _results[_j["i"]] = _exec(_j)

    # 串行的（写文件等有副作用的）也丢进线程等 ——
    # ★ 不是为了并发（它们是串行的，一个等一个），而是为了让**主线程空出来**
    #   看停止请求。直接调用等于把主线程抵押给这个工具。
    if _seq and not _stopped_mid_tools and not _batch_wait.is_set():
        _ex2 = cf.ThreadPoolExecutor(max_workers=1)
        try:
            for _j in _seq:
                _f = _ex2.submit(_exec, _j)
                _fin, _val, _stop = _await(_f, _deadline)
                if _fin:
                    _results[_j["i"]] = _val
                    if _stopped_mid_tools or _batch_wait.is_set():
                        break
                elif _stop:
                    _stopped_mid_tools = True
                    break
                else:
                    _results[_j["i"]] = (
                        {"ok": False,
                         "error": "执行超时（%ds）" % tool_timeout}, 0)
        finally:
            _ex2.shutdown(wait=True, cancel_futures=True)
    return _results, _t_batch, _stopped_mid_tools, _par_i


def _record_tool_result(job, result, *, session, turn, elapsed_ms, snapshot_id,
                        parallel, notify_hooks, record):
    """Record the UI event and remove the diff from the model-bound result copy."""
    from .check_sessions import pending as check_pending, reused as check_reused
    from .tools import describe

    name = job["name"]
    args = job["args"]
    is_object = isinstance(result, dict)
    diff_text = str(result.pop("diff", "") or "") if is_object else ""
    diff_file = ""
    if diff_text and session is not None:
        try:
            directory = Path(session.dir) / "diff"
            directory.mkdir(parents=True, exist_ok=True)
            # The review event and the rollback snapshot share this number.
            diff_file = "%04d.diff" % int(snapshot_id or 0)
            (directory / diff_file).write_text(diff_text, encoding="utf-8")
        except OSError:
            diff_file = ""

    tool_output = (
        {key: value for key, value in result.items() if key not in {"image", "imageView"}}
        if is_object else result
    )
    try:
        payload = json.dumps(tool_output, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError) as error:
        from .tool_results import fallback_value

        tool_output = fallback_value(tool_output, error, facts_only=True)
        payload = json.dumps(tool_output, ensure_ascii=False)
    summary = str(tool_output.get("summary") or "") if is_object else ""
    if not summary:
        try:
            summary = describe(name, args)
        except Exception:
            summary = ""
    background_desktop = (
        name in {"desktop_wait", "desktop_request_input"}
        and is_object and result.get("background") is True
    )
    background = (
        (
            name in {"run_project_check", "run_project_shell"}
            and check_pending(result) and not check_reused(result)
        )
        or background_desktop
    )
    state = None
    if background_desktop:
        state = "running"
    elif background:
        state = "unknown" if result["execution"]["state"] == "unknown" else "running"
    ok = bool(result.get("ok")) if is_object else None
    path = (tool_output.get("path") or tool_output.get("written") or tool_output.get("edited")) if is_object else None
    diff = (
        {"add": result.get("diff_add"), "del": result.get("diff_del"), "file": diff_file}
        if diff_file else None
    )
    desktop_meta = None
    if isinstance(name, str) and name.startswith("desktop_") and is_object:
        from . import desktop_tools as _DESKTOP_TOOLS

        desktop_meta = _DESKTOP_TOOLS.event_meta(name, args, result)
    extra_fields = {}
    if desktop_meta is not None:
        extra_fields["desktopMeta"] = desktop_meta
        if desktop_meta.get("operationId"):
            extra_fields["operationId"] = desktop_meta["operationId"]
    record(
        "tool", action_id=job["action_id"], tool=name, args=args, state=state,
        backgroundPending=background, turn=turn, ok=ok, summary=summary,
        snap=snapshot_id, diff=diff, out=_brief(tool_output, name),
        ctx_chars=min(len(payload), 4000), elapsed_ms=elapsed_ms, call_id=job["cid"],
        parallel=parallel, path=path, **extra_fields,
    )
    if notify_hooks:
        # PostToolUse observes the result. A failing hook cannot interrupt the run.
        try:
            hooks = _HOOKS.run("PostToolUse", {
                "event": "PostToolUse", "tool": name, "args": args, "ok": ok, "path": path,
            }, Path.cwd())
            for hook in hooks:
                record("hook", **hook, note=_HOOKS.brief(hook))
        except Exception:
            pass


def _tool_result_message(job, result, *, session, turn, run_id, native, registry, record):
    """Prepare the model-facing tool receipt and detach any image for the batch."""
    from .tool_results import project as project_tool_result

    image = None
    if isinstance(result, dict) and result.get("image"):
        image = result.pop("image")
        result.pop("imageView", None)

    tool = job["tool"]
    name = job["name"]
    action_id = job["action_id"]
    args = job["args"]
    projection = project_tool_result(tool, result, args)
    if native or projection.metadata["state"] != "rendered":
        record("tool_projection", action_id=action_id, tool=name, **projection.metadata)
    model_view = projection.value
    model_result = (
        dict(model_view, _harnessEvidence={"actionId": action_id, "runId": run_id})
        if isinstance(model_view, dict) else model_view
    )

    if native:
        from .tool_spill import payload as retained_tool_payload

        if isinstance(model_result, dict) and job.get("codePageSource"):
            model_result["_harnessCodePage"] = job["codePageSource"]
        content = retained_tool_payload(
            model_result, session, action_id=action_id, run_id=run_id,
            tool_name=name, args=args, page_policy=getattr(tool, "result_page", None),
            recoverable=registry.get("read_action_evidence") is not None
                and "read_action_evidence" in registry.names()
                and registry.get("use_tool_group") is not None,
            record=record, renderer=projection.metadata["renderer"],
        )
    else:
        page_policy = getattr(tool, "result_page", None)
        content = _tool_msg_payload(
            model_result, session, turn, job["i"], action_id=action_id,
            bounded_code_page=page_policy == "code" or name in {
                "search_project_code", "inspect_code", "read_project_resource",
            },
            bounded_requirements_page=page_policy == "requirements"
                or name == "read_task_requirements",
        )
    return Msg("tool", content, tool_call_id=job["cid"]), image


# `outcome` 是本次运行已结算的结果，`messages` 是供下次续跑的消息对象。先落盘，再发结束事件。
def _publish_run_end(session, outcome, *, run_id, task, messages, actions,
                     execution_core, record, model_name="", usage_start_offset=0):
    """Persist the run checkpoint before announcing the end or invoking Stop."""
    status = outcome["status"]
    turns = outcome["turns"]
    why = outcome["why"]
    if session is not None:
        question = next((row for row in reversed(actions) if row.get("act") == "ask_human"), {})
        try:
            saved_payload = dict(
                outcome, run_id=run_id,
                public_reply_persisted=True,
                waitQuestion=status == "needs_human" and bool(question),
                waitConflictId=question.get("memoryConflictId") if status == "needs_human" else None,
                task=task, msgs=[message.dump() for message in messages],
            )
            if isinstance(model_name, str) and model_name.strip():
                saved_payload["model"] = model_name.strip()
            session.save(**saved_payload)
            if execution_core:
                execution_core.finish(status, outcome["verify"], why)
            if getattr(session, "worker_contract", False):
                from .worker_plugins import parent_finished

                parent_finished(session, status)
            end_extra = {}
            if getattr(session, "dir", None):
                try:
                    from . import cost as _COST

                    run_usage = _COST.run_usage(
                        session.dir,
                        run_id,
                        conversation_id=Path(session.dir).name,
                        start_offset=usage_start_offset,
                    )
                    if run_usage:
                        end_extra["runUsage"] = run_usage
                except Exception:
                    pass
            if "budgetExceeded" in outcome:
                end_extra["budgetExceeded"] = outcome["budgetExceeded"]
            if "budgetUsage" in outcome:
                end_extra["budgetUsage"] = outcome["budgetUsage"]
            session.emit("end", run_id=run_id, status=status, turns=turns, why=why or "", **end_extra)
        except Exception as error:
            record("session_save_failed", error="%s: %s" % (type(error).__name__, error))

    # Stop also covers sessionless runs and runs ending to wait for the user.
    try:
        for hook in _HOOKS.run("Stop", {
            "event": "Stop", "status": status, "turns": turns, "why": (why or "")[:400],
            "session": str(getattr(session, "dir", "") or ""),
        }, Path.cwd()):
            record("hook", **hook, note=_HOOKS.brief(hook))
    except Exception:
        pass


def _record_run_failure(error, *, review, executor_only, record):
    """Record the recovery event and select which run outcome to publish."""
    from .context_manager import ContextBlocked
    from .execution_policy import BudgetExhausted
    from .provider import ProviderError

    if review and review.active and isinstance(error, (BudgetExhausted, ProviderError, ContextBlocked)):
        return "review", True
    if executor_only and isinstance(error, ProviderError) and error.kind == 'budget':
        record('model_output_truncated', role='executor', reason=str(error))
        return "budget", True
    if isinstance(error, ProviderError) and error.kind == 'recovery_exhausted':
        fields = dict(role='executor', reason=str(error))
        for attr, key in (
            ('model_name', 'modelName'),
            ('stage', 'stage'),
            ('request_id', 'requestId'),
            ('attempt', 'attempt'),
            ('cause_kind', 'errorKind'),
        ):
            value = getattr(error, attr, None)
            if value not in (None, ''):
                fields[key] = value
        record('provider_unavailable', **fields)
        return "paused", True
    if str(getattr(error, "code", "")).startswith(("approval_", "security_", "sandbox_", "unsupported_runtime")):
        record("needs_human", reason="security_boundary", why=str(error))
        return "needs_human", False
    if isinstance(error, ContextBlocked):
        record("paused", reason="context_blocked", note=str(error))
        return "paused", False
    record("error", error="%s: %s" % (type(error).__name__, error))
    return "error", False


# `task` 是启动方传入的任务目标，`task_message` 可携带本次用户消息及其来源。`resume_msgs` 来自上次落盘的会话检查点。
# `turn` 是主循环的执行步编号。一步内可有 Provider 重试，一次运行可以包含多步及工具往返。
def run(task: str, provider, registry, verify, *,
        system: str = "", max_turns: int = 0, max_same: int = 2,
        allow_danger: bool = False, trace_path: Path | None = None,
        session=None, should_stop=None, resume_msgs=None,
        on_turn=None, parallel_tools: bool = True, should_stop_step=None, should_stop_model=None,
        tool_timeout: float | None = None, on_delta=None, on_flush=None, policy=None,
        watch=None, peer=None, inbox=None,
        compact_at: int = 0, compact_cfg: dict | None = None,
        ctx_limit: int = 0, task_message=None,
        executor_only=False, execution_core=None, system_fragments=None,
        input_images=(), submission_message=None, submission_attachments=(),
        session_budget: dict | None = None,
        scheduled_budget: dict | None = None,
        subagent_budget: dict | None = None) -> dict:
    """跑一轮。返回结果 dict，不抛异常（除非 provider 自己炸）。

    session（可选）
        落盘载体。给了它，**每条事件立刻写一行**，**每一轮存一次 msgs**。
        不给就退化成"攒到最后写 trace"，和以前一样（366 条验收靠这条保持不动）。

    should_stop（可选）
        每轮开头问一次。返回 True 就进 **paused** 出口 —— 这是第五个出口。
        为什么用回调而不是在这里装信号处理：装信号是平台的事，
        库装了就会干扰调用方（比如 UI 自己也要处理 Ctrl+C）。**库不碰信号。**

    should_stop_step（可选）
        模型调用和工具执行期间问的停止回调。普通调用不传时等于 should_stop；
        「步边界插话」会单独传一个只响应立即暂停的回调，使当前执行步完整结束。

    resume_msgs（可选）
        从存档恢复的消息列表。给了就接着跑，不再塞 task。

    on_turn（可选）
        每轮开头调一次，参数是轮次。用来续租约 / 刷心跳 ——
        不刷的话，一次长时间的模型调用会让别人以为这个会话已经死了。

    on_flush（可选）
        每次模型调用返回后、写 llm/say 定稿前调用。流式调用方用它清空本次增量缓冲，
        保证顺序恒为「增量 → 定稿」，不把上一轮的残片带进下一轮。

    parallel_tools / tool_timeout（可选）
        同一条回复里**标了 readonly 的工具**并发执行，其余串行。
        默认开。关掉（False）只用于两种情况：调试"到底哪一步慢"、
        或者某个调用方自己就是单线程环境不想引入线程。
        ★ 并发的是**只读**工具，写类永远串行 —— 两个写操作同时动一个文件，
          谁都不会报错，而顺序不可复现。这一点不靠自觉，靠 `Tool.readonly` 默认 False。

    compact_at 保留旧调用兼容，不再按估算值触发压缩。
        所有实际压缩统一在 provider 请求边界核对用户/API实际限额。
    """
    from . import review_notes

    audit_enabled = bool(getattr(session, "dir", None))
    from .prompt_fragments import PromptFragments
    fragments = system_fragments.copy() if system_fragments is not None else PromptFragments().add('base', system)
    if audit_enabled and system:
        fragments.add('review-notes', review_notes.INSTRUCTION, 800)
        fragments.add('tool-prelude', TOOL_PRELUDE_INSTRUCTION, 900)
        if registry.get("edit_project_file"):
            fragments.add('editing-and-checks', (
                "\n【编辑与验证】改代码优先 edit_project_file 精准替换，整写不用占位符；误写可按需开启 recovery 工具组后用原 operationId 调 undo_own_project_write。"
                "先跑最小复现检查再跑相关回归；额外诊断或宽测调用前标 purpose=exploration，真实验收用 acceptance（已失败的验收不降级为探索）。"
                "环境或外部依赖受阻时保留证据并收口，不循环重复、不在检查里 stash；收尾按当前版本 verification 回执说明覆盖范围。"
            ), 1000)
    has_desktop_tools = bool(
        registry is not None
        and any(registry.get(name) is not None for name in ("desktop_observe", "desktop_act", "desktop_list_targets"))
    )
    if has_desktop_tools or (audit_enabled and system):
        from .desktop_cu.screen_guard import UNTRUSTED_SCREEN_SYSTEM_RULE
        fragments.add('untrusted-screen-guard', "\n" + UNTRUSTED_SCREEN_SYSTEM_RULE, 950)
    system = fragments.render()
    msgs = []
    if resume_msgs:
        msgs = list(resume_msgs)          # 对话历史保留，系统注入采用本次运行快照
        if system:
            msgs = [Msg("system",system,context_parts=fragments.parts())] + [m for m in msgs if m.role != "system"]
    else:
        if system:
            msgs.append(Msg("system", system, context_parts=fragments.parts()))
        msgs.append(task_message if task_message is not None else Msg("user", task))
    # Keep the exact human message identity even if an agreement or runtime update follows it.
    attached_images = list(input_images)
    delivered_videos = set()
    attachment_send = bool(submission_attachments or attached_images)
    if attachment_send and submission_message is None:
        if resume_msgs:
            # A resumed submission may already be in the checkpoint, followed by host notes.
            submission_message = next((m for m in reversed(msgs) if m.role == "user"
                                       and task_message is not None and m.content == task_message.content), None)
        else:
            submission_message = msgs[-1]

    actions: list[dict] = []
    trace = []
    last_sig = None
    same = 0
    status = "budget"
    final = ""
    last_verify = None

    # ★ 门禁。没传 policy 时**按默认档围住**，不再退回 trusted。
    #   原来这里是 `Policy("trusted")`，理由是"兼容现有用例"——
    #   但那意味着：谁忘了传 policy，谁就拿到了全开权限，而且看不出来。
    #   一个默认值只有两种：要么拦住，要么等于没装门禁。
    #   调用方要全开，请显式写 Policy("trusted") 并说明理由。
    _pol = policy if policy is not None else Policy("workspace")

    # ★ 快照模块要会话目录（存档就放在那儿）。不设 = 不存快照，安静跳过。
    try:
        _SNAP.init(getattr(session, "dir", None) if session is not None else None)
    except Exception:
        pass
    from . import tools as _TOOLS
    _run_id = (session.owned_run_id() if callable(getattr(session,'owned_run_id',None)) else None) or uuid.uuid4().hex
    if getattr(session, "dir", None):
        from . import permissions as _PERMISSIONS
        _PERMISSIONS.freeze(_run_id, Path(session.dir).name)
        # Legacy trusted configuration must not silently bypass the new mode.
        _permission_owner = _TOOLS.set_call(dict(runId=_run_id,sessionId=Path(session.dir).name))
        try:
            if _pol.mode == "trusted" and _PERMISSIONS.effective_sandbox() != "danger-full-access":
                _pol = Policy("workspace",root=_pol.root,rules=_pol.rules,scope=_pol.scope)
        finally:
            _TOOLS.reset_call(_permission_owner)
    _execution_attempt_id=uuid.uuid4().hex

    def rec(kind, **kw):
        kw.setdefault("run_id", _run_id)
        if (kind == "say" and kw.get("roleSummary") and restart_pair
                and kw.get("text", "").startswith(restart_pair[0].content.strip()[:20000])):
            kw["continuedRuns"] = session.task_input.get("continuedRuns", [])
        # ★ 有 session 就立刻落盘。没有就只攒内存 —— 保持老行为，验收不受影响。
        if session is not None:
            row = session.emit(kind, **kw)
        else:
            row = {"t": dt.datetime.now().strftime("%H:%M:%S"), "act": kind}
            row.update(kw)
        actions.append(row)
        trace.append(row)
        return row

    from .completion_review import CompletionReview, ReviewLimit, actionable, closing_text
    from . import cost as _COST, project_delivery, project_task_view
    project_owner = Path(session.dir).name if executor_only and execution_core and session else None
    usage_start_offset = 0 if resume_msgs else int(getattr(session, "_size", 0) or 0)
    _session_id = Path(session.dir).name if getattr(session, "dir", None) else ""

    def _resolve_initial_budgets() -> dict[str, dict | None]:
        sess_b = _COST.normalize_budget(session_budget)
        if sess_b is None and session is not None:
            sess_b = _COST.get_session_budget(session)
        sched_b = _COST.normalize_budget(scheduled_budget)
        if sched_b is None and session is not None:
            sched_b = _COST.normalize_budget(getattr(session, "scheduled_budget", None))
        if sched_b is None and _session_id:
            try:
                from . import scheduled_tasks as _SCHED
                sched_b = _SCHED.effective_scheduled_budget(_session_id, run_id=_run_id)
            except Exception:
                sched_b = None
        sub_b = _COST.normalize_budget(subagent_budget)
        if sub_b is None and session is not None:
            sub_b = _COST.normalize_budget(getattr(session, "subagent_budget", None))
        if sub_b is None and _session_id:
            _del_id = None
            if getattr(session, "dir", None):
                try:
                    _cfg_path = Path(session.dir) / "execution-runs" / (_run_id + ".json")
                    if _cfg_path.is_file():
                        _cfg_doc = json.loads(_cfg_path.read_text(encoding="utf-8"))
                        if isinstance(_cfg_doc, dict) and isinstance(_cfg_doc.get("config"), dict):
                            _del_id = _cfg_doc["config"].get("delegationId")
                except (OSError, ValueError):
                    pass
            try:
                from . import delegations as _DELEGATIONS
                sub_b = _DELEGATIONS.effective_subagent_budget(_session_id, delegation_id=_del_id)
            except Exception:
                sub_b = None
        return {
            "session": sess_b,
            "scheduled_task": sched_b,
            "subagent": sub_b,
        }

    _base_budgets = _resolve_initial_budgets()
    _has_budgets = any(_base_budgets.values())
    _effective_budgets = {k: (dict(v) if v else None) for k, v in _base_budgets.items()}
    _run_llm_events: list[dict] = []
    _prior_session_llm_events: list[dict] = []
    if _has_budgets and _base_budgets.get("session") is not None and getattr(session, "dir", None):
        try:
            _prior_session_llm_events = [
                ev for ev in _COST._events(Path(session.dir))
                if _COST._is_llm_event(ev)
            ]
        except Exception:
            _prior_session_llm_events = []
    _budget_warned: set[tuple[str, str]] = set()
    _budget_halted = False
    _budget_breaches: list[dict] = []
    _budget_approved_count = 0
    _partial_texts: list[str] = []
    hold_text = False
    tool_text_retries = 0
    length_continued = False
    restart_pair = getattr(session, "restart_continuation", None)
    continuation: tuple[Msg, Msg] | None = restart_pair
    continuation_tools: list[Msg] = []
    confirmation = ''
    confirmation_prefix = ''

    def _join_continuation(tail, *, truncated=False):
        """只撤掉本轮临时放入的首段和续写提示，保留夹在中间的工具调用和回执。"""
        nonlocal continuation, confirmation
        if continuation is None:
            return tail
        was_confirmation = bool(confirmation)
        if confirmation and (candidate := tail.strip()):
            # 确认码可能被包裹在反引号/标点/简短确认语里，或传输中断只传出一半；均按已完整处理，不把控制字符写进正文。
            if confirmation in candidate:
                remainder = candidate.replace(confirmation, "").strip(" \t\r\n`*_~\"'.,!?，。！？：:；;")
                tail = '' if (not remainder or len(remainder) <= 24) else candidate.replace(confirmation, "").strip()
            elif truncated and confirmation.startswith(candidate):
                tail = ''
        confirmation = ''
        first, prompt = continuation
        continuation = None
        msgs[:] = [m for m in msgs if m is not first and m is not prompt]
        # DeepSeek 可以在同一条回复中先续写再调用工具。直到工具结果返回
        # 才把这些正文移入最终答复，保留调用 ID、推理字段和成对的工具结果。
        body = first.content
        if restart_pair and first is restart_pair[0]:
            from .conversation_recovery import join_restart
            if continuation_tools:
                body = join_restart(body, continuation_tools[0].content)
                continuation_tools[0].content = ""
            else:
                return join_restart(body, tail)
        had_tools = bool(continuation_tools)
        for message in continuation_tools:
            body = _stitch_continuation(body, message.content)
            message.content = ''
        if had_tools and tail and not body.endswith('\n') and not tail.startswith('\n'):
            body += '\n\n'
        continuation_tools.clear()
        return _stitch_continuation(body, tail, confirmation_mode=(was_confirmation and not had_tools))

    recovered_transport = None
    downloads = project_delivery.DownloadReceipts()
    buffered_final = False
    audit_notes = []
    writeback_rows = None
    recovered_answer = None
    review = None
    review_reason = None
    continuous_delegation = getattr(session, "continuous_delegation", False)
    if executor_only and execution_core and not continuous_delegation:
        try:
            review = CompletionReview.enabled(session, _run_id)
        except (OSError, ValueError, KeyError, TypeError):
            rec("completion_review", status="skipped", reason="ledger_unavailable")
    if review and review.state is not None and not review.active:
        saved = session.load()
        if saved.get('run_id') == _run_id and saved.get('status') in {'success', 'paused', 'budget', 'needs_human', 'error'}:
            return _finish(saved['status'], saved.get('turns', 0), actions, saved.get('final', ''),
                           saved.get('verify'), trace_path, trace, why=saved.get('why') or '')
    selection = getattr(session, 'task_selection', None)
    from .adaptive_reasoning import NextEffort
    effort = NextEffort(provider) if executor_only and execution_core else None
    # A tool call can settle the task before the model sends its public answer.
    routed_turn = selection is not None

    def resume_drafts(*, draft_ids=None):
        if not project_owner:
            return []
        return project_task_view.resume(execution_core.root, project_owner, _run_id,
                                        getattr(session, 'task_input', None), should_stop, draft_ids=draft_ids)

    def report_drafts(rows):
        if rows:
            from .working_context import append_update
            append_update(msgs, 'project-drafts', json.dumps(rows, ensure_ascii=False))

    resumed_drafts = [] if selection else resume_drafts()
    report_drafts(resumed_drafts)

    def resume_switched_drafts(resource_id):
        # 模型可在切树后同一批工具里立即读文件。只重接本任务起初未能恢复的那份草稿。
        pending = {r['draftId']: i for i, r in enumerate(resumed_drafts)
                   if r['resourceId'] == resource_id and r['state'] == 'retained'}
        if pending:
            for row in resume_drafts(draft_ids=pending):
                if row['draftId'] in pending:
                    resumed_drafts[pending[row['draftId']]] = row

    def _settle_and_publish_reply(st, turns, why, settlement):
        """Settle project changes before publishing the final answer."""
        # Share partial progress with _done's error path so a failure after
        # settlement cannot cause it to repeat the filesystem writeback.
        nonlocal last_verify, final, writeback_rows
        review_final = bool(st == 'success' and review and review_reason)
        reviewed = bool(review and review.state is not None)
        unmet = ((last_verify or {}).get('acceptance') or {}).get('ok') is False
        changed = False
        if review_final:
            task_input = getattr(session, 'task_input', None)
            changed = reviewed and review.candidate_unverified(last_verify, task_input)
            unconfirmed = settlement and settlement['reason'] in {'deadline', 'unconfirmed'}
            if unmet or changed or unconfirmed:
                final = closing_text(last_verify, settlement, reviewed=reviewed)
            elif reviewed and (review_reason != 'final_reply' or not final):
                draft = review.draft_text(last_verify, task_input)
                final = '\n\n'.join(part for part in (closing_text(last_verify, settlement), draft) if part)
            elif settlement:
                if review.contradicted(settlement, msgs):
                    final = review.draft_text(last_verify, task_input)
                final = closing_text(last_verify, settlement) + '\n\n' + final

        if project_owner and writeback_rows is None:
            writeback_rows = project_task_view.settle(project_owner, _run_id, st, downloads=downloads)
            writeback_rows.extend(v for v in resumed_drafts if v['state'] == 'retained')
            if writeback_rows:
                session.save(projectWriteback=writeback_rows, projectWritebackRunId=_run_id,
                             projectWritebackBoundary=dict(status=st, turns=turns, why=why))
                rec('project_writeback', results=writeback_rows)
        atlas_rows = []
        # 最近一次成功保存时已经见过本轮是否登记图谱。没有登记时不再读整份会话。
        if project_owner and getattr(session, "atlas_settlement_run", _run_id) == _run_id:
            from .atlas_annotations import settle_run_turns

            try:
                atlas_rows = settle_run_turns(session, _run_id, writeback_rows or [])
            except (OSError, RuntimeError, ValueError, MemoryError) as error:
                rec('atlas_turn_settlement', state='failed', cause=type(error).__name__)
        if writeback_rows:
            # 若本轮内置模型在 Git 仓库写回了实质代码改动且未主动调 atlas_record_turn，宿主零负担自动补记一条人类可读摘要
            if project_owner and st == 'success' and not any(r.get('state') == 'recorded' for r in atlas_rows):
                try:
                    from .atlas_annotations import auto_record_git_turn_if_needed
                    from . import projects as _proj_mod
                    _sc_info = _proj_mod.scope(project_owner)
                    _res_by_id = {r.get('id'): r for r in (_sc_info.get('resources') or []) if isinstance(r, dict)}
                    for _wb in writeback_rows:
                        if not isinstance(_wb, dict) or _wb.get('state') != 'published':
                            continue
                        _rid = _wb.get('resourceId')
                        _res = _res_by_id.get(_rid) or {}
                        _rpath = _res.get('path') or _wb.get('path') or ''
                        _cpaths = [
                            str(f.get('path') or f) if isinstance(f, dict) else str(f)
                            for f in (_wb.get('files') or _wb.get('changedFiles') or ())
                        ]
                        if _rid and _rpath and _cpaths:
                            auto_record_git_turn_if_needed(
                                project_owner,
                                _rid,
                                _rpath,
                                task_text=str(task or ''),
                                final_text=str(final or ''),
                                changed_paths=_cpaths,
                                engine_label='Modot',
                            )
                except Exception:
                    pass
            receipt = project_delivery.receipt_message(writeback_rows)
            if atlas_rows:
                receipt += '\n[atlas-turns]\n' + json.dumps(atlas_rows, ensure_ascii=False)
            if recovered_answer is None:
                final, extra = project_delivery.close_answer(provider, task, final, writeback_rows, receipt,
                    can_request=st == 'success' and turns < _limit,
                    stop=lambda: stop_model() or bool(should_stop and should_stop()), review=review, record=rec, turn=turns,
                    preserve_draft=length_continued)
                turns += extra
            else:
                final, turns = recovered_answer['text'], recovered_answer.get('turn', turns)
            from .working_context import append_update
            append_update(msgs, 'project-writeback', receipt)
            held = [row for row in writeback_rows if row['state'] not in {'published', 'unchanged'}
                    and row.get('code') not in {'background_command_running', 'background_command_stopped'}
                    and not (row.get('code') == 'shell_receipt_unconfirmed' and not row.get('hasDraftChanges'))]
            if any(row['state'] != 'download_failed' for row in held):
                reason = '；'.join(dict.fromkeys(row['reason'] for row in held))
                last_verify = dict(last_verify or {}, ok=False, writeback='incomplete', reason=reason)
                if st == 'success':
                    st, why = 'error', reason
        if atlas_rows and recovered_answer is None:
            atlas_text = '\n'.join(
                f'图谱已记录「{row["title"]}」。' if row['state'] == 'recorded'
                else f'图谱未记录「{row["title"]}」。{row["reason"]}' for row in atlas_rows
            )
            final = '\n\n'.join(part for part in (final, atlas_text) if part)
        if review_final or writeback_rows or buffered_final or atlas_rows:
            def say(text, **fields):
                if writeback_rows:
                    fields['projectWritebackRunId'] = _run_id
                if _active_model():
                    fields['model'] = _active_model()
                return rec('say', role='executor', turn=turns, text=text[:20000], roleSummary=True,
                           truncated=len(text) > 20000, full_len=len(text), attempt_id=_execution_attempt_id, **fields)

            if reviewed:
                final = review.publish(final, review_reason or st, lambda text: say(text, completionReview=review.review_id),
                                       refresh_unsent=bool(writeback_rows) or unmet or changed)
            elif final.strip() and recovered_answer is None:
                say(final.strip(), reviewNotes=audit_notes)
            if final:
                msgs.append(Msg('assistant', content=final))
        return st, turns, why

    def _summarize_final_verification(st, why):
        """Collect versioned checks and required evidence for the closing reply."""
        nonlocal last_verify, final
        if executor_only and session is not None and st in {"success", "paused"}:
            from .code_service import executor_verification

            try:
                prior_runs = review.prior_run_ids() if review and review.state else ()
                summary = executor_verification(Path(session.dir).name, _run_id,
                                                task=getattr(session, 'task_input', None),
                                                prior_run_ids=prior_runs)
            except Exception as error:
                summary = dict(status="unknown", resources=[])
                rec("verification_unavailable", reason=str(error)[:240])
            if summary:
                if execution_core and last_verify is not None:
                    # Keep the original criterion distinct from observational
                    # check coverage; unverified probes are not failed criteria.
                    last_verify = dict(last_verify, verifierOk=bool(last_verify.get('ok')))
                last_verify = dict(last_verify or {}, codeChecks=summary)
                if summary["status"] != "checked":
                    last_verify["ok"] = False
                    if not execution_core:
                        note = "当前交付版本仍有未通过、未运行或未确认的检查。请以对应版本的回执为准。"
                        gaps=[gap.get('text','') for row in summary.get('resources',[]) for gap in row.get('pending',[])]
                        if gaps:
                            note=(note+'\n当前版本尚未验收：'+'；'.join(dict.fromkeys(gaps))[:500]).strip()
                        rec("say", role="executor", text=note, attempt_id=_execution_attempt_id)
                        final = (final + "\n\n" + note).strip()
                        msgs.append(Msg("assistant", content=note))
                if not project_owner and (summary["status"] == "unknown"
                        or any(row["status"] == "unknown" for row in summary["resources"])):
                    st, why = "paused", "检查或工作区版本尚未核实，保留进度"
                rec("executor_verification", **summary)
            if st == "success" and not continuous_delegation and (task_input := getattr(session, "task_input", None)):
                from .delivery_review import executor_gate

                try:
                    gate = executor_gate(session.dir, task_input)
                except Exception as error:
                    gate = dict(ok=False, requirements=[])
                    rec("verification_unavailable", reason=str(error)[:240])
                if gate["requirements"] or not gate["ok"]:
                    last_verify = dict(last_verify or {}, acceptance=gate)
                    if gate["ok"] and last_verify.get("ok"):
                        last_verify["reason"] = "当前交付版本的已登记必验项均有证据"
                    rec("executor_acceptance", **gate)
                if not gate["ok"]:
                    last_verify["ok"] = False
                    gaps = [row["text"][:120] for row in gate["requirements"]
                            if row["status"] not in {"passed", "confirmed"}]
                    why = "必验项尚无当前版本证据" + ("：" + "、".join(gaps[:5]) if gaps else "")
                    last_verify["reason"] = why
                    if not review_reason:
                        rec("say", role="executor", text=why, attempt_id=_execution_attempt_id)
                        final = (final + "\n\n" + why).strip()
                        msgs.append(Msg("assistant", content=why))
        return st, why

    def _prepare_run_end(st, turns, why):
        """Resolve child work, stop signals and pending review before publication."""
        nonlocal final
        _joined_at_exit = _join_children(cancel_pending=st in {'paused','failed','error','needs_human','stuck'}
                                        or bool(execution_core and st == 'budget'), closing=True)
        if _joined_at_exit and (_joined_at_exit.get('unknown') or st == 'success'):
            st, why = 'needs_human', '子任务刚刚汇总或状态未知；没有继续模型判断或假定完成'
        if st == "success" and ((_stop_step and _stop_step()) or (should_stop and should_stop())):
            st, why = "paused", "收到停止请求，保留已确认的进度和回执"
        settlement = None
        if st == 'success' and review and review.active and not review.state.get('publication'):
            settlement = (review.wait_for_checks(getattr(session, 'task_input', None))
                          if not (project_owner and project_task_view.pending_changes(project_owner, _run_id)) else None)
            if settlement:
                rec('completion_review_wait', **settlement)
                if (settlement['reason'] == 'stopped' or (_stop_step and _stop_step())
                        or (should_stop and should_stop())):
                    st, why = 'paused', '收到停止请求，保留复核回执'
            if st == 'success':
                from . import corrections

                if corrections.deliver(session, msgs, _run_id, turns):
                    st, why = 'paused', '收到用户纠正，已写入会话，待继续处理'
                    final = ''
        return st, why, settlement

    def _done(st, turns, why=""):
        """统一出口：先把状态存档，再走原来的 _finish。

        存档放在这里而不是散在各处调用的地方 —— 五个出口漏一个，
        那次中断就会「看起来跑完了，其实没存」，那是最难查的一类。
        """
        nonlocal final, buffered_final
        if continuation and confirmation:
            # 确认请求被停止或失败时，保留断点正文，撤掉临时确认提示。
            final = _join_continuation('')
            buffered_final = True
        st, why, settlement = _prepare_run_end(st, turns, why)
        st, why = _summarize_final_verification(st, why)
        st, turns, why = _settle_and_publish_reply(st, turns, why, settlement)
        if review and review.active:
            try:
                reason = 'paused' if st == 'paused' else review_reason or st
                rec("completion_review", **review.finish(reason, time.time()),
                    verification=last_verify)
            except (OSError, ValueError, KeyError):
                rec("completion_review", status="unconfirmed", reason="ledger_unavailable")
        rec('role_phase',attempt_id=_execution_attempt_id,role='executor',state={'success':'completed','paused':'paused','needs_human':'waiting_human'}.get(st,'failed'),reason=why or st)
        outcome = dict(status=st, turns=turns, why=why, final=final, verify=last_verify)
        if _has_budgets:
            _cur_usage = _COST.summarize_usage_cost(_run_llm_events, model=_active_model())
            outcome["budgetExceeded"] = bool(_budget_halted)
            outcome["budgetUsage"] = _cur_usage
            if _budget_breaches:
                outcome["budgetBreaches"] = list(_budget_breaches)
            if _budget_approved_count > 0:
                outcome["budgetApproved"] = True
        _publish_run_end(
            session, outcome, run_id=_run_id, task=task, messages=msgs, actions=actions,
            execution_core=execution_core, record=rec, model_name=_active_model(),
            usage_start_offset=usage_start_offset,
        )
        return _finish(actions=actions, trace_path=trace_path, trace=trace, **outcome)

    def _join_children(cancel_pending=False, *, wait=True, closing=False, native_only=False, before_delivery=None):
        from . import subtasks, evidence
        if not native_only and getattr(session,'worker_contract',False):
            from .worker_plugins import updates
            updates(session,msgs,closing=closing or cancel_pending,stopping=cancel_pending)
        def accept(result):
            items = [item for item in result["tasks"] if item["state"] != "unknown"]
            if not items:
                return True
            new_messages = [subtasks.result_message(result, item) for item in items]
            if before_delivery is not None:
                new_messages.insert(0, before_delivery)
            try:
                saved = session.load()
                accepted = set(saved.get("nativeSubtaskDeliveries", ()))
                # The parent can pause between saving a child and sending it to the model.
                received = {item["deliveryId"] for item in items}
                pending = set(saved.get("nativeSubtaskPending", ()))
                session.save(run_id=_run_id, nativeSubtaskDeliveries=sorted(accepted | received),
                             nativeSubtaskPending=sorted(pending | received),
                             msgs=[m.dump() for m in [*msgs, *new_messages]])
            except (OSError, ValueError, RuntimeError) as error:
                rec("session_save_failed", error=str(error)[:240])
                return False
            msgs.extend(new_messages)
            return True

        timeout = max(0, review.time_left()) if review and review.active else None
        result = subtasks.join(session, should_stop, cancel_pending, timeout=timeout, wait=wait, accept=accept)
        if result:
            action = uuid.uuid4().hex
            rec('action', action_id=action, tool='harness_join_subtasks', actor='harness', role='executor', state='running', args={}, startedAt=time.time())
            observed = evidence.capture(session, action, result)
            rec('action', action_id=action, tool='harness_join_subtasks', actor='harness', role='executor', state='unknown' if result['unknown'] else 'completed', finishedAt=time.time(), outputEvidence=observed)
        return result

    # 同一次运行的下一次模型请求也可能中断。起点保留在首次执行工具之前。
    write_run_offset = getattr(session, "_size", 0)

    def _checkpoint(turn: int, *, handoff_id=None) -> bool:
        """保存当前消息和这次运行的写入查找起点。"""
        if session is None:
            return False
        try:
            state = dict(run_id=_run_id, status="running", turns=turn, task=task,
                         msgs=[m.dump() for m in msgs])
            state["writeRunOffset"] = write_run_offset
            if handoff_id:
                # 等待时应用可能直接退出。交接编号与这一步工具历史要落在同一份检查点。
                state['taskInput'] = dict(session.task_input, suspendedOperation=handoff_id)
            session.save(**state)
            return True
        except Exception as e:
            rec("session_save_failed", error="%s: %s" % (type(e).__name__, e))
            return False

    # 判据喂回去的次数。到 1 就不再拦 —— 判据是提醒，不是关卡（见下面那个出口）。

    # ★★ 轮数上限：`<= 0` 表示**不限**（2026-10-24 用户拍板）
    #   原话：「轮数上限这种限制是不应该加的……一个是不卡时限，尽量提供资源，
    #         一个是让 ai 自己确认自己是否都做到了。」
    #   轮数上限本来就是"用数字代替判断"，它不知道活干完没有，只知道跑了多少次。
    #   现在停下来的理由变成三个，都是行为判据，不是数字：
    #     ① 模型给出最终答复（且二次询问后仍这么说）
    #     ② stuck：同工具同参数连续重复（真正卡住的唯一可靠信号）
    #     ③ 人叫停（control.json）
    #   ★ 代价要说清：nag 只拦"原地打转"，拦不住"每次换个花样试"。
    #     那种情况只能靠人看事件流 —— 所以事件流必须好用（这也是为什么在改渲染）。
    _limit = max_turns if max_turns > 0 else 10 ** 9

    # ★★ 把 should_stop 挂到工具层 —— 这是「暂停要等很久」的根因修复点。
    #   原来停止只在**模型调用**期间被检查（provider 每 0.1 秒看一次），
    #   而工具执行是 `subprocess.run(timeout=120)` 整条阻塞：
    #   一条 `python bin/accept.py`（实测 130 秒）跑起来之后，control.json 没人看，
    #   人按了暂停要等它跑完 —— 观感就是"我点了暂停，很久之后才停"。
    #   现在 run_check 内部每 0.1 秒看一次这个钩子，收到就杀进程树。
    #   摘钩子放在 finally：进程里可能跑第二个 agent，摘晚了会把别人的停掉。
    # ★★ 停止钩子不再挂到模块级全局（2026-10-27 改）。
    #   原来的写法是"进来时给 `_TOOLS.STOP` 赋值、finally 再还原"，单任务时看不出问题；
    #   两个任务同时跑就会：A 读到 B 的钩子、A 先结束把全局还原成 None
    #   ⇒ **B 从此停不下来**。谁先结束决定结果，不是谁该停。
    #   现在改成"执行工具的那个线程自己挂"（见下面 _exec 的 set_stop），
    #   并发天然隔离 —— 线程池里的每个 worker 只认自己这一次调用。
    from . import tools as _TOOLS

    # 轮次边界、模型调用与工具执行是三种停止语义：默认完全相同；
    # 步边界插话不截断工具与模型；「立即打断重审」可立即截断模型思考/流式，但仍不截断正在执行的工具。
    _stop_step = should_stop_step if should_stop_step is not None else should_stop
    _stop_model = should_stop_model if should_stop_model is not None else _stop_step
    import threading as _threading
    _tool_cancel = _threading.Event()
    closed_verification = None

    def stop_model():
        return bool((_stop_model and _stop_model()) or review and review.timed_out())

    def wait_for_background(turn, *, handoff_id=None):
        from . import corrections

        if handoff_id:
            _checkpoint(turn, handoff_id=handoff_id)
        waiting = False
        while True:
            if stop_model() or (should_stop and should_stop()):
                if waiting:
                    rec('background_wait', role='executor', state='interrupted', turn=turn)
                return 'stopped'
            if handoff_id:
                # Only this handoff can release its step. Collect its receipt and
                # any unrelated results together in _prepare_turn_request.
                from . import desktop_tools

                state = desktop_tools.handoff_state(session.dir, handoff_id)
                if state != 'waiting':
                    rec('background_wait', role='executor', state=state, turn=turn, operationIds=[handoff_id])
                    return 'stopped' if state == 'interrupted' else 'continue'
                pending = [handoff_id]
            else:
                pending, delivered = execution_core.awaited_background(msgs)
                if delivered:
                    from . import desktop_tools

                    desktop_tools.reconcile_completed_waits(session.dir, rec, turn, owner=session)
                    rec('background_wait', role='executor', state='ready', turn=turn)
                    return 'continue'
                if not pending:
                    return None
            if corrections.deliver(session, msgs, _run_id, turn):
                if waiting:
                    rec('background_wait', role='executor', state='interrupted', turn=turn)
                return 'continue'
            if not waiting:
                if not handoff_id:
                    _checkpoint(turn)
                rec('background_wait', role='executor', state='waiting', turn=turn, operationIds=pending)
                waiting = True
            # Workers and the model runner are separate processes. The original
            # operation becomes visible after the host commits its receipt.
            time.sleep(.2)

    def finish_review(turn, reason):
        nonlocal final, review_reason
        if (_stop_step and _stop_step()) or (should_stop and should_stop()):
            return _done("paused", turn, why="收到停止请求，保留复核回执")
        review_reason = reason
        final = ""
        return _done("success", turn)

    def prepare_final_review(turn, draft):
        if review is None or review.state is not None:
            return False
        from .code_service import executor_verification
        from .delivery_review import executor_gate

        try:
            task_input = getattr(session, 'task_input', None)
            checks = executor_verification(Path(session.dir).name, _run_id, task=task_input,
                                           include_review_receipts=True)
            acceptance = executor_gate(session.dir, task_input) if task_input else {}
            reason = review.start(actionable(checks, acceptance), _limit - turn,
                                  draft=draft, checks=checks, acceptance=acceptance, task=task_input)
        except (OSError, ValueError, Problem):
            reason = 'evidence_unavailable'
        if reason == 'started':
            session.save(completionReviewId=review.review_id)
            rec("completion_review", **review.event_fields())
            review.feedback(msgs)
            return True
        rec("completion_review", status="skipped", reason=reason)
        return False

    def _handle_waits_before_final_reply(turn, reply):
        """Collect pending work or prepare review before publishing a final reply."""
        nonlocal review_reason
        if execution_core:
            # A proposed final reply can race a child. Give the parent its
            # actual result before publishing a final or evaluating delivery.
            children = _join_children(native_only=True, before_delivery=Msg("assistant", content=reply.text))
            if children:
                if should_stop and should_stop():
                    return True, _done("paused", turn, why="收到停止请求，保留已取得的子任务回执")
                if children.get("unknown"):
                    if review and review.timed_out():
                        review_reason = 'deadline'
                        return True, _done("needs_human", turn, why="收尾复核等待子任务到期，保留已确认的回执")
                    return True, _done("needs_human", turn, why="子任务状态无法确认，不继续或重放")
                return True, None
        if project_owner or execution_core:
            background = wait_for_background(turn)
            if background == 'continue':
                return True, None
            if background == 'stopped':
                if review and review.timed_out():
                    return True, finish_review(turn, 'deadline')
                return True, _done("paused", turn, why="已暂停会话，后台操作由宿主继续管理")
        if review is not None:
            if (should_stop and should_stop()) or (_stop_step and _stop_step()):
                return True, _done("paused", turn, why="收到停止请求，保留检查回执")
            if _CORRECTIONS.deliver(session, msgs, _run_id, turn):
                return True, None
            if project_owner and project_task_view.pending_changes(project_owner, _run_id):
                rec('completion_review', status='skipped', reason='项目写回不等待收尾检查')
            else:
                if prepare_final_review(turn, reply.text or ''):
                    return True, None
                if review.timed_out():
                    return True, finish_review(turn, 'deadline')
                review_reason = 'final_reply'
        return False, None

    def _active_model(reply=None):
        return str(getattr(reply, "model", "") or getattr(provider, "model", "") or "").strip()

    if session is not None and _active_model():
        session.configured_model = _active_model()

    def _record_final_reply(turn, reply):
        """Record the reply and emit it unless review or project writeback holds it."""
        nonlocal buffered_final, final
        buffered_final = bool(project_owner and (hold_text or project_task_view.pending_changes(project_owner, _run_id)))
        if (reply.text or "").strip() and review_reason != 'final_reply' and not buffered_final:
            say_text = reply.text.strip()
            reply_model = _active_model(reply)
            # ★ 不再截到 500 字。原来流式时能看到全文、事件里只有前 500 字，
            #   于是"它说完了"和"我看到的"对不上 —— 人分不清是模型输出坏了
            #   还是我们截的。要截就截得足够大，并且**明确标出来**。
            rec("say", role='executor',turn=turn,text=say_text[:20000], roleSummary=True,
                attempt_id=_execution_attempt_id, reviewNotes=audit_notes,
                truncated=len(say_text) > 20000, full_len=len(say_text),
                **({"model": reply_model} if reply_model else {}))
        # ★★ 模型已经说了话，就先把这段话记成 final（2026-10-28 实测）：
        #   原来 `final = reply.text` 只在**判据通过**那条分支里赋值，
        #   于是判据没过时 out.md 是空的 —— 界面上看到的是"它一个字没说"，
        #   而事件流里明明有一条 say。这两种结论对人完全相反。
        #   "判据没通过"是结论问题，不是"它没说话"。
        final = reply.text or final
        if review_reason != 'final_reply' and not buffered_final:
            msgs.append(Msg("assistant", content=reply.text))

    def _verify_final_reply(turn, reply):
        """Record the verdict and self-check; ask for help if a non-project criterion is blocked."""
        nonlocal last_verify
        v = _call_verify(verify, actions)
        last_verify = v
        rec("verify", ok=bool(v.get("ok")), reason=str(v.get("reason", ""))[:200])

        # 可选自检只记录本步观察，不触发另一轮模型调用。
        if watch is not None and (reply.text or "").strip():
            try:
                _notes = watch(reply.text.strip(), actions, v, turn, msgs)
            except Exception as _e:
                _notes = []
                rec("watch_failed", error="%s: %s" % (type(_e).__name__, _e))
            if _notes:
                rec("check", items=_notes,
                    note="自检（第 %d 轮）" % turn)

        # ★ 判据本身不可信 ⇒ 立刻找人，**不让它继续"努力达标"**。
        #   这时候它达的标可能是错的（契约被人改过 / 压根没锁）。
        #   让它接着跑，等于让它朝一个没人认可的目标越走越远。
        if not project_owner and not v.get("ok") and v.get("blocked"):
            rec("blocked", reason=str(v.get("reason") or "")[:300])
            return v, _done(
                "needs_human", turn,
                why="判据本身不可信，要人处理（不是 agent 能解决的）：\n%s"
                    % str(v.get("reason") or "")[:300],
            )
        return v, None

    def _finish_final_reply(turn, reply, verification):
        """Finish the run with the original reply and its recorded verification result."""
        nonlocal final
        if verification.get("ok") or executor_only:
            final = reply.text
            return _done("success", turn)

        # 独立 CLI 的判据未通过时保留结果，不自动重试。
        rec("verify_unmet", reason=str(verification.get("reason") or "")[:200],
            note="判据未过，已记录结果，不自动重试")
        return _done("success", turn,
                     why="模型给出了最终答复；判据未过（%s）——如实记录，没当通过"
                         % str(verification.get("reason") or "")[:120])

    def forward_delta(kind, value):
        nonlocal confirmation_prefix
        if confirmation and kind == 'interrupted':
            confirmation_prefix = ''
        if confirmation and kind == 'text' and confirmation_prefix is not None:
            # 只暂存可能是本次确认码的开头。普通续文仍逐字显示，保留原有空白。
            confirmation_prefix += value
            if confirmation.startswith(confirmation_prefix.strip()):
                return
            value, confirmation_prefix = confirmation_prefix, None
        if kind != 'text' or (review is None and not hold_text):
            on_delta(kind, value)

    def _record_unstarted_tools():
        """Keep the pending assistant tool calls paired in the saved conversation."""
        for call in msgs[-1].tool_calls[:]:
            msgs.append(Msg("tool", json.dumps({"ok": False,
                "execution_state": "cancelled_before_start"}), tool_call_id=call["id"]))

    def _authorize_tool_batch(calls, action_ids, soft_denied=None):
        """Check the whole batch before dispatch; return a reason if approval is needed."""
        # Approvals are checked in call order before any tool starts.
        _blocked = []
        _b_sig = {}
        for _c in calls:
            _t = registry.get(_c.get("name"))
            if _t is None or not _t.danger or _c.get("name")=="ask_human":
                continue
            if getattr(session, "dir", None):
                from . import permissions as _AP
                _owner = _TOOLS.set_call(dict(runId=_run_id, sessionId=Path(session.dir).name,
                    actionId=action_ids[id(_c)], tool=_c.get("name")))
                try:
                    _AP.authorize(dict(kind="tool", tool=_c.get("name"), arguments=_c.get("args") or {},
                        cwd=str(_pol.root)), human_only=_t.zone=="consumed")
                except Problem as _perm_err:
                    # 软拒绝：跳过该工具并把原因回传给模型；仅硬停止（如连续拒绝达上限/撤销/超时）才整轮停下。
                    if _perm_err.code == "approval_denied" and soft_denied is not None:
                        soft_denied[id(_c)] = _perm_err.message
                        continue
                    _record_unstarted_tools()
                    raise
                finally:
                    _TOOLS.reset_call(_owner)
                continue
            if allow_danger:
                continue
            # ★★ 人批过的**这一次**就放行（2026-10-26）。不认许可的话，
            #   MCP 这类"每次都要点头"的工具就是每调一次停一轮 ——
            #   人烦到最后会把整条关掉，那比"没这道闸"更糟。
            _sg = ""
            try:
                if getattr(_t, "sig_of", None):
                    _sg = _t.sig_of(_c.get("args") or {}) or ""
            except Exception:
                _sg = ""
            if _sg:
                try:
                    from . import grants as _G0
                    if _G0.take(_sg) is not None:
                        rec("grant_used", action_id=action_ids[id(_c)], role="executor", tool=_c.get("name"), sig=_sg, approvalRefs=[_sg])
                        continue
                except Exception:
                    pass
            _blocked.append(_c)
            _b_sig[id(_c)] = _sg
        if _blocked:
            for _c in calls:
                _t = registry.get(_c.get("name"))
                _zone = getattr(_t, "zone", None) if _t is not None else None
                _needs = _t is not None and _t.danger and not allow_danger
                rec("not_run", action_id=action_ids[id(_c)], role="executor", state="waiting_approval" if _needs else "cancelled_before_start", approvalRefs=[_b_sig[id(_c)]] if _b_sig.get(id(_c)) else [], tool=_c.get("name"), args=_c.get("args") or {},
                    zone=_zone,
                    why=("要人点头" if _needs else
                         "同一条回复里有别的调用要人点头，整条一起停下"))
            _b0 = _blocked[0]
            _b0t = registry.get(_b0.get("name"))
            _b0sig = _b_sig.get(id(_b0)) or ""
            # ★ 带上 sig/label：界面拿到才有「允许这一次」那个按钮
            #   （2026-10-26）。不带的话，MCP/consumed 档只能"每次重问"。
            rec("needs_human", action_id=action_ids[id(_b0)], role="executor", tool=_b0.get("name"), args=_b0.get("args") or {},
                zone=_b0t.zone if _b0t else None,
                blocked=len(_blocked), total=len(calls),
                sig=_b0sig, gkind=("mcp" if str(_b0.get("name") or "").startswith("mcp__")
                                   else ""),
                label=("%s（%s 档，要人点头）"
                       % (_b0.get("name"),
                          (_b0t.zone if _b0t else "?"))))
            _record_unstarted_tools()
            return ("%d 个调用里有 %d 个落在需要人点头的档（%s）；"
                    "整条回复都没执行，%d 个全部记为未执行"
                    % (len(calls), len(_blocked), _b0t.zone if _b0t else "?", len(calls)))
        return None

    def _plan_tool_jobs(turn, calls, action_ids, soft_denied=None):
        """Plan jobs in call order, returning None if repetition blocks the batch."""
        nonlocal same, last_sig
        # ── 这一批调用：**先分类，再执行** ─────────────────────
        #   为什么必须"先分类"：并发之后执行顺序不再等于调用顺序，
        #   而 stuck 判据（同工具同参数连续 N 次）是**依赖顺序**的。
        #   所以顺序判据必须在动手之前跑完，否则同一个批里判出来的结果不可信。
        #   顺带统一了一件事：stuck 和 needs_human 现在都是"整条不执行"，
        #   不再出现"前两条已经写了文件、第三条才发现它在原地打转"。
        jobs = []
        for i, call in enumerate(calls):
            name = call.get("name")
            args = call.get("args") or {}
            # ★ 拿不到 name 时要能查。实测踩过：测试夹具用了 OpenAI 原始格式
            #   `{"function": {"name": ...}}`，而这里期望 `{"name": ..., "args": ...}`
            #   ⇒ 原来报"没有这个工具：None"，看起来像"工具没注册"，
            #   实际是"消息格式不对"。两种错法查起来差很远。
            bad_call = ""
            if not name:
                bad_call = ("这个 tool_call 没有 name 字段（拿到的是 %s）。"
                        "是不是用了 OpenAI 原始格式 function.name？"
                        "这里要的是 {id, name, args}"
                        % (json.dumps(call, ensure_ascii=False)[:120]))
            call_id = call.get("id") or "c%d_%d" % (turn, i)
            signature = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))

            if signature == last_sig:
                same += 1
            else:
                same, last_sig = 1, signature
            if same > max_same and not execution_core and not (name == "run_project_check" and closed_verification):
                rec("stuck", tool=name, args=args, repeat=same)
                return None

            jobs.append({"i": i, "name": name, "args": args, "cid": call_id,
                          "action_id": action_ids[id(call)],
                          "bad": bad_call, "denied_reason": (soft_denied or {}).get(id(call)),
                          "tool": registry.get(name)})
        return jobs

    def _enforce_budgets(turn, *, pending_reply=None):
        """检查三级预算（会话 / 定时任务 / 子代理）；超限时发事件并强制人工审批，批准后抬升本轮水位，拒绝则干净停轮并保留已产出内容。"""
        nonlocal final, _budget_halted, _budget_breaches, _budget_approved_count
        if not _has_budgets:
            return None
        model_hint = _active_model(pending_reply)
        run_usage = _COST.summarize_usage_cost(_run_llm_events, model=model_hint)
        if _prior_session_llm_events:
            session_usage = _COST.summarize_usage_cost(
                _prior_session_llm_events + _run_llm_events, model=model_hint
            )
        else:
            session_usage = run_usage
        scope_usages = {
            "session": session_usage,
            "scheduled_task": run_usage,
            "subagent": run_usage,
        }
        evaluation = _COST.evaluate_budgets(
            run_usage,
            session_budget=_effective_budgets.get("session"),
            scheduled_budget=_effective_budgets.get("scheduled_task"),
            subagent_budget=_effective_budgets.get("subagent"),
            scope_usages=scope_usages,
        )
        for warn in evaluation["warnings"]:
            wkey = (warn["scope"], warn["metric"])
            if wkey not in _budget_warned:
                _budget_warned.add(wkey)
                rec("budget_warning", turn=turn, **warn, sessionId=_session_id)
        if not evaluation["exceeded"]:
            return None

        breaches = evaluation["breaches"]
        primary = breaches[0]
        p_scope = primary["scope"]
        p_usage = scope_usages.get(p_scope) or evaluation["usage"]
        p_budget = _effective_budgets.get(p_scope) or {}
        limit_tokens = p_budget.get("maxTokens")
        limit_cost = p_budget.get("maxCostUsd")
        used_tokens = int(p_usage["totalTokens"])
        used_cost = float(p_usage["costUsd"])

        rec(
            "budget_exceeded",
            turn=turn,
            scope=p_scope,
            metric=primary["metric"],
            usedTokens=used_tokens,
            limitTokens=limit_tokens,
            usedCostUsd=used_cost,
            limitCostUsd=limit_cost,
            breaches=breaches,
            usage=p_usage,
            sessionId=_session_id,
        )
        action_payload = dict(
            kind="budget-limit-exceeded",
            scope=p_scope,
            metric=primary["metric"],
            usedTokens=used_tokens,
            limitTokens=limit_tokens,
            usedCostUsd=used_cost,
            limitCostUsd=limit_cost,
            breaches=breaches,
            sessionId=_session_id,
            turn=turn,
            model=model_hint,
        )

        from . import permissions as _PERM
        _prev_stop = _TOOLS.set_stop(
            lambda: bool((_stop_step and _stop_step()) or (should_stop and should_stop()))
        )
        try:
            grant_id = _PERM.authorize(action_payload, human_only=True)
        except (Problem, PermissionError) as perm_err:
            _budget_halted = True
            _budget_breaches = list(breaches)
            parts = list(_partial_texts)
            if continuation is not None:
                cont_txt = _join_continuation(getattr(pending_reply, "text", "") or "").strip()
                if cont_txt and cont_txt not in parts:
                    parts.append(cont_txt)
            else:
                cur_txt = (getattr(pending_reply, "text", "") or "").strip()
                if cur_txt:
                    if cur_txt not in parts:
                        parts.append(cur_txt)
                    rec(
                        "say",
                        role="executor",
                        turn=turn,
                        text=cur_txt[:20000],
                        roleSummary=True,
                        attempt_id=_execution_attempt_id,
                        **({"model": model_hint} if model_hint else {}),
                    )
                    msgs.append(Msg("assistant", content=cur_txt))
            if final and final.strip() and final.strip() not in parts:
                parts.append(final.strip())
            final = "\n\n".join(parts)

            scope_labels = {
                "session": "会话预算",
                "scheduled_task": "定时任务预算",
                "subagent": "子代理预算",
            }
            scope_zh = scope_labels.get(p_scope, "运行预算")
            if primary["metric"] == "tokens":
                detail_zh = f"已用 {used_tokens} / 上限 {limit_tokens} tokens"
            else:
                detail_zh = f"已用 ${used_cost:.6g} / 上限 ${limit_cost:.6g} USD"
            err_msg = getattr(perm_err, "message", str(perm_err))
            why = f"已达到{scope_zh}上限（{detail_zh}），未获继续批准（{err_msg}），已暂停并保留当前输出"
            rec(
                "budget_halted",
                turn=turn,
                scope=p_scope,
                metric=primary["metric"],
                code=getattr(perm_err, "code", "approval_denied"),
                reason=err_msg,
                breaches=breaches,
                usage=p_usage,
                sessionId=_session_id,
            )
            return _done("budget", turn, why=why)
        finally:
            _TOOLS.set_stop(_prev_stop)

        _budget_approved_count += 1
        for breach in breaches:
            b_scope = breach["scope"]
            b_metric = breach["metric"]
            eff = _effective_budgets.get(b_scope)
            base = _base_budgets.get(b_scope)
            if not eff or not base:
                continue
            if b_metric == "tokens" and base.get("maxTokens"):
                eff["maxTokens"] = int(breach["used"]) + int(base["maxTokens"])
                _budget_warned.discard((b_scope, "tokens"))
            elif b_metric == "cost_usd" and base.get("maxCostUsd"):
                eff["maxCostUsd"] = float(breach["used"]) + float(base["maxCostUsd"])
                _budget_warned.discard((b_scope, "cost_usd"))
        rec(
            "budget_approved",
            turn=turn,
            scope=p_scope,
            metric=primary["metric"],
            approvalRef=grant_id,
            sessionId=_session_id,
        )
        return None

    def _check_turn_start(turn):
        """Return an outcome if child state, Stop, budget, or review limits end the run here."""
        children = _join_children(wait=not execution_core)
        if children and children.get('unknown'):
            return _done('needs_human', turn-1, why='子任务状态无法确认，不继续或重放')
        # ★ 第五个出口：paused。放在**每轮开头**问，因为它最便宜 ——
        #   已经发出去的模型调用收不回来，但还没发的那次可以省掉。
        if should_stop is not None and should_stop():
            return _done("paused", turn - 1, why="收到停止请求；状态已存档，可以 --resume 接着跑")
        if _has_budgets:
            budget_outcome = _enforce_budgets(max(0, turn - 1))
            if budget_outcome is not None:
                return budget_outcome
        if review and review.active:
            if review.timed_out():
                return finish_review(turn - 1, 'deadline')
            if review.state['modelRequests'] >= review.state['requestLimit']:
                return finish_review(turn - 1, 'model_budget')
        return None

    def _prepare_turn_request(turn):
        """Collect pending turn updates and prepare the model request."""
        nonlocal recovered_transport
        # Legacy byte-estimate compaction is intentionally retired. The
        # provider boundary is the only owner of actual-limit compaction.
        background_pending = []
        if execution_core:
            execution_core.feedback(msgs)
            background_pending, _delivered = execution_core.awaited_background(msgs)
            if _delivered:
                from . import desktop_tools as _DESKTOP_TOOLS

                _DESKTOP_TOOLS.reconcile_completed_waits(session.dir, rec, turn, owner=session)
            from .runtime_facts import refresh
            refresh(execution_core,msgs)
            from .workspace_instructions import refresh as refresh_instructions
            refresh_instructions(session,msgs)
        if recovered_transport:
            from .working_context import append_update

            append_update(msgs, 'model-network-recovered', json.dumps(recovered_transport, ensure_ascii=False),
                prefix='宿主记录：上一次模型连接曾中断。宿主按原请求重连，现已收到完整响应，可沿已保存的任务状态继续。')
            recovered_transport = None
        _checkpoint(turn)
        if on_turn is not None:
            try:
                on_turn(turn)
            except Exception:
                pass          # 心跳失败不该带崩这一轮

        # ★★ 测试者（并行的那个模型）攒下的批注，投给**执行者**。
        #   为什么必须投进去：测试者只看不说的话，它就只是个旁白 ——
        #   执行者下一轮开口时并不知道"刚才有人在旁边指出你这句对不上"。
        #   反驳要构成反驳，就得回到它的上下文里，让它解释或修正。
        #   ★ 取走即清空（peer 那边 drain）：同一句提醒每轮重复，只会变成背景噪音。
        #   ★ 用 user 角色而不是 system：这是"有人在对话里插话"，
        #     不是规则变更。规则的入口是 charter，两者不能混。
        if peer is not None:
            try:
                _pnotes = peer() or []
            except Exception as _e:
                _pnotes = []
                rec("peer_failed", error="%s: %s" % (type(_e).__name__, _e))
            if _pnotes:
                _ptext = "；".join(str(x) for x in _pnotes)[:1200]
                msgs.append(Msg("user",
                    "（旁边有人在实时复核你刚才的话，指出：%s\n"
                    "如果它对，修正你的做法或说法；如果它不对，说明理由 —— "
                    "但不要用「这不重要」把它放过。）" % _ptext))
                rec("peer", count=len(_pnotes), text=_ptext[:400],
                    note="测试者的批注已经投给执行者（它下一句话会考虑这件事）")

        # ★★ 人中途插话（2026-10-26，steer）。
        #   和 peer 的区别：peer 是"旁边有人复核你刚才的话"，steer 是"人要你换个方向"。
        #   两者都是往上下文里插一条 user 消息，但**措辞必须不同**：
        #   把复核当成指令去执行会跑偏；把指令当成建议去参考会忽略。
        #   同样取走即清空 —— 同一句重复十遍只会变成背景噪音。
        if inbox is not None:
            try:
                _inotes = inbox() or []
            except Exception as _e:
                _inotes = []
                rec("steer_failed", error="%s: %s" % (type(_e).__name__, _e))
            if _inotes:
                _itext = "\n".join(str(x) for x in _inotes)[:1200]
                msgs.append(Msg("user",
                    "（人在中途补了一句，**优先级高于你原来的计划**：\n%s\n"
                    "按这个调整。如果它和你已经做过的事冲突，就明说冲突在哪、"
                    "你打算怎么收，别悄悄改。）" % _itext))
                rec("steer", text=_itext[:400],
                    note="人的插话已经进上下文（下一次开口就会看到）")

        origins = {}
        _call_msgs = _prepare_model_messages(
            session, msgs, attachment_send=attachment_send, submission_message=submission_message,
            attached_images=attached_images, submission_attachments=submission_attachments,
            origins=origins,
        )
        if (getattr(session, 'context_scope', None) or {}).get('checkoutProjection'):
            from .projects import project_checkout
            _call_msgs = project_checkout(_call_msgs, session.context_scope, origins)
        if selection:
            _call_msgs = selection.project(_call_msgs, origins)
        # ★ 发送前把"这一份到底是哪些东西组成的"记下来（2026-10-27 用户要的
        #   上下文面板）。为什么在这里量而不是面板打开时现算：现算就是第二套口径
        #   —— 注入了没有、工具死了几个、MCP 连上没有，都要重新判断一遍，
        #   只要有一处判断不同，人看到的就是一个**看起来很像**的数字。
        #   ★ schema 也只算这一次，三次调用共用：省一次序列化，而且保证
        #     "量到的"和"发出去的"是同一份。
        _schemas = registry.schemas()
        if review and review.active:
            _schemas = review.schemas(_schemas)
        if selection:
            _schemas = selection.tool_schemas(_schemas)
        if effort and effort.choices:
            _schemas = effort.schemas(_schemas)
        try:
            # Context size follows the actual dialogue and tool schemas.
            CTX.write(getattr(session, "dir", None), _call_msgs if attached_images or selection else msgs, _schemas,
                      cap_tokens=(ctx_limit or compact_at or 0), turn=turn)
        except Exception:
            # 面板没数据是可以接受的；让这一轮任务因此失败不行。
            pass
        return _call_msgs, _schemas, background_pending, origins

    def _request_model_reply(_call_msgs, _schemas, public_stream):
        """Dispatch a model request with this run's stop callback."""
        # ★ 把 should_stop **当参数**交给 provider，让它别把主线程闷在 socket 里。
        #   实测：不交的话，信号到达后要等这次 HTTP 读完才被处理，延迟 4.13 秒
        #   （= 卡住的剩余时间，最坏到 timeout=300 秒）⇒ "能暂停"只是"能等"。
        #   为什么不做成 provider 的属性：实测同一进程里跑父子两个 agent 时，
        #   后开的那条循环会把前一条的回调覆盖掉 —— 停一个可能把另一个也停了。
        # ★ 流式只在「调用方给了 on_delta」且「provider 声明支持」时才走。
        #   两个条件缺一个就退回整轮 —— 不能因为加了新能力就把原路改掉，
        #   原路是 505 条验收踩着的那条。
        with (review.model_call() if review and review.active else nullcontext(),
              effort.request() if effort and effort.choices else nullcontext()):
            if on_delta is not None and getattr(provider, "supports_stream", False):
                forward = public_stream.add if public_stream else forward_delta
                if routed_turn:
                    from .task_selection import HeaderStream
                    stream = HeaderStream(forward)
                    forward = stream.add
                options = {}
                if (executor_only and not selection and not (review and review.active)
                        and getattr(provider, 'supports_stream_resume', False)):
                    options['accept_partial'] = True
                reply = provider.chat_stream(
                    _call_msgs, _schemas, should_stop=stop_model, on_delta=forward, **options,
                )
                if routed_turn:
                    stream.flush()
            else:
                reply = provider.chat(_call_msgs, _schemas, should_stop=stop_model)
        if effort and effort.choices:
            effort.accept(reply)
        if routed_turn and not selection:
            from .task_selection import HeaderStream
            reply.text = HeaderStream.body(reply.text)
        return reply

    def _record_model_reply(reply, _call_msgs, public_stream, turn, origins):
        """Adopt the reply context and flush the stream before recording usage."""
        nonlocal recovered_transport, audit_notes
        if public_stream:
            public_stream.flush()
        recovered_transport = getattr(reply, 'recovered_transport', None)
        if delivered := getattr(reply, "input_subtask_deliveries", None):
            from .subtasks import confirm_deliveries
            confirm_deliveries(session, delivered)
        if attached_images or any(getattr(message, "image_action", None) for message in _call_msgs):
            from .image_evidence import confirm_model_images

            confirm_model_images(rec, [*_call_msgs, *attached_images], [*msgs, *attached_images], "executor",
                                 input_images=getattr(reply, "input_image_urls", None))
        for delivery in getattr(reply, "video_deliveries", ()):
            key = (delivery["id"], delivery["mode"])
            if key in delivered_videos:
                continue
            delivered_videos.add(key)
            payload = {field: delivery[field] for field in (
                "mode", "mime", "bytes", "name", "start_seconds", "end_seconds"
            ) if field in delivery}
            if delivery["attachment"]:
                rec("attachment_input", attachmentId=delivery["id"], run_id=_run_id,
                    role="executor", **payload)
            else:
                rec("video_delivery", action_id=delivery["id"], run_id=_run_id,
                    role="executor", **payload)
        audit_notes = []
        if audit_enabled:
            reply.text, audit_notes = review_notes.split(reply.text)
        from .context_manager import adopt as adopt_context
        adopt_context(session, 'executor', msgs, requested=_call_msgs, origins=origins)
        # ★ 每次模型调用定稿之前，先把本次尚未发出的增量冲出去。
        #   否则最后一截会拖到下一轮：llm/say 已经定稿，旧 chunk 随后又贴回来，
        #   界面上就出现「执行者…」的重复残片，看起来像结束后才补出思考流。
        if on_flush is not None:
            try:
                on_flush()
            except Exception:
                pass          # 展示缓冲失败不能推翻已经拿到的模型回复
        # ★ 把接口用量记进轨迹。
        #   理由：业务方问"执行者在这个环节是否合法、额度为什么动得少"——
        #   如果没有 usage，"有没有真调模型"就只能靠我口头保证。
        #   记下来之后，这一条就是可查的事实。
        _u = getattr(reply, "usage", None) or {}
        _rs = getattr(reply, "reasoning", "") or ""
        if _u or _rs:
            _cache_hit = _u.get("prompt_cache_hit_tokens")
            if _cache_hit is None and isinstance(_u.get("prompt_tokens_details"), dict):
                _cache_hit = _u["prompt_tokens_details"].get("cached_tokens")
            if _cache_hit is None:
                _cache_hit = _u.get("cache_read_input_tokens")
            _cache_write = _u.get("prompt_cache_write_tokens")
            if _cache_write is None and isinstance(_u.get("prompt_tokens_details"), dict):
                _cache_write = _u["prompt_tokens_details"].get("cache_creation_tokens")
            if _cache_write is None:
                _cache_write = _u.get("cache_creation_input_tokens")
            _llm_extra = {}
            if _cache_write is not None:
                _llm_extra["prompt_cache_write_tokens"] = _cache_write
            _llm_row = rec("llm", turn=turn, model=_active_model(reply),
                prompt_tokens=_u.get("prompt_tokens", _u.get("input_tokens")),
                completion_tokens=_u.get("completion_tokens", _u.get("output_tokens")),
                total_tokens=_u.get("total_tokens"),
                prompt_cache_hit_tokens=_cache_hit,
                prompt_cache_miss_tokens=_u.get("prompt_cache_miss_tokens"),
                # ★ 思考内容进事件流，界面才能「可见但折叠」（对齐 Codex 的 reasoning summary）。
                #   截断到 3000 字：完整 reasoning 可能上万字，写进 events 会让文件爆掉，
                #   而 Codex 显示的本来也是摘要不是全文。超了不静默——用 more 标出来。
                reasoning=_rs[:3000],
                reasoning_more=len(_rs) > 3000,
                reasoning_chars=len(_rs),
                **_llm_extra)
            _run_llm_events.append(_llm_row)

    def _request_turn_reply(turn, call_msgs, schemas, public_stream):
        """Return a model reply, a run outcome, or a request to retry a malformed tool response."""
        try:
            return _request_model_reply(call_msgs, schemas, public_stream), None, False
        except TypeError as _e:
            # 自定义 provider 可能是老签名。别把整个任务崩掉，退回不带回调那种调法，
            # 但**要说出来** —— 静默降级等于悄悄丢掉"能停"这个能力。
            if "should_stop" not in str(_e):
                raise
            if review and review.active:
                return None, finish_review(turn, 'provider_no_stop'), False
            rec("provider_no_stop", note="这个 provider 的 chat() 不收 should_stop，"
                                        "本次调用期间无法中断")
            return provider.chat(call_msgs, schemas), None, False
        except ReviewLimit as error:
            return None, finish_review(turn, str(error)), False
        except ProviderError as error:
            # 模型偶发把工具调用漏写成纯文本标记（如 DeepSeek DSML）时，给最多 2 次纠偏自愈机会，不直接炸停整轮。
            nonlocal tool_text_retries
            if (error.kind == "tool_text" and not (review and review.active)
                    and tool_text_retries < 2 and turn < _limit):
                tool_text_retries += 1
                rec("tool_text_retry", turn=turn, attempt=tool_text_retries, reason=str(error))
                msgs.append(Msg("user",
                    "上一次回复把工具调用写成了纯文本标记，未实际执行工具。"
                    "请直接通过结构化工具调用协议调用工具，或直接用普通文本回复用户。"))
                return None, None, True
            raise
        except Interrupted:
            # 这次调用的钱已经花掉了（请求发出去过），但人不用再等。
            # 记账上没有 usage（没读到响应），所以不要假装这一轮零成本。
            rec("interrupted", turn=turn,
                note="模型调用期间被要求停止；这一次的 token 已经花掉")
            if review and review.timed_out():
                return None, finish_review(turn, 'deadline'), False
            return None, _done("paused", turn - 1, why="模型调用期间收到停止请求"), False

    def _execute_tool_job(_j, *, turn, batch_wait, snapshots):
        """Run a job with its thread-local call identity and stop callback."""
        if _tool_cancel.is_set() or batch_wait.is_set() or stop_model():
            rec("action", action_id=_j["action_id"], tool=_j["name"], state="cancelled_before_start")
            return ({"ok": False, "error": "因暂停未执行",
                     "execution_state": "cancelled_before_start"}, 0)
        _prev = _TOOLS.set_stop(lambda: _tool_cancel.is_set() or bool(_stop_step and _stop_step())
                                or review and review.timed_out())
        identity = dict(runId=_run_id, actionId=_j["action_id"],
                        sessionId=Path(session.dir).name if getattr(session, "dir", None) else None,
                        tool=_j["name"], role="executor")
        if 'evidenceInputTokens' in _j:
            identity.update(toolCallId=_j['cid'], evidenceInputTokens=_j['evidenceInputTokens'])
        if task_input := getattr(session, "task_input", None):
            identity.update(logicalTaskId=task_input["id"], demandRevision=task_input["revision"])
        if execution_core:
            identity['nativeExecutor'] = True
        if _j["name"] in {"inspect_worker_plugins", "delegate_plugin_worker"}:
            from .task_core_models import model_identity
            primary = getattr(provider, "chain", [provider])[0]
            identity["parentModelIdentity"] = model_identity(getattr(primary, "base_url", ""),
                                                            getattr(primary, "model", ""))
        if review and review.active:
            identity['completionReviewDeadline'] = review.deadline
        if _j["name"] == "read_project_resource" and execution_core:
            from .provider import supports_native_video

            identity["nativeVideo"] = supports_native_video(provider)
        _call_token = _TOOLS.set_call(identity)
        try:
            rec("action", action_id=_j["action_id"], tool=_j["name"], state="running",
                call_id=_j["cid"], summary=_TOOLS.describe(_j["name"], _j["args"]),
                role="executor", args=_j["args"], location=str(Path.cwd()), startedAt=time.time(), turn=turn)
            value = _invoke_tool_job(_j, turn=turn, snapshots=snapshots)
            result = value[0]
            if resumed_drafts and _switches_checkout(_j) and result.get('ok'):
                resume_switched_drafts(result['current'])
            if (execution_core and _j["name"] in {"inspect_code", "read_project_resource"}
                    and isinstance(result, dict) and "_harnessCodePage" in result):
                # Preserve the original result used by evidence and
                # work records. The source travels with the model copy.
                result = dict(result)
                _j["codePageSource"] = result.pop("_harnessCodePage")
                value = result, value[1]
            if tool_waits(result) or handoff_operation(_j["name"], result):
                batch_wait.set()
            reused_check = check_reused(result)
            background_desktop = (
                _j["name"] in {"desktop_wait", "desktop_request_input"}
                and isinstance(result, dict) and result.get("background") is True
            )
            background_process = (
                (_j['name'] in {'run_project_check','run_project_shell'} and check_pending(result) and not reused_check)
                or background_desktop
            )
            if (review and _j['name'] == 'run_project_check' and background_process and result['execution']['state'] == 'starting'
                    and isinstance(resource_id := _j['args'].get('resource_id'), str)):
                review.preparing_resources.add(resource_id)
            _result_code = result.get("code") if isinstance(result, dict) and isinstance(result.get("code"), str) else None
            state = ("running" if background_desktop else
                     "unknown" if background_process and result['execution']['state']=='unknown' else
                     "running" if background_process else
                     "waiting_approval" if isinstance(result, dict) and result.get("needs_human") else
                     "cancelled_before_start" if _result_code in {
                         "verification_closed", "completion_review_budget"} else
                     "unknown" if isinstance(result, dict) and result.get("ok") is False and (result.get("state")=="unknown" or result.get("execution_state")=="unknown" or _result_code=="unknown") else
                     "failed" if isinstance(result, dict) and result.get("ok") is False else "completed")
            from . import evidence as _EVIDENCE
            observed = dict(backgroundPending=True) if background_process else dict(finishedAt=time.time(),
                outputEvidence=_EVIDENCE.capture(session, _j["action_id"], result, tool=_j["name"]))
            _j['evidence'] = observed.get('outputEvidence')
            impact = (dict(reused=True, operationId=result['operationId'],
                           evidenceActionId=result.get('evidenceActionId')) if reused_check
                      else _EVIDENCE.impact(result))
            if _j.get('codePageSource'):
                # The executor may resolve a relative path even when the model
                # supplied no directory ID. Keep the actual grant off the raw args.
                impact['resourceId'] = _j['codePageSource']['resourceId']
            desktop_action_extra = {}
            if isinstance(_j["name"], str) and _j["name"].startswith("desktop_") and isinstance(result, dict):
                from . import desktop_tools as _DESKTOP_TOOLS

                dmeta = _DESKTOP_TOOLS.event_meta(_j["name"], _j["args"], result)
                if dmeta is not None:
                    desktop_action_extra["desktopMeta"] = dmeta
                    if dmeta.get("operationId"):
                        desktop_action_extra["operationId"] = dmeta["operationId"]
            rec("action", action_id=_j["action_id"], tool=_j["name"], state=state, role="executor", turn=turn, **observed, **desktop_action_extra, error=result.get("error") if isinstance(result,dict) else None, impact=impact, approvalRefs=(result.get("approvalRefs",[]) + ([result["grant_sig"]] if result.get("grant_sig") else [])) if isinstance(result,dict) else [])
            return value
        except Exception as error:
            rec("action", action_id=_j["action_id"], tool=_j["name"], state="unknown", role="executor", finishedAt=time.time(), error=str(error))
            raise
        finally:
            _TOOLS.reset_call(_call_token)
            _TOOLS.set_stop(_prev)

    def _invoke_tool_job(_j, *, turn, snapshots):
        """Check policy, run the tool, and seal any rollback snapshot."""
        _t0 = time.time()
        _tool = _j["tool"]
        if _j.get("bad"):
            _out = {"ok": False, "error": _j["bad"]}
        elif _j.get("denied_reason"):
            _out = {
                "ok": False,
                "code": "approval_denied",
                "denied": True,
                "error": _j["denied_reason"],
                "hint": "用户拒绝了本次操作，请根据拒绝原因调整方案或直接向用户说明，不要盲目重试同一动作。",
            }
            rec("denied", tool=_j["name"], why=_j["denied_reason"], args=_j["args"])
        elif _tool is None:
            _out = {"ok": False,
                    "error": "没有这个工具：%s" % _j["name"],
                    "hint": "看 registry.names() 里有没有；"
                            "名字对不上是最常见的成因"}
        else:
            # ★★ 门禁装在**调用之前**，不是之后。
            #   装在之后就只能记录"它做了"，而发布出去的产品需要的是
            #   "它没做"。事件里记 denied，人在界面上看得见。
            # ★ 带上这个工具**自己声明的类别**（2026-10-27）：
            #   门禁不再靠"名字在不在某张名单里"判断 —— 那份名单
            #   和注册处分处两地，加工具的人只要不改它就会漏。
            #   现在单一真源是 `Tool(kind=...)`，漏声明的后果是
            #   "这个工具用不了"（当场能看见），不是"悄悄绕过"。
            if execution_core is not None and _j["name"] in {
                "open_workroom_file",
                "desktop_list_targets",
                "desktop_open_page",
                "desktop_observe",
                "desktop_act",
                "desktop_wait",
                "desktop_request_input",
            }:
                _ok, _why = True, ""
            else:
                _ok, _why = _pol.check(_j["name"], _j["args"],
                                       kind=getattr(_j["tool"], "kind", ""))
            if not _ok:
                _out = {"ok": False, "denied": True,
                        "error": "被权限策略拒绝：%s" % _why,
                        "hint": "换一个在允许范围内的做法。"
                                "确实需要，得让人把这一轮的 policy 放宽。"}
                rec("denied", tool=_j["name"], why=_why, args=_j["args"])
            else:
                # ★★ 改文件之前先留原件（2026-10-26）。
                #   放在门禁**之后**：被拒的动作根本没执行，不该留快照
                #   （留了会让人在撤回列表里看到一堆没发生过的"改动"）。
                #   ★ 为什么在 loop 这一层而不是 tools 里：
                #     `edit_file` 走的是 stage→swap 镜像（有 .bak），
                #     而 `write_file` 是**直接写盘、没有 .bak** ——
                #     两个入口两套退路，加第三个写类工具时又会漏。
                #     在这一层挂一次，将来新增的写类工具自动被覆盖。
                _snap_why = ""
                if _j["name"] in ("write_file", "edit_file"):
                    # ★★ 快照失败**不再静默**（2026-10-27 深审）。
                    #   原来这里是 `except: pass` —— 磁盘满 / 会话目录不可写 /
                    #   文件超大 / 原文件读不出来，都会变成
                    #   "改成功了，但撤不回去，而且谁都不知道"。
                    #   人以为有安全垫，其实没有 —— 这比明说"没有底稿"更坏。
                    #   ⇒ 不挡这次改动（挡了会让大文件、无会话目录的正常活全废），
                    #     但**必须留下痕迹**：事件 + 工具结果 + 给模型的话。
                    try:
                        _sn = _SNAP.take(_j["name"],
                                         (_j["args"] or {}).get("path") or "",
                                         turn=turn)
                        if _sn:
                            snapshots[_j["i"]] = _sn.get("n")
                            # 没有 file 字段 = 只记了指纹没存内容（超大/读不出）
                            if _sn.get("error"):
                                _snap_why = str(_sn.get("error"))
                    except Exception as _e:
                        _snap_why = "%s: %s" % (type(_e).__name__, _e)
                    if _snap_why:
                        try:
                            rec("snapshot_failed", tool=_j["name"],
                                path=(_j["args"] or {}).get("path") or "",
                                why=_snap_why)
                        except Exception:
                            pass
                try:
                    if review and review.active and _j["name"] == "run_project_check":
                        _out = review.run_check(_tool, execution_core.root, _j["args"])
                    else:
                        _out = _tool(_j["args"])
                except ReviewLimit:
                    _out = {"ok": False, "code": "completion_review_budget",
                            "execution_state": "cancelled_before_start",
                            "error": "收尾复核的定向检查额度已到，请按已有回执结案。"}
                except Problem as _e:
                    _out = {"ok":False, "code":_e.code, "error":_e.message}
                except Exception as _e:
                    _out = {"ok": False,
                            "error": "%s: %s" % (type(_e).__name__, _e)}
                if _j["i"] in snapshots:
                    try:
                        _SNAP.seal(snapshots[_j["i"]])
                    except Exception as _e:
                        rec("snapshot_failed", tool=_j["name"], why=str(_e))
                # ★ 改动成功但没底稿 ⇒ 在结果里说明白。
                #   工具结果会进模型上下文，也会进事件流：
                #   下一个人查"为什么撤不回来"时能直接看到原因。
                if _snap_why and isinstance(_out, dict) and _out.get("ok"):
                    _old_note = str(_out.get("note") or "")
                    _out["rollback"] = "none"
                    _out["note"] = (("这次改动**没有撤回底稿**（%s）；"
                                     "要退回去只能靠 git 或人手备份。" % _snap_why)
                                    + ("　" + _old_note if _old_note else ""))
        return _out, int((time.time() - _t0) * 1000)

    def _apply_tool_batch_results(turn, jobs, results, *, snapshots, parallel_indexes,
                                  batch_started_at, stopped):
        """Record every call in order and return the first call waiting for the user."""
        # Keep call/result pairs complete for resume, including calls that never started.
        waiting = next(
            (job for job in jobs if tool_waits(results.get(job["i"], (None, 0))[0])),
            None,
        )
        images = []
        for job in jobs:
            if job["i"] not in results:
                rec("action", action_id=job["action_id"], tool=job["name"],
                    state="cancelled_before_start", role="executor")
            out, elapsed_ms = results.get(job["i"]) or ({
                "ok": False, "execution_state": "cancelled_before_start",
                "error": "因等待用户未执行" if waiting else "因暂停未执行",
            }, 0)
            # Metadata extraction must not mutate the canonical result
            # used by audit, the work recorder and downstream consumers.
            if isinstance(out, dict):
                out = dict(out)
                if project_owner and job['name'] == 'download_project_file' and job['tool'] is not None:
                    downloads.observe(job['args'], out)
            queued_video = out.pop("_modot_video", None) if isinstance(out, dict) else None
            frame_result = out if isinstance(out, dict) and out.get("readKind") == "video_frames" else None
            if job["tool"] is None:
                rec("tool_missing", tool=job["name"])
            else:
                _record_tool_result(
                    job, out, session=session, turn=turn, elapsed_ms=elapsed_ms,
                    snapshot_id=snapshots.get(job["i"]), parallel=job["i"] in parallel_indexes,
                    notify_hooks=not (waiting or stopped), record=rec,
                )
            tool_message, receipt_image = _tool_result_message(
                job, out, session=session, turn=turn, run_id=_run_id,
                native=execution_core, registry=registry, record=rec,
            )
            msgs.append(tool_message)
            if queued_video:
                from .video_inputs import part as video_part

                queued_video = dict(queued_video, id=job["action_id"], run=_run_id, attachment=False)
                images.append(Msg("user", [video_part(queued_video)]))
            if receipt_image and receipt_image.get("data_url"):
                from .image_evidence import model_message

                img_payload = receipt_image
                if isinstance(out, dict) and isinstance(receipt_image, dict):
                    need_suspect = bool(out.get("injectionSuspect")) and not receipt_image.get("injectionSuspect")
                    need_nonce = bool(out.get("screenDataNonce")) and not receipt_image.get("screenDataNonce")
                    if need_suspect or need_nonce:
                        img_payload = dict(receipt_image)
                        if need_nonce:
                            img_payload["screenDataNonce"] = out["screenDataNonce"]
                        if need_suspect:
                            img_payload["injectionSuspect"] = True
                            img_payload["injectionReasons"] = list(out.get("injectionReasons") or [])
                message = model_message(img_payload, job["action_id"], _run_id)
                if frame_result is not None:
                    frame_info = job["args"].get("video") or {}
                    message.image_action["video"] = dict(
                        mode="local_frames", name=frame_result.get("name"),
                        start_seconds=frame_info.get("start_seconds"),
                        end_seconds=frame_info.get("end_seconds", frame_info.get("start_seconds")),
                    )
                images.append(message)

        msgs.extend(images)
        if execution_core:
            observed_jobs = [
                job for job in jobs if not check_reused(results.get(job['i'], (None, 0))[0])
            ]
            execution_core.observe(observed_jobs, results)
            if resumed_drafts and any(_switches_checkout(job) for job in jobs):
                report_drafts(resumed_drafts)
            if same > max_same:
                from .working_context import append_update
                append_update(msgs, 'repeat-warning', '同一工具同参数连续出现 ' + str(same) +
                    ' 次。核对已取得的证据和未解假设，再决定继续、改变路线或报告受阻；不会自动派助手。')

        if len(jobs) > 1:
            # 这一条是"并行到底省了多少"的唯一直接证据：
            # wall_ms 明显小于各工具 elapsed_ms 之和 ⇒ 真的并发了。
            rec("tools_batch", total=len(jobs), parallel=len(parallel_indexes),
                serial=len(jobs) - len(parallel_indexes),
                wall_ms=int((time.time() - batch_started_at) * 1000),
                note="只读工具并发、其余串行；结果按原调用顺序回填")
        return waiting

    def _finish_or_wait_after_tool_batch(turn, jobs, results, *, waiting_job, stopped):
        """Report whether this batch redirected the loop and any final run outcome."""
        if review and review.timed_out() and not waiting_job:
            return True, finish_review(turn, 'deadline')
        if stopped and not waiting_job:
            # ★ 工具跑到一半被叫停 ⇒ **当场停**，不再进下一轮模型调用。
            #   原来这里只能等工具自己跑完，再进下一轮才看停止请求 ——
            #   人看到的是"按了暂停，很久才停"，而且那一次模型调用还要花钱。
            rec("paused_mid_tools", turn=turn,
                note="工具执行期间收到停止请求；未执行的工具已标记为「因暂停未执行」，"
                     "消息已补齐，可以接着续跑")
            return True, _done("paused", turn - 1, why="工具执行期间收到停止请求（未执行的步骤已标记）")
        if waiting_job:
            result = results[waiting_job["i"]][0]
            why = emit_tool_wait(rec, result, role="executor",
                                 action_id=waiting_job["action_id"], tool=waiting_job["name"],
                                 args=waiting_job["args"], zone=getattr(waiting_job["tool"], "zone", None))
            return True, _done("needs_human", turn, why=why)
        if execution_core:
            for job in jobs:
                handoff_id = handoff_operation(job['name'], results.get(job['i'], (None, 0))[0])
                if handoff_id:
                    if wait_for_background(turn, handoff_id=handoff_id) == 'stopped':
                        return True, _done("paused", turn, why="用户接手期间暂停，已保留当前操作进度")
                    session.save(taskInput=session.task_input)
                    return True, None
        if project_owner and any(
            job['name'] in {'project_process', 'read_check_output'}
            and isinstance(value := results.get(job['i'], (None, 0))[0], dict)
            and value.get('waitReason') == 'required_background' for job in jobs
        ):
            if wait_for_background(turn) == 'stopped':
                return True, _done("paused", turn, why="已暂停会话，后台操作由宿主继续管理")
            return True, None
        return False, None

    def _handle_verification_after_tool_batch(turn, jobs, results):
        """Track the closed check revisions and finish if repeated checks cannot advance."""
        nonlocal closed_verification, final, last_verify
        boundary = verification_boundary([
            (job["name"], results.get(job["i"], (None, 0))[0]) for job in jobs
        ])
        if boundary and boundary == closed_verification and not executor_only:
            if _CORRECTIONS.deliver(session, msgs, _run_id, turn):
                closed_verification = None
                return None
            final = "执行已收尾。当前版本已有检查回执，重复检查未扩大验证范围。请以对应版本的回执为准，未覆盖的要求仍待验证。"
            verification = _call_verify(verify, actions)
            if verification.get("blocked"):
                last_verify = verification
                return _done("needs_human", turn, why=str(verification.get("reason") or "验收判据待核对"))
            last_verify = {"ok":False, "reason":final}
            rec("verify_unmet", reason=final)
            rec("say", role="executor", text=final, roleSummary=True, attempt_id=_execution_attempt_id)
            msgs.append(Msg("assistant", content=final))
            return _done("success", turn, why=final)
        if boundary or any(job["name"] not in {"read_check_output", "read_action_evidence"} for job in jobs):
            closed_verification = boundary
        return None

    rec('role_phase',attempt_id=_execution_attempt_id,role='executor',state='running',reason='执行循环已开始')
    _run_permission_token = _TOOLS.set_call(dict(runId=_run_id,sessionId=Path(session.dir).name,
        tool="__run__",cwd=str(_pol.root))) if getattr(session,"dir",None) else None
    try:
        if project_owner and resume_msgs:
            saved = session.load()
            publication_run = getattr(session, "restart_run", None) or _run_id
            if saved.get('projectWritebackRunId') == publication_run and saved.get('projectWriteback'):
                # The filesystem outcome is final even if the process stopped between
                # the receipt, answer and end event. Never replay project tools here.
                writeback_rows = saved['projectWriteback']
                owned = [e for e in session.events() if e.get('run_id') == publication_run]
                boundary = saved.get('projectWritebackBoundary') or {}
                recovered_answer = next((e for e in reversed(owned) if e.get('roleSummary')
                                         and e.get('projectWritebackRunId') == publication_run), None)
                end = next((e for e in reversed(owned) if e['act'] == 'end'), None)
                if recovered_answer and end:
                    return _finish(end['status'], end['turns'], actions, recovered_answer['text'],
                                   saved.get('verify'), trace_path, trace, why=end.get('why', ''))
                if not any(e['act'] == 'project_writeback' for e in owned):
                    rec('project_writeback', results=writeback_rows)
                return _done(boundary.get('status', 'error'), boundary.get('turns', 0), why=boundary.get('why', ''))
        if review and review.state and (publication := review.state.get('publication')):
            final, review_reason = publication['text'], publication['reason']
            return _done('success', session.load().get('turns', 0))
        if review and review.state is not None and not review.active:
            return finish_review(0, 'already_used')
        if review and review.active:
            session.save(completionReviewId=review.review_id)
            review.feedback(msgs)
            rec("completion_review", status="resumed", reviewId=review.review_id, modelRequests=review.state["modelRequests"],
                checkRequests=review.state["checkRequests"], expiresAt=review.state["expiresAt"])
        for turn in range(1, _limit + 1):
            outcome = _check_turn_start(turn)
            if outcome is not None:
                return outcome

            # ★★ 旁路观察（2026-11-01）：不是人说话，也不是复核，是"有人看着你"。
            #   和 peer 的区别：peer 是旁边那个模型在复核**这句话**；notice 是**程序**
            #   记下来的跨委托事实（典型：同一个文件另有委托在改）。
            #   为什么措辞要这么绕：它既不是指令也不是建议 —— 给成指令会被当命令执行、
            #   跑偏；给成建议会被当参考、忽略。所以写成"事实 + 你自己判断"。
            if session is not None:
                try:
                    _nts = _take_notices(session)
                except Exception as _e:
                    _nts = []
                    rec("notice_failed", error="%s: %s" % (type(_e).__name__, _e))
                if _nts:
                    _ntext = "\n".join("- " + str(x) for x in _nts)[:800]
                    msgs.append(Msg("user",
                        "（旁路观察 —— 不是人说的话，是程序记下来的事实：\n%s\n"
                        "它不改变你的任务和授权。如果它涉及你正要改的东西，先读一遍"
                        "磁盘上现在是什么再动手；如果和你无关，说一句无关就继续。）" % _ntext))
                    rec("notice", count=len(_nts), text=_ntext[:400],
                        note="旁路观察已进上下文（这个执行步就会带上）")
            # ★ 上下文压缩：放在**每轮开头**，因为这是唯一还没花钱的时刻。
            from . import corrections as _CORRECTIONS
            _CORRECTIONS.deliver(session, msgs, _run_id, turn)
            _call_msgs, _schemas, background_pending, origins = _prepare_turn_request(turn)
            hold_text = bool(project_owner and (background_pending or downloads
                             or project_task_view.pending_changes(project_owner, _run_id)))
            public_stream = review_notes.PublicStream(forward_delta) if audit_enabled and on_delta else None
            reply, outcome, retry_tool_text = _request_turn_reply(turn, _call_msgs, _schemas, public_stream)
            if outcome is not None:
                return outcome
            if retry_tool_text:
                continue
            deciding = selection is not None
            if deciding:
                task = selection.accept(session, reply, execution_core)
                selection = None
            _record_model_reply(reply, _call_msgs, public_stream, turn, origins)
            if deciding:
                resumed_drafts = resume_drafts()
                report_drafts(resumed_drafts)
                if session.task_input['kind'] != 'new':
                    from .entry_material import resume_requirements
                    from .working_context import append_update
                    resume_requirements(session, session.task_input, '', None, msgs)
                    current_turn_input = session.task_input.get('currentTurnInput')
                    selected_task_body = (
                        f"{task}\n\n[current-turn-input]\n{current_turn_input}"
                        if isinstance(current_turn_input, str) and current_turn_input.strip()
                        else task
                    )
                    append_update(msgs, 'selected-task', selected_task_body, prefix='本轮已选任务的用户要求。')
                    from .subtasks import pending_messages
                    if reports := pending_messages(session):
                        # Project only the selected task's pending results. Keep the
                        # original receipt in the old history segment exactly once.
                        session.handoff_history = [*getattr(session, 'handoff_history', ()), *reports]
                        if not reply.wants_tool:
                            continue

            interrupted = getattr(reply, 'stream_interrupted', False)
            if executor_only and (interrupted or getattr(reply, 'finish_reason', '') in {'length', 'max_tokens'}):
                if review and review.active:
                    return finish_review(turn, 'model_output_limit')
                # 断流和单次长度上限共用已有的一次续写机会。断流时短答也需要确认。
                if (not reply.wants_tool and not (reply.tool_calls or [])
                        and len((reply.text or '').strip()) >= (1 if interrupted else 120)
                        and not length_continued and turn < _limit):
                    length_continued = True
                    if continuation:
                        reply.text = _join_continuation(reply.text)
                    if interrupted:
                        confirmation = f'[[complete-{uuid.uuid4().hex}]]'
                    prompt = _continuation_prompt(reply.text, confirmation=confirmation)
                    continuation = (Msg('assistant', content=reply.text), Msg('user', prompt))
                    msgs.extend(continuation)
                    rec('model_output_continued', role='executor', turn=turn, chars=len(reply.text),
                        reason='incomplete_stream' if interrupted else 'length')
                    continue
                final = _join_continuation(reply.text or '', truncated=True)
                if hold_text:
                    buffered_final = True
                else:
                    msgs.append(Msg('assistant', content=final))
                rec('model_output_truncated', role='executor', text=final[:20000],
                    discardedToolCalls=len(reply.tool_calls or []))
                if interrupted:
                    return _done('budget', turn, why='模型传输中断，未能确认回复完整，已保留收到的正文')
                return _done('budget', turn, why='模型输出被截断，未执行本次工具请求；保留已有内容')

            # ── 要调工具 ──────────────────────────────
            if reply.wants_tool:
                if _has_budgets:
                    budget_outcome = _enforce_budgets(turn, pending_reply=reply)
                    if budget_outcome is not None:
                        return budget_outcome
                if (reply.text or "").strip():
                    _partial_texts.append(reply.text.strip())
                _record_tool_prelude(reply, turn, audit_enabled=audit_enabled, record=rec,
                                     continuing=continuation is not None, model=_active_model(reply))
                # ★★ 一条回复只能对应**一个** assistant 消息（带全部 tool_calls）。
                #    之前写成"先追加文字、再追加工具调用" ⇒ 连着两个 assistant，
                #    第一个没带 reasoning_content ⇒ DeepSeek 400：
                #    「The reasoning_content in the thinking mode must be passed back」。
                #    报错信息看起来像"少回传了思考"，实际是"消息被拆成了两条"。
                # ★ 转换抽到 provider 里了（2026-10-29）：`plan.py` 自己拼过一遍，
                #   漏了 `type: "function"` 和 `function` 那层包装 ⇒ 422
                #   「messages[2]: missing field 'type'」。那个报错指不到真正的原因。
                tool_message = Msg("assistant", content=reply.text, reasoning=reply.reasoning,
                                   tool_calls=assistant_tool_calls(reply.tool_calls, turn),
                                   provider_state=getattr(reply, "provider_state", None))
                msgs.append(tool_message)
                if continuation is not None and tool_message.content:
                    continuation_tools.append(tool_message)

                _call_actions = {id(call): uuid.uuid4().hex for call in reply.tool_calls}
                _soft_denied = {}
                approval_reason = _authorize_tool_batch(reply.tool_calls, _call_actions, _soft_denied)
                if approval_reason is not None:
                    return _done("needs_human", turn, why=approval_reason)

                _jobs = _plan_tool_jobs(turn, reply.tool_calls, _call_actions, _soft_denied)
                if _jobs is None:
                    status = "stuck"
                    _record_unstarted_tools()
                    return _done(status, turn, why="同工具同参数连续 %d 次" % same)

                lookups = [job for job in _jobs if job['name'] == 'read_action_evidence']
                remaining = getattr(session, '_evidence_input_headroom', None)
                usage = getattr(reply, 'usage', None) or {}
                if lookups and remaining is not None and (usage.get('prompt_tokens') or usage.get('input_tokens')):
                    # Reserve room for the assistant's tool requests and share
                    # the rest across the whole batch, including ordinary reads.
                    from .history_compaction import COLD_INPUT_OVERHEAD, _cold_token_bound
                    # measured() counts the framing once and requires a strict fit.
                    available = remaining - _cold_token_bound([tool_message.to_dict()], []) - COLD_INPUT_OVERHEAD - 1
                    for lookup in lookups:
                        lookup['evidenceInputTokens'] = max(0, available) // len(reply.tool_calls)

                # ★★ 它要问人 ⇒ **立刻停**，一个都不执行。
                #   这是"不限轮数"的必要配套：轮数放开之后，如果它缺信息还继续猜，
                #   会朝错的方向跑很远，而且越远越难纠。停下来问是最便宜的纠偏。
                #   也和"不可逆动作先停"同一条：宁可停一次，不要错一路。
                for _j in _jobs:
                    if _j["name"] == "ask_human":
                        _q = str((_j["args"] or {}).get("question") or "")[:500]
                        # ★ 候选的规则只有一套，放在 tools.normalize_options 里 ——
                        #   这条路径**先于**工具执行就 return 了，所以工具函数里那份
                        #   校验永远不会被调用到（2026-10-26 实测：写了等于没写）。
                        #   两处各写一份就是"第二套规则悄悄生效"的老坑。
                        _opts, _why = _TOOLS.normalize_options((_j["args"] or {}).get("options"))
                        rec("ask_human", question=_q,
                            options=_opts or None,
                            options_dropped=_why or None)
                        _record_unstarted_tools()
                        return _done("needs_human", turn,
                                     why="它在问你：%s" % _q[:300])

                _batch_wait = _threading.Event()
                from .check_sessions import pending as check_pending, reused as check_reused

                _snap_of: dict[int, int] = {}     # 调用序号 → 这是第几次改动（给界面和撤回用）
                execute_job = partial(
                    _execute_tool_job, turn=turn, batch_wait=_batch_wait, snapshots=_snap_of,
                )
                _results, _t_batch, _stopped_mid_tools, _par_i = _dispatch_tool_batch(
                    _jobs, execute_job, parallel_tools=parallel_tools, tool_timeout=tool_timeout,
                    _stop_step=_stop_step, review=review, _tool_cancel=_tool_cancel,
                    _batch_wait=_batch_wait, rec=rec, turn=turn,
                )

                waiting = _apply_tool_batch_results(
                    turn, _jobs, _results, snapshots=_snap_of, parallel_indexes=_par_i,
                    batch_started_at=_t_batch, stopped=_stopped_mid_tools,
                )

                handled, outcome = _finish_or_wait_after_tool_batch(
                    turn, _jobs, _results, waiting_job=waiting, stopped=_stopped_mid_tools,
                )
                if handled:
                    if outcome is not None:
                        return outcome
                    continue
                outcome = _handle_verification_after_tool_batch(turn, _jobs, _results)
                if outcome is not None:
                    return outcome
                continue

            # ── 模型说"做完了" ⇒ **不许信** ─────────────────
            if continuation is not None:
                reply.text = _join_continuation(reply.text or '')
            if not (reply.text or "").strip():
                # ★★ 空回复不是"做完了"（2026-10-27 故障注入逮到，之前一直判 success）：
                #   有工具、还有轮次，模型既没调工具也没写字 —— 判成功的话，界面上是
                #   「跑完了」+ 一片空白，而人以为它做了事。这属于最难发现的那类：
                #   **没有报错、没有红字、结论还是"成功"**。
                #   finish_reason 一起记：length = 预算被吃光；stop = 它自己就这么回的。
                rec("error", error="模型这一轮既没有调用工具，也没有给出正文",
                    finish_reason=str(getattr(reply, "finish_reason", "") or ""))
                return _done("failed", turn,
                             why="模型没有给出正文（finish_reason=%s）—— "
                                 "没有内容就不算做完了"
                                 % (str(getattr(reply, "finish_reason", "") or "未知")))
            handled, outcome = _handle_waits_before_final_reply(turn, reply)
            if handled:
                if outcome is not None:
                    return outcome
                continue
            _record_final_reply(turn, reply)

            v, outcome = _verify_final_reply(turn, reply)
            if outcome is not None:
                return outcome

            # 收尾期间收到的纠正仍交给模型处理，不能随着本次答复一起结束。
            if review is None and _CORRECTIONS.deliver(session, msgs, _run_id, turn):
                continue

            return _finish_final_reply(turn, reply, v)
        # 循环自然走完 ⇒ 预算用完
        if review and review.active:
            return finish_review(turn, 'run_budget')
        if continuation is not None:
            # 若最后一轮用在了工具上，仍要发表截断前的正文。
            final = _join_continuation('')
            buffered_final = True
        return _done(status, _limit if max_turns > 0 else 0,
                     why="轮数用满 %d 轮（max_turns=%d）" % (_limit, max_turns))

    except Exception as error:
        if isinstance(error, MemoryError):
            # 丢开失败步骤持有的大对象，给检查点留出内存。
            error.__traceback__ = None
        failure_status, use_current_turn = _record_run_failure(
            error, review=review, executor_only=executor_only, record=rec,
        )
        if failure_status == "review":
            return finish_review(turn, type(error).__name__)
        # 有些异常发生在进入轮次前，按原路径决定是否读取 turn。
        return _done(failure_status, turn if use_current_turn else 0, why=str(error))
    finally:
        # 无论本轮正常结束、暂停、报错还是被停止，都立即清除残留的 Modot 模拟焦点标记并收口本轮临时 UAC 提权助手。
        try:
            from . import desktop_tools as _DT_CLEAN
            _DT_CLEAN.clear_focus(getattr(session, "dir", None))
        except Exception:
            pass
        try:
            from . import desktop_backend as _DB_CLEAN
            _DB_CLEAN.close_elevated()
        except Exception:
            pass
        if _run_permission_token is not None:
            _TOOLS.reset_call(_run_permission_token)


def _call_verify(verify, actions: list[dict]) -> dict:
    """调验证器。**支持让它看执行痕迹** —— 因为"完成"经常需要证据，而不只是绿。

    传一个参数就能拿到 actions：这样验证器可以判"你有没有真的跑过那条命令"，
    而不只是判"最终状态对不对"。
    """
    if not callable(verify):
        return {"ok": True, "reason": ""}
    try:
        import inspect
        n = len(inspect.signature(verify).parameters)
    except (TypeError, ValueError):
        n = 0
    if n >= 1:
        return verify(actions) or {"ok": False, "reason": "验证器没有返回结果"}
    return verify() or {"ok": False, "reason": "验证器没有返回结果"}


def _finish(status, turns, actions, final, verify, trace_path, trace, why="", **extra) -> dict:
    res = {"status": status, "turns": turns, "actions": actions,
           "final": final, "verify": verify, "why": why}
    if extra:
        res.update(extra)
    if trace_path:
        p = Path(trace_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # ★ 用 "w" 不用 "a"：一个轨迹文件 = 一次运行。
        #   原来用 "a"，同一个路径跑第二次就在文件里叠第二个 JSON 对象，
        #   于是 json.load 报 "Extra data: line 2 column 1" —— 实测踩到过。
        #   要留多次运行的历史，请用不同的路径（bench 就是每个任务一个文件）。
        payload = {"status": status, "turns": turns, "why": why,
                   "final": final, "verify": verify,
                   "actions": trace}
        if extra:
            payload.update(extra)
        with p.open("w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return res


# 单条工具结果**进模型上下文**的软上限（字符）。超过就落盘 + 给引用，不是删内容。
# ★ 为什么还要有上限：真正的硬约束是模型的上下文窗口（撑爆之后这一轮什么都干不了，
#   代价比"分两次读"大得多）。所以这里不删，只换一种交付方式。
TOOL_MSG_MAX = 12000


def _tool_msg_payload(out, sess=None, turn: int = 0, i: int = 0,
                      limit: int = TOOL_MSG_MAX, *, action_id: str | None = None,
                      bounded_code_page: bool = False,
                      bounded_requirements_page: bool = False) -> str:
    """工具结果 -> 进模型上下文的那段 JSON。

    ★ 为什么不能 `[:4000]`（2026-10-27 深审）
      盲截有两个后果，而且都不是"少看一点"：
      ① **截断的是 JSON 文本**，切一半的结果是**结构坏了**（模型得去猜哪里断的）；
      ② 报错的头一条、测试结论、diff 的尾部常常就在 4000 字之后，
         模型看不到，然后**重跑同一条命令**再被截一次 —— 每一轮都在付利息。
    ★ 现在分三档：
      ≤ limit           原样给全；
      > limit 且有会话   全文落盘到 `<会话>/tool-out/`，消息里给**路径 + 字数 + 怎么读**，
                        长字符串字段就地换成一句"见文件"的说明（结构保持完整）；
      > limit 且没会话   只能截，但**明说截了多少、原文在哪**，不许假装是全文。
    """
    try:
        raw = json.dumps(out, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"ok": False,
                           "error": "工具结果序列化失败：%s: %s" % (type(e).__name__, e)},
                          ensure_ascii=False)
    # Code tools already bound an explicitly requested page. Do not
    # replace that page with a path unavailable to scoped agents. Context
    # capacity/archiving remains owned by the context manager.
    keep_page = (bounded_code_page and isinstance(out, dict)
                 and (isinstance(out.get('text'), str) and len(out['text'].encode('utf8')) <= 50 * 1024
                      and type(out.get('startLine')) is int and type(out.get('endLine')) is int
                      or isinstance(out.get('matches'),list) and 'fileRevisions' in out and len(raw)<=18000))
    keep_requirements = (bounded_requirements_page and isinstance(out, dict)
                         and isinstance(out.get('text'), str) and len(out['text']) <= 12000
                         and type(out.get('next')) is int and type(out.get('hasMore')) is bool)
    if len(raw) <= limit or keep_page or keep_requirements:
        return raw

    ref = ""
    if sess is not None:
        try:
            d = Path(sess.dir) / "tool-out"
            d.mkdir(parents=True, exist_ok=True)
            fp = d / ((action_id + ".json") if action_id else ("t%03d-%02d.json" % (int(turn or 0), int(i or 0))))
            fp.write_text(raw, encoding="utf-8")
            ref = str(fp)
        except Exception as e:
            ref = ""
            _err = "%s: %s" % (type(e).__name__, e)

    slim = {}
    if isinstance(out, dict):
        for k, v in out.items():
            if isinstance(v, str) and len(v) > 1200:
                slim[k] = "（%d 字，为了不撑爆上下文没放进来，全文见下面 out_ref）" % len(v)
            else:
                slim[k] = v
    else:
        slim = {"ok": True, "value": "（%d 字，全文见 out_ref）" % len(raw)}

    # ★ `pop` 必须带默认值（2026-10-29 实测撞到）：这条路径只在**输出超过 12000 字**
    #   时才会走到，所以平时不炸 —— 一旦炸了，整轮变成 `status=error` / `why='note'`，
    #   而**活其实已经干完了**（执行者改完文件、test 都绿了，就死在这行）。
    #   现象极难对上：job status 显示"失败"、turns=0、verify=null，
    #   而测试者那边说"看起来过"。差的正是这一句。
    _old_note = str(slim.pop("note", "") or "")
    if ref:
        slim["out_ref"] = ref
        slim["out_chars"] = len(raw)
        slim["note"] = ("这条结果共 %d 字，**没截断**：全文写在上面的 out_ref 里。"
                        "要看它就用 read_file 读那个文件（整篇都会给你）；"
                        "只想看某一段就先用 code_search / grep 定位行号，再用 line 读。"
                        % len(raw))
    else:
        slim["out_chars"] = len(raw)
        slim["truncated_chars"] = len(raw) - limit
        slim["note"] = ("这条结果共 %d 字，这里只放了前 %d 字（没落盘，所以拿不到剩下的）。"
                        "要看全，请把命令收窄（加 head / grep / 只查一个文件）。"
                        % (len(raw), limit))
    if _old_note:
        slim["tool_note"] = _old_note        # 工具自己那句话要留着，别被上面这句盖掉
    return json.dumps(slim, ensure_ascii=False)


def _brief(out, tool: str = "", limit: int = 300) -> str:
    """工具的返回压成一句话。压不好的话，看页面的人会把「没找到」读成「出错了」。

    ★ 只存摘要不存全文：轨迹要能被一眼扫完；全文有价值的部分可以靠 args 重跑拿到。

    ★★ 按工具名分派，不按返回的 key 反推是谁。
       原来写的是 `if "content" in out and "chars" in out`，靠形状猜。
       这跟「拿词当结构」是同一个错，只是把字符串换成了 dict 的 key：
       哪天 read_file 的返回也带个 rc、或者 run_check 也返 content，
       两个分支就会互相抢 —— 而且抢错的后果是摘要说错话，
       页面上看着还挺正常，没人会发现。名字是调用方手上就有的确定信息，没理由去猜。
    """
    if isinstance(out, dict):
        if tool == "read_file":
            # ★ 被拒的时候不能写"读到 None 字符"（2026-10-26 真跑逮到的显示 bug）：
            #   那句话读起来像"读到了空内容"，而实际是**根本没读**。
            #   轨迹是给人看的 —— 它说错话比不说话更糟。
            if out.get("ok") is False:
                return "没读成：%s" % str(out.get("error") or out.get("why") or "")[:100]
            head = [x.strip() for x in (out.get("content") or "").split("\n") if x.strip()]
            s = "读到 %s 字符，开头是「%s」" % (
                out.get("chars"), " / ".join(head[:2])[:90])
            if out.get("truncated"):
                s += "（**被截断了，只给了前 %d 字**）" % len(out.get("content") or "")
            return s
        if tool == "run_check":
            body = (out.get("out") or "").strip() or (out.get("err") or "").strip()
            s = "退出码 %s" % out.get("rc")
            if body:
                s += "｜" + body.replace("\n", " ⏎ ")
            return s[:limit]
        for k in ("summary", "text", "stdout", "error", "message"):
            v = out.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()[:limit]
        s = json.dumps(out, ensure_ascii=False)
    else:
        s = str(out)
    return s[:limit]


# ───────────────────── 验证器：把验收脚本当判据 ─────────────────────

def make_verify_from_cmd(cmd: list[str], timeout: int = 180):
    """把一条命令的退出码当成"完成没完成"。绿=完成，红=没完成。"""
    import subprocess

    def verify() -> dict:
        try:
            from . import safe_executor
            r = safe_executor.run(cmd,text=True,encoding="utf8",errors="replace",timeout=timeout,isolated=True)
            tail = (r.stdout or "").strip().splitlines()[-1:] or [""]
            return {"ok": r.returncode == 0,
                    "reason": ("退出码 %d；末行：%s" % (r.returncode, tail[0])).strip()}
        except Exception as e:
            return {"ok": False, "reason": "%s: %s" % (type(e).__name__, e)}
    return verify
