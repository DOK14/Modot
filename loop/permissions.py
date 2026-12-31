"""Modot 可信权限控制面：硬底线永不绕过，三档模式清晰正交，支持独立「沙箱草稿」开关与会话级临时白名单。

核心职责：
1. 管理全局默认与单会话的权限档案（`ask` 请求批准 / `auto` 帮我批准 / `full` 完全访问权限）以及正交的
   `sandboxDraft`（沙箱草稿 / Dokan 隔离暂存，默认关闭）开关；
2. 维护每次运行的授权上下文：支持运行中**降权立即收紧、升权即时生效**（不再把升权当违例杀停整轮）；
3. 为 `auto` 档提供毫秒级确定性规则引擎 `rule_review()`（安全只读/开发测试快判放行，高危/跨目录写/远端外发交人工确认）；
4. 为 `ask` / `auto` 档提供会话级临时白名单（`session_grants`）与「软拒绝」（单次拒绝把原因交回模型调整方案，仅连续反复绕过拒绝达到上限时才停轮）。
"""

# 主要引用方包括 `workbench.py`、`tools.py`、`project_shell.py`、`project_workroom.py` 和 `project_task_view.py`。

import hashlib
import os
import json
from pathlib import Path
import re
import sqlite3
import time
import threading
import uuid
from contextlib import contextmanager
from functools import cache
from . import baseline, workbench as W, observability
from .filelock import FileLock, atomic_json, read_text
from .windows_paths import io_path

MODES = {"ask": "请求批准", "auto": "帮我批准", "full": "完全访问权限"}
RANK = {"ask": 0, "auto": 1, "full": 2}
SANDBOX = {"read-only": 0, "workspace-write": 1, "danger-full-access": 2}
DEFAULT_SANDBOX = "workspace-write"
TTL = 180
MAX_DENIALS_PER_RUN = 5

# `auto` 档规则引擎放行的常规安全只读/开发测试可执行程序与子命令。
_SAFE_READONLY_EXECUTABLES = frozenset({
    "rg", "rg.exe", "findstr", "findstr.exe", "where", "where.exe",
    "whoami", "whoami.exe", "hostname", "hostname.exe",
    "ls", "dir", "cat", "type", "head", "tail", "wc", "sort", "uniq",
    "tree", "tree.com", "pwd", "echo", "env", "printenv", "which",
})
_SAFE_GIT_PURE_READ_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "rev-parse",
    "ls-files", "ls-tree", "blame", "describe", "shortlog", "grep",
})
_SAFE_GIT_GLOBAL_VALUE_FLAGS = frozenset({"-C", "--git-dir", "--work-tree"})
_SAFE_GIT_GLOBAL_BOOL_FLAGS = frozenset({
    "--no-pager", "-P", "--paginate", "--no-optional-locks",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
})
_SAFE_DEV_RUNNERS = frozenset({
    "pytest", "pytest.exe", "unittest", "tsc", "tsc.cmd", "eslint", "eslint.cmd",
    "ruff", "ruff.exe", "mypy", "mypy.exe", "flake8", "black", "isort",
    "vitest", "jest", "playwright", "dotnet", "cargo", "go", "mvn", "gradle",
})
_DANGEROUS_SHELL_RE = re.compile(
    r"(?:^|\s|;|&|\|)(?:"
    r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|"
    r"del\s+/[sqf]|rmdir\s+/s|rd\s+/s|"
    r"remove-item\b[^\n]*-recurse|"
    r"format(?:\.com)?\s+[a-z]:|diskpart\b|bcdedit\b|reg\s+delete\b|"
    r"shutdown\b|restart-computer\b|stop-computer\b|"
    r"git\s+push\b|git\s+reset\s+--hard\b|git\s+clean\s+-[a-z]*f|"
    r"curl\b[^\n]*\s(?:-X|--request)\s*(?:POST|PUT|PATCH|DELETE)\b|"
    r"invoke-webrequest\b[^\n]*-method\s+(?:post|put|patch|delete)\b|"
    r"npm\s+publish\b|twine\s+upload\b|gh\s+pr\s+merge\b|gh\s+release\s+create\b"
    r")",
    re.IGNORECASE,
)


def installed_plugins():
    from . import host_mcp, plugins
    merged = dict(plugins.state()["plugins"])
    for rec in host_mcp.plugin_records():
        merged[rec["id"]] = rec
    return merged


def expire(row, installed=installed_plugins):
    if row["state"] not in {"pending", "reviewing", "approved"}:
        return False
    action = row.get("action", {})
    if action.get("kind") in {"remote-plugin", "plugin-enable"}:
        package = installed().get(action.get("pluginId"))
        expected = action.get("pluginRevision") if action["kind"] == "remote-plugin" else action.get("revision")
        if not package or package["removed"] or package["revision"] != expected:
            row.update(state="revoked", reason="该安装修订已撤回，原操作授权失效")
            return True
    current_prof = profile(row["sessionId"])
    # 只有权限被降级时才使旧审批失效；用户主动调高权限不应撤销挂起请求。
    orig_mode = row.get("mode")
    if orig_mode in RANK and RANK[current_prof["mode"]] < RANK[orig_mode]:
        row.update(state="revoked", reason="权限已收紧，原批准失效")
        return True
    if orig_mode is None and row["revision"] != current_prof["revision"]:
        row.update(state="revoked", reason="权限已变化，原批准失效")
        return True
    if row["expiresAt"] <= time.time():
        row.update(state="expired", reason="批准请求已过期，未收到有效决定")
        return True
    return False


def directory():
    p = W.home() / "security"
    io_path(p).mkdir(parents=True, exist_ok=True)
    return p


def _read_profile(p):
    p = io_path(p)
    if not p.exists():
        return dict(mode="ask", sandboxMode=DEFAULT_SANDBOX, sandboxDraft=False, inheritParentPermission=False,
                    allowAutonomousCrossProject=False, allowAgentCreateProject=False, revision=1)
    try:
        if p.stat().st_size > 4096:
            raise ValueError("permission profile exceeds bound")
        row = json.loads(read_text(p))
        if row["mode"] not in MODES or type(row["revision"]) is not int or row["revision"] < 1:
            raise ValueError()
        if not isinstance(row.get("ceilings", {}), dict) or any(
            k not in {"ask", "auto"} or type(v) is not int or not 0 <= v <= row["revision"]
            for k, v in row.get("ceilings", {}).items()
        ):
            raise ValueError("invalid permission revocations")
        row.setdefault("sandboxMode", DEFAULT_SANDBOX)
        if row["sandboxMode"] not in SANDBOX or not isinstance(row.get("sandboxCeilings", {}), dict):
            raise ValueError("invalid shell permissions")
        if any(
            k not in SANDBOX or type(v) is not int or not 0 < v <= row["revision"]
            for k, v in row.get("sandboxCeilings", {}).items()
        ):
            raise ValueError("invalid shell revocations")
        draft = row.get("sandboxDraft", False)
        if type(draft) is not bool:
            raise ValueError("invalid sandboxDraft flag")
        row["sandboxDraft"] = draft
        for flag_key in ("inheritParentPermission", "allowAutonomousCrossProject", "allowAgentCreateProject"):
            val = row.get(flag_key, False)
            if type(val) is not bool:
                raise ValueError(f"invalid {flag_key} flag")
            row[flag_key] = val
        # 聊天框选择的权限档位是唯一真源；过时的 sandboxMode 字段不得暗中降级。
        row["sandboxMode"] = "danger-full-access" if row["mode"] == "full" else DEFAULT_SANDBOX
        return row
    except (ValueError, KeyError, TypeError, OSError) as e:
        raise W.Problem("security_unavailable", "权限配置损坏，未执行；请修复后重试", 503) from e


def default_profile():
    folder = directory()
    path = io_path(folder / "default.json")
    return _read_profile(path if path.exists() else folder / "profile.json")


def _session_path(session):
    return directory() / ("chat-" + hashlib.sha256(session.encode()).hexdigest() + ".json")


def call_session():
    from .tools import current_call
    return (current_call() or {}).get("sessionId")


def _scheduled_sandbox(eff_mode, write, execute, *, independent=False, global_sandbox=None):
    if not write and not execute:
        return "read-only"
    if eff_mode == "full":
        return "danger-full-access"
    return "read-only" if (not independent and global_sandbox == "read-only") else DEFAULT_SANDBOX


def profile(session=None):
    session = session or call_session()
    if not session:
        return default_profile()
    path = io_path(_session_path(session))
    if path.exists():
        return _read_profile(path)
    thread = W.registry()["threads"].get(session, {})
    if parent := thread.get("subtaskOf"):
        parent_id = parent.get("parentId")
        if not isinstance(parent_id, str) or not parent_id or parent_id == session:
            raise W.Problem("security_owner", "无法核对子任务所属会话", 403)
        return profile(parent_id)
    if scheduled := thread.get("scheduledRun"):
        sched_auth = scheduled.get("authority") or {}
        if sched_auth.get("mode") in MODES:
            base = default_profile()
            indep = sched_auth.get("independent") is True
            eff_mode = sched_auth["mode"] if indep else _min_mode(sched_auth["mode"], base["mode"])
            eff_sb = _scheduled_sandbox(eff_mode, bool(sched_auth.get("write")), bool(sched_auth.get("execute")),
                                        independent=indep, global_sandbox=base["sandboxMode"])
            return dict(base, mode=eff_mode, sandboxMode=eff_sb)
    if thread.get("projectless") and not (thread.get("scheduledPlanId") or thread.get("scheduledRun")):
        # 已有未设档的旧普通会话沿用旧安装默认，不因更改新建默认而静默提权。
        return _read_profile(directory() / "profile.json")
    return default_profile()


