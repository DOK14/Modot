"""Immutable app-owned outputs. No model-supplied filesystem destinations."""

# 主要引用方包括 `workbench.py` 和 `tools.py`。

import base64
import difflib
import hashlib
import os
from pathlib import Path
import time
import uuid
from . import workbench as W, projects, runtime as RT
from .filelock import FileLock
from .windows_paths import io_path


ARTIFACT_TOTAL_BYTES = 25 * 1024 * 1024
VIDEO_CHUNK_BYTES = 2 * 1024 * 1024


def _video_digest(handle, limit, destination=None):
    digest = hashlib.sha256()
    size = 0
    while block := handle.read(VIDEO_CHUNK_BYTES):
        size += len(block)
        if size > limit:
            return size, ""
        digest.update(block)
        if destination is not None:
            destination.write(block)
    return size, digest.hexdigest()


# 按会话登记和成果 ID 查原条目，版本内容需要另走读取入口。
def artifact(ident, aid):
    item = projects.conversation(ident).get("artifacts", {}).get(aid)
    if not item:
        raise W.Problem("not_found", "当前对话中未找到此成果", 404)
    if item["permission"] != "read":
        raise W.Problem("artifact_revoked", "此成果读取权限已撤销", 403)
    return item


# 从已登记版本构造宿主保留路径，拒绝指向成果目录外的记录。
def path_for(ident, aid, version):
    for value in (aid, version["id"]):
        if (
            not isinstance(value, str)
            or len(value) != 32
            or any(c not in "0123456789abcdef" for c in value)
        ):
            raise W.Problem("invalid_artifact", "成果标识无效")
    path = W.home() / "artifacts" / ident / aid / (version["id"] + version["extension"])
    if not path.resolve().is_relative_to(
        (W.home() / "artifacts").resolve()
    ) or not path.resolve().is_relative_to(W.home().resolve()):
        raise W.Problem("path_escape", "成果存储路径已变化", 403)
    return path


# 把存储版本转换成前端可展示的状态摘要，正文与证据由版本接口单独读取。
def project_version(ident, aid, version):
    value = dict(version)
    if value["state"] == "creating":
        owner = value["producer"]
        actual = RT.identity(owner["pid"])
        if actual is None or (actual != "unknown" and actual != owner["identity"]):
            value["state"] = "interrupted"
        elif actual == "unknown":
            value["state"] = "unknown"
    if value["state"] == "ready" and not path_for(ident, aid, version).is_file():
        value["state"] = "missing"
    return value


