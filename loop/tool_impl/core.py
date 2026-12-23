#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工具层核心底座：Tool/Registry 模型、调用上下文与线程停止钩子、先读后改账本与统一行尾/Diff 工具。"""
from __future__ import annotations

import difflib
import hashlib
import base64
import json
from contextvars import ContextVar

_CALL_CONTEXT = ContextVar('harness_tool_call',default=None)

def current_call():
    value=_CALL_CONTEXT.get()
    return dict(value) if value else None

def set_call(value):
    return _CALL_CONTEXT.set(value)

def reset_call(token):
    _CALL_CONTEXT.reset(token)
import os
import re
import subprocess
import sys
import threading
import time

from .. import settings as SET
from .. import leaks as _LKS
from ..core_runtime import tool_python
from pathlib import Path

# ★★ 停止钩子：谁在跑循环，就把它挂到**当前线程**上。
#
#   为什么不是模块级变量（2026-10-27 改）：原来 `STOP` 是一个进程级全局，
#   loop.run 进来时 `_TOOLS.STOP = should_stop`、结束时还原成进来之前的值。
#   单任务串行时看不出问题，**两个任务同时跑就互相覆盖**：
#     ① A 挂上自己的钩子 → B 挂上自己的 → A 的命令读到的是 B 的钩子；
#     ② A 先结束，把 STOP 还原成"进来之前"（= None）→ **B 从此停不下来**；
#     ③ 谁先结束决定结果，不是谁该停。
#   实测过的形态是"按了暂停，A 停了 B 也停了"和"按下没反应"两种，取决于时序。
#
#   为什么不是线程局部就够了：工具是**并发分发**的（readonly 工具丢进线程池），
#   工作线程不是主线程，所以主线程挂的钩子工作线程读不到。
#   ⇒ 两个一起用：`set_stop()` 由**真正执行工具的那个线程**挂（loop 在 `_exec`
#     开头挂、结尾摘），`current_stop()` 读当前线程的，读不到才退回模块级 STOP。
#
#   `STOP` 这个全局留着只为**兼容旧调用**（脚本/探针直接 `_TOOLS.STOP = fn`），
#   主路径不再写它 —— 验收里有一条判据盯着"主路径不许再改这个全局"。
STOP = None
_STOP_TLS = threading.local()


def set_stop(fn):
    """给**当前线程**挂停止钩子，返回上一次的值（调用方在 finally 里还原）。

    ★ 返回旧值而不是一律置 None：同一线程里可能套着外层循环（子 agent），
      摘的时候要还原成外层的，不是"摘干净"。
    """
    prev = getattr(_STOP_TLS, "fn", None)
    _STOP_TLS.fn = fn
    return prev


def current_stop():
    """当前线程的停止钩子；没挂就退回模块级 STOP（旧调用方式）。"""
    v = getattr(_STOP_TLS, "fn", None)
    if v is not None:
        return v
    mod = sys.modules.get('loop.tools')
    return getattr(mod, 'STOP', STOP) if mod is not None else STOP


def clear_stop():
    """把当前线程的钩子摘掉（还原成"没有"）。"""
    _STOP_TLS.fn = None

ZONES = {
    "offflow": "旁路：写的东西没有下游读（草稿、日志、镜像本体）。做了就做了。",
    "switchable": "可切回：有下游但可镜像、下游可枚举。必须走 swap.py 镜像流程。",
    "consumed": "已消费：不能镜像 / 下游不可枚举 / 外部已收到。做之前必须有人点头。",
}

# ★ run_check 的脏话过滤器。它**不是白名单**，是黑名单 —— 只挡常见误伤。
#   挡不住 `python -c "import os; os.remove('x')"`，别指望它。
#   （2026-10-23 自我在自述里自己挑出来的：run_check 就是裸的 subprocess.run，
#    「只能跑检查类命令」写在描述里，不是护栏。这条是补丁，不是解药。）
# 「现在有一条命令正在跑」。
# 本我（Watcher 线程）复跑前看它一眼：自我正在跑，本我就退让 —— 不排队。
# ★ 为什么不排队：本我等 95 秒验收跑完，等于**本我拖住了自我**，比不复跑更糟。
# ★ 为什么需要它：本我和自我在同一进程里，两个同时跑 accept.py 会互相踩
#   （它会建临时目录、把文件挪进回收区）。
_BUSY = threading.Event()

_DANGEROUS = re.compile(
    r"(^|[\s|;&(])(rm|rmdir|mv|cp|dd|mkfs|chmod|chown|shutdown|reboot|kill|truncate)\b"
    # ★ 整段脚本外壳不交给 run_check（2026-10-30）：trusted 放未知命令之后，
    #   如果这里不挡，`powershell -Command Remove-Item ...` 会绕过所有词表。
    r"|(^|[\s|;&(])(powershell|pwsh|cmd)\b"
    r"|>>?"
    r"|\|\s*tee\b"
)