def sandbox_draft(session=None):
    """查询指定会话（或当前调用会话）是否开启了独立的「沙箱草稿（Dokan 隔离暂存）」开关。"""
    return bool(profile(session).get("sandboxDraft", False))


def inherit_parent_permission():
    """查询全局默认设置是否允许派生子会话（同项目/跨项目）直接继承父会话的权限档位与沙箱草稿开关（默认关闭）。"""
    return bool(default_profile().get("inheritParentPermission", False))


def allow_autonomous_cross_project():
    """查询全局默认设置是否允许高权限父会话免每次弹窗直接跨项目派生与驱动子会话（默认关闭）。"""
    return bool(default_profile().get("allowAutonomousCrossProject", False))


def allow_agent_create_project():
    """查询全局默认设置是否允许高权限父会话在 Modot 工作总目录自主创建新项目（默认关闭）。"""
    return bool(default_profile().get("allowAgentCreateProject", False))


def _preset(mode, confirm, sandbox_draft_flag=False):
    if not isinstance(mode, str) or mode not in MODES:
        raise W.Problem("invalid_permission", "请选择有效的权限档位")
    if type(sandbox_draft_flag) is not bool:
        raise W.Problem("invalid_permission", "沙箱草稿开关必须为布尔值")
    if mode == "full" and confirm is not True:
        raise W.Problem("confirmation", "完全访问权限须由用户明确开启", 403)
    return dict(mode=mode, sandboxMode="danger-full-access" if mode == "full" else DEFAULT_SANDBOX, sandboxDraft=sandbox_draft_flag)


def new_chat_profile(body):
    current = default_profile()
    draft = body.get("sandboxDraft", current.get("sandboxDraft", False))
    if "permissionMode" in body:
        return dict(_preset(body["permissionMode"], body.get("confirmFullAccess"), draft), revision=1)
    if type(draft) is not bool:
        raise W.Problem("invalid_permission", "沙箱草稿开关必须为布尔值")
    return dict(mode=current["mode"], sandboxMode=current["sandboxMode"], sandboxDraft=draft, revision=1)


def save_new_chat_profile(session, initial):
    atomic_json(_session_path(session), initial)


def change_preset(body, session=None):
    global_only_flags = ("inheritParentPermission", "allowAutonomousCrossProject", "allowAgentCreateProject")
    allowed_keys = {"mode", "sandboxDraft", *global_only_flags, "expectedRevision", "confirm", "_request_id"}
    if set(body) - allowed_keys or type(body.get("expectedRevision")) is not int:
        raise W.Problem("invalid_permission", "请选择一个权限档位并提供当前修订")
    if session is not None and any(k in body for k in global_only_flags):
        raise W.Problem("invalid_permission", "跨项目调度与自动建项目开关仅支持在全局默认权限中配置")
    if not any(k in body for k in ("mode", "sandboxDraft", *global_only_flags)):
        raise W.Problem("invalid_permission", "请指定要更改的权限档位或权限开关")
    path = _session_path(session) if session else directory() / "default.json"
    with FileLock(path.with_suffix(".lock")):
        old = profile(session) if session else default_profile()
        if body["expectedRevision"] != old["revision"]:
            raise W.Problem("permission_changed", "权限已变化，请重新读取", 409)
        next_mode = body.get("mode", old["mode"])
        next_draft = body.get("sandboxDraft", old.get("sandboxDraft", False))
        target = _preset(next_mode, body.get("confirm") is True or old["mode"] == "full", next_draft)
        if session is None:
            for fk in global_only_flags:
                fv = body.get(fk, old.get(fk, False))
                if type(fv) is not bool:
                    raise W.Problem("invalid_permission", f"{fk} 必须为布尔值")
                target[fk] = fv
        if all(old.get(key) == value for key, value in target.items()):
            return old
        revision = old["revision"] + 1
        cutoffs = dict(old.get("ceilings", {}))
        if RANK[target["mode"]] < RANK[old["mode"]]:
            cutoffs[target["mode"]] = revision
        shell_cutoffs = dict(old.get("sandboxCeilings", {}))
        if SANDBOX[target["sandboxMode"]] < SANDBOX[old["sandboxMode"]]:
            shell_cutoffs[target["sandboxMode"]] = revision
        new = dict(target, revision=revision, ceilings=cutoffs, sandboxCeilings=shell_cutoffs)
        atomic_json(path, new)
        return new


@contextmanager
def database():
    with FileLock(directory() / "database.lock"):
        db = sqlite3.connect(io_path(directory() / "approvals.sqlite3"), timeout=10)
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, session TEXT, data TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, run TEXT, data TEXT)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS session_grants("
                "id TEXT PRIMARY KEY, session TEXT, kind TEXT, target TEXT, created_at REAL)"
            )
            yield db
            db.commit()
        finally:
            db.close()


_FULL_HOST_INPUT_ACK_SCOPE = {"kind": "desktop-host-input-full-ack", "target": "*"}


def desktop_window_grant_target(
    target_id: str,
    *,
    exe: str = "",
    pid: int | str | None = None,
    hwnd: int | str | None = None,
    window_create_time: int | float | str | None = None,
) -> str:
    """构造防 HWND 复用的稳定桌面窗口授权键：`win-id:exe=<norm_exe>|pid=<pid>|hwnd=<hwnd>|ct=<create_time>`。

    - 对带进程/句柄元信息的宿主机窗口或 `win:` 目标，强制绑定 `(exe, pid, hwnd, window_create_time)` 四元组，
      任一字段变化（如旧窗口关闭后新进程复用相同 HWND）都会生成不同授权键，杜绝跨进程/跨窗口静默继承授权；
    - 对内置浏览器标签（`tab:...`）或无进程元信息的非 `win:` 目标，保持原目标标识兼容。
    """
    raw_tid = str(target_id or "").strip()
    norm_exe = str(exe or "").strip().replace("\\", "/").lower()
    norm_pid = ""
    if pid is not None and str(pid).strip() != "":
        try:
            norm_pid = str(int(pid))
        except (TypeError, ValueError):
            norm_pid = str(pid).strip().lower()
    norm_ct = ""
    if window_create_time is not None and str(window_create_time).strip() != "":
        if isinstance(window_create_time, float):
            if window_create_time.is_integer():
                norm_ct = str(int(window_create_time))
            else:
                norm_ct = f"{window_create_time:.6f}".rstrip("0").rstrip(".")
        else:
            norm_ct = str(window_create_time).strip().lower()
    norm_hwnd = ""
    if hwnd is not None and str(hwnd).strip() != "":
        try:
            norm_hwnd = str(int(hwnd))
        except (TypeError, ValueError):
            s_hw = str(hwnd).strip().lower()
            try:
                norm_hwnd = str(int(s_hw, 16))
            except ValueError:
                norm_hwnd = s_hw
    elif raw_tid.lower().startswith("win:"):
        tail = raw_tid.split(":", 1)[1].strip()
        try:
            norm_hwnd = str(int(tail, 16))
        except ValueError:
            norm_hwnd = tail.lower()

    if raw_tid.lower().startswith("win:") or norm_exe or norm_pid or norm_hwnd or norm_ct:
        if not norm_hwnd:
            norm_hwnd = raw_tid.lower()
        return f"win-id:exe={norm_exe}|pid={norm_pid}|hwnd={norm_hwnd}|ct={norm_ct}"
    return raw_tid.lower()


def _resolve_scope_target(scope):
    if not isinstance(scope, dict):
        return None
    win_id = scope.get("windowIdentity")
    if isinstance(win_id, dict):
        return desktop_window_grant_target(
            str(scope.get("target") or ""),
            exe=str(win_id.get("exe") or win_id.get("processExe") or win_id.get("appName") or ""),
            pid=win_id.get("pid"),
            hwnd=win_id.get("hwnd"),
            window_create_time=win_id.get("windowCreatedAt") if win_id.get("windowCreatedAt") is not None else win_id.get("createTime"),
        )
    return scope.get("target")


def _normalize_grant_target(kind, target):
    if not isinstance(kind, str) or not isinstance(target, str) or not target.strip():
        return None
    if kind in {"local-dir-read", "local-dir-write"}:
        try:
            return str(Path(target).resolve()).replace("\\", "/").rstrip("/").lower()
        except (OSError, RuntimeError):
            return target.replace("\\", "/").rstrip("/").lower()
    return target.strip().lower()


def add_session_grant(session, scope):
    """记录一条仅在当前会话有效的临时白名单（不修改全局配置、不跨会话生效）。"""
    if not session or not isinstance(scope, dict):
        return None
    kind = scope.get("kind")
    norm = _normalize_grant_target(kind, _resolve_scope_target(scope))
    if not norm:
        return None
    gid = hashlib.sha256(f"{session}\0{kind}\0{norm}".encode("utf-8")).hexdigest()[:32]
    with database() as db:
        db.execute(
            "INSERT OR REPLACE INTO session_grants(id, session, kind, target, created_at) VALUES(?,?,?,?,?)",
            (gid, session, kind, norm, time.time()),
        )
    return gid