# 成果发布保留原动作 `source`。宿主可提交已经下载的媒体成果。
# 进入会话锁后重新核对输入与 `expectedVersion`，再追加版本。
def publish(
    ident, body, source, *, prepared_image=None, prepared_video=None, validate_input=None
):
    title = str(body.get("title") or "成果")[:120]
    with FileLock(W.home() / ("artifact-" + ident + ".lock")):
        if validate_input:
            validate_input()
        thread = projects.conversation(ident)
        aid = body.get("artifactId")
        current = artifact(ident, aid) if aid else None
        if current and body.get("expectedVersion") != current["versions"][-1]["id"]:
            raise W.Problem("artifact_changed", "成果已有新版本，请核对后再修改", 409)
        entries = thread.get("artifacts", {})
        retained = [v for a in entries.values() for v in a["versions"]]
        if len(entries) >= 20 and not current or len(retained) >= 50:
            raise W.Problem("artifact_limit", "本对话成果或版本数已达上限", 413)
        remaining = ARTIFACT_TOTAL_BYTES - sum(v["bytes"] for v in retained)
        source_id = body.get("sourceAttachmentId")
        if source_id and body.get("text") is not None:
            raise W.Problem("invalid_artifact", "正文与源资料只能选择一种")
        extra = {}
        video = None
        if prepared_video is not None:
            from .video_frames import valid_signature

            video = Path(prepared_video)
            with io_path(video).open("rb") as handle:
                if not valid_signature("mp4", handle.read(8)):
                    raise W.Problem("invalid_video_output", "视频成果必须为 MP4")
                handle.seek(0)
                size, digest = _video_digest(handle, remaining)
            mime, extension = "video/mp4", ".mp4"
        elif prepared_image is not None:
            data, mime, extra = prepared_image
            if mime not in {"image/png", "image/jpeg"} or len(data) > 2 * 1024 * 1024:
                raise W.Problem(
                    "invalid_image_output", "图片处理输出格式或体积超限", 413
                )
            extension = ".png" if mime == "image/png" else ".jpg"
        elif source_id:
            item = thread.get("attachments", {}).get(source_id)
            selected = thread.get("resourceIds", [])
            if source.get("actor") == "agent":
                selected = [
                    r["id"]
                    for r in thread.get("resourceSnapshot", {}).get("resources", [])
                ]
            if not item or source_id not in selected or item["permission"] != "read":
                raise W.Problem("resource_denied", "输入资料未获本轮读取授权", 403)
            if item["mime"] not in {
                "image/png",
                "image/jpeg",
                "text/plain",
                "text/markdown",
            }:
                raise W.Problem("unsupported_artifact", "此资料请使用另存原件")
            candidate = W.file_path({"path": item["path"]}, item["file"])
            if candidate.stat().st_size > 2 * 1024 * 1024:
                raise W.Problem("artifact_limit", "资料过大", 413)
            data = candidate.read_bytes()
            if W.digest(data) != item["hash"]:
                raise W.Problem("resource_changed", "输入资料已变化", 409)
            mime = item["mime"]
            extension = {
                "image/png": ".png",
                "image/jpeg": ".jpg",
                "text/plain": ".txt",
                "text/markdown": ".md",
            }[mime]
            extra = {"inputResource": {"id": source_id, "hash": item["hash"]}}
            for key in ("width", "height"):
                if key in item:
                    extra[key] = item[key]
        else:
            text = body.get("text")
            if not isinstance(text, str) or not text.strip() or "\x00" in text:
                raise W.Problem("invalid_artifact", "请输入成果正文")
            data = text.encode("utf-8")
            if len(data) > 1024 * 1024:
                raise W.Problem("artifact_limit", "文本成果最多 1 MiB", 413)
            form = str(body.get("format", "markdown") or "markdown").strip().lower()
            text_formats = {
                "markdown": ("text/markdown", ".md"),
                "md": ("text/markdown", ".md"),
                "text": ("text/plain", ".txt"),
                "txt": ("text/plain", ".txt"),
                "html": ("text/html", ".html"),
                "svg": ("image/svg+xml", ".svg"),
                "json": ("application/json", ".json"),
                "csv": ("text/csv", ".csv"),
            }
            if form not in text_formats:
                raise W.Problem("invalid_format", "成果格式必须是 Markdown、纯文本、HTML、SVG、JSON 或 CSV")
            mime, extension = text_formats[form]
        if video is None:
            size, digest = len(data), W.digest(data)
        if size > remaining:
            raise W.Problem("artifact_limit", "成果保留体积已达上限", 413)
        aid = aid or uuid.uuid4().hex
        version = {
            "id": uuid.uuid4().hex,
            "hash": digest,
            "bytes": size,
            "mime": mime,
            "extension": extension,
            "created": time.time(),
            "source": dict(source, taskId=thread["taskId"], threadId=ident),
            "state": "creating",
            "producer": {"pid": os.getpid(), "identity": RT.identity(os.getpid())},
            **extra,
        }
        version["title"] = title
        destination = path_for(ident, aid, version)
        destination.parent.mkdir(parents=True, exist_ok=True)

        def reserve(registry):
            artifacts = registry["threads"][ident].setdefault("artifacts", {})
            item = artifacts.setdefault(
                aid, {"id": aid, "title": title, "permission": "read", "versions": []}
            )
            item["title"] = title
            item["versions"].append(version)

        W.change_registry(reserve)
        try:
            with destination.open("xb") as handle:
                if video is None:
                    handle.write(data)
                else:
                    with io_path(video).open("rb") as stream:
                        if _video_digest(stream, size, handle) != (size, digest):
                            raise W.Problem("artifact_changed", "视频成果在保存时已变化", 409)
                handle.flush()
                os.fsync(handle.fileno())
            W.change_registry(
                lambda registry: registry["threads"][ident]["artifacts"][aid][
                    "versions"
                ][-1].update(state="ready")
            )
            version = dict(version, state="ready")
            try:
                if thread.get("sessionDir"):
                    from . import session_folders
                    session_folders.sync_conversation_assets(ident)
            except Exception:
                pass
        except Exception as error:
            destination.unlink(missing_ok=True)
            W.change_registry(
                lambda registry: registry["threads"][ident]["artifacts"][aid][
                    "versions"
                ][-1].update(state="failed", error=str(error)[:300])
            )
            raise
        return {"id": aid, "title": title, "version": version}


