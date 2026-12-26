"""Bounded, validated imports owned by one conversation; no arbitrary paths."""

# 主要引用方包括 `workbench.py` 和 `projects.py`。

import base64
import binascii
from io import BytesIO
import os
from pathlib import Path
from subprocess import TimeoutExpired
import time
import uuid
import warnings
import re
from . import attachment_references, documents, projects, video_frames, workbench as W
from .attachment_references import verify as verify_reference
from .windows_paths import io_path, resolve_path

REVOCATION_NOTICE_LIMIT = 20
PER_MESSAGE_ATTACHMENT_LIMIT = 20
DEFAULT_ATTACHMENT_COUNT = 1000
MAX_ATTACHMENT_COUNT_CAP = 100_000
DEFAULT_DIRECT_BYTES = 2 * 1024 * 1024
MAX_DIRECT_BYTES_CAP = 2 * 1024 * 1024
DEFAULT_TOTAL_DIRECT_BYTES = 1024 * 1024 * 1024
MAX_TOTAL_DIRECT_BYTES_CAP = 8 * 1024 * 1024 * 1024
DEFAULT_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_PIXELS_CAP = 20_000_000
DEFAULT_TOTAL_PIXELS = 4_000_000_000
MAX_TOTAL_PIXELS_CAP = 100_000_000_000
REGISTRY_TEXT_PREVIEW_CHARS = 500


def message_attachments(ident, ids):
    """Resolve an explicit message selection to public, conversation-local metadata."""
    if ids is None:
        return []
    if not isinstance(ids, list):
        raise W.Problem("invalid_attachment_selection", "消息附件选择无效")
    if len(ids) > PER_MESSAGE_ATTACHMENT_LIMIT:
        raise W.Problem(
            "invalid_attachment_selection",
            f"单条消息最多附带 {PER_MESSAGE_ATTACHMENT_LIMIT} 个附件，请取消部分勾选后分批发送",
        )
    if (any(not isinstance(rid, str) or not re.fullmatch(r"[a-fA-F0-9-]{32,36}", rid) for rid in ids)
            or len(set(ids)) != len(ids)):
        raise W.Problem("invalid_attachment_selection", "消息附件选择无效")
    if not ids:
        return []
    thread = projects.conversation(ident)
    readable = {resource["id"] for resource in projects.scope(ident)["resources"]
                if resource["kind"] == "attachment" and resource["permission"] == "read"}
    result = []
    for rid in ids:
        item = thread.get("attachments", {}).get(rid)
        if not item or item.get("status") != "ready" or rid not in readable:
            raise W.Problem("attachment_unavailable", "消息中的附件已移除或不可用，请重新选择", 409)
        if attachment_references.is_reference(item) or attachment_references.is_streamed_copy(item):
            verify_reference(item)
        fields = ("id", "name", "mime", "bytes", "width", "height", "copiedFrom")
        result.append({**{key: item[key] for key in fields if key in item},
                       **({"storage": item["storage"]} if attachment_references.is_reference(item) else {})})
    return result


def message_images(ident, selected, run_id):
    """Read the images from this send, using the normal project scope and content checks."""
    from . import image_evidence

    images = []
    for item in selected:
        if item["mime"] not in image_evidence.SUPPORTED_MIMES:
            continue
        payload = projects.read_resource(ident, item["id"])["image"]
        message = image_evidence.model_message(payload, item["id"], run_id)
        message.image_action["attachment"] = True
        images.append(message)
    return images


def check_submission_access(body):
    """Recheck one send at dispatch, including after a potentially long auxiliary summary."""
    ids = [rid for parts in getattr(body, "parts", {}).values()
           for kind, rid in parts if kind == "submissionAttachment"]
    if ids:
        from .context_inspection import active_request
        from .context_manager import ContextBlocked
        owner = active_request.get()
        if owner is None:
            raise ContextBlocked("无法核对本次发送的附件所属会话。")
        try:
            message_attachments(Path(owner[0].dir).name, ids)
        except W.Problem as error:
            message = error.message if error.code in {"attachment_moved", "attachment_changed"} else (
                "本次发送的附件已不可读取。请移除不可读的附件后重新发送。")
            raise ContextBlocked(message) from error


# 附件上限从宿主配置读取（支持按需调低或安全上限内调高），解析失败沿用内置默认值。
def limit(name, default, *, hard_max=None):
    try:
        raw = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    cap = hard_max if hard_max is not None else max(default, 10_000)
    return max(1, min(cap, raw))