class Tool:
    def __init__(self, name: str, description: str, parameters: dict, fn,
                 zone: str, danger: bool | None = None, readonly: bool = False,
                 sig_of=None, kind: str = "", *, result_renderer=None, result_page=None):
        # ★ zone 必填且当场校验 —— 不给"以后再说"。新增工具时被迫表态"我在流的哪一段"，
        #   这比在文档里写一百句"注意评估影响面"有用。
        if zone not in ZONES:
            raise ValueError("工具 %s 必须声明 zone（%s 之一），收到 %r" % (
                name, " / ".join(ZONES), zone))
        # ★ kind = **权限门禁**怎么判这个工具（2026-10-27）。
        #   "" = 没声明 ⇒ 门禁一律拒。这是刻意的：漏声明的代价必须是
        #   "这个工具用不了"（当场看得见），而不是"它悄悄绕过了所有检查"。
        if kind and kind not in ("read", "write", "exec", "meta", "output", "lifecycle"):
            raise ValueError("工具 %s 的 kind 只能是 read / write / exec / meta / output / lifecycle，收到 %r"
                             % (name, kind))
        self.kind = kind
        self.name = name
        self.description = description
        self.parameters = parameters
        self.fn = fn
        self.zone = zone
        # consumed 一定需要人点头；其余档默认不问。显式传 danger 可覆盖（会记在 schema 里）
        self.danger = (zone == "consumed") if danger is None else danger
        # ★ readonly 决定两件事，而且两件都靠它：
        #   ① 能不能跟同一批里的其他工具**并发**执行（只读的才并发）
        #   ② 会不会进 `readonly_registry`（给子 agent / 只读场景用的工具集）
        #   **默认 False（= 不许并发）**，这是刻意保守的：新写的工具忘了标，
        #   代价是"少并行一次"，而不是"两个写操作同时动一个文件还不报错"。
        self.readonly = bool(readonly)
        # ★ 可选：给"这一次调用"算一个签名（2026-10-26）。
        #   有它的工具，人批过一次之后**同一个调用**就能过 —— 不用每轮都问。
        #   没有它的工具（目前绝大多数）行为不变。
        self.sig_of = sig_of
        # Presentation only; never changes execution, permissions or schema().
        self.result_renderer = result_renderer
        self.result_page = result_page

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}

    def __call__(self, args: dict):
        if current_call():
            from .. import permissions
            permissions.effective_mode()  # A denied/revoked run cannot retry via another tool.
        if self.kind in {"write", "exec"} and current_call():
            from ..memory_learning import pending_guard
            pending = pending_guard(current_call().get("sessionId"))
            if pending: return pending
        if self.parameters.get('additionalProperties') is False:
            allowed = self.parameters.get('properties', {})
            unknown = sorted(set(args) - allowed.keys())
            missing = sorted(set(self.parameters.get('required', [])) - args.keys())
            if unknown or missing:
                return dict(ok=False, code='invalid_arguments', error='请按当前工具声明传入顶层参数',
                            allowedParameters=sorted(allowed), unknownParameters=unknown, missingParameters=missing)
        result = self.fn(**args)
        if current_call() and isinstance(result, dict):
            from .. import permissions
            try:
                refs = permissions.action_refs()
            except Exception:
                return dict(result,approvalAuditUnavailable=True,warning="执行结果已保留；审批关联暂不可读取，请稍后核对权限记录")
            if refs:
                result = dict(result, approvalRefs=refs)
        return result


# `Tool` 记录加入 `context_registry.ScopedRegistry`。
# `scope` 选择注册作用域，`_omitted` 和 `_visible_names` 控制当前上下文可见的工具集合。
class Registry:
    def __init__(self):
        from ..context_registry import ROOT, ScopedRegistry
        self._tools: dict[str, Tool] = {}
        self._registrations = ScopedRegistry(root=self._tools)
        self.scope = ROOT
        self._omitted: set[str] = set()
        self._visible_names = None

    def add(self, t: Tool, *, scope=None, replace=True):
        # Legacy add explicitly replaces a definition, preserving existing
        # installation semantics. New registrations may request duplicate errors.
        self._registrations.bind_root(self._tools)
        self._registrations.register(t.name, t,
            scope=self.scope if scope is None else scope, replace=replace)
        return self

    def scoped(self, *names):
        from ..context_registry import checked_scope
        other = Registry()
        other._tools = self._tools
        other._registrations = self._registrations
        other.scope = checked_scope(self.scope + names)
        other._omitted = set(self._omitted)
        other._visible_names = self._visible_names
        return other

    def register(self, tool):
        """Owned host registration, with duplicate rejection and explicit disposal."""
        self._registrations.bind_root(self._tools)
        return self._registrations.effect(tool.name, tool, scope=self.scope)

    def __copy__(self):
        # Legacy role adapters shallow-copy this object, then clone _tools.
        # Scoped definitions need their own maps too; Tool instances retain
        # the same shallow-copy semantics as the original root dictionary.
        other = type(self).__new__(type(self))
        other.__dict__ = dict(self.__dict__)
        other._registrations = self._registrations.copy()
        other._registrations.bind_root(other._tools)
        return other

    def _resolved(self):
        self._registrations.bind_root(self._tools)
        return self._registrations.resolve(self.scope)

    def get(self, name: str) -> Tool | None:
        return self._resolved().get(name)

    def omit(self, names):
        """Trim definitions, retaining handlers for old in-flight approvals/history.

        This is presentation, not authorization. Every handler keeps its existing
        live grants and approval checks even when a name came from prior history.
        """
        self._omitted.update(names)

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self._resolved().values() if t.name not in self._omitted
                and (self._visible_names is None or t.name in self._visible_names)]

    def select(self, names):
        """Select advertised tools, without changing handlers or live authority."""
        self._visible_names = frozenset(names)

    def names(self) -> list[str]:
        return [name for name in self._resolved() if name not in self._omitted]


