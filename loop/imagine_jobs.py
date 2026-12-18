"""Host-owned video generation. Accepted jobs survive the initiating Agent turn."""

import json
import logging
from pathlib import Path
import re
import threading
import time

from . import artifacts, grok_imagine, permissions, workbench as W
from .check_sessions import operation_identity
from .filelock import FileLock, atomic_json, read_text
from .session import Session
from .windows_paths import io_path


RESULT_EVENT = "video_generation_result"
_POLL_SECONDS = 4
_TERMINAL = {"completed", "failed", "unknown"}
_ACTIVE = {"queued", "submitting", "polling"}
_OPERATION_ID = re.compile(r"[0-9a-f]{32}\Z")
_closing = threading.Event()
_log = logging.getLogger(__name__)


def _path(directory, operation_id):
    return Path(directory) / "imagine-video-jobs" / f"{operation_id}.json"


def _source_thread(ident):
    thread = (W.registry().get("threads") or {}).get(ident)
    if not thread or not thread.get("projectless") or thread.get("deletionPending"):
        raise W.Problem("not_found", "原会话已不可用", 404)
    return thread


def _read(path, ident):
    try:
        row = json.loads(read_text(path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise W.Problem("grok_job_unavailable", "本地视频任务回执暂不可读。", 503) from error
    if (not isinstance(row, dict) or not isinstance(row.get("source"), dict)
            or row["source"].get("sessionId") != ident or row.get("operationId") != path.stem
            or not isinstance(row.get("state"), str) or row["state"] not in _ACTIVE | _TERMINAL):
        raise W.Problem("grok_job_unavailable", "本地视频任务回执无效。", 503)
    return row


def _receipt(row):
    receipt = {
        "ok": True, "operationId": row["operationId"], "state": row["state"],
        "title": row["title"], "background": row["state"] not in _TERMINAL,
    }
    if isinstance(row.get("params"), dict):
        receipt["params"] = row["params"]
    if row.get("updatedAt") is not None:
        receipt["updatedAt"] = row["updatedAt"]
        if isinstance(row["updatedAt"], (int, float)) and row["updatedAt"] > 0:
            receipt["updatedAtLocal"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["updatedAt"]))
    for field in ("code", "detail", "artifact"):
        if row.get(field) is not None:
            receipt[field] = row[field]
    return receipt


def _write(path, row, **fields):
    updated = dict(row, **fields, updatedAt=time.time())
    atomic_json(path, updated)
    row.update(updated)


def _start_worker(path, ident):
    threading.Thread(target=_work, args=(path, ident), name="imagine-video",
                     daemon=True).start()


def enqueue(ident, directory, source, *, prompt, title, connection_id=None,
            duration=None, aspect_ratio=None, resolution=None, generate_audio=None,
            validate_live):
    thread = _source_thread(ident)
    if (thread.get("archived") or thread.get("subtaskOf") or thread.get("readonlyEvidence")
            or not source.get("nativeExecutor") or source.get("role") != "executor"
            or source["sessionId"] != ident):
        raise W.Problem("wrong_source", "视频生成须由原会话的执行者发起", 403)
    if not isinstance(title, str) or not title.strip():
        raise W.Problem("invalid_title", "请提供非空的视频标题")
    title = title.strip()[:120]
    params = dict(duration=duration, aspect_ratio=aspect_ratio, resolution=resolution,
                  generate_audio=generate_audio)
    operation_id = operation_identity(source)
    path = _path(directory, operation_id)

    def check():
        validate_live()
        if W.RT.read(directory).get("run_id") != source["runId"]:
            raise W.Problem("expired_run", "所属运行已轮换，未提交视频生成", 403)

    with FileLock(path.with_suffix(".enqueue.lock"), check=check):
        check()
        if row := _read(path, ident):
            if (row["prompt"] != prompt or row["title"] != title or row["params"] != params
                    or (connection_id is not None and row["connection"] != connection_id)):
                raise W.Problem("request_changed", "同一动作的视频生成参数已变化", 409)
            if row["state"] not in _TERMINAL and not _closing.is_set():
                _start_worker(path, ident)
            return _receipt(row)
        if _closing.is_set():
            raise W.Problem("service_stopping", "本地服务正在退出，未提交视频生成", 503)
        try:
            configured = grok_imagine.connection(binding=connection_id)
            payload = grok_imagine.video_payload(prompt, **params)
        except grok_imagine.ImagineError as error:
            raise W.Problem(error.code, str(error), error.status or 400) from None
        permissions.authorize(
            dict(kind="generate-video", provider="Grok Imagine", title=title,
                 url=configured.base_url + "/videos/generations", **payload),
            validate_live=check,
        )
        check()
        row = {
            "operationId": operation_id, "source": dict(source, actor="agent"),
            "title": title, "prompt": prompt, "params": params, "connection": configured.identity,
        }
        _write(path, row, state="queued")
    _start_worker(path, ident)
    return _receipt(row)


def job_status(ident, directory, operation_id):
    _source_thread(ident)
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise W.Problem("invalid_operation", "视频生成编号无效")
    if not (row := _read(_path(directory, operation_id), ident)):
        raise W.Problem("not_found", "本会话没有这项视频生成", 404)
    return _receipt(row)


def _is_cancelled(path, ident):
    try:
        latest = _read(path, ident)
    except W.Problem:
        return False
    return bool(latest and latest.get("code") == "cancelled" and latest.get("state") == "failed")


def cancel_job(ident, directory, operation_id):
    """取消排队中或轮询中的视频生成任务（已完成的成果不会删除）。"""
    _source_thread(ident)
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise W.Problem("invalid_operation", "视频生成编号无效")
    path = _path(directory, operation_id)
    with FileLock(path.with_suffix(".enqueue.lock")):
        row = _read(path, ident)
        if not row:
            raise W.Problem("not_found", "本会话没有这项视频生成", 404)
        if row["state"] in _TERMINAL:
            return dict(_receipt(row), cancelled=False, note="任务已处于终态，未重复取消。")
        _finish(
            path,
            row,
            "failed",
            code="cancelled",
            detail="已取消本地视频轮询任务；若上游已开始计费生成，实际计费仍以服务商账单为准。",
        )
    return dict(_receipt(row), cancelled=True)


def list_jobs(ident, directory, *, limit=30):
    """列出当前会话内所有已登记的视频生成任务（按更新时间倒序），避免跨轮或换模型后失联。"""
    _source_thread(ident)
    jobs_dir = io_path(_path(directory, "").parent)
    if not jobs_dir.is_dir():
        return {"ok": True, "count": 0, "jobs": []}
    rows = []
    for entry in jobs_dir.glob("*.json"):
        if not _OPERATION_ID.fullmatch(entry.stem):
            continue
        try:
            row = _read(_path(directory, entry.stem), ident)
        except W.Problem:
            continue
        if not row:
            continue
        item = _receipt(row)
        item.pop("ok", None)
        if isinstance(row.get("prompt"), str) and row["prompt"].strip():
            item["prompt"] = row["prompt"].strip()[:160]
        if isinstance(row.get("source"), dict) and row["source"].get("runId"):
            item["sourceRunId"] = row["source"]["runId"]
        rows.append(item)
    rows.sort(key=lambda r: float(r.get("updatedAt") or 0), reverse=True)
    return {"ok": True, "count": len(rows), "jobs": rows[: max(1, int(limit))]}


def machine_room_entries(ident, directory, *, limit=8):
    """为 runtime-facts 生成极简机房视频任务索引条目（空时返回空列表）。"""
    try:
        listed = list_jobs(ident, directory, limit=limit)["jobs"]
    except (OSError, W.Problem, KeyError):
        return []
    entries = []
    for row in listed:
        entry = {
            "operationId": row["operationId"],
            "title": row["title"],
            "state": row["state"],
        }
        if isinstance(row.get("params"), dict):
            compact = {k: v for k, v in row["params"].items() if v is not None}
            if compact:
                entry["params"] = compact
        if isinstance(row.get("artifact"), dict) and row["artifact"].get("ref"):
            entry["artifactId"] = row["artifact"].get("id")
            entry["artifactRef"] = row["artifact"]["ref"]
        if row.get("detail") and row["state"] in {"failed", "unknown"}:
            entry["detail"] = str(row["detail"])[:120]
        entries.append(entry)
    return entries


def _finish(path, row, state, *, code=None, detail=None, artifact=None):
    _write(path, row, state=state, code=code, detail=detail, artifact=artifact)


def _artifact_ref(aid, version):
    vid = version["id"]
    return dict(id=aid, versionId=vid, bytes=version["bytes"], mime=version["mime"],
                ref=f"retained-output:{aid}/{vid}")


def _saved_artifact(ident, operation_id):
    for aid, item in _source_thread(ident).get("artifacts", {}).items():
        for version in item["versions"]:
            if (version["state"] == "ready"
                    and version["source"].get("operationId") == operation_id
                    and version["mime"] == "video/mp4"):
                return _artifact_ref(aid, version)
    return None


def _event_exists(path, operation_id):
    # Recover an event appended just before termination without loading the entire conversation.
    try:
        with io_path(path).open("rb") as events:
            identity = operation_id.encode("ascii")
            kind = RESULT_EVENT.encode("ascii")
            for line in events:
                if identity not in line or kind not in line:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if (isinstance(event, dict) and event.get("act") == RESULT_EVENT
                        and event.get("operationId") == operation_id):
                    return True
    except FileNotFoundError:
        pass
    return False


def _deliver(path, row, ident):
    if row.get("resultPublished"):
        return
    directory = path.parent.parent
    _source_thread(ident)
    identity = row["operationId"]
    if not _event_exists(directory / "events.jsonl", identity):
        if row["state"] == "completed":
            result = row["artifact"]
            message = f"视频已生成并保存到本会话。[预览或下载视频]({result['ref']})"
        else:
            message = row["detail"]
        Session(directory).emit(RESULT_EVENT, run_id=row["source"]["runId"], role="executor",
                                operationId=identity, state=row["state"], text=message)
    _write(path, row, resultPublished=True)


def _transfer(row, operation, *args, **kwargs):
    # The original action owns the outbound submission and media download.
    # Repeated provider status polls stay out of the conversation's tool trace.
    from .tools import reset_call, set_call

    token = set_call(row["source"])
    try:
        return operation(*args, **kwargs)
    finally:
        reset_call(token)


def _submit(path, row, conn):
    # After this write, a crash or an uncertain HTTP response must never cause a
    # second paid POST. Only a returned request ID can be polled after restart.
    _write(path, row, state="submitting")
    try:
        request_id = _transfer(row, grok_imagine.submit_video, conn, row["prompt"], **row["params"])
    except grok_imagine.ImagineError as error:
        if error.code in {"grok_network", "grok_server", "grok_invalid_response"}:
            _finish(path, row, "unknown", code=error.code,
                    detail=f"未能确认 Grok 是否已接受视频生成。{error} 本机没有再次提交。")
        else:
            _finish(path, row, "failed", code=error.code, detail=str(error))
    else:
        _write(path, row, state="polling", requestId=request_id)


def _collect(path, row, ident, conn):
    partial = path.with_suffix(".mp4.part")
    while not _closing.is_set():
        if _is_cancelled(path, ident):
            return
        try:
            _source_thread(ident)
            result = grok_imagine.poll_video(conn, row["requestId"])
            if _is_cancelled(path, ident):
                return
            status = result["status"]
            if status == "done":
                with io_path(partial).open("wb") as handle:
                    _transfer(
                        row, grok_imagine.download_video, result["url"], handle,
                        cancelled=lambda: _closing.is_set() or _is_cancelled(path, ident),
                        max_bytes=artifacts.ARTIFACT_TOTAL_BYTES,
                    )
                if _closing.is_set() or _is_cancelled(path, ident):
                    return
                output = artifacts.publish(
                    ident, {"title": row["title"]}, dict(row["source"], operationId=row["operationId"]),
                    prepared_video=partial, validate_input=lambda: _source_thread(ident),
                )
                _finish(path, row, "completed", artifact=_artifact_ref(output["id"], output["version"]))
                return
            if status in {"failed", "expired"}:
                detail = "Grok 视频生成失败。" if status == "failed" else "Grok 视频生成记录已过期。"
                _finish(path, row, "failed", code="grok_generation_" + status, detail=detail)
                return
            if row.get("code"):
                _write(path, row, code=None, detail=None)
        except grok_imagine.ImagineError as error:
            if _closing.is_set():
                return
            if not error.retryable:
                _finish(path, row, "failed", code=error.code, detail=str(error))
                return
            if row.get("code") != error.code:
                _write(path, row, code=error.code, detail=str(error))
        finally:
            io_path(partial).unlink(missing_ok=True)
        _closing.wait(_POLL_SECONDS)


def _continue(path, row, ident):
    # A stopped host can leave a partial download. The worker holds this job's lock.
    io_path(path.with_suffix(".mp4.part")).unlink(missing_ok=True)
    if row["state"] == "submitting":
        _finish(path, row, "unknown", code="grok_submission_unconfirmed",
                detail="本地服务在 Grok 接受回执返回前退出，无法确认是否已发起视频生成。本机没有再次提交。")
    if row["state"] in _TERMINAL or _closing.is_set():
        return
    if saved := _saved_artifact(ident, row["operationId"]):
        _finish(path, row, "completed", artifact=saved)
        return
    conn = grok_imagine.connection(binding=row["connection"])
    if row["state"] == "queued":
        if _is_cancelled(path, ident):
            return
        _submit(path, row, conn)
    if row["state"] == "polling":
        _collect(path, row, ident, conn)


def _work(path, ident):
    claim = FileLock(path.with_suffix(".worker.lock"), timeout=0, create_parent=False)
    try:
        if not claim.acquire():
            return
    except FileNotFoundError:
        return
    try:
        try:
            row = _read(path, ident)
        except W.Problem:
            _log.warning("Video generation record could not be read")
            return
        if row is None:
            return
        try:
            _continue(path, row, ident)
        except W.Problem as error:
            if not _closing.is_set() and error.code != "not_found":
                _finish(path, row, "failed", code=error.code, detail=error.message)
        except grok_imagine.ImagineError as error:
            if not _closing.is_set():
                _finish(path, row, "failed", code=error.code, detail=str(error))
        except OSError:
            if not _closing.is_set():
                if row["state"] == "submitting":
                    _finish(path, row, "unknown", code="grok_local_io",
                            detail="本机未能保存 Grok 的受理回执，未再次提交。")
                elif row["state"] in {"queued", "polling"}:
                    _finish(path, row, "failed", code="grok_local_io",
                            detail="本机未能保存这项 Grok 视频的状态或文件。")
        if row["state"] in _TERMINAL and not _closing.is_set():
            try:
                _deliver(path, row, ident)
            except (OSError, RuntimeError, W.Problem):
                # The tool can still read the terminal result from the journal.
                _log.warning("Video generation result could not be appended to the original conversation")
    except OSError:
        _log.warning("Video generation record could not be updated")
    finally:
        claim.release()


def recover(resolve_sid):
    for ident in W.registry()["threads"]:
        directory = resolve_sid(ident)
        if not directory or _closing.is_set():
            continue
        for entry in io_path(_path(directory, "").parent).glob("*.json"):
            if not _OPERATION_ID.fullmatch(entry.stem):
                continue
            path = _path(directory, entry.stem)
            try:
                row = _read(path, ident)
            except W.Problem:
                _log.warning("Video generation record could not be recovered")
                continue
            if row and not row.get("resultPublished"):
                _start_worker(path, ident)


def close():
    """Leave queued work and any provider request IDs for the next host."""
    _closing.set()