def _max_attachment_count():
    return limit("HARNESS_ATTACHMENT_COUNT", DEFAULT_ATTACHMENT_COUNT, hard_max=MAX_ATTACHMENT_COUNT_CAP)


# 将附件 ID 定位到受控的独立导入目录。
def import_directory(ident, rid):
    if not isinstance(rid, str) or not re.fullmatch(r"[a-fA-F0-9-]{32,36}", rid):
        raise W.Problem("invalid_import", "导入标识无效")
    directory = W.home().resolve() / "attachments" / ident / rid
    if directory.resolve() != directory:
        raise W.Problem("invalid_path", "资料存储路径无效", 403)
    return directory


def _reference_file(ident, body, thread):
    rid = body.get("importId")
    directory = import_directory(ident, rid)
    if "data" in body or body.get("staged") is not True:
        raise W.Problem("invalid_import", "本地引用需要由桌面重新选择文件。")
    item = attachment_references.create(body["referencePath"], rid, staged=True)
    current = thread.get("attachments", {}).get(rid)
    if current:
        if (current.get("status") == "cancelled" or not attachment_references.is_reference(current)
                or any(current[key] != item[key] for key in ("path", "file", "fileIdentity"))):
            raise W.Problem("import_conflict", "导入标识已取消或对应其他文件", 409)
        return attachment_references.public(current)
    if len(thread.get("attachments", {})) >= _max_attachment_count():
        raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)
    try:
        directory.mkdir(parents=True)
    except FileExistsError as error:
        raise W.Problem("import_unavailable", "导入已取消，请重新选择文件", 409) from error

    def add(registry):
        registry["threads"][ident].setdefault("attachments", {})[rid] = item

    W.change_registry(add)
    return attachment_references.public(item)


# `workbench.py` 的资料路由交入上传正文与导入 ID。
# 相同 ID 复用登记，暂存态关闭读取授权且解析工作随启用流转。
def _file_format(name):
    if (
        not isinstance(name, str)
        or len(name) > 160
        or not name.strip()
        or "/" in name
        or "\\" in name
        or ":" in name
        or name in {".", ".."}
    ):
        raise W.Problem("invalid_attachment", "文件名无效")
    ext = Path(name).suffix.lower()
    file_format = ext[1:]
    if getattr(os.path, "isreserved", lambda value: False)(name):
        raise W.Problem("invalid_attachment", "文件名被系统保留")
    if (
        ext not in {".txt", ".md", ".png", ".jpg", ".jpeg"}
        and file_format not in documents.FORMATS
        and file_format not in video_frames.FORMATS
    ):
        raise W.Problem(
            "unsupported_attachment", "当前支持 TXT、Markdown、PNG/JPEG、PDF、DOCX、CSV、TSV、XLSX、MP4 和 WebM"
        )
    return ext, file_format