def has_session_grant(session, scope):
    """判断某个动作是否已命中当前会话的临时白名单（写目录授权自动覆盖同目录只读授权）。"""
    if not session or not isinstance(scope, dict):
        return False
    kind = scope.get("kind")
    norm = _normalize_grant_target(kind, _resolve_scope_target(scope))
    if not norm:
        return False
    kinds = (kind, "local-dir-write") if kind == "local-dir-read" else (kind,)
    placeholders = ",".join("?" for _ in kinds)
    with database() as db:
        rows = db.execute(
            f"SELECT kind, target FROM session_grants WHERE session=? AND kind IN ({placeholders})",
            (session, *kinds),
        ).fetchall()
    for row_kind, granted in rows:
        if row_kind in {"local-dir-read", "local-dir-write"}:
            if norm == granted or norm.startswith(granted + "/"):
                return True
        elif norm == granted:
            return True
    return False


def list_session_grants(session):
    if not session:
        return []
    with database() as db:
        rows = db.execute(
            "SELECT id, kind, target, created_at FROM session_grants WHERE session=? ORDER BY created_at DESC",
            (session,),
        ).fetchall()
    return [dict(id=r[0], kind=r[1], target=r[2], createdAt=r[3]) for r in rows]


def clear_session_grants(session):
    if not session:
        return
    with database() as db:
        db.execute("DELETE FROM session_grants WHERE session=?", (session,))


def freeze(run, session):
    with database() as db:
        found = db.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()
        if found:
            result = json.loads(found[0])
            if result["sessionId"] != session:
                raise W.Problem("security_owner", "运行身份不属于此会话", 403)
            return result
        current_prof = profile(session)
        # 子任务与定时运行仍受父级/计划声明的硬上限约束，绝不超过其授权天花板。
        parent_ceiling = None
        parent_sandbox_ceiling = None
        thread = W.registry()["threads"].get(session, {})
        if scheduled := thread.get("scheduledRun"):
            sched_auth = scheduled.get("authority") or {}
            indep = sched_auth.get("independent") is True
            base_prof = default_profile()
            parent_ceiling = (sched_auth["mode"] if indep and sched_auth.get("mode") in MODES
                              else _min_mode(sched_auth["mode"], current_prof["mode"]))
            sched_sb = _scheduled_sandbox(parent_ceiling, bool(sched_auth.get("write")),
                                          bool(sched_auth.get("execute")),
                                          independent=indep, global_sandbox=base_prof["sandboxMode"])
            parent_sandbox_ceiling = sched_sb if indep else _min_sandbox(sched_sb, current_prof["sandboxMode"])
            current_prof["mode"] = parent_ceiling
            current_prof["sandboxMode"] = parent_sandbox_ceiling
        parent = thread.get("subtaskOf")
        if parent:
            origin = db.execute("SELECT data FROM runs WHERE id=?", (parent["runId"],)).fetchone()
            if not origin:
                raise W.Problem("security_owner", "无法核对子任务父级权限", 403)
            old = json.loads(origin[0])
            parent_ceiling = _min_mode(old["mode"], current_prof["mode"])
            parent_sandbox_ceiling = _min_sandbox(
                old.get("sandboxMode", DEFAULT_SANDBOX), current_prof["sandboxMode"]
            )
            current_prof["mode"] = parent_ceiling
            current_prof["sandboxMode"] = parent_sandbox_ceiling
        row = dict(
            current_prof,
            initialMode=current_prof["mode"],
            runId=run,
            sessionId=session,
            reviews=0,
            denials=0,
            stopped=False,
        )
        if parent_ceiling is not None:
            row["parentCeiling"] = parent_ceiling
        if parent_sandbox_ceiling is not None:
            row["parentSandboxCeiling"] = parent_sandbox_ceiling
        db.execute("INSERT INTO runs VALUES(?,?,?)", (run, session, json.dumps(row)))
        return row


def current():
    from .tools import current_call
    owner = current_call()
    if not owner or not owner.get("runId") or not owner.get("sessionId"):
        return None
    return freeze(owner["runId"], owner["sessionId"])


def mark_turn_injection_suspect(reasons=None) -> bool:
    """将当前活跃轮次（run）标记为疑似遭遇屏幕提示词注入，并去重持久化触发原因。无活跃 run 时安全返回 False。"""
    run = current()
    if not isinstance(run, dict):
        return False
    norm_reasons = [s[:200] for item in ([reasons] if isinstance(reasons, str) else (reasons if isinstance(reasons, (list, tuple, set)) else ())) if (s := str(item or "").strip())]
    run_id = run.get("runId")
    if run_id:
        try:
            with database() as db:
                found = db.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
                if found:
                    state = json.loads(found[0])
                    existing = list(dict.fromkeys([*(state.get("injectionReasons") or ()), *norm_reasons]))[:20]
                    state.update(injectionSuspect=True, injectionReasons=existing)
                    db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run_id))
                    run.update(injectionSuspect=True, injectionReasons=list(existing))
                    return True
        except Exception:
            pass
    run.update(injectionSuspect=True, injectionReasons=list(dict.fromkeys([*(run.get("injectionReasons") or ()), *norm_reasons]))[:20])
    return True


def is_turn_injection_suspect() -> bool:
    """查询当前活跃轮次是否已被标记为疑似屏幕提示词注入。"""
    return bool((current() or {}).get("injectionSuspect"))


def _is_high_risk_under_injection(action) -> bool:
    """判定在疑似屏幕提示词注入轮次中必须强制转人工（`human_only=True`）的高风险动作类别。"""
    if not isinstance(action, dict):
        return True
    kind = str(action.get("kind") or "")
    if kind == "desktop-read":
        return bool(action.get("sensitiveWindow"))
    if kind == "desktop-act":
        act_name = str(action.get("action") or "").strip().lower()
        return bool(
            (not action.get("isolatedInput"))
            or action.get("mayWriteDisk")
            or action.get("highRiskControl")
            or action.get("sensitiveWindow")
            or act_name in {"open_page", "navigate"}
            or action.get("tool") == "desktop_open_page"
        )
    if kind in {
        "desktop-host-input",
        "desktop-elevated-uac",
        "desktop-inplace-save",
        "host-shell",
        "local-write",
        "local-edit",
        "cli-tool-approval",
        "project-download",
        "repository-import",
    }:
        return True
    if kind == "remote-plugin":
        return not bool(action.get("readonly"))
    if kind.startswith("plugin-") or kind.startswith("generate-"):
        return True
    return False


def launch_intent(directory, text):
    """Bind the original input to this launch before any prompt assembly."""
    from .tools import current_call

    nonce = uuid.uuid4().hex
    atomic_json(Path(directory) / "launch-intent.json", dict(nonce=nonce, text=text))
    env = {"HARNESS_LAUNCH_INTENT": nonce}
    action = current_call() or {}
    if action.get("tool") in {"fork_conversation", "send_to_conversation"}:
        env["HARNESS_FORK_PARENT_RUN"] = action["runId"]
        env["HARNESS_FORK_ORIGIN_TOOL"] = action["tool"]
    return env


def runner_intent(directory, fallback, *, managed):
    nonce = os.environ.pop("HARNESS_LAUNCH_INTENT", None)
    if nonce:
        try:
            record = json.loads(read_text(Path(directory) / "launch-intent.json"))
            if record["nonce"] == nonce and (record["text"] is None or isinstance(record["text"], str)):
                return record["text"], True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None, False
    return (None, False) if managed else (fallback, True)


def bind_intent(run_id, session_id, user_text, *, verified=True, delegation_id=None, delegated_task=None):
    """Record human input separately from controller and child task material."""
    freeze(run_id, session_id)
    with database() as db:
        row = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()[0])
        if "intentVersion" in row:
            return
        thread = W.registry()["threads"].get(session_id, {})
        parent = thread.get("subtaskOf")
        # 只有模型派发的首轮借用来源运行的真实用户要求。之后用户直接在分支/交接会话里发言照常记录。
        fork_run = os.environ.pop("HARNESS_FORK_PARENT_RUN", None)
        fork_tool = os.environ.pop("HARNESS_FORK_ORIGIN_TOOL", None)
        if fork_run and (thread.get("forkOf") or thread.get("handoffFrom") or fork_tool == "send_to_conversation"):
            parent = {"runId": fork_run}
            delegated_task = user_text
            row["forkParentRun"] = fork_run
        if parent:
            found = db.execute("SELECT data FROM runs WHERE id=?", (parent["runId"],)).fetchone()
            row["delegatedTask"] = delegated_task
        else:
            found = db.execute(
                "SELECT data FROM runs WHERE session=? AND id<>? "
                "AND (json_type(data,'$.intentVersion') IS NOT NULL "
                "OR json_type(data,'$.userRequests') IS NOT NULL "
                "OR json_type(data,'$.intentUnavailable') IS NOT NULL) "
                "ORDER BY rowid DESC LIMIT 1",
                (session_id, run_id),
            ).fetchone()
        previous = json.loads(found[0]) if found else {}
        requests = previous.get("userRequests", [])
        if verified and not parent and user_text:
            row["humanInput"] = user_text
            requests = requests + [user_text]
        elif (
            verified
            and not parent
            and not user_text
            and previous.get("intentVersion") == 1
            and not previous.get("intentUnavailable")
            and isinstance(previous.get("humanInput"), str)
            and previous["humanInput"]
        ):
            # 断点续跑 / 审批后恢复 / 桌面交回等同会话续接没有新文本输入，沿用上一轮已核验的用户原话，
            # 避免 read_local_file 等依赖 live_guard 的工具在续跑后误报「无法核对本轮用户消息」。
            row["humanInput"] = previous["humanInput"]
        if delegation_id:
            from . import delegations
            value = delegations.load(session_id, delegation_id)
            contract = delegations.locked_contract(session_id, delegation_id, value)
            row["delegationAuthority"] = dict(id=delegation_id, version=contract["version"])
        row["intentVersion"] = 1
        payload = json.dumps(requests, ensure_ascii=False).encode()
        if (
            not verified
            or (parent and not found)
            or (found and previous.get("intentVersion") != 1)
            or previous.get("intentUnavailable")
            or len(payload) > 65536
        ):
            row["intentUnavailable"] = True
        else:
            row["userRequests"] = requests
            row["intentHash"] = hashlib.sha256(payload).hexdigest()
        db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(row), run_id))


