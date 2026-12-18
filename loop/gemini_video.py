"""Gemini Developer API transport for Modot's request-only video parts."""

from contextlib import contextmanager
import json
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from uuid import uuid4

from . import netpath

_ORIGIN = "https://generativelanguage.googleapis.com"
_COMPAT_BASE = _ORIGIN + "/v1beta/openai"
_API = _ORIGIN + "/v1beta"
_MIMES = {"video/mp4", "video/webm"}
# The supported models publish this limit for synchronous GenerateContent.
OUTPUT_LIMIT = 65_536
# Google documents video input and GenerateContent for these text-output models.
# A gateway with an identical model ID has a different upload contract.
_MODELS = {
    "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro",
    "gemini-3-flash-preview", "gemini-3.1-pro-preview", "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash",
    "gemini-4-argon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon",
}
_FILE = re.compile(r"files/[A-Za-z0-9_-]+\Z")
_IMAGE = re.compile(r"data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=]+)\Z")


def supports(base_url, model):
    return base_url.rstrip("/") == _COMPAT_BASE and model in _MODELS


def _check_stop(should_stop):
    if should_stop is not None and should_stop():
        from .provider import Interrupted

        raise Interrupted("收到停止请求，未继续发送视频")


def _error(message, kind="video_input"):
    from .provider import ProviderError

    return ProviderError(message, kind=kind, can_fallback=kind in {"network", "server"})


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(url, api_key=None, *, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    if api_key:
        req.add_unredirected_header("X-Goog-Api-Key", api_key)
    return req


def _valid_upload_url(url):
    try:
        parsed = urlsplit(url)
    except (ValueError, AttributeError):
        return False
    return (parsed.scheme == "https" and parsed.netloc == "generativelanguage.googleapis.com"
            and parsed.path == "/upload/v1beta/files" and bool(parsed.query) and not parsed.fragment)


def video_failure(detail, status=None):
    """Recognize a typed media rejection without echoing any remote file reference."""
    if status is not None and status not in {400, 413, 415, 422}:
        return None
    if status == 415:
        return _error("Gemini 接口拒收这次视频格式")
    if not isinstance(detail, dict):
        return None
    text = " ".join(str(detail.get(key) or "")[:1000] for key in ("code", "status", "message")).lower()
    media = re.search(r"video|videometadata|video_metadata|start_offset|end_offset|content_layers", text)
    rejected = re.search(r"unsupported|not[_ -]support|doesn['’]t support|invalid|not allowed|not recognized|unknown|too large", text)
    if media and rejected:
        return _error("Gemini 接口拒收这次视频格式或时间范围")
    return None


class _Files:
    def __init__(self, provider, should_stop):
        self.key = provider.api_key
        self.opener = netpath.opener(provider.proxy, handlers=(_NoRedirect(),))
        self.timeout = provider.timeout
        self.should_stop = should_stop
        self.names = []

    def _call(self, request):
        _check_stop(self.should_stop)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.headers, response.read()
        except urllib.error.HTTPError as exc:
            from .provider import ProviderError, _kind_of

            with exc:
                try:
                    detail = json.loads(exc.read(65536)).get("error")
                except (ValueError, AttributeError, OSError):
                    detail = None
                if rejection := video_failure(detail, exc.code):
                    raise rejection from None
                kind, can_fallback = _kind_of(exc.code)
                raise ProviderError(f"Gemini 私有文件接口 HTTP {exc.code}",
                                    kind=kind, status=exc.code, can_fallback=can_fallback) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            from .provider import transport_failure

            raise transport_failure(exc) from None

    def upload(self, mime, data, authorize=None):
        if mime not in _MIMES or not isinstance(data, bytes) or not data:
            raise _error("没有可提交的 MP4 或 WebM 视频内容")
        headers, _ = self._call(_request(_ORIGIN + "/upload/v1beta/files", self.key,
            data=b'{"file":{"displayName":"Modot video"}}', headers={
                "Content-Type": "application/json",
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Type": mime,
                "X-Goog-Upload-Header-Content-Length": str(len(data)),
            }))
        upload_url = headers.get("X-Goog-Upload-URL", "")
        if not _valid_upload_url(upload_url):
            raise _error("Gemini 未返回可验证的私有上传地址", "server")
        if authorize is not None:
            authorize()
        _, payload = self._call(_request(upload_url, data=data, headers={
            "Content-Type": mime,
            "Content-Length": str(len(data)),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        }))
        try:
            info = json.loads(payload)["file"]
            name = info["name"]
            if not isinstance(name, str) or not _FILE.fullmatch(name):
                raise ValueError("invalid resource name")
            self.names.append(name)
            deadline = time.monotonic() + self.timeout
            while info.get("state") == "PROCESSING":
                if time.monotonic() >= deadline:
                    raise _error("Gemini 私有视频仍在处理，等待超过当前连接时限", "network")
                _check_stop(self.should_stop)
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))
                _, payload = self._call(_request(f"{_API}/{name}", self.key))
                info = json.loads(payload)
            if info.get("state") == "FAILED":
                raise _error("Gemini 无法处理这份视频")
            uri = f"{_API}/{name}"
            if info.get("state") != "ACTIVE" or info.get("uri") != uri or info.get("mimeType") != mime:
                raise ValueError("invalid file metadata")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise _error("Gemini 返回了无效的私有视频引用", "server") from None
        return uri

    def close(self):
        failures = 0
        for name in self.names:
            try:
                with self.opener.open(_request(f"{_API}/{name}", self.key, method="DELETE"),
                                      timeout=min(5, self.timeout)):
                    pass
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code != 404:
                    failures += 1
            except OSError:
                failures += 1
        self.names.clear()
        return failures