def _import_file(ident, body):
    t = projects.conversation(ident)
    name = body.get("name")
    ext, file_format = _file_format(name)
    encoded = body.get("data")
    max_bytes = limit("HARNESS_ATTACHMENT_BYTES", DEFAULT_DIRECT_BYTES, hard_max=MAX_DIRECT_BYTES_CAP)
    if not isinstance(encoded, str) or len(encoded) > ((max_bytes + 2) // 3) * 4:
        raise W.Problem("attachment_limit", "单个资料超出导入体积上限", 413)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise W.Problem("invalid_attachment", "资料编码损坏")
    if not data or len(data) > max_bytes:
        raise W.Problem("attachment_limit", "资料为空或超出体积上限", 413)
    active = list(t.get("attachments", {}).values())
    if len(active) >= _max_attachment_count():
        raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)
    if (
        sum(
            r["bytes"]
            for r in active
            if not (attachment_references.is_reference(r) or attachment_references.is_streamed_copy(r))
        )
        + len(data)
        > limit("HARNESS_ATTACHMENT_TOTAL_BYTES", DEFAULT_TOTAL_DIRECT_BYTES, hard_max=MAX_TOTAL_DIRECT_BYTES_CAP)
    ):
        raise W.Problem("attachment_limit", "本会话直传资料总体积已达上限", 413)
    item = {
        "id": body.get("importId") or uuid.uuid4().hex,
        "name": name,
        "file": name,
        "kind": "attachment",
        "permission": "read",
        "bytes": len(data),
        "hash": W.digest(data),
        "status": "ready",
        "uploadedAt": time.time(),
    }
    root = import_directory(ident, item["id"])
    existing = t.get("attachments", {}).get(item["id"])
    if existing:
        if existing.get("status") == "cancelled":
            raise W.Problem("import_unavailable", "导入已取消，请重新选择文件", 409)
        if existing["hash"] != item["hash"] or existing["name"] != name:
            raise W.Problem("import_conflict", "导入标识对应其他内容", 409)
        return existing
    if body.get("staged") is True:
        item.update(permission="none", status="staged")
    if ext in {".txt", ".md"}:
        try:
            text = data.decode("utf-8-sig")
            if "\x00" in text:
                raise ValueError()
        except (UnicodeError, ValueError):
            raise W.Problem(
                "invalid_attachment", "文本必须是 UTF-8，且不能包含二进制内容"
            )
        item.update(
            mime="text/markdown" if ext == ".md" else "text/plain",
            preview=text[:REGISTRY_TEXT_PREVIEW_CHARS],
        )
    elif file_format in documents.FORMATS:
        if (ext == ".pdf" and b"%PDF-" not in data[:1024]) or (
            ext in {".docx", ".xlsx"} and not data.startswith(b"PK")
        ):
            raise W.Problem("invalid_document", "文件签名与文档扩展名不符")
        item["mime"] = documents.FORMATS[file_format]
    elif file_format in video_frames.FORMATS:
        if not video_frames.valid_signature(file_format, data):
            raise W.Problem("invalid_video", "视频容器与文件扩展名不符")
        item["mime"] = video_frames.FORMATS[file_format]
    else:
        try:
            from PIL import Image
        except ImportError:
            raise W.Problem("unavailable", "图片校验组件 Pillow 尚未安装", 503)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(data)) as image:
                    expected = "PNG" if ext == ".png" else "JPEG"
                    if image.format != expected:
                        raise ValueError("format")
                    width, height = image.size
                    pixels = width * height
                    if pixels > limit("HARNESS_ATTACHMENT_PIXELS", DEFAULT_IMAGE_PIXELS, hard_max=MAX_IMAGE_PIXELS_CAP) or sum(
                        r.get("pixels", 0) for r in active
                    ) + pixels > limit("HARNESS_ATTACHMENT_TOTAL_PIXELS", DEFAULT_TOTAL_PIXELS, hard_max=MAX_TOTAL_PIXELS_CAP):
                        raise W.Problem(
                            "attachment_limit", "图片尺寸或解码总预算超限", 413
                        )
                    image.verify()
                with Image.open(BytesIO(data)) as image:
                    image.load()
            item.update(
                mime="image/png" if ext == ".png" else "image/jpeg",
                width=width,
                height=height,
                pixels=pixels,
            )
        except W.Problem:
            raise
        except Exception:
            raise W.Problem("invalid_attachment", "图片损坏或与扩展名不符")
    try:
        root.mkdir(parents=True)
    except FileExistsError as error:
        raise W.Problem(
            "import_unavailable", "导入标识已取消或有未完成的记录，请重新选择文件", 409
        ) from error
    item["path"] = str(root)
    destination = root / name
    try:
        with destination.open("xb") as f:
            f.write(data)

        # 只在同一会话登记表中增加新附件，写入与登记失败时使用同一目录回收。
        def add(registry):
            thread = registry["threads"][ident]
            thread.setdefault("attachments", {})[item["id"]] = item
            if item["permission"] == "read":
                thread.setdefault("resourceIds", []).append(item["id"])

        W.change_registry(add)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    if item["mime"] in documents.FORMAT_BY_MIME and item["permission"] == "read":
        item["document"] = documents.start(ident, item["id"])
    return item