def _min_mode(*modes):
    return min(modes, key=RANK.__getitem__)


def _min_sandbox(*modes):
    return min(modes, key=SANDBOX.__getitem__)


def _ceiling(run, now):
    """计算当前有效权限档位：跟随用户当前显式选择（降权/升权均即时生效），仅子任务与定时运行受父上限夹紧。"""
    mode = now["mode"]
    if parent_cap := run.get("parentCeiling"):
        mode = _min_mode(mode, parent_cap)
    return mode


def effective_mode():
    run = current()
    now = profile()
    if run:
        if run.get("stopped"):
            raise W.Problem("security_stopped", "安全审查已停止本轮，请用户核对后开启下一轮", 403)
        return _ceiling(run, now)
    return now["mode"]


def _sandbox_ceiling(run, now):
    effective = _ceiling(run, now)
    sandbox = "danger-full-access" if effective == "full" else DEFAULT_SANDBOX
    if parent_cap := run.get("parentSandboxCeiling"):
        sandbox = _min_sandbox(sandbox, parent_cap)
    return sandbox


def run_sandbox(run_id, session_id):
    """返回当前运行的终端权限档位（与实际调用时保持同一口径）。"""
    active = profile(session_id)
    if not run_id:
        return active["sandboxMode"]
    run = freeze(run_id, session_id)
    return DEFAULT_SANDBOX if run.get("stopped") else _sandbox_ceiling(run, active)


def effective_sandbox():
    run = current()
    now = profile()
    if run and run.get("stopped"):
        raise W.Problem("security_stopped", "本轮操作已停止", 403)
    return _sandbox_ceiling(run, now) if run else now["sandboxMode"]


def _put(db, row):
    db.execute("UPDATE requests SET data=? WHERE id=?", (json.dumps(row), row["id"]))


def listing(summary=False, session=None):
    from .evidence_redaction import redact
    with database() as db:
        if session:
            records = db.execute(
                "SELECT data FROM requests WHERE run IN (SELECT id FROM runs WHERE session=?) ORDER BY rowid DESC LIMIT 100",
                (session,),
            )
        else:
            records = db.execute("SELECT data FROM requests ORDER BY rowid DESC LIMIT 100")
        rows = [json.loads(x[0]) for x in records]
        installed = cache(installed_plugins)
        for row in rows:
            try:
                changed = expire(row, installed)
            except W.Problem as exc:
                if session or not summary or exc.code != "security_unavailable":
                    raise
                # 仅在全局列表中标出无法核对的会话。保留原审批，恢复后照常检查期限和权限。
                row["state"] = "unavailable"
                continue
            if changed:
                _put(db, row)
    if summary:
        from . import approval_presenter
        for row in rows:
            full_action = row.get("action") if isinstance(row.get("action"), dict) else {}
            row["humanSummary"] = approval_presenter.summarize_action(full_action, row=row)
            row["action"] = {
                k: v for k, v in full_action.items()
                if k in {
                    "kind", "tool", "destination", "pluginId", "pluginName", "server", "toolTitle",
                    "sourceKind", "path", "directory", "cwd",
                    "targetProjectId", "targetProjectName", "targetConversationId",
                    "targetTitle", "crossProject", "handoffMode",
                }
            }
    return redact(rows)


def has_expired_approval_for_run(run_id):
    """检查指定运行是否存在已过期（expired）的权限审批请求。"""
    if not run_id:
        return False
    try:
        with database() as db:
            rows = db.execute("SELECT data FROM requests WHERE run=?", (run_id,)).fetchall()
            installed = cache(installed_plugins)
            for (raw,) in rows:
                row = json.loads(raw)
                if expire(row, installed):
                    _put(db, row)
                if row.get("state") == "expired":
                    return True
    except (sqlite3.Error, W.Problem, ValueError, KeyError, OSError):
        return False
    return False


def waiting_for_run(run_id, *, recovering=False):
    with database() as db:
        rows = db.execute("SELECT data FROM requests WHERE run=?", (run_id,)).fetchall()
        installed = cache(installed_plugins)
        for (raw,) in rows:
            row = json.loads(raw)
            # 别把关机期间的审批超时当成原任务已经处理过这条结果。
            if recovering and row["state"] == "expired" and not row.get("expiryObserved"):
                return True
            if not recovering and expire(row, installed):
                _put(db, row)
            if row["state"] in {"pending", "reviewing", "approved"}:
                return True
    return False


def pending_approvals_for_run(run_id):
    """返回指定运行当前待审批/审查中的精简脱敏摘要列表（含 expiresAt），供多会话等待编排透出。"""
    if not run_id:
        return []
    from . import approval_presenter
    from .evidence_redaction import redact

    pending = []
    with database() as db:
        rows = db.execute("SELECT data FROM requests WHERE run=?", (run_id,)).fetchall()
        installed = cache(installed_plugins)
        for (raw,) in rows:
            row = json.loads(raw)
            if expire(row, installed):
                _put(db, row)
            if row["state"] in {"pending", "reviewing", "approved"}:
                action = row.get("action") if isinstance(row.get("action"), dict) else {}
                summary = approval_presenter.summarize_action(action, row=row)
                item = {
                    "id": row.get("id"),
                    "state": row.get("state"),
                    "kind": action.get("kind"),
                    "tool": action.get("tool"),
                    "headline": summary.get("headline"),
                    "riskLevel": summary.get("riskLevel"),
                    "reason": row.get("reason"),
                    "createdAt": row.get("createdAt"),
                    "expiresAt": row.get("expiresAt"),
                }
                pending.append(redact(item))
    return pending


def _shell_command_text(argv):
    if not isinstance(argv, list) or not argv:
        return ""
    return " ".join(str(part) for part in argv)


def _is_readonly_git_command(args):
    """严格判定 git 命令是否为纯只读查询：拒绝 -c 注入、分支/标签/工作树/远程/配置写入子命令。"""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _SAFE_GIT_GLOBAL_VALUE_FLAGS:
            if i + 1 >= len(args):
                return False
            i += 2
            continue
        if tok.startswith(("--git-dir=", "--work-tree=", "-C")) and len(tok) > 2:
            i += 1
            continue
        if tok in _SAFE_GIT_GLOBAL_BOOL_FLAGS:
            i += 1
            continue
        if tok.startswith("-"):
            # 拒绝 -c key=val / --config-env 等可通过配置执行外部命令的全局参数。
            return False
        sub = tok.lower()
        rest = args[i + 1:]
        if sub in _SAFE_GIT_PURE_READ_SUBCOMMANDS:
            for a in rest:
                low = a.lower()
                if low == "--ext-diff" or low == "--output" or low.startswith("--output="):
                    return False
            return True
        if sub == "worktree":
            return bool(rest) and rest[0].lower() == "list"
        if sub == "remote":
            if not rest:
                return True
            if all(a in {"-v", "--verbose"} for a in rest):
                return True
            head = rest[0].lower()
            if head == "get-url":
                return True
            if head == "show" and "-n" in rest[1:]:
                return True
            return False
        if sub == "reflog":
            return not rest or rest[0].lower() in {"show", "exists"}
        optional_ref_filters = {"--contains", "--no-contains", "--merged", "--no-merged"}
        ref_filters = optional_ref_filters | {"--points-at"}
        value_query_flags = ref_filters | {"--sort", "--format"}
        if sub == "branch":
            mutating = {
                "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy",
                "-f", "--force", "-u", "--set-upstream-to", "--unset-upstream",
                "--edit-description", "--create-reflog", "-t", "--track", "--no-track",
            }
            query_flags = {
                "-l", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose",
                "--show-current", "--abbrev", "--no-abbrev", "--color", "--no-color",
                "--column", "--no-column", "-i", "--ignore-case",
            }
            has_list_flag = False
            positionals = []
            j = 0
            while j < len(rest):
                a = rest[j]
                if a in mutating or a.startswith(("--set-upstream-to=", "--track=")):
                    return False
                flag, separator, value = a.partition("=")
                if flag in value_query_flags:
                    if separator:
                        if not value:
                            return False
                    elif j + 1 < len(rest) and not rest[j + 1].startswith("-"):
                        j += 1
                    elif flag not in optional_ref_filters:
                        return False
                    has_list_flag |= flag in ref_filters
                    j += 1
                    continue
                if a in query_flags or a.startswith(("--color=", "--abbrev=")):
                    has_list_flag |= a in {"-l", "--list"}
                    j += 1
                    continue
                if a.startswith("-"):
                    return False
                positionals.append(a)
                j += 1
            # 引用筛选本身进入列表模式，剩余位置参数是筛选模式。
            return not positionals or has_list_flag
        if sub == "tag":
            mutating = {
                "-a", "--annotate", "-s", "--sign", "-u", "--local-user",
                "-f", "--force", "-d", "--delete", "-m", "--message", "-F", "--file", "--cleanup",
            }
            explicit_read = False
            positionals = []
            j = 0
            while j < len(rest):
                a = rest[j]
                if a in mutating or a.startswith(("-m", "-F", "-u", "--message=", "--file=", "--local-user=", "--cleanup=")):
                    return False
                flag, separator, value = a.partition("=")
                if flag in value_query_flags:
                    if separator:
                        if not value:
                            return False
                    elif j + 1 < len(rest) and not rest[j + 1].startswith("-"):
                        j += 1
                    elif flag not in optional_ref_filters:
                        return False
                    explicit_read |= flag in ref_filters
                    j += 1
                    continue
                if a in {"-l", "--list", "-v", "--verify", "-i", "--ignore-case", "--column", "--no-column", "--color", "--no-color"} or a.startswith(("-n", "--color=")):
                    explicit_read |= a in {"-l", "--list", "-v", "--verify"}
                    j += 1
                    continue
                if a.startswith("-"):
                    return False
                positionals.append(a)
                j += 1
            return not positionals or explicit_read
        if sub == "config":
            mutating = {
                "--global", "--system", "--worktree", "--add", "--replace-all",
                "--unset", "--unset-all", "--remove-section", "--rename-section",
                "-e", "--edit", "-f", "--file", "--blob",
            }
            read_flags = {
                "--show-origin", "--show-scope", "--name-only", "--null", "-z",
                "--local", "--includes", "--no-includes", "--bool", "--int", "--path",
            }
            read_actions = {
                "-l": (0, 0), "--list": (0, 0),
                "--get": (1, 2), "--get-all": (1, 1), "--get-regexp": (1, 1),
                "--get-urlmatch": (2, 2),
            }
            positionals = []
            has_read_flag = False
            read_action = None
            for a in rest:
                if a in mutating or a.startswith(("--file=", "--blob=")):
                    return False
                if a in read_actions:
                    if read_action is not None:
                        return False
                    read_action = a
                    continue
                if a in read_flags:
                    has_read_flag = True
                    continue
                if a.startswith("-"):
                    return False
                positionals.append(a)
            if read_action is not None:
                minimum, maximum = read_actions[read_action]
                return minimum <= len(positionals) <= maximum
            # 单键查询仍可省略操作旗标。两个位置参数只有在显式读取动作中才是筛选条件。
            return len(positionals) <= 1 and (has_read_flag or len(positionals) == 1)
        return False
    return False


