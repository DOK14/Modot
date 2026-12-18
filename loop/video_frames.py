"""Read a video attachment as a bounded set of timestamped image evidence."""
# 主要引用方包括 `attachments.py` 和 `projects.py`。

import base64
import json
import math
import subprocess
import threading
from pathlib import Path

from . import image_evidence, parser_process, workbench as W


FORMATS = {"mp4": "video/mp4", "webm": "video/webm"}
FORMAT_BY_MIME = {mime: name for name, mime in FORMATS.items()}
_slots = threading.BoundedSemaphore(2)


def valid_signature(file_format, data):
    if file_format == "mp4":
        return data[4:8] == b"ftyp"
    return data.startswith(b"\x1a\x45\xdf\xa3") and b"\x42\x82\x84webm" in data[:1024]


def _range(value):
    invalid = W.Problem("invalid_video_range", "请提供有限的起止秒数，起点不晚于终点；每次可请求 1 至 4 帧")
    if not isinstance(value, dict) or value.keys() - {"start_seconds", "end_seconds", "frame_count"}:
        raise invalid
    start = value.get("start_seconds")
    end = value.get("end_seconds", start)
    count = value.get("frame_count", 1 if start == end else 3)
    if (type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start <= end < math.inf
            or type(count) is not int or not 1 <= count <= 4):
        raise invalid
    return dict(start_seconds=start, end_seconds=end, frame_count=1 if start == end else count)


def _decode(request, *, readonly_input=None):
    if not _slots.acquire(timeout=8):
        raise W.Problem("video_busy", "视频抽帧繁忙，请稍后重试", 429)
    process = None
    try:
        if readonly_input is None:
            process = parser_process.start("video", request)
        else:
            process = parser_process.start("video", request, readonly_input=readonly_input)
        output, _ = process.communicate(timeout=8)
        if process.returncode or len(output) > 2 * 1024 * 1024:
            raise W.Problem("video_decode_failed", "视频解析进程异常结束或触及资源限制", 409)
        return json.loads(output)
    except subprocess.TimeoutExpired as error:
        raise W.Problem("video_decode_timeout", "视频解析超过时间上限", 409) from error
    except (OSError, ValueError) as error:
        raise W.Problem("video_decode_failed", "无法读取视频原件或解码结果", 409) from error
    finally:
        try:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream:
                        stream.close()
        finally:
            _slots.release()


def read(conversation_id, attachment, path, video=None):
    file_format = FORMAT_BY_MIME[attachment["mime"]]
    query = _range(video) if video is not None else None
    request = dict(path=str(path), hash=attachment["hash"], format=file_format, video=query)
    if attachment.get("storage") in {"local_reference", "streamed_copy"}:
        with parser_process.open_attachment(attachment) as stream:
            result = _decode(request, readonly_input=stream)
    else:
        result = _decode(request)
    source = dict(resourceId=attachment["id"], root=attachment["path"], originalHash=attachment["hash"])
    # 解析器退出后再核对原附件授权，把抽帧期间的撤权落实到返回结果前。
    image_evidence.authorize(conversation_id, {"source": source})
    if not result.get("ok"):
        raise W.Problem(result["code"], result["error"], 409)
    locator = "metadata" if query is None else f'{query["start_seconds"]}–{query["end_seconds"]} s'
    payload = dict(ok=True, name=attachment["name"], durationSeconds=result["durationSeconds"],
                   source=dict(id=attachment["id"], hash=attachment["hash"], locator=locator))
    if query is None:
        return dict(payload, readKind="video_metadata", summary="查看视频信息",
                    notice="可为此附件指定 video.start_seconds、end_seconds 和 frame_count 读取画面。")
    data = base64.b64decode(result["image"], validate=True)
    width, height = image_evidence.decode(data, "JPEG")
    image = dict(name=Path(attachment["name"]).stem + " · " + locator + ".jpg", mime="image/jpeg",
                 format="JPEG", width=width, height=height, bytes=len(data), hash=W.digest(data),
                 source=source, data_url=image_evidence.data_url(data, "image/jpeg"))
    return dict(payload, readKind="video_frames", summary="读取视频画面", frames=result["frames"], image=image)


def read_artifact(conversation_id, aid, title, version, path, video=None):
    """对会话内 MP4 视频成果执行沙箱元信息查询或抽帧自检，不写回磁盘。"""
    from .windows_paths import io_path

    if version.get("mime") != "video/mp4":
        raise W.Problem("invalid_video_artifact", "仅支持对 MP4 视频成果抽帧查看")
    query = _range(video) if video is not None else None
    request = dict(hash=version["hash"], format="mp4", video=query)
    with io_path(path).open("rb") as stream:
        result = _decode(request, readonly_input=stream)
    if not result.get("ok"):
        raise W.Problem(result["code"], result["error"], 409)
    vid = version["id"]
    ref = f"retained-output:{aid}/{vid}"
    base_payload = dict(
        ok=True,
        id=aid,
        version=version,
        url=ref,
        durationSeconds=result.get("durationSeconds"),
        codec=result.get("codec"),
    )
    if query is None:
        return dict(
            base_payload,
            readKind="video_metadata",
            summary="查看视频成果信息",
            notice="可传入 video={start_seconds, end_seconds, frame_count} 抽帧查看视频画面，或用 export_artifact_to_project 导出视频/封面帧到项目目录。",
        )
    data = base64.b64decode(result["image"], validate=True)
    width, height = image_evidence.decode(data, "JPEG")
    locator = f'{query["start_seconds"]}–{query["end_seconds"]} s'
    source = dict(kind="artifact-video-frames", artifactId=aid, versionId=vid)
    image_evidence.authorize(conversation_id, {"source": source})
    image = dict(
        name=f"{title} · {locator}.jpg",
        mime="image/jpeg",
        format="JPEG",
        width=width,
        height=height,
        bytes=len(data),
        hash=W.digest(data),
        source=source,
        data_url=image_evidence.data_url(data, "image/jpeg"),
    )
    return dict(
        base_payload,
        readKind="video_frames",
        summary="抽帧自检视频成果",
        frames=result["frames"],
        image=image,
    )


def extract_artifact_frame(path, version, seconds, *, output_format="JPEG"):
    """从 MP4 成果提取单张无水印干净画面帧（用于导出封面图等）。"""
    from .windows_paths import io_path

    if type(seconds) not in (int, float) or not 0 <= seconds < math.inf:
        raise W.Problem("invalid_video_range", "frame_seconds 须为非负有限秒数")
    fmt = "PNG" if str(output_format or "").upper() == "PNG" else "JPEG"
    request = dict(
        hash=version["hash"],
        format="mp4",
        video=dict(start_seconds=float(seconds), end_seconds=float(seconds), frame_count=1, clean_frame=True, output_format=fmt),
    )
    with io_path(path).open("rb") as stream:
        result = _decode(request, readonly_input=stream)
    if not result.get("ok"):
        raise W.Problem(result["code"], result["error"], 409)
    data = base64.b64decode(result["image"], validate=True)
    width, height = image_evidence.decode(data, fmt)
    return dict(
        data=data,
        format=fmt,
        mime="image/png" if fmt == "PNG" else "image/jpeg",
        width=width,
        height=height,
        frames=result.get("frames") or [],
        durationSeconds=result.get("durationSeconds"),
    )
