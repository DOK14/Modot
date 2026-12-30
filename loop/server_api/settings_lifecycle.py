"""Health, diagnostics, onboarding, settings, policy, models, watchtower, parent watchdog & lifecycle shutdown."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time

from loop import runtime as RT


ONBOARDING_STARTER_TASKS: tuple[dict[str, str], ...] = (
    {
        "id": "workspace_tour",
        "titleZh": "认识当前工作环境",
        "titleEn": "Inspect your workspace",
        "summaryZh": "检查目录结构、可用工具与关键文件，3 分钟快速上手。",
        "summaryEn": "Inspect directory layout, available tools, and key files in minutes.",
        "promptZh": "请帮我快速概览当前工作目录的结构、常用开发工具以及可以立刻开始的下一步建议。",
        "promptEn": "Please give me a concise overview of the current working directory, available tools, and recommended next steps.",
    },
    {
        "id": "repo_health",
        "titleZh": "体检项目改动与风险",
        "titleEn": "Review recent changes & risks",
        "summaryZh": "梳理近期代码状态、待办事项与潜在隐患并列出清单。",
        "summaryEn": "Summarize recent changes, open risks, and a prioritized checklist.",
        "promptZh": "请检查当前目录（若是 Git 仓库则查看最近状态与改动），总结核心模块职责并列出优先级最高的 3 条改进建议。",
        "promptEn": "Inspect the current folder (and git status/recent diffs if it is a git repo), summarize the core modules, and list the top 3 improvements.",
    },
    {
        "id": "quick_script",
        "titleZh": "写一个可验证的小工具",
        "titleEn": "Build & verify a quick utility",
        "summaryZh": "生成一个自包含脚本并附上运行与自测命令。",
        "summaryEn": "Create a self-contained helper script with a verification command.",
        "promptZh": "请用 Python 写一个轻量的本地目录统计小脚本（按文件类型统计数量与体积），并运行一次验证结果。",
        "promptEn": "Write a lightweight Python utility script that summarizes file counts and sizes by extension in the working directory, then run it to verify.",
    },
)


def onboarding_file(sv) -> Path:
    return sv.P.data_root() / "onboarding.json"


def read_onboarding_record(sv) -> dict:
    raw = sv._read_json(sv._onboarding_file(), {})
    return raw if isinstance(raw, dict) else {}


def build_onboarding_status(sv, *, refresh: bool = False) -> dict:
    record = sv._read_onboarding_record()
    conversation_count = 0
    try:
        from loop import workbench as _WB
        reg = _WB.registry()
        threads = reg.get("threads") if isinstance(reg, dict) else {}
        if isinstance(threads, dict):
            conversation_count = sum(
                1
                for row in threads.values()
                if isinstance(row, dict) and not row.get("subtaskOf")
            )
    except Exception:
        conversation_count = 0

    raw_engines: list[dict] = []
    try:
        from loop import cli_engines as _CE
        summary = _CE.list_all_engines_summary(include_quota=False, force=bool(refresh))
        if isinstance(summary, dict) and isinstance(summary.get("engines"), list):
            raw_engines = [row for row in summary["engines"] if isinstance(row, dict)]
    except Exception:
        raw_engines = []

    normalized_engines: list[dict] = []
    for row in raw_engines:
        installed = bool(row.get("installed"))
        auth = row.get("authStatus") if isinstance(row.get("authStatus"), dict) else None
        authenticated = bool(auth["authenticated"]) if auth and "authenticated" in auth else None
        if installed and authenticated is True:
            eng_status = "ready"
        elif installed and authenticated is False:
            eng_status = "needs_login"
        elif installed:
            eng_status = "installed"
        else:
            eng_status = "not_installed"
        models_out = []
        for m in (row.get("models") or [])[:12]:
            if isinstance(m, dict) and m.get("id"):
                models_out.append({
                    "id": str(m.get("id") or ""),
                    "label": str(m.get("label") or m.get("id") or ""),
                })
        normalized_engines.append({
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or row.get("id") or ""),
            "vendor": str(row.get("vendor") or ""),
            "shortBadge": str(row.get("shortBadge") or ""),
            "tier": int(row.get("tier") or 3),
            "installed": installed,
            "enabled": bool(row.get("enabled", True)),
            "authenticated": authenticated,
            "authDetail": str((auth or {}).get("detail") or "") if auth else "",
            "status": eng_status,
            "version": str(row.get("version") or ""),
            "defaultModel": str(row.get("defaultModel") or ""),
            "defaultEffort": str(row.get("defaultEffort") or ""),
            "installHint": str(row.get("installHint") or ""),
            "docsUrl": str(row.get("docsUrl") or ""),
            "models": models_out,
        })

    _status_rank = {"ready": 0, "needs_login": 1, "installed": 2, "not_installed": 3}
    normalized_engines.sort(key=lambda item: (_status_rank.get(item["status"], 9), item["tier"], item["id"]))

    perm_mode = "ask"
    perm_rev = 1
    try:
        from loop import permissions as _PERM
        prof = _PERM.default_profile()
        perm_mode = str(prof.get("mode") or "ask")
        perm_rev = int(prof.get("revision") or 1)
    except Exception:
        pass

    has_api_model = False
    main_api_model = ""
    try:
        from loop import models as _MD
        mpub = _MD.public()
        eff_main = (mpub.get("effective") or {}).get("main") or {}
        main_api_model = str(eff_main.get("model") or "")
        has_api_model = bool(main_api_model and eff_main.get("source") != "none")
    except Exception:
        pass

    saved_engine = record.get("selectedEngine")
    if saved_engine:
        default_engine = saved_engine
    else:
        first_ready = next((e for e in normalized_engines if e["status"] == "ready"), None)
        first_installed = next((e for e in normalized_engines if e["installed"]), None)
        if first_ready:
            default_engine = {
                "kind": "cli",
                "engine": first_ready["id"],
                "model": first_ready["defaultModel"],
                "effort": first_ready["defaultEffort"],
            }
        elif has_api_model:
            default_engine = {"kind": "api", "engine": "modot", "model": main_api_model}
        elif first_installed:
            default_engine = {
                "kind": "cli",
                "engine": first_installed["id"],
                "model": first_installed["defaultModel"],
                "effort": first_installed["defaultEffort"],
            }
        else:
            default_engine = {"kind": "api", "engine": "modot", "model": main_api_model}

    completed = record.get("completed") is True
    skipped = record.get("skipped") is True
    should_show = (not completed) and (not skipped) and (conversation_count == 0)

    return {
        "ok": True,
        "shouldShow": should_show,
        "completed": completed,
        "skipped": skipped,
        "completedAt": record.get("completedAt"),
        "selectedEngine": saved_engine,
        "selectedPermissionMode": record.get("selectedPermissionMode"),
        "conversationCount": conversation_count,
        "defaultEngine": default_engine,
        "permissionMode": perm_mode,
        "permissionRevision": perm_rev,
        "hasApiModel": has_api_model,
        "mainApiModel": main_api_model,
        "engines": normalized_engines,
        "installedCount": sum(1 for e in normalized_engines if e["installed"]),
        "readyCount": sum(1 for e in normalized_engines if e["status"] == "ready"),
        "needsLoginCount": sum(1 for e in normalized_engines if e["status"] == "needs_login"),
        "starterTasks": list(getattr(sv, "ONBOARDING_STARTER_TASKS", ONBOARDING_STARTER_TASKS)),
    }


def normalize_onboarding_engine(raw: object) -> dict | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        val = raw.strip().lower()
        if not val:
            return None
        if val in ("api", "modot"):
            return {"kind": "api", "engine": "modot"}
        return {"kind": "cli", "engine": val}
    if isinstance(raw, dict):
        kind = str(raw.get("kind") or "").strip().lower()
        engine = str(raw.get("engine") or "").strip().lower()
        if kind not in ("cli", "api"):
            kind = "api" if engine in ("", "api", "modot") else "cli"
        out: dict[str, str] = {"kind": kind, "engine": engine or ("modot" if kind == "api" else "")}
        if isinstance(raw.get("model"), str) and raw["model"].strip():
            out["model"] = raw["model"].strip()
        if isinstance(raw.get("effort"), str) and raw["effort"].strip():
            out["effort"] = raw["effort"].strip()
        return out if out["engine"] else None
    return None


def save_onboarding_complete(sv, body: dict) -> tuple[int, dict]:
    if not isinstance(body, dict):
        return 400, {"ok": False, "code": "invalid_request", "errorCode": "invalid_request", "error": "请求体必须是 JSON 对象"}

    skipped = body.get("skipped") is True
    completed = body.get("completed") is True if "completed" in body else (not skipped)
    selected_engine = sv._normalize_onboarding_engine(body.get("selectedEngine"))

    raw_perm = body.get("selectedPermissionMode")
    selected_perm: str | None = None
    if raw_perm is not None and raw_perm != "":
        perm_str = str(raw_perm).strip().lower()
        if perm_str not in ("ask", "auto", "full"):
            return 400, {
                "ok": False,
                "code": "invalid_permission",
                "errorCode": "invalid_permission",
                "error": "权限档位必须是 ask、auto 或 full。",
            }
        selected_perm = perm_str

    eff_perm_mode = "ask"
    eff_perm_rev = 1
    try:
        from loop import permissions as _PERM
        cur_prof = _PERM.default_profile()
        eff_perm_mode = str(cur_prof.get("mode") or "ask")
        eff_perm_rev = int(cur_prof.get("revision") or 1)
        if selected_perm and not skipped and selected_perm != eff_perm_mode:
            updated = _PERM.change_preset({
                "mode": selected_perm,
                "expectedRevision": eff_perm_rev,
                "confirm": body.get("confirmFullAccess") is True,
            })
            eff_perm_mode = str(updated.get("mode") or selected_perm)
            eff_perm_rev = int(updated.get("revision") or eff_perm_rev)
    except Exception as exc:
        status = int(getattr(exc, "status", 500) or 500)
        code = str(getattr(exc, "code", "permission_error") or "permission_error")
        msg = str(getattr(exc, "message", str(exc)) or "权限更新失败")
        if 400 <= status < 500:
            return status, {"ok": False, "code": code, "errorCode": code, "error": msg}

    record = {
        "completed": completed,
        "skipped": skipped,
        "completedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "selectedEngine": selected_engine,
        "selectedPermissionMode": selected_perm or eff_perm_mode,
    }
    try:
        sv.atomic_json(sv._onboarding_file(), record)
    except OSError as exc:
        return 500, {
            "ok": False,
            "code": "onboarding_write_failed",
            "errorCode": "onboarding_write_failed",
            "error": f"无法保存引导状态：{exc}",
        }

    return 200, {
        "ok": True,
        "shouldShow": False,
        **record,
        "permissionMode": eff_perm_mode,
        "permissionRevision": eff_perm_rev,
    }


def get_onboarding_status(handler, sv, q):
    refresh = (q.get("refresh") or ["0"])[0].strip().lower() in ("1", "true", "yes")
    return handler._json(sv._build_onboarding_status(refresh=refresh), 200)


def post_onboarding_complete(handler, sv, body):
    code, result = sv._save_onboarding_complete(body)
    return handler._json(result, code)


def watchtower_start(sv, every: int = 10) -> bool:
    """起一个常驻线程，盯着两个委托同时改同一个文件（实现见 `bin/watchtower.py`）。"""
    if str(os.environ.get("HARNESS_WATCHTOWER", "1")) == "0":
        return False
    try:
        if sv._WT_LOCK.exists() and (time.time() - sv._WT_LOCK.stat().st_mtime) < 60:
            return False
    except OSError:
        pass
    try:
        from bin import watchtower as _WT
    except Exception:
        return False

    def _loop():
        while True:
            try:
                _WT.scan_once()
            except Exception:
                pass
            try:
                sv._WT_LOCK.parent.mkdir(parents=True, exist_ok=True)
                sv._WT_LOCK.write_text(str(os.getpid()), encoding="utf-8")
            except OSError:
                pass
            time.sleep(max(2, every))

    threading.Thread(target=_loop, daemon=True, name="watchtower").start()
    sv._WT_ON = True
    return True


def track_owned_proc(sv, sid: str, proc: subprocess.Popen) -> None:
    """Record creation identity and (in headless/supervised Windows mode) a Job Object for a spawned Popen."""
    if not isinstance(proc, subprocess.Popen):
        return
    ident = sv.RT.identity(proc.pid)
    family = None
    if sv._ATTACH_PROC_FAMILY and os.name == "nt":
        try:
            from loop.process_family import Family

            family = Family(proc)
        except Exception:
            family = None
    old_family = None
    with sv._PROC_OWNERSHIP_LOCK:
        prev = sv._PROC_OWNERSHIP.get(sid)
        if prev is not None and prev[0] is not proc:
            old_family = prev[2]
        sv._PROC_OWNERSHIP[sid] = (proc, ident, family)
    if old_family is not None:
        try:
            old_family.close()
        except Exception:
            pass


def release_owned_proc(sv, sid: str, proc: subprocess.Popen | None = None) -> None:
    """Release tracked ownership metadata and Job Object handle after a spawned Popen has exited."""
    family = None
    with sv._PROC_OWNERSHIP_LOCK:
        rec = sv._PROC_OWNERSHIP.get(sid)
        if rec is not None and (proc is None or rec[0] is proc):
            sv._PROC_OWNERSHIP.pop(sid, None)
            family = rec[2]
    if family is not None:
        try:
            family.close()
        except Exception:
            pass


def policy_file(sv):
    return sv.P.data_root() / "harness" / "policy.json"


def load_policy(sv) -> str:
    """上次选的档位（没有就空串）。只在没给 `--policy` 时才用。"""
    try:
        d = json.loads(sv._policy_file().read_text(encoding="utf-8"))
        v = str(d.get("policy") or "")
        return v if v in sv.POLICY_CHOICES else ""
    except Exception:
        return ""


def save_policy(sv, v: str) -> str:
    """记住这一档（下次启动仍然用它）。写不进去就返回原因，不影响本次生效。"""
    try:
        f = sv._policy_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"policy": v, "at": time.strftime("%Y-%m-%d %H:%M")}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(str(tmp), str(f))
        return ""
    except OSError as e:
        return "记不住（%s），本次仍然生效，但重启会回到上一档" % e


def state(sv) -> dict:
    return {"policy": sv.POLICY}


def get_health(handler, sv, q):
    if "full" not in q:
        return handler._json({"ok": True, "time": int(time.time()), "auth": True})
    return handler._json({
        "ok": True,
        "time": int(time.time()),
        "paths": sv.P.describe(),
        "instance": sv.INSTANCE_ID,
        "protocol": sv.PROTOCOL.PROTOCOL_VERSION,
        "agentFirstClient": 2,
        "activeRuns": sv._active_run_count(),
        "dataFormat": __import__("loop.legacy_migration", fromlist=["format_state"]).format_state(),
        "features": sv.PROTOCOL.FEATURES,
        "isolation": {
            "required": bool(sv.ISO._cfg().get("require_container")),
            "scope": "per-command; Python/MCP may be ineligible",
        },
    })


def get_judge_probe(handler, sv, q):
    _sid = (q.get("id") or [""])[0]
    _args = sv.core_command("probe_judge.py", "--json")
    if _sid:
        _args += ["--dir", str(sv.RUNS / _sid)]
    try:
        _pr = subprocess.run(
            _args,
            cwd=str(sv.APP),
            capture_output=True,
            timeout=240,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        _txt = (_pr.stdout or b"").decode("utf-8", "replace").strip()
        _obj = (
            json.loads(_txt)
            if _txt.startswith("{")
            else {
                "error": "体检没输出",
                "raw": _txt[:300],
                "err": (_pr.stderr or b"").decode("utf-8", "replace")[:300],
            }
        )
    except subprocess.TimeoutExpired:
        _obj = {"error": "体检超过 240 秒，这条判据太慢了"}
    except Exception as e:
        _obj = {"error": "%s: %s" % (type(e).__name__, e)}
    return handler._json(_obj)


def post_diagnostics(handler, body):
    from loop import diagnose as _Dg
    _r = _Dg.build(with_logs=bool(body.get("logs", True)), keep_dir=bool(body.get("dir", False)))
    return handler._json(_r)


def get_model_profiles(handler):
    from loop import models as _MD
    return handler._json(_MD.public())


def post_model_profiles(handler, body):
    from loop import models as _MD
    r = _MD.user_action(body)
    if r.get("ok"):
        r["state"] = _MD.public()
    return handler._json(r)


def get_global_config(handler):
    from loop import settings as _SET
    c = _SET.load()
    return handler._json({
        "agents": c["agents"],
        "sandbox": c["sandbox"],
        "warns": c["warns"],
        "path": str(_SET.CONFIG),
    })


def post_legacy_policy(handler, sv, body):
    want = str(body.get("policy") or "").strip()
    if want not in sv.POLICY_CHOICES:
        return handler._json({
            "ok": False,
            "error": "不认识的档位：%s（只认 %s）" % (want or "空", " / ".join(sv.POLICY_CHOICES)),
        }, 400)
    if want == "trusted" and not body.get("confirm"):
        return handler._json({
            "ok": False,
            "need_confirm": True,
            "why": "trusted = 不再逐条问你。底线清单仍然拦凭据读写、写系统目录、改放权配置这三类 —— 但其余都不问了。",
        })
    if want == sv.POLICY:
        return handler._json({
            "ok": True,
            "policy": sv.POLICY,
            "note": "本来就是「%s」" % sv.POLICY_CN[want],
        })
    _bad = sv._save_policy(want)
    if _bad:
        return handler._json({
            "ok": False,
            "error": _bad,
            "policy": sv.POLICY,
            "note": "保存失败，旧有效权限保留",
        }, 503)
    sv.POLICY = want
    return handler._json({
        "ok": True,
        "policy": sv.POLICY,
        "note": "已改成「%s」，只影响**后面开始**的轮次" % sv.POLICY_CN[want] + ("；" + _bad if _bad else ""),
    })


def post_desktop_efficiency(handler, sv, body):
    background, revision = body.get("background"), body.get("revision")
    if type(background) is not bool or type(revision) is not int or revision < 1:
        return handler._json({"error": "无效的桌面窗口状态"}, 400)
    sv._DESKTOP_EFFICIENCY.visibility(background, revision, sv._desktop_work_active)
    return handler._json({"ok": True})


def port_busy(port: int) -> bool:
    """这个端口上已经有人在听吗。"""
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def install_shutdown_signals(sv, srv):
    """注册 SIGTERM（及 Windows SIGBREAK）信号处理器，触发优雅关闭流程，避免跳过共享收尾清理。"""
    triggered = threading.Event()

    def _handle_shutdown(signum, frame):
        if triggered.is_set():
            return
        triggered.set()
        if not sv._request_shutdown(delay=0.0):
            threading.Thread(target=srv.shutdown, daemon=True, name="server-signal-shutdown").start()

    installed = []
    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_shutdown)
            installed.append(sig)
        except (OSError, ValueError, RuntimeError):
            pass
    return installed, _handle_shutdown


def set_active_server(sv, srv) -> None:
    with sv._ACTIVE_SERVER_LOCK:
        sv._ACTIVE_SERVER = srv
        if srv is None:
            sv._SHUTDOWN_REQUESTED_SERVER = None
            sv._SERVER_SERVE_STATE = "stopped"
        else:
            srv._shutting_down = False
            srv._owned_cleanup_done = False
            sv._SHUTDOWN_REQUESTED_SERVER = None
            sv._SERVER_SERVE_STATE = "starting"


def mark_shutting_down(sv, srv=None) -> bool:
    """Stop accepting new mutating work on the active server immediately."""
    with sv._ACTIVE_SERVER_LOCK:
        target = srv if srv is not None else sv._ACTIVE_SERVER
        if target is None:
            return False
        target._shutting_down = True
    try:
        sv.OE.get_event_bus().close_subscribers()
    except Exception:
        pass
    return True


def mark_owned_cleanup_done(sv, srv=None) -> None:
    """Record that owned-resource stop already completed after shutdown began."""
    with sv._ACTIVE_SERVER_LOCK:
        target = srv if srv is not None else sv._ACTIVE_SERVER
        if target is not None and getattr(target, "_shutting_down", False):
            target._owned_cleanup_done = True


def is_shutting_down(sv, srv=None) -> bool:
    if srv is not None:
        return bool(getattr(srv, "_shutting_down", False))
    with sv._ACTIVE_SERVER_LOCK:
        return bool(getattr(sv._ACTIVE_SERVER, "_shutting_down", False)) if sv._ACTIVE_SERVER is not None else False


def enter_serve_loop(sv, srv) -> bool:
    """Atomically transition starting -> serving unless shutdown was already requested."""
    with sv._ACTIVE_SERVER_LOCK:
        if sv._ACTIVE_SERVER is not srv:
            return False
        if sv._SHUTDOWN_REQUESTED_SERVER is srv or getattr(srv, "_shutting_down", False):
            sv._SERVER_SERVE_STATE = "stopped"
            return False
        sv._SERVER_SERVE_STATE = "serving"
        return True


def leave_serve_loop(sv, srv) -> None:
    with sv._ACTIVE_SERVER_LOCK:
        if sv._ACTIVE_SERVER is srv:
            sv._SERVER_SERVE_STATE = "stopped"


def request_shutdown(sv, delay: float = 0.05) -> bool:
    """Thread-safe graceful server shutdown trigger with a brief yield so HTTP 200 flushes."""
    with sv._ACTIVE_SERVER_LOCK:
        srv = sv._ACTIVE_SERVER
        if srv is None:
            return False
        srv._shutting_down = True
        if sv._SHUTDOWN_REQUESTED_SERVER is srv:
            return True
        sv._SHUTDOWN_REQUESTED_SERVER = srv
        should_call_shutdown = sv._SERVER_SERVE_STATE == "serving"

    try:
        sv.OE.get_event_bus().close_subscribers()
    except Exception:
        pass

    if not should_call_shutdown:
        return True

    def _do_shutdown():
        if delay and delay > 0:
            time.sleep(float(delay))
        try:
            srv.shutdown()
        except Exception:
            pass

    threading.Thread(target=_do_shutdown, daemon=True, name="server-graceful-shutdown").start()
    return True


def bind_data_dir(sv, data_dir: str | Path) -> Path:
    """Bind HARNESS_DATA and refresh cached module-level data-root paths."""
    resolved = Path(data_dir).expanduser().resolve()
    os.environ["HARNESS_DATA"] = str(resolved)
    root = sv.P.data_root()
    sv.ROOT = root
    sv.RUNS = root / "runs"
    sv.JOBS = sv.RUNS / "jobs"
    sv._WT_LOCK = sv.RUNS / "watchtower.pid"
    sv.GFLOW_CFG = root / "harness" / "gitflow.json"
    sv.TOKEN_PATH = sv.P.token_file()
    sv.CH.ROOT = root
    for mod_name, attrs in (
        ("loop.settings", (("ROOT", root), ("CONFIG", root / "harness" / "charter.json"))),
        ("loop.session", (("ROOT", root), ("SESSIONS", root / "runs" / "sessions"))),
        ("loop.claims", (("ROOT", root), ("DIR", root / "runs" / "claims"))),
        ("loop.distill", (("ROOT", root), ("INBOX", root / "memory" / "inbox"))),
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            for attr, val in attrs:
                setattr(mod, attr, val)
    return root


def win32_pid_exists(pid: int) -> bool:
    """Fallback Windows process existence check when OpenProcess(SYNCHRONIZE) gets ACCESS_DENIED."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        return err == 5
    try:
        exit_code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == 259
    finally:
        k32.CloseHandle(handle)