def _stream_file(ident, thread, body, action):
    from . import attachment_stream, image_evidence

    rid = body[action]
    directory = import_directory(ident, rid)
    attachments = thread.get("attachments", {})
    current = attachments.get(rid)
    if current:
        if (attachment_references.is_streamed_copy(current) and action == "streamFinish"
                and current["status"] in {"staged", "ready"}):
            verify_reference(current)
            return {"ok": True}
        raise W.Problem("import_conflict", "此导入标识已对应会话中的附件。", 409)
    if action == "streamBegin":
        name = body.get("name")
        _file_format(name)
        if len(attachments) >= _max_attachment_count():
            raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)
        return dict(attachment_stream.begin(directory, name, body.get("bytes")), ok=True)
    if action == "streamChunk":
        return dict(attachment_stream.append(directory, body.get("offset"), body.get("data")), ok=True)
    if len(attachments) >= _max_attachment_count():
        raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)
    completed = attachment_stream.finish(directory)
    path = completed["path"]
    ext, file_format = _file_format(path.name)
    mime = (documents.FORMATS.get(file_format) or video_frames.FORMATS.get(file_format)
            or {".txt": "text/plain", ".md": "text/markdown", ".png": "image/png"}.get(ext)
            or "image/jpeg")
    item = dict(id=rid, name=path.name, file=path.name, path=str(directory), kind="attachment",
                storage=attachment_references.STREAMED_COPY, mime=mime, bytes=completed["bytes"],
                hash=completed["hash"], fileIdentity=attachment_references.file_identity(completed["stat"]),
                status="staged", permission="none", uploadedAt=time.time())
    if mime.startswith("image/"):
        item.update(image_evidence.streamed_image_metadata(item))
    else:
        with path.open("rb") as stream:
            verify_reference(item, opened=stream)
            header = stream.read(1024)
        if file_format in video_frames.FORMATS and not video_frames.valid_signature(file_format, header):
            raise W.Problem("invalid_video", "视频容器与文件扩展名不符")
        if ((ext == ".pdf" and b"%PDF-" not in header)
                or (ext in {".docx", ".xlsx"} and not header.startswith(b"PK"))):
            raise W.Problem("invalid_document", "文件签名与文档扩展名不符")
    verify_reference(item)

    def add(registry):
        registry["threads"][ident].setdefault("attachments", {})[rid] = item

    W.change_registry(add)
    return {"ok": True}


def _copy_source(thread, rid):
    if not thread or not thread.get("projectless"):
        raise W.Problem("not_found", "对话不存在", 404)
    if thread.get("deletionPending"):
        raise W.Problem("archive_cleanup_pending", "会话正在删除", 409)
    source = thread.get("attachments", {}).get(rid)
    if (not source or source.get("status") != "ready" or source.get("permission") != "read"
            or rid not in thread.get("resourceIds", []) or not attachment_references.is_reference(source)):
        raise W.Problem("not_found", "要保存的原件引用不存在或不可读取。", 404)
    return source


def _saved_copy(thread, source_id):
    return next(
        (item for rid, item in thread.get("attachments", {}).items()
         if item.get("copiedFrom") == source_id and attachment_references.is_streamed_copy(item)
         and item.get("status") == "ready" and item.get("permission") == "read"
         and rid in thread.get("resourceIds", [])),
        None,
    )


def _save_copy(ident, source_id):
    """Publish a saved attachment version without holding the dispatch lock over file I/O."""
    from . import attachment_stream, image_evidence

    if not isinstance(source_id, str) or not re.fullmatch(r"[a-fA-F0-9-]{32,36}", source_id):
        raise W.Problem("invalid_attachment", "原件引用标识无效。")
    thread = projects.conversation(ident)
    source = _copy_source(thread, source_id)
    existing = _saved_copy(thread, source_id)
    if existing:
        verify_reference(existing)
        return attachment_references.public(existing)
    if len(thread.get("attachments", {})) >= _max_attachment_count():
        raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)

    rid = uuid.uuid4().hex
    directory = import_directory(ident, rid)
    name = source["file"]
    path = verify_reference(source)
    try:
        original = io_path(path).open("rb")
    except OSError as error:
        raise W.Problem("attachment_moved", "无法打开原文件，请重新定位。", 409) from error
    staged = published = False
    try:
        with original:
            verify_reference(source, opened=original)
            stamp = W.file_text_stamp(original)
            saved = attachment_stream.copy_original(directory, name, original, source["bytes"])
            staged = True
            suffix = Path(name).suffix.lower()
            mime = (documents.FORMATS.get(suffix[1:]) or video_frames.FORMATS.get(suffix[1:])
                    or image_evidence.FORMATS.get(suffix, (None, source["mime"]))[1])
            item = dict(
                id=rid, name=source["name"], file=name, path=str(directory), kind="attachment",
                storage=attachment_references.STREAMED_COPY, mime=mime, bytes=saved["bytes"],
                hash=saved["hash"], fileIdentity=attachment_references.file_identity(saved["stat"]),
                status="ready", permission="read", copiedFrom=source_id,
                uploadedAt=source.get("uploadedAt") or time.time(),
            )

            def publish(registry):
                current = registry["threads"].get(ident)
                refreshed = _copy_source(current, source_id)
                if any(refreshed[key] != source[key] for key in ("path", "file", "fileIdentity", "hash")):
                    raise W.Problem("attachment_changed", "本地原文件已变化，请重新选择。", 409)
                existing = _saved_copy(current, source_id)
                if existing:
                    verify_reference(existing)
                    return existing
                attachments = current.setdefault("attachments", {})
                if len(attachments) >= _max_attachment_count():
                    raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)
                verify_reference(refreshed, opened=original)
                if W.file_text_stamp(original) != stamp:
                    raise W.Problem("attachment_changed", "本地原文件已变化，请重新选择。", 409)
                verify_reference(item)
                attachments[rid] = item
                current.setdefault("resourceIds", []).append(rid)
                return item

            with W._lock:
                copy = W.change_registry(publish)
                published = copy["id"] == rid
                if published and mime in documents.FORMAT_BY_MIME:
                    try:
                        copy["document"] = documents.start(ident, rid)
                    except W.Problem:
                        # The archived bytes remain available if parsing must be retried.
                        copy = W.registry()["threads"].get(ident, {}).get("attachments", {}).get(rid, copy)
                return attachment_references.public(copy)
    finally:
        if staged and not published:
            attachment_stream.discard_copy(directory, name, saved["stat"])