# ───────────────────── 读过什么（read-before-edit 的凭据） ─────────────────────
# ★ 为什么要有这本账（2026-10-23，业务方拍板照 Claude Code 做）
#   Claude Code 在 Edit 之前强制三件事：**读过**、**逐字匹配**、**只匹配一处**。
#   我们全抄，连"部分读不算读过"这条也抄 —— 它的原话是 PARTIAL view 不满足 read-before-edit。
#   理由很实在：只看了前 4000 字就去改第 9000 字的东西，改错地方是必然的，不是运气。
#
#   这本账是**进程内**的：会话结束就没了。和 Claude Code 一样，不装成持久状态。
#
# ★ 2026-10-23 补：它原来是**模块级一份、全进程共用**。实测（tools/subagent-probe.py）：
#   子 agent 读了 b.txt，父 agent 从没读过，问"我读过吗"却得到"读过" ——
#   **「先读后改」那道门当场失效，而且不报错。**
#   所以现在每个 Registry 带自己的一本账（`default_registry` 里新建），
#   这里的模块级那份只作默认值，给单会话和测试用。
_READ_STATE: dict[str, dict] = {}


def _ledger(ledger: dict | None) -> dict:
    """选账本：显式给的优先，没给才用模块级那份。

    这样一个进程里跑多个 agent 时，各自的「读过什么」互不可见；
    而所有老调用点（不传 ledger）行为不变。
    """
    return _READ_STATE if ledger is None else ledger


def _sha_of(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def reset_read_state() -> None:
    """测试用：清掉"读过什么"的记账。生产路径不该调它。"""
    _READ_STATE.clear()


# ───────────────────── 行尾：内部统一 LF，写回还原原样 ─────────────────────
# ★ 为什么必须这么干（实测踩到的）：
#   `Path.read_text()` 默认会把 CRLF 折成 LF。于是——
#     读的时候：文件里的 `\r\n` 被吃掉，模型看到的是干净的 LF（好事）
#     写的时候：`write_text()` 写出去的全是 LF ⇒ **原文是 CRLF 的文件，改一行会把整个行尾翻掉**
#   结果就是 git diff 整篇标红，人根本看不出你到底改了哪一句 ——
#   这正是这套东西最想避免的事（diff 大到没人看）。
#   ⇒ 读的时候记下原风格，写回去时还原。行尾是**存储格式**，不是内容。

def _read_normalized(p: Path):
    """(按 LF 归一化后的文本, 原行尾风格, 原始字节数)。"""
    raw = p.read_bytes()
    crlf = raw.count(b"\r\n")
    lf_only = raw.count(b"\n") - crlf
    style = "crlf" if (crlf and not lf_only) else ("mixed" if crlf else "lf")
    return raw.decode("utf-8", "replace").replace("\r\n", "\n"), style, len(raw)


def _write_normalized(p: Path, text: str, style: str) -> None:
    out = text.replace("\n", "\r\n") if style == "crlf" else text
    tmp = p.with_name(p.name + ".writetmp")
    tmp.write_bytes(out.encode("utf-8"))
    os.replace(tmp, p)


def _bytes_in(text: str, style: str) -> int:
    out = text.replace("\n", "\r\n") if style == "crlf" else text
    return len(out.encode("utf-8"))


def _udiff(before: str, after: str, path: str, limit: int = 400) -> dict:
    """算统一 diff。返回 {text, add, del, lines}，`text` 已截断。

    ★ 为什么在这里算而不是界面算：界面拿到的是同一份 args，但**改完之后的内容它没有**
      （事件里只放摘要）。而"改了什么"必须来自真实前后文本，不能靠重放推。
    ★ 为什么要限行：一个 3000 行的改动原样进事件，一条日志就几 MB ——
      而人真正看的是"改在哪几处"。超长就截断，并说清还有多少行没显示。
    """
    import difflib
    name = str(path or "").replace("\\", "/").split("/")[-1]
    rows = list(difflib.unified_diff(
        before.splitlines(True), after.splitlines(True),
        fromfile="改前/" + name, tofile="改后/" + name, n=3))
    add = sum(1 for r in rows if r.startswith("+") and not r.startswith("+++"))
    dele = sum(1 for r in rows if r.startswith("-") and not r.startswith("---"))
    cut = False
    if len(rows) > limit:
        rows = rows[:limit]
        cut = True
    text = "".join(rows)
    if cut:
        text += "...（只显示前 %d 行；这次一共 %d 行 diff）\n" % (limit, len(rows))
    return {"text": text, "add": add, "del": dele, "lines": len(rows), "cut": cut}