def _duration(seconds):
    return f"{seconds:.9f}".rstrip("0").rstrip(".") + "s"


def _video_part(marker, uri):
    metadata = {"contentLayers": ["FRAMES"]}
    if "start_seconds" in marker:
        start, end = marker["start_seconds"], marker["end_seconds"]
        if not 0 <= start < end < float("inf"):
            raise _error("Gemini 原生视频需要有长度的有效时间段")
        metadata.update(startOffset=_duration(start), endOffset=_duration(end))
    return {"fileData": {"mimeType": marker["mime"], "fileUri": uri}, "videoMetadata": metadata}


def _content_parts(content, video_part):
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts = []
    for block in content or ():
        kind = block.get("type")
        if kind == "text" and block.get("text"):
            parts.append({"text": block["text"]})
        elif kind == "image_url":
            url = block.get("image_url", {}).get("url", "")
            match = _IMAGE.fullmatch(url)
            if not match:
                raise _error("Gemini 原生请求不能携带这种图片引用", "image_input")
            parts.append({"inlineData": {"mimeType": match[1], "data": match[2]}})
        elif kind == "modot_video":
            parts.append(video_part(block["modot_video"]))
    return parts


def _tool_args(value):
    if not value:
        return {}
    return json.loads(value) if isinstance(value, str) else value


def _tool_response(content):
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        parsed = content
    return parsed if isinstance(parsed, dict) else {"output": parsed}


def thinking_config(model, effort):
    """Translate the compatible Gemini setting into supported GenerateContent fields."""
    # Google documents distinct 2.5 budgets and model-specific 3/4 levels.
    if model.startswith("gemini-2.5-"):
        if effort == "none" and model in {"gemini-2.5-flash", "gemini-2.5-flash-lite"}:
            return {"thinkingBudget": 0}
        budget = {"minimal": 1024, "low": 1024, "medium": 8192, "high": 24576}.get(effort)
        return {"thinkingBudget": budget} if budget is not None else {}
    if model not in _MODELS:
        return {}
    if effort == "minimal" and model not in {
        "gemini-3-flash-preview", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.6-flash",
    }:
        effort = "low"
    if effort in {"minimal", "low", "medium", "high"} or (
        effort == "xhigh" and model in {"gemini-4-neon", "gemini-4-hydrogen"}
    ):
        return {"thinkingLevel": effort.upper()}
    return {}


def _body(body, video_part):
    system = []
    contents = []
    calls = {}

    def push(role, parts):
        if parts:
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})

    for message in body["messages"]:
        role = message["role"]
        content = message.get("content")
        if role in {"system", "developer"}:
            if isinstance(content, str) and content:
                system.append({"text": content})
            continue
        if role == "tool":
            ident = message.get("tool_call_id", "")
            if name := calls.get(ident):
                push("user", [{"functionResponse": {
                    "name": name, "id": ident, "response": _tool_response(content),
                }}])
            elif content:
                push("user", [{"text": str(content)}])
            continue
        parts = _content_parts(content, video_part)
        for index, call in enumerate(message.get("tool_calls") or []):
            ident = call["id"]
            function = call["function"]
            calls[ident] = function["name"]
            part = {"functionCall": {"id": ident, "name": function["name"],
                                     "args": _tool_args(function.get("arguments"))}}
            signature = (call.get("extra_content") or {}).get("google", {}).get("thought_signature")
            if signature:
                part["thoughtSignature"] = signature
            elif index == 0 and body["model"].startswith(("gemini-3", "gemini-4")):
                # A switched model's call can lack a Gemini signature.
                part["thoughtSignature"] = "skip_thought_signature_validator"
            parts.append(part)
        push("model" if role == "assistant" else "user", parts)

    native = {"contents": contents}
    if system:
        native["systemInstruction"] = {"parts": system}
    declarations = []
    for tool in body.get("tools", []):
        function = tool["function"]
        declaration = {"name": function["name"], "description": function.get("description", "")}
        if function.get("parameters"):
            declaration["parametersJsonSchema"] = function["parameters"]
        declarations.append(declaration)
    if declarations:
        native["tools"] = [{"functionDeclarations": declarations}]
    generation = {}
    if limit := body.get("max_completion_tokens", body.get("max_tokens")):
        generation["maxOutputTokens"] = min(limit, OUTPUT_LIMIT)
    google_thinking = ((body.get("extra_body") or {}).get("google") or {}).get("thinking_config") or {}
    effective_effort = body.get("reasoning_effort") or google_thinking.get("thinking_level")
    if thinking := thinking_config(body["model"], effective_effort):
        if google_thinking.get("include_thoughts") is True and thinking.get("thinkingBudget") != 0:
            thinking = {**thinking, "includeThoughts": True}
        generation["thinkingConfig"] = thinking
    elif google_thinking.get("include_thoughts") is True:
        generation["thinkingConfig"] = {"includeThoughts": True}
    if generation:
        native["generationConfig"] = generation
    return native