# 只读定位已鉴权的视频成果磁盘路径，供流式票据签发复用，不修改既有读取/下载接口。
def resolve_video_version(ident, aid, vid):
    from . import media_stream

    item = artifact(ident, aid)
    version = next((v for v in item["versions"] if v["id"] == vid), None)
    if not version:
        raise W.Problem("not_found", "成果版本不存在", 404)
    projected = project_version(ident, aid, version)
    if projected["state"] != "ready":
        raise W.Problem(
            "artifact_unavailable",
            "成果状态为 " + projected["state"] + "，不能作为完整交付读取",
            409,
        )
    file = path_for(ident, aid, version)
    media_stream.check_no_link_or_junction(file, stop_at=W.home() / "artifacts")
    mime = media_stream.video_mime_for_path(file, explicit_mime=version.get("mime"))
    if not mime:
        raise W.Problem("unsupported_media_type", "该成果不是支持流式播放的视频文件", 415)
    try:
        size_on_disk = file.stat().st_size
    except OSError as exc:
        raise W.Problem("artifact_unavailable", "成果文件不存在或不可读取", 404) from exc
    if size_on_disk != version["bytes"]:
        raise W.Problem("artifact_changed", "成果文件已变化", 409)
    with io_path(file).open("rb") as handle:
        if _video_digest(handle, version["bytes"]) != (version["bytes"], version["hash"]):
            raise W.Problem("artifact_changed", "成果内容与已登记版本不一致", 409)
    artifact(ident, aid)
    title = version.get("title", item["title"])
    return {
        "id": aid,
        "versionId": version["id"],
        "title": title,
        "fileName": title + version["extension"],
        "mime": mime,
        "path": file,
        "bytes": version["bytes"],
        "version": projected,
    }


# 按成果和版本读取已保留内容，每次检查读取授权和内容哈希。
def read_version(ident, aid, vid, download=False, *, media_offset=None):
    item = artifact(ident, aid)
    version = next((v for v in item["versions"] if v["id"] == vid), None)
    if not version:
        raise W.Problem("not_found", "成果版本不存在", 404)
    projected = project_version(ident, aid, version)
    if projected["state"] != "ready":
        raise W.Problem(
            "artifact_unavailable",
            "成果状态为 " + projected["state"] + "，不能作为完整交付读取",
            409,
        )
    file = path_for(ident, aid, version)
    if file.stat().st_size != version["bytes"]:
        raise W.Problem("artifact_changed", "成果文件已变化", 409)
    title = version.get("title", item["title"])
    result = {
        "id": aid,
        "title": title,
        "version": projected,
        "fileName": title + version["extension"],
    }
    if version["mime"] == "video/mp4":
        if media_offset is not None and not 0 <= media_offset < version["bytes"]:
            raise W.Problem("invalid_cursor", "视频读取偏移无效")
        with file.open("rb") as handle:
            if _video_digest(handle, version["bytes"]) != (version["bytes"], version["hash"]):
                raise W.Problem("artifact_changed", "成果内容与已登记版本不一致", 409)
            if media_offset is not None:
                handle.seek(media_offset)
                chunk = handle.read(VIDEO_CHUNK_BYTES)
                end = media_offset + len(chunk)
                result.update(data=base64.b64encode(chunk).decode(), byteOffset=media_offset,
                              nextByteOffset=end if end < version["bytes"] else None)
        artifact(ident, aid)
        if download:
            result["protectedRoot"] = str(W.home().resolve())
        return result
    if media_offset is not None:
        raise W.Problem("invalid_cursor", "此成果不支持视频读取偏移")
    data = file.read_bytes()
    if W.digest(data) != version["hash"]:
        raise W.Problem("artifact_changed", "成果内容与已登记版本不一致", 409)
    if download:
        result.update(
            data=base64.b64encode(data).decode(), protectedRoot=str(W.home().resolve())
        )
    elif version["mime"].startswith("image/"):
        result["dataUrl"] = (
            "data:" + version["mime"] + ";base64," + base64.b64encode(data).decode()
        )
        if version["mime"] == "image/svg+xml":
            try:
                result["text"] = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                pass
    else:
        result["text"] = data.decode("utf-8-sig")
    return result