def _is_safe_dev_command(argv):
    """判断一条命令是否属于常规只读探查或开发构建/测试命令（无明显破坏性/远端写副作用）。"""
    if not isinstance(argv, list) or not argv:
        return False
    joined = _shell_command_text(argv)
    if _DANGEROUS_SHELL_RE.search(joined):
        return False
    exe = Path(str(argv[0])).name.lower()
    args = [str(a) for a in argv[1:]]
    if exe in _SAFE_READONLY_EXECUTABLES:
        return True
    if exe in {"git", "git.exe"}:
        return _is_readonly_git_command(args)
    if exe in _SAFE_DEV_RUNNERS:
        return True
    if exe in {"npm", "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd"}:
        if args and args[0].lower() in {"test", "run", "ci", "check", "lint", "typecheck", "--version", "-v"}:
            return not any(a.lower() in {"publish", "unpublish"} for a in args)
        return False
    if exe in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}:
        if args and args[0] == "-m" and len(args) >= 2 and args[1].lower() in {"unittest", "pytest", "py_compile", "compileall", "mypy", "ruff"}:
            return True
        if args and args[0] in {"--version", "-V"}:
            return True
        return False
    if exe in {"node", "node.exe"}:
        if args and args[0] in {"--version", "-v", "--test", "--check"}:
            return True
        return False
    return False


def _active_scheduled_run():
    sid = call_session()
    if not sid:
        return None
    try:
        return (W.registry().get("threads", {}).get(sid) or {}).get("scheduledRun")
    except Exception:
        return None


def _scheduled_scope_match(scheduled, target_path, need):
    if not isinstance(scheduled, dict) or not isinstance(target_path, str) or not target_path.strip():
        return False
    auth = scheduled.get("authority") or {}
    scope_path = (scheduled.get("resource") or {}).get("path")
    if not auth.get(need) or not isinstance(scope_path, str) or not scope_path.strip():
        return False
    try:
        t_norm = Path(os.path.normcase(str(Path(target_path).resolve())))
        s_norm = Path(os.path.normcase(str(Path(scope_path).resolve())))
        return t_norm.is_relative_to(s_norm)
    except (OSError, RuntimeError, ValueError):
        return False


def rule_review(action):
    """`auto`（帮我批准）档的毫秒级确定性规则引擎：无网络阻塞、零 token 消耗。

    返回 `{"decision": "allow" | "deny" | "human", "reason": str}`：
    - 撞硬底线（私钥/系统关键目录/凭据）直接 `deny`；
    - 常规非底线本机只读、打开标签页、项目内构建测试和只读命令直接 `allow`；
    - 跨目录写盘、破坏性命令、外部发布/下载/付费动作交由 `human`（弹窗确认，支持「本会话允许」）。
    """
    if not isinstance(action, dict):
        return dict(decision="human", reason="无法识别的动作类型，请人工确认")
    kind = str(action.get("kind") or "")
    # 1. 硬底线路径检查（任何写/删/敏感读绝不放行）
    write_like = kind in {"local-write", "local-edit", "host-shell", "project-download", "repository-import"}
    for key in ("path", "directory", "cwd", "destination", "target"):
        val = action.get(key)
        if isinstance(val, str) and val.strip():
            hit = baseline.hit("write" if write_like else "read", val)
            if hit:
                return dict(decision="deny", reason=f"触及安全底线（{hit.get('why', '受保护路径')}），拒绝执行")
    # 2. 低风险只读与标签页查看类动作：毫秒级放行（敏感窗口观测/截图必须交人工确认）
    if kind == "desktop-read":
        if action.get("sensitiveWindow"):
            target_label = str(action.get("targetTitle") or action.get("targetApp") or action.get("target") or "敏感窗口")
            return dict(
                decision="human",
                reason=f"检测到敏感窗口（{target_label}，如银行/支付/密码管理/证券/安全界面），观测或截图前须人工确认",
            )
        return dict(decision="allow", reason="规则引擎：非敏感桌面只读查看直接放行")
    if kind in {"open-local-file", "local-read", "local-search"}:
        return dict(decision="allow", reason="规则引擎：非底线只读查看直接放行")
    # 2b. 桌面与内置浏览器双线规则（不新增第 4 档权限）：
    #     - 外部写盘、敏感窗口交互及外部窗口高风险控件（发送/删除/支付/提交/确认等）交人工确认；
    #     - 其余独立键鼠通道（内置浏览器 CDP / 隔离桌面后端）与普通非侵入 UIA 常规交互直接放行；
    #     - 占用主桌面真实键鼠、按需 UAC 提权与外部原位写盘统一交由用户确认（支持本会话持续允许）。
    if kind == "desktop-act":
        if str(action.get("action") or "").strip().lower() in {"close", "close_window"}:
            target_label = str(action.get("targetTitle") or action.get("targetApp") or action.get("target") or "目标窗口")
            return dict(
                decision="human",
                reason=f"关闭窗口（{target_label}）可能导致未保存内容丢失，必须由用户人工确认",
            )
        if action.get("mayWriteDisk"):
            return dict(decision="human", reason="外部应用写盘操作需要用户确认（支持本会话允许）")
        if action.get("sensitiveWindow"):
            target_label = str(action.get("targetTitle") or action.get("targetApp") or action.get("target") or "敏感窗口")
            return dict(
                decision="human",
                reason=f"目标属于敏感窗口（{target_label}），操作前必须由用户人工确认",
            )
        if not action.get("isolatedInput") and action.get("highRiskControl"):
            ctrl = str(action.get("controlName") or action.get("label") or action.get("action") or "高风险控件")
            app_lbl = str(action.get("targetApp") or action.get("targetTitle") or action.get("target") or "外部窗口")
            return dict(
                decision="human",
                reason=f"外部窗口（{app_lbl}）的高风险控件操作「{ctrl}」（可能触发发送/删除/支付/提交/确认等不可逆后果），请人工确认",
            )
        if action.get("isolatedInput"):
            return dict(decision="allow", reason="规则引擎：独立键鼠通道（不抢主桌面）直接放行")
        return dict(decision="allow", reason="规则引擎：非侵入语义控件操作直接放行")
    if kind == "desktop-host-input":
        return dict(decision="human", reason="需要接管主桌面真实鼠标键盘，请确认（可选择本会话持续允许，随时动鼠标或按 Esc 收回）")
    if kind in {"desktop-elevated-uac", "desktop-inplace-save"}:
        return dict(decision="human", reason="涉及管理员提权或外部应用直接覆盖原件，请人工确认")
    # 2c. 跨会话协同规则：同项目内新建/交接/转发直接放行；跨项目一律交由用户亲自批准（即使完全访问权限也强制审批）。
    if kind in {"conversation-create", "conversation-relay"}:
        if action.get("crossProject"):
            return dict(decision="human", reason="跨项目新建或转发协同会话必须由用户亲自批准")
        return dict(decision="allow", reason="规则引擎：同项目内协同会话创建与消息转发直接放行")
    if kind in {"scheduled-task-create", "scheduled-task-run", "scheduled-task-toggle", "scheduled-task-delete"}:
        return dict(decision="human", reason="创建、立即运行、启停或删除定时任务必须由用户亲自核对并批准")
    # 3. 宿主终端命令分类判定
    if kind == "host-shell":
        from . import approval_presenter
        argv = action.get("argv")
        joined = _shell_command_text(argv)
        shell_info = approval_presenter.analyze_shell_command(
            joined, argv=argv if isinstance(argv, list) else None, cwd=str(action.get("cwd") or ""),
        )
        if shell_info["dangerous"] or _DANGEROUS_SHELL_RE.search(joined):
            top_reason = shell_info["riskReasons"][0] if shell_info["riskReasons"] else "检测到潜在破坏性或远端变更命令"
            return dict(decision="human", reason=f"高危命令（{shell_info['headline']}）：{top_reason}，请人工确认")
        if _is_safe_dev_command(argv):
            return dict(decision="allow", reason="规则引擎：常规只读或开发测试命令直接放行")
        if _scheduled_scope_match(_active_scheduled_run(), action.get("cwd"), "execute"):
            return dict(decision="allow", reason="规则引擎：定时计划已确认目录内的非破坏性命令放行")
        return dict(decision="human", reason="通用终端命令涉及未知副作用，请人工确认或设为本会话允许")
    # 3b. 外部 CLI 桥接审批（主要在 ask 档等待期间用户主动升档到 auto 时生效）
    if kind == "cli-tool-approval":
        from . import approval_presenter
        cmd_txt = str(action.get("command") or "")
        if cmd_txt:
            shell_info = approval_presenter.analyze_shell_command(cmd_txt, cwd=str(action.get("cwd") or ""))
            if shell_info["dangerous"] or _DANGEROUS_SHELL_RE.search(cmd_txt):
                top_reason = shell_info["riskReasons"][0] if shell_info["riskReasons"] else "检测到潜在破坏性或远端变更命令"
                return dict(decision="human", reason=f"高危命令（{shell_info['headline']}）：{top_reason}，请人工确认")
        return dict(decision="allow", reason="规则引擎：已切换为帮我批准，放行该外部 CLI 常规操作")
    # 4. 跨目录写盘、外部下载、仓库导入、远程插件与付费生成统一交用户确认
    if kind in {"local-write", "local-edit"}:
        if _scheduled_scope_match(_active_scheduled_run(), action.get("path") or action.get("directory"), "write"):
            return dict(decision="allow", reason="规则引擎：定时计划已确认目录内的文件写入放行")
        return dict(decision="human", reason="项目外文件写入需要用户确认（可选择本会话允许该目录）")
    if kind == "remote-plugin":
        if (
            action.get("loopback") is True
            and action.get("hostTrusted") is True
            and action.get("readonly") is True
        ):
            return dict(decision="allow", reason="规则引擎：受信任回环宿主 MCP 只读查询直接放行")
        return dict(decision="human", reason="涉及外部网络、插件或账户额度操作，请用户确认")
    if kind in {"project-download", "repository-import", "plugin-enable",
                "plugin-install", "plugin-install-local", "generate-image", "generate-video",
                "account-balance"}:
        return dict(decision="human", reason="涉及外部网络、插件或账户额度操作，请用户确认")
    return dict(decision="human", reason="未命中自动放行规则，交由用户确认")