def _download_item(thread, rid):
    item = thread.get("attachments", {}).get(rid)
    if not item or item["permission"] != "read":
        raise W.Problem("not_found", "资料不存在或已移除", 404)
    return item


def _download_chunk(ident, rid, raw_offset):
    from .attachment_stream import CHUNK_BYTES

    # Each page uses the same conversation lock as removal. No chunk is served
    # against a stale grant, and the opened file must still be the imported copy.
    with W._lock:
        item = _download_item(projects.conversation(ident), rid)
        if not attachment_references.is_streamed_copy(item):
            raise W.Problem("invalid_download", "该资料不支持分块导出。", 409)
        offset = int(raw_offset) if re.fullmatch(r"[0-9]{1,16}", raw_offset) else -1
        if not 0 <= offset < item["bytes"]:
            raise W.Problem("invalid_download_offset", "资料导出位置无效。", 416)
        size = min(CHUNK_BYTES, item["bytes"] - offset)
        try:
            with io_path(verify_reference(item)).open("rb") as source:
                verify_reference(item, opened=source)
                source.seek(offset)
                data = source.read(size)
                verify_reference(item, opened=source)
        except OSError as error:
            raise W.Problem("resource_changed", "会话附件已不可读，请重新导入。", 409) from error
        if len(data) != size:
            raise W.Problem("resource_changed", "会话附件已变化，请重新导入。", 409)
        return 200, {
            "data": base64.b64encode(data).decode("ascii"),
            "hash": item["hash"],
            "nextOffset": offset + size,
        }


