"""Projects, files, legacy job history, gitflow, atlas writeback, media stream, context & memory handlers."""

from __future__ import annotations

import json
import logging
import re
import threading
import urllib.parse


def read_json(p, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def job_archive(sv):
    return sv.LegacyJobArchive(sv.RUNS, sv.JOBS)


def jobs_index(sv, *, workspace=None):
    return sv._job_archive().index(workspace=workspace)


def job_round_events(sv, jid, n, after=0, offset=0, limit=0):
    return sv._job_archive().round_events(jid, n, after, offset, limit, read_events=sv._events)


def job_history_response(sv, path, query):
    """Resolve retired task history routes after the caller authenticates the request."""
    if path == "/api/jobs":
        return 200, sv._jobs_index()
    archive = sv._job_archive()
    job_id = re.match(r"/api/jobs/([A-Za-z0-9._-]+)(?:/|$)", path)
    if job_id and (job_id[1] in {".", ".."} or archive.managed(sv.JOBS / job_id[1])):
        return 404, {"code": "not_found", "error": "没有这个旧任务"}
    overview = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)", path)
    if overview:
        return 200, archive.overview(overview.group(1))
    round_events = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/round/(\d+)/events", path)
    if round_events:
        try:
            after = int((query.get("after") or ["0"])[0])
            off = int((query.get("offset") or ["0"])[0])
            lim = int((query.get("limit") or ["0"])[0])
        except ValueError:
            return 400, {"error": "after / offset / limit 必须是整数"}
        return 200, sv._job_round_events(
            round_events.group(1), int(round_events.group(2)), after, offset=off, limit=lim
        )
    round_detail = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/round/(\d+)", path)
    if round_detail:
        return 200, archive.round_detail(round_detail.group(1), int(round_detail.group(2)))
    contract = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/contract", path)
    if contract:
        return 200, archive.contract(contract.group(1))
    return None


def gflow_config(sv) -> dict:
    d = sv._read_json(sv.GFLOW_CFG, {}) or {}
    return {
        "codeowners": str(d.get("codeowners") or sv.GFLOW_DEFAULT["codeowners"]),
        "pr_template": str(d.get("pr_template") or sv.GFLOW_DEFAULT["pr_template"]),
    }