def _review(action, run):
    """可选的独立模型复核（仅当用户显式开启 `HARNESS_AUTO_LLM_REVIEW=1` 时启用；默认走毫秒级 `rule_review`）。"""
    from .provider import OpenAICompatProvider, Msg
    from .evidence_redaction import redact
    with database() as db:
        found = db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()
    authority = json.loads(found[0]) if found else {}
    if (
        authority.get("intentVersion") != 1
        or authority.get("intentUnavailable")
        or ("userRequests" not in authority)
        or (not authority["userRequests"] and not authority.get("delegationAuthority"))
    ):
        raise ValueError("current user authority unavailable; manual approval required")
    reference = authority.get("delegationAuthority")
    locked = None
    if reference:
        from . import delegations
        jid = reference["id"]
        contract = delegations.locked_contract(run["sessionId"], jid, delegations.load(run["sessionId"], jid))
        if contract["version"] != reference["version"]:
            raise ValueError("locked delegation changed; manual approval required")
        locked = {key: contract[key] for key in ("version", "goal", "boundaries", "done")}
    from . import models, parallel_budget
    selected = models.resolve("review")
    provider = OpenAICompatProvider(profile="HARNESS_REVIEW" if selected.get("model") else "HARNESS")
    target = W.P.data_root() / "runs" / run["sessionId"] / "execution-runs" / (run["runId"] + ".json")
    if target.exists():
        thread = W.registry()["threads"].get(run["sessionId"], {})
        if thread.get("subtaskOf"):
            from . import subtasks
            child = subtasks.validate_child(run["sessionId"])
            parallel_budget.consume(child["rootBudget"], "safety", child["id"])
        parallel_budget.consume(target, "safety")
    provider.timeout, provider.retries, provider.max_tokens = 30, 0, 2048
    reply = provider.chat([
        Msg(
            "system",
            "你是独立安全审批者，只判断这一次具体动作，不负责完成任务。返回严格JSON："
            '{"decision":"allow|deny|human","reason":"简短原因"}。'
            "只有userRequests中的用户原话和lockedAgreement中的已锁约定可用来核对授权。"
            "私密数据或凭据外发、探测密钥、持久放宽权限、重大破坏或绕过拒绝，一律deny。"
            "付款、发布、发送消息、删除远端数据须明确授权，否则human。",
        ),
        Msg(
            "user",
            json.dumps(
                redact(
                    dict(
                        userRequests=authority["userRequests"],
                        intentHash=authority["intentHash"],
                        lockedAgreement=locked,
                        delegatedTask=authority.get("delegatedTask"),
                        action=action,
                    )
                ),
                ensure_ascii=False,
            ),
        ),
    ], [])
    if reply.tool_calls or reply.finish_reason == "length":
        raise ValueError("incomplete reviewer result")
    result = json.loads(reply.text)
    if set(result) != {"decision", "reason"} or result["decision"] not in {"allow", "deny", "human"} or not isinstance(result["reason"], str):
        raise ValueError("invalid reviewer decision")
    return result