# streamFinish 使用 streamBegin 分配的导入 ID；ready=True 时登记副本的同时选入会话。
def _finish_stream(ident, body):
    from . import attachment_stream, image_evidence

    rid = body["streamFinish"]
    ready = body.get("ready") is True
    directory = import_directory(ident, rid)
    with W._lock:
        thread = projects.conversation(ident)
        attachments = thread.get("attachments", {})
        current = attachments.get(rid)
        if current:
            if (attachment_references.is_streamed_copy(current)
                    and current["status"] in {"staged", "ready"}):
                verify_reference(current)
                if ready and current["status"] != "ready":
                    def activate_existing(data):
                        th = data["threads"][ident]
                        entry = th["attachments"][rid]
                        entry.update(status="ready", permission="read")
                        th["resourceIds"] = list(dict.fromkeys(th.get("resourceIds", []) + [rid]))
                        return entry
                    entry = W.change_registry(activate_existing)
                    if entry["mime"] in documents.FORMAT_BY_MIME:
                        entry["document"] = documents.start(ident, rid)
                    return attachment_references.public(entry)
                return attachment_references.public(current) if ready else {"ok": True}
            raise W.Problem("import_conflict", "此导入标识已对应会话中的附件。", 409)
        if len(attachments) >= _max_attachment_count():
            raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)

    completed = attachment_stream.finish(directory)
    path = completed["path"]
    ext, file_format = _file_format(path.name)
    mime = (documents.FORMATS.get(file_format) or video_frames.FORMATS.get(file_format)
            or {".txt": "text/plain", ".md": "text/markdown", ".png": "image/png"}.get(ext)
            or "image/jpeg")
    item = dict(id=rid, name=path.name, file=path.name, path=str(directory), kind="attachment",
                storage=attachment_references.STREAMED_COPY, mime=mime, bytes=completed["bytes"],
                hash=completed["hash"], fileIdentity=attachment_references.file_identity(completed["stat"]),
                status="ready" if ready else "staged", permission="read" if ready else "none",
                uploadedAt=time.time())
    if mime.startswith("image/"):
        item.update(image_evidence.streamed_image_metadata(item))
    else:
        with path.open("rb") as stream:
            verify_reference(item, opened=stream)
            header = stream.read(1024)
        if file_format in video_frames.FORMATS and not video_frames.valid_signature(file_format, header):
            raise W.Problem("invalid_video", "视频容器与文件扩展名不符")
        if ((ext == ".pdf" and b"%PDF-" not in header)
                or (ext in {".docx", ".xlsx"} and not header.startswith(b"PK"))):
            raise W.Problem("invalid_document", "文件签名与文档扩展名不符")
    verify_reference(item)

    def add(registry):
        th = registry["threads"].get(ident)
        if not th or th.get("deletionPending"):
            raise W.Problem("not_found", "对话不存在或正在删除", 404)
        existing = th.get("attachments", {}).get(rid)
        if existing:
            if (attachment_references.is_streamed_copy(existing)
                    and existing["status"] in {"staged", "ready"}):
                verify_reference(existing)
                activated = ready and existing["status"] != "ready"
                if activated:
                    existing.update(status="ready", permission="read")
                    th["resourceIds"] = list(dict.fromkeys(th.get("resourceIds", []) + [rid]))
                return existing, activated
            raise W.Problem("import_conflict", "此导入标识已对应会话中的附件。", 409)
        if len(th.get("attachments", {})) >= _max_attachment_count():
            raise W.Problem("attachment_limit", "本会话资料数量已达上限", 413)
        if not attachment_stream.is_pending(directory):
            raise W.Problem("import_unavailable", "导入已取消，请重新选择文件", 409)
        verify_reference(item)
        th.setdefault("attachments", {})[rid] = item
        if ready:
            th["resourceIds"] = list(dict.fromkeys(th.get("resourceIds", []) + [rid]))
        return item, ready

    with W._lock:
        entry, activated = W.change_registry(add)
        if activated and entry["mime"] in documents.FORMAT_BY_MIME:
            entry["document"] = documents.start(ident, rid)
        return attachment_references.public(entry) if ready else {"ok": True}


# preview 是会话附件 ID，thumbnail 仅决定返回缩略图还是预览图。
def _preview_attachment(ident, body):
    rid = body["preview"]
    with W._lock:
        item = _download_item(projects.conversation(ident), rid)
    payload = _read_preview(ident, item, body)
    with W._lock:
        current = _download_item(projects.conversation(ident), rid)
        if (any(item.get(key) != current.get(key) for key in ("path", "file", "hash", "fileIdentity"))
                or item.get("document", {}).get("attempt") != current.get("document", {}).get("attempt")):
            raise W.Problem("resource_changed", "资料在读取期间已变化，请重新打开预览", 409)
    return payload