class _ParentProcessMonitor:
    """Early-bound parent process monitor with creation-identity & kernel-handle pinning."""

    def __init__(self, parent_pid: int, *, identity_fn=None):
        self.pid = int(parent_pid or 0)
        self.initial_ppid = os.getppid() if hasattr(os, "getppid") else 0
        self._identity_fn = identity_fn or RT.identity
        self._custom_identity = identity_fn is not None
        self._lock = threading.Lock()
        self._handle = None
        self._k32 = None
        self._in_use = 0
        self._close_requested = False
        self._access_denied_fallback = False
        self.identity: str | None = None
        self.alive_at_bind = False

    def _init_win32_k32(self):
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        return k32

    def bind(self) -> bool:
        """Bind parent identity & handle as early as possible; returns False if parent is already gone."""
        if self.pid <= 0:
            self.alive_at_bind = False
            return False
        if self._custom_identity:
            ident = self._identity_fn(self.pid)
            if ident is None:
                self.alive_at_bind = False
                return False
            self.identity = ident
            self.alive_at_bind = True
            return True
        if os.name == "nt":
            import ctypes

            SYNCHRONIZE = 0x00100000
            QUERY_LIMITED = 0x1000
            WAIT_OBJECT_0 = 0x00000000
            ERROR_ACCESS_DENIED = 5
            ERROR_INVALID_PARAMETER = 87

            k32 = self._init_win32_k32()
            self._k32 = k32
            handle = k32.OpenProcess(SYNCHRONIZE | QUERY_LIMITED, False, self.pid)
            if handle:
                vals = [ctypes.c_ulonglong() for _ in range(4)]
                if k32.GetProcessTimes(handle, *(ctypes.byref(v) for v in vals)):
                    if vals[1].value != 0:
                        k32.CloseHandle(handle)
                        self.alive_at_bind = False
                        return False
                    self.identity = str(vals[0].value)
                else:
                    if k32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
                        k32.CloseHandle(handle)
                        self.alive_at_bind = False
                        return False
                    self.identity = "unknown"
                self._handle = handle
                self.alive_at_bind = True
                return True

            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                self.alive_at_bind = False
                return False
            handle = k32.OpenProcess(SYNCHRONIZE, False, self.pid)
            if handle:
                if k32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
                    k32.CloseHandle(handle)
                    self.alive_at_bind = False
                    return False
                self._handle = handle
                self.identity = self._identity_fn(self.pid)
                self.alive_at_bind = True
                return True
            if err == ERROR_ACCESS_DENIED or win32_pid_exists(self.pid):
                self._access_denied_fallback = err == ERROR_ACCESS_DENIED
                self.identity = self._identity_fn(self.pid)
                self.alive_at_bind = True
                return True
            self.alive_at_bind = False
            return False

        if self.initial_ppid and self.pid == self.initial_ppid:
            try:
                if os.getppid() == 1:
                    self.alive_at_bind = False
                    return False
            except OSError:
                pass
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            self.alive_at_bind = False
            return False
        except PermissionError:
            pass
        except OSError:
            self.alive_at_bind = False
            return False
        self.identity = self._identity_fn(self.pid)
        self.alive_at_bind = True
        return True

    def _acquire_handle(self):
        with self._lock:
            if not self._handle or self._close_requested:
                return None
            self._in_use += 1
            return self._handle

    def _release_handle(self):
        to_close = None
        with self._lock:
            self._in_use = max(0, self._in_use - 1)
            if self._close_requested and self._in_use == 0 and self._handle:
                to_close = self._handle
                self._handle = None
        if to_close and self._k32 is not None:
            try:
                self._k32.CloseHandle(to_close)
            except Exception:
                pass

    def is_alive(self) -> bool:
        if not self.alive_at_bind:
            return False
        if self._custom_identity:
            cur = self._identity_fn(self.pid)
            if cur is None:
                return False
            if self.identity not in (None, "unknown") and cur != self.identity:
                return False
            return True
        if os.name == "nt":
            WAIT_OBJECT_0 = 0x00000000
            WAIT_TIMEOUT = 0x00000102
            handle = self._acquire_handle()
            if handle:
                try:
                    res = self._k32.WaitForSingleObject(handle, 0)
                    if res == WAIT_OBJECT_0:
                        return False
                    if res == WAIT_TIMEOUT:
                        return True
                finally:
                    self._release_handle()
            if not self._access_denied_fallback and self.identity not in (None, "unknown"):
                return self._identity_fn(self.pid) == self.identity
            return win32_pid_exists(self.pid)
        if self.initial_ppid and self.pid == self.initial_ppid:
            try:
                if os.getppid() == 1:
                    return False
            except OSError:
                pass
        if self.identity not in (None, "unknown"):
            cur = self._identity_fn(self.pid)
            if cur is None or (cur != "unknown" and cur != self.identity):
                return False
        try:
            os.kill(self.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def wait_until_exit(self, stop_event: threading.Event, poll_interval: float = 0.25) -> bool:
        """Block until the bound parent exits (returns True) or stop_event is set (returns False)."""
        if not self.alive_at_bind:
            return not stop_event.is_set()
        if not self._custom_identity and os.name == "nt":
            WAIT_OBJECT_0 = 0x00000000
            WAIT_TIMEOUT = 0x00000102
            wait_ms = max(50, min(250, int(poll_interval * 1000)))
            while not stop_event.is_set():
                handle = self._acquire_handle()
                if not handle:
                    break
                try:
                    res = self._k32.WaitForSingleObject(handle, wait_ms)
                finally:
                    self._release_handle()
                if res == WAIT_OBJECT_0:
                    return True
                if res != WAIT_TIMEOUT:
                    if not self.is_alive():
                        return True
                    stop_event.wait(poll_interval)
            if stop_event.is_set():
                return False
        while not stop_event.is_set():
            if not self.is_alive():
                return True
            stop_event.wait(poll_interval)
        return False

    def close(self) -> None:
        to_close = None
        with self._lock:
            self._close_requested = True
            if self._in_use == 0 and self._handle:
                to_close = self._handle
                self._handle = None
        if to_close and self._k32 is not None:
            try:
                self._k32.CloseHandle(to_close)
            except Exception:
                pass


def start_parent_watchdog(
    sv,
    parent_pid: int,
    on_parent_exit,
    *,
    stop_event: threading.Event | None = None,
    poll_interval: float = 0.25,
    monitor: _ParentProcessMonitor | None = None,
    identity_fn=None,
) -> threading.Thread | None:
    """Monitor parent_pid cross-platform and invoke on_parent_exit() cleanly when it exits."""
    ppid = int(parent_pid or 0)
    if ppid <= 0:
        return None
    stop = stop_event or threading.Event()
    owns_monitor = monitor is None
    mon = monitor if monitor is not None else sv._ParentProcessMonitor(ppid, identity_fn=identity_fn)
    if owns_monitor:
        mon.bind()

    def _trigger():
        if not stop.is_set():
            try:
                on_parent_exit()
            except Exception:
                pass

    def _watch():
        try:
            if mon.wait_until_exit(stop, poll_interval=poll_interval):
                _trigger()
        finally:
            if owns_monitor:
                mon.close()

    thread = threading.Thread(target=_watch, daemon=True, name="parent-pid-watchdog")
    thread.start()
    return thread


def stop_owned_procs(sv, *, grace_seconds: float = 1.5) -> None:
    """Terminate only Popen handles owned by this server, verifying identity before any signal."""
    from loop import agent_gateway, delegations, subtasks

    has_cooperative = bool(getattr(subtasks, "_workers", None) or getattr(delegations, "_controllers", None))
    if has_cooperative and grace_seconds > 0:
        deadline = time.monotonic() + float(grace_seconds)
        while time.monotonic() < deadline:
            alive_any = any(
                isinstance(p, subprocess.Popen) and p.poll() is None
                for p in list(sv.PROCS.values())
            )
            if not alive_any:
                break
            time.sleep(0.05)

    for sid, proc in list(sv.PROCS.items()):
        meta = None
        with sv._PROC_OWNERSHIP_LOCK:
            rec = sv._PROC_OWNERSHIP.get(sid)
            if rec is not None and rec[0] is proc:
                meta = sv._PROC_OWNERSHIP.pop(sid, None)
        if not isinstance(proc, subprocess.Popen):
            continue
        family = meta[2] if meta is not None else None
        saved_ident = meta[1] if meta is not None else None
        if proc.poll() is None:
            identity_ok = True
            if saved_ident not in (None, "unknown"):
                cur_ident = sv.RT.identity(proc.pid)
                if cur_ident != saved_ident:
                    identity_ok = False
            if identity_ok:
                if family is not None:
                    try:
                        family.close()
                    except Exception:
                        pass
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
                    except OSError:
                        pass
        elif family is not None:
            try:
                family.close()
            except Exception:
                pass
        sv.PROCS.pop(sid, None)
        try:
            agent_gateway.retire(sid, pid=proc.pid)
        except Exception:
            pass
        try:
            from loop import cli_engines as _ce

            _ce.revoke_run_mcp_token(conversation_id=sid)
        except Exception:
            pass

    me = threading.current_thread()
    workers = [w for w in list(getattr(subtasks, "_workers", {}).values()) if w is not me and w.is_alive()]
    if workers:
        deadline = time.monotonic() + 2.0
        for worker in workers:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            worker.join(timeout=rem)


def shutdown_server_resources(
    sv,
    srv,
    *,
    drain_timeout: float = 8.0,
) -> None:
    """Shared, idempotent, re-entrant shutdown cleanup for lifecycle, parent-watchdog, and signal exits."""
    sv._mark_shutting_down(srv)
    try:
        from loop import workbench as _wb  # noqa: F401
        from loop.workbench_parts import workspace_routes as _wsr

        already_stopped = bool(getattr(srv, "_owned_cleanup_done", False)) if srv is not None else False
        if not already_stopped or _wsr._has_active_owned_resources(sv):
            _wsr.stop_owned_resources(sv)
            if srv is not None:
                srv._owned_cleanup_done = True
        _wsr.drain_owned_resources(sv, timeout=drain_timeout)
    except Exception:
        pass
    try:
        sv._stop_owned_procs(grace_seconds=1.5)
    except Exception:
        pass
    try:
        from loop import cli_warm_pool as _cwp_exit

        _cwp_exit.shutdown_all()
    except Exception:
        pass
    try:
        sv.OE.get_event_bus().shutdown(timeout=1.5)
    except Exception:
        pass


def start_background_services(sv, srv, base_url: str, tickets) -> object:
    """Start scheduler, background recovery workers, checkout reclaim, and sandbox recovery."""
    from loop import (
        agent_gateway,
        checkout_reclaim,
        conversation_record,
        conversation_recovery,
        imagine_jobs as _imagine_jobs,
        project_task_view,
        project_transaction,
        repository_staging,
        sandbox_lifecycle,
        scheduled_tasks,
        subtasks,
    )

    agent_gateway.origin = base_url
    sv.SCHEDULED_TASKS = scheduled_tasks.Scheduler(sv)
    sv.SCHEDULED_TASKS.start()
    threading.Thread(target=_imagine_jobs.recover, args=(sv._resolve_sid,), daemon=True).start()
    threading.Thread(target=conversation_record.recover, args=(sv._resolve_sid,), daemon=True).start()
    threading.Thread(target=repository_staging.recover, name="repository-staging-recovery", daemon=True).start()

    def recover_projects(store):
        if sv._is_shutting_down(srv):
            return
        project_transaction.recover(store)
        subtasks.recover(sv)
        conversation_recovery.recover(sv, tickets)

    threading.Thread(
        target=recover_projects,
        args=(project_task_view.store(),),
        name="project-write-staging-recovery",
        daemon=True,
    ).start()
    checkout_reclaim.start(sv)
    sandbox_lifecycle.start_recovery(sv.P.data_root())
    return _imagine_jobs


def finalize_server_shutdown(
    sv,
    *,
    srv,
    imagine_jobs,
    watchdog_stop: threading.Event,
    prewarm_stop: threading.Event,
    watchdog_thread: threading.Thread | None,
    ready_file_path: Path | None,
    run_instance_id: str,
    parent_monitor,
    prev_attach_family: bool,
) -> None:
    """Tear down background watchdogs, owned processes, scheduler, socket, and ready-file."""
    watchdog_stop.set()
    prewarm_stop.set()
    if watchdog_thread is not None and watchdog_thread is not threading.current_thread():
        watchdog_thread.join(timeout=1.0)
    if srv is not None:
        sv._shutdown_server_resources(sv, srv)
        sv._set_active_server(None)
    if imagine_jobs is not None:
        try:
            imagine_jobs.close()
        except Exception:
            pass
    scheduler_obj = getattr(sv, "SCHEDULED_TASKS", None)
    if scheduler_obj is not None:
        try:
            scheduler_obj.close()
        except Exception:
            pass
    if srv is not None:
        try:
            srv.server_close()
        except Exception:
            pass
    try:
        from loop import verification_workspace

        verification_workspace.cleanup()
    except Exception:
        pass
    if ready_file_path is not None:
        sv._cleanup_ready_file(ready_file_path, run_instance_id)
    if parent_monitor is not None:
        parent_monitor.close()
    sv._ATTACH_PROC_FAMILY = prev_attach_family

