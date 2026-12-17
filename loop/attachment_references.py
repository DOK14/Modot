"""Conversation attachments that refer to one original file on this computer."""

import json
import mimetypes
import os
from pathlib import Path
import stat
import time

from . import workbench as W
from .windows_paths import io_path, resolve_path


STORAGE = "local_reference"
STREAMED_COPY = "streamed_copy"


def is_reference(item):
    return item.get("storage") == STORAGE


def is_streamed_copy(item):
    return item.get("storage") == STREAMED_COPY


def file_identity(info):
    return dict(device=info.st_dev, inode=info.st_ino, bytes=info.st_size, modifiedNs=info.st_mtime_ns)


def _checked_path(path, *, owned=False):
    from . import baseline

    if baseline.hit("read", path, scoped_app_resource=owned):
        raise W.Problem("protected_resource", "该文件属于受保护的应用数据，请选择要提供的资料。", 403)
    return path


def _moved():
    return W.Problem("attachment_moved", "本地原文件已移动、改名或不可访问。请重新定位文件，再拖入会话。", 409)


def _changed():
    return W.Problem("attachment_changed", "本地原文件已变化。请重新选择或拖入当前版本。", 409)


def verify(item, *, opened=None):
    """Check the recorded original and, when provided, the opened read handle."""
    path = Path(item["path"]) / item["file"]
    owned = is_streamed_copy(item)
    if owned and not path.is_relative_to(W.home().resolve() / "attachments"):
        raise W.Problem("invalid_path", "会话附件的存储位置无效。", 409)
    try:
        resolved = resolve_path(path, strict=True)
        info = io_path(resolved).stat()
    except (OSError, ValueError):
        if owned:
            raise W.Problem("resource_changed", "会话附件已不可读，请重新导入。", 409) from None
        raise _moved() from None
    if (resolved != path or not stat.S_ISREG(info.st_mode) or file_identity(info) != item["fileIdentity"]
            or opened is not None and file_identity(os.fstat(opened.fileno())) != item["fileIdentity"]):
        if owned:
            raise W.Problem("resource_changed", "会话附件已变化，请重新导入。", 409)
        raise _changed()
    return _checked_path(resolved, owned=owned)


def describe(item):
    """Keep attachment listing responsive after a rename or replacement."""
    if not is_reference(item) or item.get("status") == "cancelled":
        return item
    try:
        verify(item)
    except W.Problem as error:
        status = "changed" if error.code == "attachment_changed" else "moved"
        return dict(item, availability=status, availabilityMessage=error.message)
    return dict(item, availability="available")


def public(item):
    if is_streamed_copy(item):
        return {key: value for key, value in item.items() if key not in {"storage", "fileIdentity"}}
    if not is_reference(item):
        return item
    return {key: value for key, value in describe(item).items()
            if key not in {"path", "fileIdentity"}}


def create(path, ident, *, staged):
    from .documents import FORMATS as DOCUMENT_FORMATS
    from .local_file_access import _local_path
    from .video_frames import FORMATS, valid_signature

    if not isinstance(path, str) or not path or "\0" in path:
        raise W.Problem("invalid_local_path", "请重新选择要挂入会话的本机文件。")
    try:
        resolved = _checked_path(resolve_path(_local_path(path), strict=True))
        info = io_path(resolved).stat()
    except (OSError, ValueError):
        raise _moved() from None
    if not stat.S_ISREG(info.st_mode):
        raise W.Problem("invalid_local_path", "请选择要挂入会话的普通文件。")
    ext = resolved.suffix.lower().lstrip(".")
    mime = FORMATS.get(ext) or DOCUMENT_FORMATS.get(ext) or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    identity = file_identity(info)
    item = dict(id=ident, name=resolved.name, file=resolved.name, path=str(resolved.parent),
                kind="attachment", storage=STORAGE, mime=mime, bytes=info.st_size, fileIdentity=identity,
                hash=W.digest(json.dumps(identity, sort_keys=True).encode("utf-8")),
                permission="none" if staged else "read", status="staged" if staged else "ready",
                uploadedAt=time.time())
    if ext in FORMATS:
        with io_path(resolved).open("rb") as stream:
            verify(item, opened=stream)
            if not valid_signature(ext, stream.read(1024)):
                raise W.Problem("invalid_video", "视频容器与文件扩展名不符")
    return item


def read(item, offset, *, text_page=None, stopped=None):
    """Reuse bounded substantive reads for explicit text or binary requests."""
    from . import local_file_access

    if type(offset) is not int or offset < 0:
        raise W.Problem("invalid_offset", "请提供有效的文件读取位置。")
    path = verify(item)
    if text_page and ('line' in text_page or 'cursor' in text_page):
        from . import project_text

        def filtered_page(stream, start, text):
            verify(item, opened=stream)
            return local_file_access._text_page(stream, start, text)[0]

        result = project_text.read({'path': item['path']}, item['file'], text_page, stopped or (lambda: False),
                                   filter_text=filtered_page)
        return dict(result, ok=True, name=item["name"], source=dict(id=item["id"], hash=item["hash"]))
    result = local_file_access._file(path, io_path(path), offset, "text", None,
                                     verify_opened=lambda stream: verify(item, opened=stream))
    result["nextOffset"] = result.pop("next")
    return dict(result, readMode="stream", name=item["name"],
                source=dict(id=item["id"], hash=item["hash"]))