def _read_preview(ident, item, body):
    if item["mime"] in documents.FORMAT_BY_MIME:
        return documents.read(ident, item, body.get("locator"), body.get("offset", 0))
    if item["mime"] in video_frames.FORMAT_BY_MIME:
        raise W.Problem("video_range_required", "请在会话中指定时间点或时间段读取视频画面")
    if attachment_references.is_reference(item) or attachment_references.is_streamed_copy(item):
        from . import image_evidence

        if item["mime"] in image_evidence.SUPPORTED_MIMES:
            image = image_evidence.read_streamed(item, thumbnail=body.get("thumbnail") is True)
            return {"dataUrl": image["data_url"]}
        page = attachment_references.read(item, body.get("offset", 0))
        return {"text": page.get("text", ""), "nextOffset": page["nextOffset"]}
    if item["mime"].startswith("image/"):
        from . import image_evidence

        candidate = W.file_path({"path": item["path"]}, item["file"])
        with candidate.open("rb") as source:
            data = source.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024 or W.digest(data) != item["hash"]:
            raise W.Problem("resource_changed", "资料已变化，请重新导入", 409)
        mime = item["mime"]
        if body.get("thumbnail") is True:
            fmt = "PNG" if mime == "image/png" else "JPEG"
            try:
                data = image_evidence.cached_thumbnail(item["hash"], data, fmt)
            except (OSError, ValueError) as error:
                raise W.Problem("invalid_attachment", "图片预览不可用", 415) from error
            mime = "image/png"
        return {"dataUrl": image_evidence.data_url(data, mime)}
    if not item["mime"].startswith("text/"):
        return {"text": item.get("preview", ""), "nextOffset": None}
    offset = body.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise W.Problem("invalid_offset", "请提供有效的文件读取位置。")
    with W.text_file_snapshot({"path": item["path"]}, item["file"]) as (stream, _, size):
        if size > W.LIMIT or W.digest(stream.read(W.LIMIT + 1)) != item["hash"]:
            raise W.Problem("resource_changed", "资料已变化，请重新导入", 409)
        if offset > size:
            raise W.Problem("invalid_offset", "读取位置超过文件末尾。")
        page = W._page_contents(stream, offset, size, "page")
    return {"text": page["text"], "nextOffset": page["nextOffset"] if page["hasMore"] else None}


# The outer dispatch and this route share the same classification so mixed
# requests cannot enter a mutating handler without its normal lock.
def unlocked_post_action(body):
    if "saveCopy" in body:
        return "saveCopy"
    if "streamFinish" in body and not (set(body) & {"streamBegin", "streamChunk"}):
        return "streamFinish"
    if body.get("preview") and not (set(body) & {
        "streamBegin", "streamChunk", "streamFinish", "parse", "cancelParse",
        "activate", "remove", "referencePath", "data",
    }):
        return "preview"
    return None


# 列表读取和资料变更各有入口；发布、启用和删除共用会话锁。
def route(ident, method, body, *, query=None):
    if method == "GET":
        if query and query.get("download"):
            return _download_chunk(ident, query["download"][0], (query.get("offset") or [""])[0])
        return _route(ident, method, body)
    action = unlocked_post_action(body) if method == "POST" else None
    if "saveCopy" in body:
        if method != "POST" or set(body) - {"saveCopy", "_request_id"}:
            raise W.Problem("invalid_import", "保存副本只能指定一个原件引用。")
        return 200, _save_copy(ident, body["saveCopy"])
    if action == "streamFinish":
        return 200, _finish_stream(ident, body)
    if action == "preview":
        return 200, _preview_attachment(ident, body)
    # Publish, activate and remove against the same serialized registry view,
    # including callers that bypass the HTTP dispatch lock.
    with W._lock:
        return _route(ident, method, body)