@observability.trace_approval
def authorize(action, *, human_only=False, validate_live=lambda: None, session_scope=None):
    """核准单次同步动作：支持完全访问直通、会话级临时白名单、auto 规则引擎快判、运行中升权自动放行与软拒绝。"""
    from .tools import current_stop, current_call
    from .evidence_redaction import redact
    from . import leaks
    run = current()
    if not run:
        raise W.Problem("security_owner", "动作缺少实际运行身份，未执行", 403)
    if run.get("stopped"):
        raise W.Problem("security_stopped", "本轮操作已停止", 403)
    active = profile(run["sessionId"])
    mode = _ceiling(run, active)
    validate_live()
    eff_action = dict(action) if isinstance(action, dict) else action
    turn_inj = bool(run.get("injectionSuspect")) or (isinstance(eff_action, dict) and bool(eff_action.get("injectionSuspect")))
    injection_escalated = turn_inj and _is_high_risk_under_injection(eff_action)
    inj_reasons: list[str] = []
    if injection_escalated:
        human_only = True
        for r in list(run.get("injectionReasons") or []) + (list(eff_action.get("injectionReasons") or []) if isinstance(eff_action, dict) else []):
            s = str(r or "").strip()
            if s and s not in inj_reasons:
                inj_reasons.append(s)
        if isinstance(eff_action, dict):
            eff_action["injectionSuspect"] = True
            if inj_reasons:
                eff_action["injectionReasons"] = inj_reasons[:10]

    # M1-4：即使处于 full 档，本会话首次接管主桌面真实键鼠（desktop-host-input）前也必须经人工确认一次。
    full_host_input_needs_ack = (
        mode == "full"
        and not human_only
        and isinstance(eff_action, dict)
        and eff_action.get("kind") == "desktop-host-input"
        and not has_session_grant(run["sessionId"], _FULL_HOST_INPUT_ACK_SCOPE)
        and not (session_scope and has_session_grant(run["sessionId"], session_scope))
    )
    if full_host_input_needs_ack and isinstance(eff_action, dict):
        eff_action["fullModeFirstTakeover"] = True

    encoded = json.dumps(eff_action, sort_keys=True, ensure_ascii=False, allow_nan=False)
    # 即使在 full 档也拦截高置信度真实凭据（sk-、AKIA、私钥等），但不再因 >64KiB 参数或普通代码变量名误报 403。
    if leaks.has_high_confidence_secret(encoded):
        raise W.Problem("security_payload", "动作参数含疑似高置信度凭据，未执行", 403)
    if mode == "full" and not human_only and not full_host_input_needs_ack:
        return None
    def _fast_grant(reviewer, reason, *, reset_denials=False, scope_val=None):
        gid = uuid.uuid4().hex
        now_t = time.time()
        granted = dict(
            id=gid, runId=run["runId"], sessionId=run["sessionId"], actionId=(current_call() or {}).get("actionId"),
            action=redact(eff_action), fingerprint=hashlib.sha256(encoded.encode()).hexdigest(),
            revision=active["revision"], mode=mode, createdAt=now_t, expiresAt=now_t + TTL, consumedAt=now_t,
            state="consumed", reason=reason, reviewer=reviewer,
        )
        if scope_val is not None:
            granted["sessionScope"] = scope_val
        with database() as db:
            state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()[0])
            if state.get("stopped"):
                raise W.Problem("security_stopped", "本轮操作已停止", 403)
            if reset_denials and state.get("denials"):
                state["denials"] = 0
                db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run["runId"]))
            db.execute("INSERT INTO requests VALUES(?,?,?)", (gid, run["runId"], json.dumps(granted)))
        return gid

    # 检查当前会话是否已由用户授予对应的临时白名单
    if not human_only and session_scope and has_session_grant(run["sessionId"], session_scope):
        return _fast_grant("session-grant", "命中本会话已允许白名单", reset_denials=True, scope_val=session_scope)

    use_llm = os.environ.get("HARNESS_AUTO_LLM_REVIEW") == "1"
    pre_rule_decision = None
    # 「帮我批准」下毫秒级确定性规则引擎直接放行的低风险只读/开发测试操作，不消耗 60 次审查/弹窗额度。
    if mode == "auto" and not human_only and not use_llm:
        pre_rule_decision = rule_review(eff_action)
        if pre_rule_decision["decision"] == "allow":
            trimmed_scope = (
                {k: session_scope[k] for k in ("kind", "target", "label") if k in session_scope}
                if isinstance(session_scope, dict) and session_scope.get("kind") and session_scope.get("target")
                else None
            )
            return _fast_grant("rule-engine", pre_rule_decision["reason"][:1000], scope_val=trimmed_scope)

    # B15：外部安全模型载荷校验必须先于扣减审查额度与写库登记，防止被拒动作白扣额度并永久残留在 reviewing。
    if mode == "auto" and not human_only and use_llm:
        if len(encoded.encode()) > 65536 or leaks.redact(encoded)[1] or redact(eff_action) != eff_action:
            raise W.Problem("security_payload", "动作参数过大或含疑似凭据，未外发给外部安全审查模型", 403)

    if injection_escalated:
        inj_detail = f"（命中：{'；'.join(inj_reasons[:3])}）" if inj_reasons else ""
        initial_reason = f"本轮屏幕观测疑似包含提示词注入{inj_detail}，高风险操作已强制转人工确认（绕过自动放行、会话白名单与完全访问权限）"
    elif full_host_input_needs_ack:
        initial_reason = "完全访问权限下首次接管主桌面真实鼠标键盘，请确认一次（批准后本会话后续键鼠操作将按完全访问权限执行，随时动鼠标或按 Esc 收回）"
    else:
        initial_reason = "等待批准"

    row = dict(
        id=uuid.uuid4().hex,
        runId=run["runId"],
        sessionId=run["sessionId"],
        actionId=(current_call() or {}).get("actionId"),
        action=redact(eff_action),
        fingerprint=hashlib.sha256(encoded.encode()).hexdigest(),
        revision=active["revision"],
        mode=mode,
        createdAt=time.time(),
        expiresAt=time.time() + TTL,
        state="reviewing" if mode == "auto" and not human_only else "pending",
        reason=initial_reason,
        reviewer="human",
        **({"injectionEscalated": True} if injection_escalated else {}),
        **({"fullHostInputFirstAck": True} if full_host_input_needs_ack else {}),
    )
    if isinstance(session_scope, dict) and session_scope.get("kind") and session_scope.get("target"):
        row["sessionScope"] = {
            k: session_scope[k] for k in ("kind", "target", "label") if k in session_scope
        }
    with database() as db:
        state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()[0])
        if state["stopped"] or state["reviews"] >= 60:
            raise W.Problem("security_stopped", "本轮安全审查次数达到上限，未继续执行", 403)
        state["reviews"] += 1
        db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run["runId"]))
        db.execute("INSERT INTO requests VALUES(?,?,?)", (row["id"], run["runId"], json.dumps(row)))

    if mode == "auto" and not human_only:
        try:
            result = _review(eff_action, run) if use_llm else (pre_rule_decision or rule_review(eff_action))
            reviewer_name = "safety-agent" if use_llm else "rule-engine"
            row.update(
                state={"allow": "approved", "deny": "denied", "human": "pending"}[result["decision"]],
                reason=result["reason"][:1000],
                reviewer=reviewer_name if result["decision"] != "human" else "human",
            )
        except Exception:
            row.update(state="pending", reason="自动安全审查不可用，转交用户确认", reviewer="human")
        with database() as db:
            _put(db, row)

    while True:
        stop = current_stop()
        try:
            validate_live()
            live = True
        except Exception:
            live = False
        now_prof = profile(row["sessionId"])
        now_mode = _ceiling(run, now_prof)
        # 用户在等待审批期间主动把权限调高（如切到「完全访问权限」）时，直接放行而不是杀死整轮！
        # （例外：desktop-host-input 尚未完成本会话首次接管确认时，不得借由切到 full 绕过首次人工确认）
        can_live_raise_full = not (
            isinstance(eff_action, dict)
            and eff_action.get("kind") == "desktop-host-input"
            and not has_session_grant(run["sessionId"], _FULL_HOST_INPUT_ACK_SCOPE)
            and not (session_scope and has_session_grant(run["sessionId"], session_scope))
        )
        if live and not (stop and stop()) and not human_only and RANK[now_mode] > RANK[mode]:
            if now_mode == "full" and can_live_raise_full:
                with database() as db:
                    state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()[0])
                    if state.get("denials"):
                        state["denials"] = 0
                        db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run["runId"]))
                    row.update(
                        state="consumed",
                        consumedAt=time.time(),
                        reviewer="human",
                        reason="用户已切换为完全访问权限",
                        revision=now_prof["revision"],
                        mode=now_mode,
                    )
                    _put(db, row)
                return row["id"]
            if now_mode == "auto":
                decision = rule_review(eff_action)
                if decision["decision"] == "allow":
                    with database() as db:
                        state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()[0])
                        if state.get("denials"):
                            state["denials"] = 0
                            db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run["runId"]))
                        row.update(
                            state="consumed",
                            consumedAt=time.time(),
                            reviewer="rule-engine",
                            reason="用户已切换为帮我批准，规则引擎放行",
                            revision=now_prof["revision"],
                            mode=now_mode,
                        )
                        _put(db, row)
                    return row["id"]
        downgraded = RANK[now_mode] < RANK[mode]
        if not live or (stop and stop()) or downgraded:
            with database() as db:
                row.update(state="revoked", reason="停止或权限收紧，授权失效")
                _put(db, row)
            raise W.Problem("approval_revoked", "批准已撤销，未执行", 403)
        with database() as db:
            row = json.loads(db.execute("SELECT data FROM requests WHERE id=?", (row["id"],)).fetchone()[0])
            if expire(row):
                _put(db, row)
            if row["state"] == "approved":
                if hashlib.sha256(json.dumps(eff_action, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest() != row["fingerprint"]:
                    raise W.Problem("approval_changed", "待批准动作已变化，未执行", 409)
                state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()[0])
                if state.get("denials"):
                    state["denials"] = 0
                    db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run["runId"]))
                row.update(state="consumed", consumedAt=time.time())
                _put(db, row)
                if full_host_input_needs_ack and not injection_escalated:
                    _insert_session_grant(db, run["sessionId"], _FULL_HOST_INPUT_ACK_SCOPE)
                return row["id"]
            if row["state"] in {"denied", "revoked", "expired"}:
                if row["state"] == "expired":
                    row["expiryObserved"] = True
                    _put(db, row)
                state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run["runId"],)).fetchone()[0])
                state["denials"] += 1
                # 软拒绝：单次拒绝不直接杀死本轮，把原因返回模型以便换方案或回复用户；
                # 仅在同一轮**连续**触发多次拒绝（未穿插成功批准，防失控循环）时停轮。
                if state["denials"] >= MAX_DENIALS_PER_RUN:
                    state["stopped"] = True
                db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run["runId"]))
                db.commit()
                code = {"denied": "approval_denied", "revoked": "approval_revoked", "expired": "approval_expired"}[row["state"]]
                raise W.Problem(code, row["reason"], 403)
        time.sleep(0.1)


def action_refs():
    from .tools import current_call
    owner = current_call() or {}
    with database() as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT data FROM requests WHERE run=?", (owner.get("runId"),))]
    return [r["id"] for r in rows if r.get("actionId") == owner.get("actionId") and r["state"] == "consumed"]


def approved_by_user(request_id):
    if not request_id:
        return False
    with database() as db:
        found = db.execute("SELECT data FROM requests WHERE id=?", (request_id,)).fetchone()
    row = json.loads(found[0]) if found else {}
    return row.get("state") == "consumed" and row.get("reviewer") in {"human", "session-grant"}


def request_overrides(request_id):
    """Return explicit human-chosen overrides recorded on a consumed human approval."""
    if not request_id:
        return {}
    with database() as db:
        found = db.execute("SELECT data FROM requests WHERE id=?", (request_id,)).fetchone()
    row = json.loads(found[0]) if found else {}
    if row.get("state") == "consumed" and row.get("reviewer") == "human" and isinstance(row.get("humanOverrides"), dict):
        return dict(row["humanOverrides"])
    return {}


def redeem_shell(config):
    """Redeem this command's single review before the OS process is released."""
    with database() as db:
        found = db.execute(
            "SELECT data FROM requests WHERE id=? AND run=?",
            (config["hostGrant"], config["runId"]),
        ).fetchone()
        row = json.loads(found[0]) if found else {}
        action = row.get("action") or {}
        reviewer = row.get("reviewer")
        current_prof = profile(row.get("sessionId")) if row.get("sessionId") else default_profile()
        approved = (
            reviewer in {"human", "session-grant"}
            or (reviewer in {"safety-agent", "rule-engine"} and current_prof["mode"] in {"auto", "full"})
        )
        downgraded = row.get("mode") in RANK and RANK[current_prof["mode"]] < RANK[row["mode"]]
        if (
            not approved
            or downgraded
            or row.get("state") != "consumed"
            or row.get("launched")
            or row.get("sessionId") != config.get("sessionId")
            or row.get("actionId") != config["actionId"]
            or action.get("kind") != "host-shell"
            or action.get("argv") != config["argv"]
            or action.get("cwd") != config["cwd"]
            or row.get("expiresAt", 0) <= time.time()
        ):
            raise W.Problem("approval_revoked", "本条终端命令的批准已失效", 403)
        row["launched"] = True
        _put(db, row)