# 从 `tools.current_call` 取得实际动作会话，确认宿主和子任务归属后再发布。
def tool_publish(root, body):
    from .tools import current_call

    context = current_call()
    if not context:
        return {"ok": False, "error": "成果必须关联实际工具动作"}
    data = W.registry()
    for thread in data["threads"].values():
        workspace = data["workspaces"].get(thread["workspaceId"], {})
        if (
            thread.get("projectless")
            and Path(workspace.get("path", "")).resolve() == Path(root).resolve()
            and thread["id"] == context["sessionId"]
        ):
            try:
                from .subtasks import validate_child

                return dict(
                    publish(
                        thread["id"],
                        body,
                        dict(context, actor="agent"),
                        validate_input=lambda: validate_child(thread["id"]),
                    ),
                    ok=True,
                )
            except W.Problem as error:
                return {"ok": False, "code": error.code, "error": error.message}
    return {"ok": False, "error": "此工具无权写入当前会话成果"}


def list_session_artifacts(ident, *, limit=20):
    """列出本会话内所有已发布的成果摘要（供模型与 runtime-facts 快速找回，不泄露撤销项内容）。"""
    items = []
    for aid, value in projects.conversation(ident).get("artifacts", {}).items():
        versions = value.get("versions") or []
        latest = versions[-1] if versions else {}
        vid = latest.get("id")
        updated_ts = (
            latest.get("created")
            or latest.get("createdAt")
            or value.get("created")
            or value.get("createdAt")
        )
        entry = {
            "id": aid,
            "title": value.get("title") or aid,
            "permission": value.get("permission", "read"),
            "versionCount": len(versions),
            "latestVersionId": vid,
            "state": latest.get("state"),
            "mime": latest.get("mime"),
            "bytes": latest.get("bytes"),
            "updatedAt": updated_ts,
        }
        if isinstance(updated_ts, (int, float)) and updated_ts > 0:
            entry["updatedAtLocal"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(updated_ts))
        if vid and latest.get("state") == "ready" and value.get("permission", "read") == "read":
            entry["ref"] = f"retained-output:{aid}/{vid}"
        items.append(entry)
    items.sort(key=lambda r: float(r.get("updatedAt") or 0), reverse=True)
    return items[: max(1, int(limit))]


# `tools.current_call` 提供实际工具会话。
# 先核对 `root` 与会话工作区，再按成果和版本读回；有子任务时还经 `subtasks.py` 核验归属。
def tool_read(root, aid=None, vid=None, offset=0, video=None):
    from .tools import current_call

    context = current_call()
    if not context:
        return {"ok": False, "error": "读取成果必须关联实际会话"}
    data = W.registry()
    thread = data["threads"].get(context["sessionId"])
    if (
        not thread
        or not thread.get("projectless")
        or Path(data["workspaces"][thread["workspaceId"]]["path"]).resolve()
        != Path(root).resolve()
    ):
        return {"ok": False, "error": "成果不属于此会话"}
    try:
        from .subtasks import validate_child

        validate_child(thread["id"])
        if aid is None or (isinstance(aid, str) and not aid.strip()):
            listed = list_session_artifacts(thread["id"], limit=50)
            return {"ok": True, "count": len(listed), "artifacts": listed}
        item = artifact(thread["id"], aid)
        vid = vid or item["versions"][-1]["id"]
        value = read_version(thread["id"], aid, vid)
        if value["version"]["mime"] == "video/mp4":
            from . import video_frames

            target_file = path_for(thread["id"], aid, value["version"])
            return video_frames.read_artifact(
                thread["id"], aid, value["title"], value["version"], target_file, video=video
            )
        if video is not None:
            raise W.Problem("invalid_video_range", "video 抽帧参数仅适用于 MP4 视频成果")
        if value["version"]["mime"].startswith("image/"):
            return {
                "ok": True,
                "id": aid,
                "version": value["version"],
                "image": {
                    "name": value["title"],
                    "data_url": value["dataUrl"],
                    "bytes": value["version"]["bytes"],
                    "source": {"artifactId": aid},
                },
            }
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise W.Problem("invalid_cursor", "文字偏移无效")
        text = value["text"]
        return {
            "ok": True,
            "id": aid,
            "version": value["version"],
            "text": text[offset : offset + 4000],
            "totalChars": len(text),
            "nextOffset": offset + 4000 if offset + 4000 < len(text) else None,
        }
    except W.Problem as error:
        return {"ok": False, "code": error.code, "error": error.message}