def gflow_config_save(sv, body: dict) -> tuple[int, dict]:
    co = str(body.get("codeowners") or "")
    pr = str(body.get("pr_template") or "")
    if len(co) > 20000 or len(pr) > 20000:
        return 400, {"error": "模板太长了（单份上限 20000 字）"}
    try:
        sv.GFLOW_CFG.parent.mkdir(parents=True, exist_ok=True)
        sv.GFLOW_CFG.write_text(
            json.dumps({"codeowners": co, "pr_template": pr}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
    except OSError as e:
        return 500, {"error": "写不进去：%s" % e}
    return 200, {"ok": True, "note": "模板已保存（harness/gitflow.json）"}


def schedule_atlas_writeback(sv, directory, process):
    run = sv.RT.read(directory)
    if run.get("pid") != process.pid or run.get("phase") != "finished" or not run.get("run_id"):
        return
    job = directory.name, process.pid
    with sv._ATLAS_WRITEBACK_LOCK:
        if job in sv._ATLAS_WRITEBACK_JOBS:
            return
        sv._ATLAS_WRITEBACK_JOBS.add(job)

    def dispatch():
        try:
            from loop.native_atlas import sidecar_after_writeback

            sidecar_after_writeback(directory, run["run_id"])
        except Exception as error:
            logging.getLogger(__name__).warning("Atlas writeback dispatch failed (%s)", type(error).__name__)
        finally:
            with sv._ATLAS_WRITEBACK_LOCK:
                sv._ATLAS_WRITEBACK_JOBS.discard(job)

    try:
        threading.Thread(target=dispatch, daemon=True, name="atlas-writeback").start()
    except RuntimeError as error:
        with sv._ATLAS_WRITEBACK_LOCK:
            sv._ATLAS_WRITEBACK_JOBS.discard(job)
        logging.getLogger(__name__).warning("Atlas writeback dispatch failed (%s)", type(error).__name__)


def inject_media_stream_url(handler, code: int, result):
    if (
        code == 200
        and isinstance(result, dict)
        and isinstance(result.get("streamPath"), str)
        and result["streamPath"].startswith("/api/v2/media/stream/")
        and not result.get("streamUrl")
    ):
        srv = getattr(handler, "server", None)
        port = getattr(srv, "server_port", None)
        if not port and srv is not None and getattr(srv, "server_address", None):
            port = srv.server_address[1]
        if port:
            result = dict(
                result,
                streamUrl="http://127.0.0.1:%d%s" % (int(port), result["streamPath"]),
            )
    return result


def maybe_revoke_media_stream(path: str, body) -> None:
    m = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/(delete|archive|scope|permissions)", path)
    if not m:
        m = re.fullmatch(r"/api/v2/workspaces/[^/]+/threads/([^/]+)/(archive)", path)
    if m:
        cid, action = m.group(1), m.group(2)
        if action == "archive" and isinstance(body, dict) and body.get("archived") is False:
            return
        try:
            from loop import media_stream
            media_stream.revoke_conversation(cid)
        except Exception:
            pass
        return
    pm = re.fullmatch(r"/api/v2/projects/([^/]+)/resources/([^/]+)/permission", path)
    if pm:
        pid, rid = pm.group(1), pm.group(2)
        if isinstance(body, dict) and (
            body.get("permission") == "none"
            or body.get("write") is False
            or body.get("execute") is False
        ):
            try:
                from loop import media_stream
                media_stream.revoke_resource(pid, rid)
            except Exception:
                pass
        return
    proj_m = re.fullmatch(r"/api/v2/projects/([^/]+)/(delete|visibility)", path)
    if proj_m:
        pid, action = proj_m.group(1), proj_m.group(2)
        if action == "delete" or (isinstance(body, dict) and body.get("removed") is True):
            try:
                from loop import media_stream
                media_stream.revoke_project(pid)
            except Exception:
                pass


def get_context_snapshot(handler, sv, q):
    from loop import context as _CTX
    _sid = (q.get("session") or [""])[0]
    _base = sv.ROOT / "runs"
    if _sid:
        if "/" in _sid or "\\" in _sid or ".." in _sid:
            return handler._json({"ok": False, "why": "会话 id 不合法"}, 400)
        _d = _base / _sid
        if not _d.is_dir():
            _alt = _base / "sessions" / _sid
            if _alt.is_dir():
                _d = _alt
    else:
        _cands = []
        for _b in (_base, _base / "sessions"):
            try:
                _items = list(_b.iterdir())
            except OSError:
                continue
            for _x in _items:
                if _x.is_dir() and not _x.name.startswith("_") and (_x / "context.json").exists():
                    _cands.append((_x.stat().st_mtime, _x))
        _d = sorted(_cands)[-1][1] if _cands else None
    if _d is None:
        return handler._json({"ok": False, "why": "还没有会话跑过，暂时没有上下文可看"})
    _out = _CTX.read(_d)
    _out["session"] = _d.name
    return handler._json(_out)


def get_legacy_memory(handler, sv):
    from loop import agents as _AGm
    from loop import facts as _Fm
    from loop import habits as _HBm
    from loop import memperms as _MPm
    rows = []
    try:
        _r0 = _Fm.read("project", "main", sv.ROOT)
        rows.append({
            "kind": "main", "scope": "project",
            "who": "主 agent（人这一半）",
            "path": _r0["path"], "exists": _r0["exists"],
            "chars": len(_r0["text"]), "files": _r0["listed"],
            "stale_days": _r0["stale_days"], "note": _r0["note"],
        })
        for a in _AGm.scan(sv.ROOT):
            if not a.get("memory"):
                continue
            r = _Fm.read(a["memory"], a["name"], sv.ROOT)
            rows.append({
                "kind": a["name"], "scope": a["memory"],
                "who": a.get("desc") or "",
                "path": r["path"], "exists": r["exists"],
                "chars": len(r["text"]), "files": r["listed"],
                "stale_days": r["stale_days"], "note": r["note"],
            })
    except Exception as e:
        rows = [{"error": "%s: %s" % (type(e).__name__, e)}]
    _tiers = {"main": _MPm.main_tiers(), "types": []}
    try:
        for a in _AGm.scan(sv.ROOT):
            _tiers["types"].append({
                "name": a["name"],
                "mem": a.get("mem") or {},
                "text": _MPm.describe(a.get("mem") or {}),
            })
    except Exception:
        pass
    _aud = []
    try:
        _aud = _MPm.all_audit(sv.ROOT, 30)
    except Exception:
        pass
    return handler._json({
        "habits": _HBm.outline(),
        "facts": rows,
        "tiers": _tiers,
        "audit": _aud,
        "regions": {k: list(v) for k, v in _MPm.GRANTS.items()},
    })


def get_legacy_facts(handler, sv, query):
    from loop import facts as _Ff
    q = urllib.parse.parse_qs(query)
    sc = (q.get("scope") or ["project"])[0]
    kd = (q.get("kind") or ["main"])[0]
    return handler._json(_Ff.entries(sc, kd, sv.ROOT))


def get_legacy_habits(handler):
    from loop import habits as _HAB
    return handler._json(_HAB.outline())


def post_legacy_habits(path, body):
    if path == "/api/habits/add":
        from loop import habits as _Ha
        return _Ha.add(
            str(body.get("title") or ""),
            str(body.get("body") or ""),
            str(body.get("group") or ""),
        )
    if path == "/api/habits/body":
        from loop import habits as _Hb
        return _Hb.edit_body(str(body.get("title") or ""), str(body.get("body") or ""))
    if path == "/api/habits/remove":
        from loop import habits as _Hd
        return _Hd.remove(str(body.get("title") or ""))
    if path == "/api/habits/prune":
        from loop import habits as _Hp
        return _Hp.prune()
    if path == "/api/habits/rename":
        from loop import habits as _Hr
        return _Hr.rename(str(body.get("old") or ""), str(body.get("new") or ""))
    if path == "/api/habits/toggle":
        from loop import habits as _Ht
        return _Ht.toggle(str(body.get("title") or ""))
    if path == "/api/habits" and body.get("create"):
        from loop import habits as _HAB
        return _HAB.ensure()
    return None


def post_legacy_facts(handler, sv, path, body):
    from loop import facts as _Ff
    sc = str(body.get("scope") or "project")
    kd = str(body.get("kind") or "")
    if not kd:
        return handler._json({"ok": False, "error": "要指明是哪个类型的事实"}, 400)
    if path.endswith("/drop"):
        r = _Ff.drop(sc, kd, int(body.get("n") or 0), sv.ROOT)
    elif path.endswith("/edit"):
        r = _Ff.edit_entry(sc, kd, int(body.get("n") or 0), str(body.get("text") or ""), sv.ROOT)
    else:
        _d = body.get("days")
        r = _Ff.prune(sc, kd, int(_d) if _d not in (None, "") else None, sv.ROOT)
    return handler._json(r, 200 if r.get("ok") else 400)


def post_legacy_memory_revert(handler, sv, body):
    from loop import memperms as _MPr
    r = _MPr.revert(
        str(body.get("region") or ""),
        str(body.get("file") or ""),
        str(body.get("backup") or ""),
        str(body.get("why") or ""),
        sv.ROOT,
    )
    return handler._json(r, 200 if r.get("ok") else 400)