@contextmanager
def open_request(provider, body, resolve, should_stop=None, *, authorize=None):
    """Upload only the final request's local attachments and own their lifetime."""
    if not supports(provider.base_url, provider.model) or body["model"] != provider.model:
        raise _error("当前 Gemini 端点或模型未声明原生视频输入")
    files = _Files(provider, should_stop)
    uris = {}
    markers = {}

    def add(marker):
        ident = marker["id"]
        if ident not in uris:
            check_access = (lambda: authorize(marker)) if authorize is not None else None
            uris[ident] = files.upload(marker["mime"], resolve(marker), check_access)
        markers[ident] = marker
        return _video_part(marker, uris[ident])

    req = None
    try:
        native = _body(body, add)
        for marker in markers.values():
            if authorize is not None:
                authorize(marker)
        _check_stop(should_stop)
        suffix = "streamGenerateContent?alt=sse" if body.get("stream") else "generateContent"
        req = _request(f"{_API}/models/{provider.model}:{suffix}", provider.api_key,
                       data=_json(native), headers={"Content-Type": "application/json"})
        from .context_inspection import model_request_parameters

        req._model_request_parameters = model_request_parameters(native, protocol="gemini_generate_content")
        req._gemini_video_ids = frozenset(markers)
        req._gemini_file_cleanup_failures = 0
        yield req
    finally:
        failures = files.close()
        if req is not None:
            req._gemini_file_cleanup_failures = failures


def _usage(usage):
    if not usage:
        return {}
    thoughts = usage.get("thoughtsTokenCount", 0)
    return {"prompt_tokens": usage.get("promptTokenCount", 0),
            "completion_tokens": usage.get("candidatesTokenCount", 0) + thoughts,
            "total_tokens": usage.get("totalTokenCount", 0),
            "prompt_tokens_details": {"cached_tokens": usage.get("cachedContentTokenCount", 0)},
            "completion_tokens_details": {"reasoning_tokens": thoughts}}


def _reply(candidate, model):
    text, thoughts, calls = [], [], []
    for part in (candidate.get("content") or {}).get("parts", []):
        if value := part.get("text"):
            (thoughts if part.get("thought") else text).append(value)
        if function := part.get("functionCall"):
            if function.get("willContinue") or function.get("partialArgs"):
                raise _error("Gemini 返回了不完整的工具参数", "incomplete_stream")
            call = {"id": function.get("id") or "call_" + uuid4().hex,
                    "type": "function",
                    "function": {"name": function.get("name", ""), "arguments": _json(function.get("args", {})).decode()}}
            if signature := part.get("thoughtSignature"):
                google = {"thought_signature": signature}
                if model:
                    google["modot_model"] = model
                call["extra_content"] = {"google": google}
            calls.append(call)
    return {"content": "".join(text), "reasoning_content": "".join(thoughts), "tool_calls": calls}


def _finish(reason, has_calls):
    if reason == "STOP":
        return "tool_calls" if has_calls else "stop"
    if reason == "MAX_TOKENS":
        return "length"
    return (reason or "").lower()


def normalize_response(response, *, model=None):
    if error := response.get("error"):
        if rejection := video_failure(error):
            raise rejection
        return response
    candidates = response.get("candidates") or []
    if not candidates:
        return {"choices": [], "usage": _usage(response.get("usageMetadata"))}
    candidate = candidates[0]
    message = _reply(candidate, model)
    return {"choices": [{"message": message, "finish_reason": _finish(
        candidate.get("finishReason"), bool(message["tool_calls"]))}],
        "usage": _usage(response.get("usageMetadata"))}


def normalize_stream(lines, *, model=None):
    from .provider import sse_payload

    call_index = 0
    finished = False
    for line in lines:
        response = sse_payload(line)
        if not isinstance(response, dict):
            continue
        converted = normalize_response(response, model=model)
        if converted.get("error"):
            yield b"data: " + _json(converted) + b"\n"
            continue
        choices = converted["choices"]
        if choices:
            choice = choices[0]
            delta = choice.pop("message")
            for call in delta["tool_calls"]:
                call["index"] = call_index
                call_index += 1
            choice["delta"] = delta
            if choice["finish_reason"] == "stop" and call_index:
                choice["finish_reason"] = "tool_calls"
            finished = finished or bool(choice["finish_reason"])
        yield b"data: " + _json(converted) + b"\n"
    if finished:
        yield b"data: [DONE]\n"