def tool_export_to_project(
    root,
    artifact_id,
    relative_path,
    version_id=None,
    resource_id=None,
    replace_existing=False,
    frame_seconds=None,
):
    """在标准写入与可回滚暂存护栏下，将已就绪会话成果（或 MP4 成果的指定封面帧）导出到项目路径。"""
    from . import code_service, permissions, project_download, project_task_view, video_frames
    from .tools import current_call, current_stop

    context = current_call()
    if not context:
        return {"ok": False, "code": "identity_required", "error": "导出成果必须关联实际会话动作"}
    if type(replace_existing) is not bool:
        return {"ok": False, "code": "invalid_arguments", "error": "replace_existing 须为布尔值"}
    if not isinstance(relative_path, str) or not relative_path.strip():
        return {"ok": False, "code": "invalid_arguments", "error": "请提供有效的项目相对目标路径"}
    try:
        ident = context["sessionId"]
        data = W.registry()
        thread = data["threads"].get(ident)
        if (
            not thread
            or not thread.get("projectless")
            or not project_download.accepts_thread(thread)
            or Path(data["workspaces"][thread["workspaceId"]]["path"]).resolve()
            != Path(root).resolve()
        ):
            raise W.Problem("export_scope", "当前会话无权导出成果到项目", 403)
        item = artifact(ident, artifact_id)
        vid = version_id or item["versions"][-1]["id"]
        checked = read_version(ident, artifact_id, vid)
        version = checked["version"]
        src_file = path_for(ident, artifact_id, version)

        rid = resource_id
        if not rid:
            writable = [
                r["id"]
                for r in projects.scope(ident).get("resources", [])
                if r.get("kind") == "code" and r.get("permission") == "read" and r.get("write")
            ]
            if len(writable) == 1:
                rid = writable[0]
            else:
                raise W.Problem("resource_required", "当前会话存在多个或零个可写代码资源，请显式传入 resource_id")

        extracted_frame = None
        if frame_seconds is not None:
            if version["mime"] != "video/mp4":
                raise W.Problem("invalid_video_range", "frame_seconds 仅适用于 MP4 视频成果")
            out_fmt = "PNG" if Path(relative_path).suffix.lower() == ".png" else "JPEG"
            extracted_frame = video_frames.extract_artifact_frame(
                src_file, version, frame_seconds, output_format=out_fmt
            )

        with project_task_view.action_gate(rid):
            thread, resource, ws, owner = code_service.context_resource(root, rid, "write")
            if not owner.get("nativeExecutor") or owner.get("role") != "executor":
                raise W.Problem("export_scope", "导出成果需要当前会话的执行写入权限", 403)
            view = project_task_view.for_action(root, thread, resource, ws, owner, "write", force_stage=True)
            if view is None:
                raise W.Problem("export_scope", "当前运行没有项目暂存区", 403)
            try:
                name = view.normalize(relative_path)
            except PermissionError as err:
                raise W.Problem("export_destination_denied", "目标路径受保护，未导出成果", 403) from err
            try:
                previous = view.download_base(name)
            except FileNotFoundError as err:
                raise W.Problem("export_directory_missing", "目标父目录不存在，请先在项目中建立目录或修改路径", 404) from err
            if previous is not None and not replace_existing:
                raise W.Problem("export_file_exists", "目标文件已存在；覆盖已有文件须显式传 replace_existing=true", 409)

            perm_rev = permissions.profile(ident)["revision"]
            stop = current_stop()

            def live():
                if (stop and stop()) or permissions.profile(ident)["revision"] != perm_rev:
                    raise W.Problem("approval_revoked", "导出已停止或权限已变化，项目原件未改动", 403)
                view.guard()
                code_service.context_resource(root, rid, "write", register_workspace=False)

            permissions.authorize(
                dict(
                    kind="export-artifact",
                    artifactId=artifact_id,
                    versionId=vid,
                    destination=name,
                    resourceId=rid,
                    replaceExisting=replace_existing,
                    **({"frameSeconds": float(frame_seconds)} if frame_seconds is not None else {}),
                ),
                validate_live=live,
            )
            live()
            if extracted_frame is not None:
                payload_bytes = extracted_frame["data"]
                expected_sha = W.digest(payload_bytes)
                view.download_space(len(payload_bytes), 0, view.download_backup_bytes(name))
                size, digest = view.receive_file(name, previous, [payload_bytes], live, expected_sha)
            else:
                expected_sha = version["hash"]
                view.download_space(version["bytes"], 0, view.download_backup_bytes(name))

                def _file_chunks():
                    with io_path(src_file).open("rb") as handle:
                        while block := handle.read(256 * 1024):
                            live()
                            yield block

                size, digest = view.receive_file(name, previous, _file_chunks(), live, expected_sha)
            out = dict(
                ok=True,
                state="staged",
                staged=True,
                resourceId=rid,
                path=name,
                bytes=size,
                sha256=digest,
                sourceArtifact=dict(id=artifact_id, versionId=vid, mime=version["mime"]),
                projectRevision=view.revision(),
                note="已写入本轮可回滚暂存区，正常收尾时写回项目目录。",
            )
            if extracted_frame is not None:
                out["extractedFrame"] = dict(
                    format=extracted_frame["format"],
                    width=extracted_frame["width"],
                    height=extracted_frame["height"],
                    frames=extracted_frame["frames"],
                )
            return out
    except W.Problem as error:
        return {"ok": False, "code": error.code, "error": error.message}