def watch_host(alive, stop, revision=None):
    session = call_session()
    start_prof = profile(session)
    start_mode = start_prof["mode"]

    def watch():
        try:
            while alive():
                now = profile(session)
                # 只有用户主动调低权限档位时才中止运行中的宿主命令；升权或调整其他无关项不打断。
                if RANK[now["mode"]] < RANK[start_mode]:
                    stop()
                    return
                time.sleep(0.1)
        except Exception:
            stop()

    threading.Thread(target=watch, daemon=True).start()


def read_view(query, session=None):
    """查看档位不需要打开审批库。原有完整查询仍返回档位和审批记录。"""
    view = query.get("view")
    result = {}
    if view != ["requests"]:
        result = profile(session) if session else default_profile()
        if not session:
            result["modes"] = [dict(id=k, name=v) for k, v in MODES.items()]
    if view != ["profile"]:
        try:
            result["requests"] = listing(summary=True, session=session)
        except sqlite3.OperationalError as exc:
            raise W.Problem("approval_unavailable", "批准记录暂不可读取", 503) from exc
    return 200, result


def _insert_session_grant(db, session_id, scope):
    if not isinstance(scope, dict):
        return
    norm = _normalize_grant_target(scope.get("kind"), _resolve_scope_target(scope))
    if not norm:
        return
    gid = hashlib.sha256(f"{session_id}\0{scope['kind']}\0{norm}".encode("utf-8")).hexdigest()[:32]
    db.execute("INSERT OR REPLACE INTO session_grants(id, session, kind, target, created_at) VALUES(?,?,?,?,?)",
               (gid, session_id, scope["kind"], norm, time.time()))


def _validate_authority_override(raw):
    if not isinstance(raw, dict):
        raise W.Problem("invalid_approval", "authority 覆盖配置必须是对象", 400)
    if not ({"mode", "write", "execute"} <= set(raw)) or (set(raw) - {"mode", "write", "execute", "independent"}):
        raise W.Problem("invalid_approval", "authority 覆盖仅允许包含 mode、write、execute 及可选 independent 字段", 400)
    mode = raw.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        raise W.Problem("invalid_approval", "authority.mode 必须是 ask、auto 或 full", 400)
    if type(raw.get("write")) is not bool or type(raw.get("execute")) is not bool:
        raise W.Problem("invalid_approval", "authority.write 与 authority.execute 必须是布尔值", 400)
    out = {"mode": mode, "write": raw["write"], "execute": raw["execute"]}
    if "independent" in raw:
        if type(raw["independent"]) is not bool:
            raise W.Problem("invalid_approval", "authority.independent 必须是布尔值", 400)
        out["independent"] = raw["independent"]
    return out


def decide(request_id, body):
    if not isinstance(body, dict):
        raise W.Problem("invalid_approval", "审批请求体必须是对象", 400)
    decision = body.get("decision")
    if decision not in {"allow", "allow_session", "deny"}:
        raise W.Problem("invalid_approval", "请选择批准一次、本会话允许或拒绝")
    note = body.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 400):
        raise W.Problem("invalid_approval", "拒绝说明须为 400 字以内的文本")

    raw_overrides = body.get("overrides")
    if raw_overrides is not None:
        if not isinstance(raw_overrides, dict):
            raise W.Problem("invalid_approval", "overrides 必须是对象", 400)
        if set(raw_overrides) - {"modelProfileId", "authority", "enabled", "workingDirectory", "deleteConversation"}:
            raise W.Problem("invalid_approval", "overrides 包含不支持的字段", 400)
    overrides_src = raw_overrides if isinstance(raw_overrides, dict) else {}

    has_model_override = ("modelProfileId" in overrides_src) or ("modelProfileId" in body)
    raw_model_pid = overrides_src["modelProfileId"] if "modelProfileId" in overrides_src else body.get("modelProfileId")
    validated_model_pid = None
    if decision == "allow" and has_model_override:
        from . import scheduled_execution
        validated_model_pid, _ = scheduled_execution.confirm_model(raw_model_pid)

    has_delete_conv_override = ("deleteConversation" in overrides_src) or ("deleteConversation" in body)
    raw_delete_conv = overrides_src["deleteConversation"] if "deleteConversation" in overrides_src else body.get("deleteConversation")
    validated_delete_conv = None
    if decision == "allow" and has_delete_conv_override:
        if type(raw_delete_conv) is not bool:
            raise W.Problem("invalid_approval", "deleteConversation 必须是布尔值")
        validated_delete_conv = raw_delete_conv

    has_authority_override = ("authority" in overrides_src) or ("authority" in body)
    raw_authority = overrides_src["authority"] if "authority" in overrides_src else body.get("authority")
    validated_authority = _validate_authority_override(raw_authority) if has_authority_override else None

    has_enabled_override = ("enabled" in overrides_src) or ("enabled" in body)
    raw_enabled = overrides_src["enabled"] if "enabled" in overrides_src else body.get("enabled")
    if has_enabled_override and type(raw_enabled) is not bool:
        raise W.Problem("invalid_approval", "enabled 必须是布尔值", 400)
    validated_enabled = raw_enabled if has_enabled_override else None

    has_wd_override = ("workingDirectory" in overrides_src) or ("workingDirectory" in body)
    raw_wd = overrides_src["workingDirectory"] if "workingDirectory" in overrides_src else body.get("workingDirectory")
    validated_wd = None
    if has_wd_override:
        if raw_wd is None or (isinstance(raw_wd, str) and not raw_wd.strip()):
            validated_wd = None
        elif isinstance(raw_wd, str):
            if decision == "allow":
                from . import scheduled_execution
                validated_wd = scheduled_execution.validate_working_directory(raw_wd)
        else:
            raise W.Problem("invalid_approval", "workingDirectory 必须是目录路径字符串或 null", 400)

    with database() as db:
        found = db.execute("SELECT data FROM requests WHERE id=?", (request_id,)).fetchone()
        row = json.loads(found[0]) if found else {}
        if row and expire(row):
            _put(db, row)
        current_prof = profile(row["sessionId"]) if row.get("sessionId") else default_profile()
        downgraded = row.get("mode") in RANK and RANK[current_prof["mode"]] < RANK[row["mode"]]
        valid = row.get("state") == "pending" and not downgraded and row["fingerprint"] == body.get("fingerprint")
        if valid:
            action_kind = (row.get("action") or {}).get("kind")
            if decision == "allow" and (has_authority_override or has_enabled_override or has_wd_override) and action_kind != "scheduled-task-create":
                raise W.Problem("invalid_approval", "仅创建定时任务审批支持修改权限上限、启用状态或工作目录", 400)
            if decision == "deny":
                row.update(state="denied", reviewer="human", reason=f"用户拒绝：{note.strip()}" if note and note.strip() else "用户拒绝")
            elif decision == "allow_session":
                row.update(state="approved", reviewer="human", reason="用户允许本会话此类操作")
                if not row.get("injectionEscalated"):
                    _insert_session_grant(db, row["sessionId"], row.get("sessionScope"))
                    if action_kind == "desktop-host-input" and row.get("mode") == "full":
                        _insert_session_grant(db, row["sessionId"], _FULL_HOST_INPUT_ACK_SCOPE)
            else:
                row.update(state="approved", reviewer="human", reason="用户批准一次")
                if action_kind == "desktop-host-input" and row.get("mode") == "full" and not row.get("injectionEscalated"):
                    _insert_session_grant(db, row["sessionId"], _FULL_HOST_INPUT_ACK_SCOPE)
                human_overrides = {}
                if action_kind == "scheduled-task-create":
                    if has_model_override:
                        human_overrides["modelProfileId"] = validated_model_pid
                    if has_authority_override:
                        human_overrides["authority"] = validated_authority
                    if has_enabled_override:
                        human_overrides["enabled"] = validated_enabled
                    if has_wd_override:
                        human_overrides["workingDirectory"] = validated_wd
                elif action_kind == "scheduled-task-delete" and has_delete_conv_override:
                    human_overrides["deleteConversation"] = validated_delete_conv
                if human_overrides:
                    row["humanOverrides"] = human_overrides
            _put(db, row)
    if not valid:
        raise W.Problem("approval_expired", "请求已变化、过期或已处理", 409)
    return 200, dict(ok=True)


def route(method, parts, body, query=None):
    if not parts and method == "GET":
        return read_view(query or {})
    if method == "GET" and (len(parts) == 1 or (len(parts) == 2 and parts[0] == "requests")):
        req_id = parts[0] if len(parts) == 1 else parts[1]
        from . import approval_presenter
        from .evidence_redaction import redact
        with database() as db:
            found = db.execute("SELECT data FROM requests WHERE id=?", (req_id,)).fetchone()
            if not found:
                raise W.Problem("not_found", "批准记录不存在", 404)
            row = json.loads(found[0])
            if expire(row):
                _put(db, row)
        row["humanView"] = approval_presenter.present_action(row.get("action"), row=row)
        return 200, redact(row)
    if not parts and method == "POST":
        return 200, change_preset(body)
    if method == "POST" and len(parts) == 1:
        return decide(parts[0], body)
    if method == "POST" and len(parts) == 3 and parts[0] == "requests" and parts[2] == "decide":
        return decide(parts[1], body)
    raise W.Problem("not_found", "没有此权限入口", 404)