# 根据请求选择读取、启用、移除或导入。文档重新解析与读取交给 `documents.py`。
def _route(ident, method, body):
    t = projects.conversation(ident)
    if method == "GET":
        documents.reconcile(ident)
        t = projects.conversation(ident)
        return 200, {"attachments": [attachment_references.public(item)
                                     for item in t.get("attachments", {}).values()]}
    actions = [key for key in ("streamBegin", "streamChunk", "streamFinish") if key in body]
    if actions:
        if method != "POST" or len(actions) != 1:
            raise W.Problem("invalid_import", "会话附件分块操作无效。")
        return 200, _stream_file(ident, t, body, actions[0])
    if (body.get("parse") or body.get("cancelParse")) and body.get(
        "expectedAttempt"
    ) is not None:
        target = t.get("attachments", {}).get(
            body.get("parse") or body.get("cancelParse")
        )
        if (
            not target
            or target.get("document", {}).get("attempt") != body["expectedAttempt"]
        ):
            raise W.Problem(
                "parse_changed", "解析任务已变化，请查看当前状态后操作", 409
            )
    if body.get("parse"):
        return 200, {"ok": True, "document": documents.start(ident, body["parse"])}
    if body.get("cancelParse"):
        documents.cancel(ident, body["cancelParse"])
        return 200, {"ok": True}
    if body.get("activate"):
        rid = body["activate"]
        item = t.get("attachments", {}).get(rid)
        if not item or item.get("status") == "cancelled":
            raise W.Problem("not_found", "导入资料不存在或已取消", 404)

        if attachment_references.is_reference(item) or attachment_references.is_streamed_copy(item):
            verify_reference(item)

        # 从原暂存 ID 激活读取权限，按当前登记状态更新。
        def activate(data):
            thread = data["threads"][ident]
            entry = thread["attachments"][rid]
            entry.update(status="ready", permission="read")
            thread["resourceIds"] = list(
                dict.fromkeys(thread.get("resourceIds", []) + [rid])
            )
            return entry

        entry = W.change_registry(activate)
        if entry["mime"] in documents.FORMAT_BY_MIME:
            entry["document"] = documents.start(ident, rid)
        return 200, attachment_references.public(entry)
    if body.get("preview"):
        return 200, _preview_attachment(ident, body)
    if body.get("download"):
        item = _download_item(t, body["download"])
        if attachment_references.is_reference(item):
            verify_reference(item)
            raise W.Problem("reference_download", "原文件已在本机，移出会话或另行打开原文件。", 409)
        metadata = {
            "fileName": item["name"],
            "hash": item["hash"],
            "mime": item["mime"],
            "protectedRoot": str(W.home().resolve()),
        }
        if attachment_references.is_streamed_copy(item):
            verify_reference(item)
            return 200, dict(metadata, streamed=True, bytes=item["bytes"])
        candidate = W.file_path({"path": item["path"]}, item["file"])
        with candidate.open("rb") as source:
            data = source.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise W.Problem("resource_changed", "资料体积已变化", 409)
        if W.digest(data) != item["hash"]:
            raise W.Problem("resource_changed", "资料内容已变化", 409)
        return 200, dict(metadata, data=base64.b64encode(data).decode("ascii"))
    if body.get("remove"):
        rid = body["remove"]
        if rid not in t.get("attachments", {}):
            # Removed imports keep their directory as a reservation. Reserve
            # it even if cancel arrived before the upload, across reloads.
            from . import attachment_stream

            directory = import_directory(ident, rid)
            directory.mkdir(parents=True, exist_ok=True)
            attachment_stream.cancel(directory)
            return 200, {"ok": True}

        # 查原附件 ID 后撤销，保留取消所需的会话归属核对。
        def remove(data):
            thread = data["threads"][ident]
            entry = thread["attachments"][rid]
            if entry.get("permission") == "read":
                notices = thread.setdefault("revokedAttachments", [])
                notices.append({key: entry[key] for key in ("id", "name", "mime")})
                del notices[:-REVOCATION_NOTICE_LIMIT]
            entry.update(permission="none", status="cancelled")
            entry.pop("preview", None)
            thread["resourceIds"] = [
                r for r in thread.get("resourceIds", []) if r != rid
            ]

        W.change_registry(remove)

        item = t["attachments"][rid]
        if attachment_references.is_reference(item):
            directory = import_directory(ident, rid)
            try:
                documents.cancel(ident, rid)
                W.file_path({"path": str(directory)}, "parse-result.json").unlink(missing_ok=True)
            except (OSError, TimeoutExpired) as error:
                raise W.Problem("attachment_cleanup_pending", "资料已取消，请重试清理", 409) from error
            W.change_registry(lambda data: data["threads"][ident]["attachments"].pop(rid, None))
            return 200, {"ok": True}
        attachments_root = resolve_path(W.home() / "attachments")
        expected = attachments_root / ident / rid
        candidate = Path(item["path"]) / item["file"]
        if (resolve_path(item["path"]) != resolve_path(expected)
                or not resolve_path(candidate).is_relative_to(attachments_root)):
            raise W.Problem(
                "invalid_path", "读取权限已撤销；资料存储路径变化，未删除文件", 409
            )
        try:
            documents.cancel(ident, rid)
            io_path(candidate).unlink(missing_ok=True)
            parsed = W.file_path({"path": str(expected)}, "parse-result.json")
            io_path(parsed).unlink(missing_ok=True)
        except (OSError, TimeoutExpired) as error:
            raise W.Problem("attachment_cleanup_pending", "资料已取消，请关闭占用文件的程序后重试清理", 409) from error
        if attachment_references.is_streamed_copy(item):
            from . import attachment_stream

            attachment_stream.cancel(expected)
        W.change_registry(
            lambda data: data["threads"][ident]["attachments"].pop(rid, None)
        )
        return 200, {"ok": True}
    if "referencePath" in body:
        return 200, _reference_file(ident, body, t)
    return 200, _import_file(ident, body)