# 按会话处理列出、发布、版本预览、比较和授权。预览偏移以字符计，比较结果按行数和字符上限截断。
def route(ident, parts, method, query, body, sv=None):
    if not parts:
        if method == "POST":
            return 200, publish(
                ident,
                body,
                {
                    "actor": "user",
                    "actionId": body.get("_request_id") or "user-" + uuid.uuid4().hex,
                    "runId": None,
                },
            )
        values = []
        for value in projects.conversation(ident).get("artifacts", {}).values():
            values.append(
                dict(
                    value,
                    versions=[
                        project_version(ident, value["id"], v)
                        for v in value["versions"]
                    ],
                )
            )
        video_jobs = []
        if sv is not None and hasattr(sv, "_resolve_sid"):
            directory = sv._resolve_sid(ident)
            if directory is not None:
                from . import imagine_jobs
                try:
                    video_jobs = imagine_jobs.list_jobs(ident, directory, limit=30)["jobs"]
                except (OSError, W.Problem):
                    video_jobs = []
        return 200, {"artifacts": values, "videoJobs": video_jobs}
    aid = parts[0]
    if len(parts) == 3 and parts[1] == "versions" and method == "GET":
        download = (query.get("download") or [""])[0] == "1"
        try:
            media_offset = int(query["mediaOffset"][0]) if "mediaOffset" in query else None
        except (ValueError, TypeError, IndexError):
            raise W.Problem("invalid_cursor", "视频读取偏移无效")
        value = read_version(ident, aid, parts[2], download, media_offset=media_offset)
        if not download and "text" in value:
            try:
                offset = max(0, int((query.get("offset") or ["0"])[0]))
            except (ValueError, TypeError):
                raise W.Problem("invalid_cursor", "成果预览偏移无效")
            text = value["text"]
            value.update(
                text=text[offset : offset + 8000],
                totalChars=len(text),
                offset=offset,
                nextOffset=offset + 8000 if offset + 8000 < len(text) else None,
            )
        return 200, value
    if len(parts) == 2 and parts[1] == "compare" and method == "POST":
        left = read_version(ident, aid, body["left"])
        right = read_version(ident, aid, body["right"])

        # 归一比较的字符和行数上限，原文是否超出上限由 `truncated` 表示。
        def lines(value):
            return value[:60000].splitlines(True)[:500]

        lt = left.get("text", "")
        rt = right.get("text", "")
        ll = lines(lt)
        rl = lines(rt)
        diff = "".join(
            difflib.unified_diff(ll, rl, fromfile=body["left"], tofile=body["right"])
        )
        truncated = len(diff) > 100000 or "".join(ll) != lt or "".join(rl) != rt
        for value in (left, right):
            if "text" in value:
                text = value["text"]
                value.update(
                    text=text[:8000],
                    totalChars=len(text),
                    nextOffset=8000 if len(text) > 8000 else None,
                )
        return 200, {
            "left": left,
            "right": right,
            "diff": diff[:100000],
            "truncated": truncated,
        }
    if len(parts) == 2 and parts[1] == "permission" and method == "POST":
        value = body.get("permission")
        if (
            value not in {"none", "read"}
            or value == "read"
            and body.get("confirm") is not True
        ):
            raise W.Problem("confirmation", "恢复成果读取需要明确确认")
        if aid not in projects.conversation(ident).get("artifacts", {}):
            raise W.Problem("not_found", "成果不存在", 404)
        W.change_registry(
            lambda data: data["threads"][ident]["artifacts"][aid].update(
                permission=value
            )
        )
        return 200, {"ok": True}
    raise W.Problem("not_found", "没有这个成果接口", 404)
