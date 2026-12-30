#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""模型入口 —— 一个接口，两种实现

为什么要抽这一层
    一开始本机没有可用的模型入口（环境里只有桌面本地服务，`/v1/models` 返回
    `{"ret":1,"version":"3"}`，不是 OpenAI 兼容网关）。但"能不能调模型"不该
    阻挡"循环对不对" ⇒ 先用 `MockProvider` 把循环的全部机制验通，拿到 key 只换一行实现。
    后来两家 key 都到位，`OpenAICompatProvider` 成了主路径，`MockProvider` 退居测试。

两个实现
    MockProvider        按剧本走，确定性。用来验循环、终止条件、验证器。离线跑验收靠它。
    OpenAICompatProvider  任何 OpenAI 兼容端点（base_url + api_key 从环境读）。
                          已实测两家：DeepSeek deepseek-flash / 智谱 glm-5.3-flash。
"""
# 主要引用方包括 `subtasks.py` 和 `execution_policy.py`。
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
from pathlib import Path
import queue
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote

from . import netpath as _NP
from . import private_keys, tool_markup


class StreamProgress:
    """Per-attempt stage, socket handle, transport activity, and effective model progress."""

    def __init__(self):
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.phase = "connecting"
        self.sent_at = None
        self.headers_at = None
        self.last_transport_at = None
        self.first_progress_at = None
        self.last_progress_at = None
        self.transport_lines = 0
        self.heartbeat_lines = 0
        self.progress_events = 0
        self._connection = None
        self._closed = False

    @property
    def has_progress(self) -> bool:
        return self.first_progress_at is not None

    def bind_connection(self, conn):
        with self._lock:
            self._connection = conn
            closed = self._closed
        if closed:
            self._shutdown_conn(conn)

    def mark_sent(self):
        now = time.monotonic()
        with self._lock:
            if self.sent_at is None:
                self.sent_at = now
            if self.phase == "connecting":
                self.phase = "awaiting_first_chunk"

    def mark_headers(self):
        now = time.monotonic()
        with self._lock:
            if self.headers_at is None:
                self.headers_at = now
            self.last_transport_at = now
            if self.phase == "connecting":
                self.phase = "awaiting_first_chunk"

    def mark_transport(self):
        now = time.monotonic()
        with self._lock:
            self.last_transport_at = now
            self.transport_lines += 1

    def mark_progress(self):
        now = time.monotonic()
        with self._lock:
            if self.first_progress_at is None:
                self.first_progress_at = now
            self.last_progress_at = now
            self.phase = "streaming"
            self.progress_events += 1

    def mark_non_progress(self):
        with self._lock:
            self.heartbeat_lines += 1

    @staticmethod
    def _shutdown_conn(conn):
        if conn is None:
            return
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):
            pass
        def _close_conn():
            try:
                conn.close()
            except (OSError, ValueError):
                pass
        threading.Thread(target=_close_conn, daemon=True).start()

    def close_connection(self):
        with self._lock:
            self._closed = True
            conn = self._connection
            self._connection = None
        self._shutdown_conn(conn)

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            return {
                "stage": self.phase,
                "requestSent": self.sent_at is not None,
                "elapsedMs": round((now - self.started_at) * 1000),
                "waitedAfterSendMs": round((now - self.sent_at) * 1000) if self.sent_at is not None else None,
                "lastTransportAgeMs": round((now - self.last_transport_at) * 1000) if self.last_transport_at is not None else None,
                "lastProgressAgeMs": round((now - self.last_progress_at) * 1000) if self.last_progress_at is not None else None,
                "transportLines": self.transport_lines,
                "heartbeatLines": self.heartbeat_lines,
                "progressEvents": self.progress_events,
                "heartbeatOnly": (self.first_progress_at is None and (self.heartbeat_lines > 0 or self.transport_lines > 0)),
            }


class _ObserveModelSend:
    def do_open(self, http_class, req, **kwargs):
        observation = getattr(req, '_response_observation', None)
        progress = getattr(req, '_stream_progress', None)
        connect_timeout = getattr(req, '_connect_timeout', None)
        if observation is None and progress is None and connect_timeout is None:
            return super().do_open(http_class, req, **kwargs)

        class ObservedConnection(http_class):
            def connect(self):
                if progress is not None:
                    progress.bind_connection(self)
                prev_timeout = getattr(self, "timeout", None)
                use_conn_timeout = (
                    isinstance(connect_timeout, (int, float))
                    and connect_timeout > 0
                    and (not isinstance(prev_timeout, (int, float)) or connect_timeout < prev_timeout)
                )
                if use_conn_timeout:
                    self.timeout = float(connect_timeout)
                try:
                    super().connect()
                finally:
                    if use_conn_timeout:
                        self.timeout = prev_timeout
                if (use_conn_timeout and getattr(self, "sock", None) is not None
                        and isinstance(prev_timeout, (int, float))):
                    try:
                        self.sock.settimeout(prev_timeout)
                    except OSError:
                        pass
                if progress is not None:
                    progress.bind_connection(self)

            def request(self, *args, **options):
                if progress is not None:
                    progress.bind_connection(self)
                super().request(*args, **options)
                # urllib reads the response only after the request body is written.
                if progress is not None:
                    progress.mark_sent()
                if observation is not None:
                    observation.sent()

        return super().do_open(ObservedConnection, req, **kwargs)


class _ModelHTTPHandler(_ObserveModelSend, urllib.request.HTTPHandler):
    pass


class _ModelHTTPSHandler(_ObserveModelSend, urllib.request.HTTPSHandler):
    pass


class Interrupted(Exception):
    """被要求停下。**不是错误，是第五个出口（paused）。**"""


class ProviderError(RuntimeError):
    """模型接口报错，带**能不能换个模型再试**这个判断。

    ★ 为什么要单独一个类型（2026-10-26）：
      原来一律 `RuntimeError(一句话)`，于是"该换个模型"和"该去改凭据"
      长得一模一样 —— 两种处置完全不同，混在一起只能靠人读错误文本猜。
      它是 RuntimeError 的子类，所有 `except RuntimeError` 的老代码不受影响。

    kind 只有五种，对应五种处置：
      auth        凭据不对 → 换模型也没用，去改 key
      bad_request 请求格式错 → 换模型也没用，去改代码
      rate_limit  限流     → 等一会儿或换模型
      server      服务端 5xx → 换模型
      network     连不上/超时 → 换模型（同机同网，但换个端点可能通）
    """

    def __init__(self, msg: str, kind: str = "server", status: int = 0,
                 can_fallback: bool = True, detail: str = ""):
        super().__init__(msg)
        self.kind = kind
        self.status = status
        self.detail = detail
        # ★ 默认**可以**切换：默认值选错的方向要选"多试一次"，
        #   因为不切的结果是整轮失败，而多切一次最坏是多花一次调用。
        #   auth / bad_request 显式置 False。
        self.can_fallback = bool(can_fallback)


def _kind_of(code: int) -> tuple[str, bool]:
    """HTTP 码 → (kind, 能不能换个模型再试)。"""
    if code in (401, 403):
        return "auth", False
    if code == 402:
        return "balance", False
    if code == 429:
        return "rate_limit", True
    if 400 <= code < 500:
        return "bad_request", False      # 请求本身不对，换谁都没用
    return "server", True


def retryable(code: int) -> bool:
    """这个 HTTP 状态码值得重试吗？

    只认「会自己好的」：限流 / 服务端 5xx / 并发冲突 / 请求超时。
    4xx 里的语义错误（400 / 401 / 403 / 404 / 422）重试一百次也一样，
    而且每次都可能计费 —— 那种必须立刻停，把错误体带给人看。

    ★ 400 是最典型的"不该重试"：我们踩过的两次 400
      （`reasoning_content` 空串没回传、一条回复拆成两个 assistant 消息）
      都是消息格式问题，重试只会同样失败，还多花钱。
    """
    return code in (408, 409, 425, 429, 500, 502, 503, 504, 529)


def backoff(attempt: int, base: float = 1.0, cap: float = 8.0) -> float:
    """第 attempt 次（从 0 起）失败后等多久：1s → 2s → 4s → 8s 封顶。

    为什么不加随机抖动：我们是单机单任务，没有惊群问题；
    加抖动只会让"这次等了多久"更难解释。真要并发跑多个再考虑。
    """
    return min(base * (2 ** attempt), cap)


def transport_failure(error, *, progress=None, first_limit=None):
    cause = getattr(error, 'reason', error)
    if not isinstance(cause, BaseException):
        cause = error
    cause_name = type(cause).__name__
    if isinstance(cause, ssl.SSLCertVerificationError):
        err = ProviderError('模型服务的 TLS 证书验证失败', kind='tls_certificate', can_fallback=False)
        err.stage = progress.phase if progress is not None else 'connecting'
        err.transport_cause = cause_name
        err.request_sent = bool(progress and progress.sent_at is not None)
        return err

    sent = bool(progress is not None and progress.sent_at is not None)
    if progress is not None and progress.has_progress:
        err = ProviderError('模型流式输出中途断开', kind='incomplete_stream')
        err.stage = 'streaming'
    elif sent:
        waited = time.monotonic() - progress.sent_at
        long_wait_floor = min(15.0, max(0.25, float(first_limit) * 0.5)) if first_limit else 15.0
        if isinstance(cause, (TimeoutError, socket.timeout)):
            err = ProviderError('请求已发送但等待首段响应超时', kind='no_first_chunk')
            err.stage = 'awaiting_first_chunk'
        elif progress.headers_at is not None:
            if progress.heartbeat_lines > 0 or progress.transport_lines > 0:
                err = ProviderError('上游仅返回保活或空帧，未收到有效模型输出', kind='heartbeat_timeout')
                err.heartbeat_only = True
            else:
                err = ProviderError('上游已返回响应头但未收到有效模型输出', kind='no_first_chunk')
            err.stage = 'awaiting_first_chunk'
        elif isinstance(cause, (RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError)) and waited >= long_wait_floor:
            err = ProviderError('请求已发送，等待首段响应期间连接断开', kind='no_first_chunk')
            err.stage = 'awaiting_first_chunk'
        else:
            err = ProviderError('请求已发送，等待首段响应期间连接断开', kind='network')
            err.stage = 'awaiting_first_chunk'
    else:
        err = ProviderError('模型连接中断或超时', kind='network')
        err.stage = 'connecting'
    err.transport_cause = cause_name
    err.request_sent = sent
    return err


def _context_limit_error(error):
    if not isinstance(error,dict):return None
    code=str(error.get('code','')).lower()
    message=str(error.get('message',''))
    if code not in {'context_length_exceeded','context_window_exceeded','input_too_long','prompt_too_long'} and not re.search(
            r'maximum context length|context (?:length|window).*(?:exceed|too (?:long|large))'
            r'|(?:prompt|input)\s+(?:is\s+)?too\s+long'
            r'|range of input length'
            r'|input\s+token\s+count.*exceed|exceeds?\s+(?:the\s+)?(?:model[\'’]s\s+)?(?:context|input)\s+(?:limit|window|length)'
            r'|超过.*上下文|上下文.*超',message,re.I):return None
    def number(keys,patterns):
        for key in keys:
            value=error.get(key)
            if type(value) is int and value>0:return value
        for pattern in patterns:
            match=re.search(pattern,message,re.I)
            if match:return int(match[1])
        return None
    return dict(kind='api_context_limit',
                limit=number(('context_window','max_context_tokens','context_length'),
                             (r'maximum context length is\s*(\d+)',
                              r'>\s*(\d+)\s+maximum',
                              r'range of input length should be \[\d+,\s*(\d+)\]',
                              r'allowed\s*\((\d+)\)')),
                inputTokens=number(('input_tokens','prompt_tokens'),
                                   (r'(\d+)\s+in (?:the )?(?:messages|prompt|input)',
                                    r'(?:prompt|input)\s+is\s+too\s+long:\s*(\d+)\s+tokens',
                                    r'input\s+token\s+count\s*\((\d+)\)')))


def _output_limit_rejected(error):
    """只在服务明确拒绝请求中的输出长度时重新查目录。"""
    if not isinstance(error, dict):
        return False
    if error.get("code") in {"max_tokens_exceeded", "max_output_tokens_exceeded"}:
        return True
    detail = f"{error.get('param', '')} {error.get('message', '')}"
    return bool(re.search(r"\bmax_(?:completion_|output_)?tokens\b", detail, re.I)
                and re.search(r"<=|less than|at most|too (?:large|high)|exceed|maximum|上限|超过|不大于", detail, re.I))


def _image_failure(error, status=None):
    if not isinstance(error, dict):
        return None
    detail = " ".join(str(error.get(key) or "")[:1000] for key in ("code", "type", "param", "message")).lower()
    if not re.search(r"image|vision|multi.?modal|图片|图像|视觉", detail):
        return None
    if not re.search(r"unsupported|not[_ -]support|doesn['’]t support|invalid|text.only|不支持|不接受|无效|无法", detail):
        return None
    return ProviderError("模型接口拒收图片输入。可以切换模型后重新附上图片发送。",
                         kind="image_input", status=status, can_fallback=False)


_AUTHORIZATION_VALUE = re.compile(
    r"""(?i)(\b(?:proxy-)?authorization["']?\s*[:=]\s*["']?(?:bearer|basic)\s+)[^\s"',;]+"""
)
_QUOTA_ERROR_RE = re.compile(
    r"insufficient_user_quota|insufficient_quota|not enough quota|credit balance is too low|"
    r"exceeded your current quota|余额不足|配额不足",
    re.I,
)


def _safe_upstream_detail(raw_bytes, *, api_key=""):
    """Extract a concise, secret-redacted upstream error summary for 429/403/5xx diagnostics."""
    if not raw_bytes:
        return ""
    from .evidence_redaction import MASK, redact

    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    snippet = ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            parsed = parsed[0]
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                status = str(err.get("status") or err.get("code") or "").strip()
                msg = str(err.get("message") or "").strip()
                snippet = f"{status}: {msg}" if status and msg and status not in msg else (msg or status)
            elif isinstance(err, str):
                snippet = err.strip()
            elif isinstance(parsed.get("message"), str):
                snippet = parsed["message"].strip()
    except (ValueError, TypeError):
        snippet = text.splitlines()[0].strip()
    # The active credential may have any form, including one our generic scanner does not know.
    # Redact the parsed value before whitespace normalization or clipping the public detail.
    if api_key:
        encoded_key = quote(api_key, safe="")
        if encoded_key != api_key:
            snippet = snippet.replace(encoded_key, MASK)
        snippet = snippet.replace(api_key, MASK)
    snippet = _AUTHORIZATION_VALUE.sub(r"\1" + MASK, snippet)
    snippet = re.sub(r"\s+", " ", snippet).strip()
    if not snippet:
        return ""
    return str(redact(snippet))[:180]


def _read_http_error_body(error, limit, *, should_stop=None, timeout=5.0):
    """Read an HTTP error body with cancellation polling and a bounded wall-clock cap."""
    from .provider_recovery import close_response

    if limit <= 0:
        return b""
    chunks = []
    done = threading.Event()
    cancelled = threading.Event()

    def work():
        remaining = limit
        try:
            while remaining > 0 and not cancelled.is_set():
                part = error.read(min(4096, remaining))
                if not part:
                    break
                chunks.append(part)
                remaining -= len(part)
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            done.set()

    th = threading.Thread(target=work, daemon=True)
    th.start()
    deadline = time.monotonic() + max(0.05, float(timeout)) if timeout is not None else None
    try:
        while not done.is_set():
            if should_stop is not None and should_stop():
                raise Interrupted("收到停止请求，放弃读取错误响应")
            if deadline is not None and time.monotonic() >= deadline:
                break
            done.wait(0.05)
    finally:
        cancelled.set()
        if not done.is_set():
            close_response(error)
    return b"".join(chunks)


def _http_failure(error, *, native_video=False, api_key="", should_stop=None, body_timeout=5.0):
    from .provider_recovery import close_response

    kind,fallback=_kind_of(error.code)
    if retryable(error.code) and kind=='bad_request':kind='server'
    details=None
    media_error=None
    upstream_detail=""
    if error.code in {400,401,403,413,415,422,429,500,502,503,504,529}:
        try:
            read_limit = 65536 if error.code in {400,413,415,422} else 8192
            raw = _read_http_error_body(error, read_limit, should_stop=should_stop, timeout=body_timeout)
            if error.code in {400,413,415,422}:
                try:
                    detail=json.loads(raw).get('error')
                    details=_context_limit_error(detail)
                    if not details and _output_limit_rejected(detail):
                        kind = "output_limit"
                    if not details and native_video:
                        from .gemini_video import video_failure
                        media_error = video_failure(detail, error.code)
                    if not details and not media_error:media_error=_image_failure(detail,error.code)
                except (ValueError, AttributeError):
                    pass
                if not details and not media_error and kind != "output_limit":
                    upstream_detail = _safe_upstream_detail(raw, api_key=api_key)
            else:
                upstream_detail = _safe_upstream_detail(raw, api_key=api_key)
            if error.code in {400, 402, 403} and upstream_detail and _QUOTA_ERROR_RE.search(upstream_detail):
                kind = "balance"
                fallback = False
        except ProviderError as deadline:
            # The caller's explicit deadline elapsed while reading the error body.
            # Keep the HTTP facts and let the caller finalize this attempt as usual.
            deadline.status = error.code
            deadline.stage = 'http_error'
            deadline.request_sent = True
            return deadline
        except (ValueError,AttributeError,OSError):pass
    base_msg = '模型接口 HTTP %s' % error.code
    if upstream_detail:
        base_msg = f"{base_msg}（{upstream_detail}）"
    result=media_error or ProviderError(base_msg,kind='context_limit' if details else kind,
                         status=error.code,can_fallback=False if details else fallback)
    if upstream_detail:
        result.upstream_detail = upstream_detail
    result.stage = 'http_error'
    result.request_sent = True
    if details:result.context_limit=details
    try:result.retry_after=max(0,float(error.headers.get('Retry-After',0)))
    except (TypeError,ValueError,AttributeError):pass
    close_response(error)
    return result


def _recover_output(provider, body, should_stop):
    """只重发未被受理的模型请求。保留上次发包的消息和工具回执，不重走执行循环。"""
    from copy import copy
    from .context_inspection import active_request
    from .context_manager import bind_capacity, capacity_for
    from .limits import probe_limits

    key = "max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"
    sent = body.get(key)
    if not sent:
        return None
    should_stop()
    caps = provider.model_capabilities
    window, output = probe_limits(provider.base_url, provider.api_key, provider.model, timeout=3,
                                  allow_input_hint=not caps.get("maxInputTokens"), rejected_output=sent)
    if not output or output >= sent:
        return None
    provider.model_output_limit = output
    provider.max_tokens = min(provider.max_tokens, output)
    revised = copy(body)
    revised[key] = output
    owner = active_request.get()
    if owner:
        session, role = owner
        if window:
            bind_capacity(session, provider, window)
        if getattr(body, "input_budget", None):
            from .input_budget import report_after_rejection
            revised.input_budget = report_after_rejection(session, provider, revised, capacity_for(session, provider))
        session.emit("context_output_adjustment", role=role, limit=window, maxOutput=output)
    return revised


def _recover_context(provider,body,error,attempt,should_stop):
    if error.kind == "output_limit" and not attempt:
        return _recover_output(provider, body, should_stop)
    details=getattr(error,'context_limit',None)
    if not details:return None
    from .context_inspection import active_request
    from .context_manager import prepare,capacity_for,bind_capacity,model_window,RequestBody
    owner=active_request.get()
    if not owner:return None
    window=details.get('limit');tokens=details.get('inputTokens')
    effective = capacity_for(owner[0], provider)
    current_window = (effective if getattr(owner[0], 'context_model_limits', None) is None
                      else model_window(owner[0], provider))
    if window and (current_window is None or window < current_window):
        bind_capacity(owner[0],provider,window)
        if current_window:
            from .limits import remember_smaller_window
            remember_smaller_window(provider, current_window, window)
    effective=capacity_for(owner[0],provider)
    if getattr(body, 'budget_optional_retry', False):
        from .input_budget import reject_optional_retry
        reject_optional_retry(owner[0], provider, owner[1], body, effective, details)
    # A combined input/output rejection need not discard any input at all.
    output_key='max_completion_tokens' if 'max_completion_tokens' in body else 'max_tokens'
    if window and tokens and tokens<window and (not effective or tokens<effective) and type(body.get(output_key)) is int and body[output_key]>window-tokens:
        revised=RequestBody(dict(body),getattr(body,'parts',{}));revised[output_key]=window-tokens
        if getattr(body, 'input_budget', None):
            from .input_budget import report_after_rejection
            revised.budget_deferred = body.input_budget["deferred"]
            revised.input_budget = report_after_rejection(owner[0], provider, revised, effective)
        owner[0].emit('context_output_adjustment',role=owner[1],limit=window,inputTokens=tokens,maxOutput=window-tokens)
        return revised
    # A summary is an auxiliary prefix, not the live history. Its caller owns
    # shortening that prefix; prepare() intentionally cannot compact recursively.
    if getattr(owner[0],'context_summary_active',False):return None
    if attempt>=3 or not getattr(owner[0],'context_compaction_enabled',True):return None
    # Rebuild each attempt from the original working history. Compacting the
    # previous candidate would make adoption compare against the wrong source.
    pending=getattr(owner[0],'context_adoptions',{}).get(owner[1],{})
    source=pending.get('original',body)
    source=RequestBody(dict(source),getattr(source,'parts',{}))
    for key in ('max_tokens','max_completion_tokens'):
        if key in body:source[key]=body[key]
    revised=prepare(provider,source,should_stop,limit_evidence=details,keep_tools=(6,3,1)[attempt])
    from .context_manager import fingerprint
    if getattr(revised, 'budget_optional_retry', False) and len(json.dumps(revised)) >= len(json.dumps(body)):
        from .input_budget import block
        block(owner[0], owner[1], revised.input_budget, "provider", details)
    if fingerprint(revised)==fingerprint(body):return None
    adopted=getattr(owner[0],'context_adoptions',{}).get(owner[1])
    if adopted and pending.get('previousToolReceipts'):
        adopted['previousToolReceipts']={**adopted.get('previousToolReceipts',{}),**pending['previousToolReceipts']}
    return revised


# 当前 `content` 接受文本或多模态内容块。`context_parts` 记录宿主材料的来源，`image_action` 回指图片证据。
# `dump()` 保留续跑字段，`to_dict()` 写模型协议字段。两处对模型思考文本分别使用 `reasoning` 和 `reasoning_content`。
class Msg:
    """一条消息。够用就好，不做多模态。"""
    def __init__(self, role: str, content: str = "", tool_calls=None,
                 tool_call_id: str = "", reasoning: str = "", context_parts=(), image_action=None,
                 provider_state=None):
        self.role = role
        self.content = private_keys.clean(content)
        self.tool_calls = private_keys.clean(tool_calls) if tool_calls else []
        self.tool_call_id = private_keys.text(tool_call_id)
        # ★ DeepSeek 思考模式要求把 reasoning_content 原样回传，否则下一轮 400。
        #   （实测错误：The `reasoning_content` in the thinking mode must be passed back）
        self.reasoning = private_keys.text(reasoning)
        self.context_parts = [(kind, private_keys.text(part)) for kind, part in context_parts] if context_parts else context_parts
        if self.content != content and self.context_parts and "".join(part for _, part in self.context_parts) != self.content:
            # A marker split across two contextual spans has only one safe projection.
            self.context_parts = ()
        self.image_action = image_action
        self.provider_state = provider_state if isinstance(provider_state, dict) and provider_state else None

    def to_dict(self) -> dict:
        # ★ 带 tool_calls 的 assistant 消息，content 必须是 null 而不是 ""，
        #   否则 DeepSeek 报 400（实测）。这是 OpenAI 兼容层最常见的坑之一。
        if self.tool_calls:
            d = {"role": self.role, "content": self.content or None, "tool_calls": self.tool_calls}
            # ★★ 坑中坑：DeepSeek 思考模式要求 `reasoning_content` **字段必须存在**，
            #    哪怕它是空字符串。原来是 `if self.reasoning:` 才加 —— 空串被当"没有"，
            #    字段整个没发出去，报了个看起来毫不相干的
            #    「The reasoning_content in the thinking mode must be passed back」。
            #    ⇒ **"空"和"不存在"不是一回事**，这里必须显式发空串。
            d["reasoning_content"] = self.reasoning or ""
        else:
            d = {"role": self.role, "content": self.content}
        if self.tool_call_id:
            d["tool_call_id"] = self.tool_call_id
        if self.reasoning and not self.tool_calls:
            d["reasoning_content"] = self.reasoning
        return d

    def dump(self) -> dict:
        """存档用（续跑要用它，**不能用 `to_dict()`**）。

        区别只有一个，但是致命的：`to_dict()` 是**发给模型**的格式，
        会按规则裁掉不需要回传的字段；而存档要的是**能原样还原**的格式。
        实测过的坑：DeepSeek 思考模式要求 `reasoning_content` 必须回传，
        只存 `to_dict()` 的话续跑时那条 assistant 消息没有 reasoning，
        报「reasoning_content must be passed back」，而错误信息看起来跟存档毫无关系。
        """
        from .context_manager import content_spans
        spans = content_spans(self.content, self.context_parts)
        return {"role": self.role,
                "content": self.content,
                "tool_calls": self.tool_calls or [],
                "tool_call_id": self.tool_call_id or "",
                "reasoning": self.reasoning or "",
                **({"context_spans": spans} if spans else {}),
                **({"image_action": self.image_action} if self.image_action else {}),
                **({"provider_state": self.provider_state} if self.provider_state else {})}

    @classmethod
    def load(cls, d: dict) -> "Msg":
        content = d.get("content") or ""
        parts = d.get("context_parts") or ()
        if isinstance(content, str) and d.get("context_spans"):
            parts = [(kind, content[start:end]) for kind, start, end in d["context_spans"]
                     if 0 <= start < end <= len(content)]
        return cls(d.get("role") or "user",
                   content=content,
                   tool_calls=d.get("tool_calls") or [],
                   tool_call_id=d.get("tool_call_id") or "",
                   reasoning=d.get("reasoning") or "",
                   context_parts=parts, image_action=d.get("image_action"),
                   provider_state=d.get("provider_state"))


class Reply:
    """模型的一次回应。要么要调工具，要么给最终话。"""
    def __init__(self, text: str = "", tool_calls=None, reasoning: str = "",
                 usage: dict | None = None, finish_reason: str = "",
                 provider_state: dict | None = None):
        self.text = private_keys.text(tool_markup.public_text(text))
        self.only_tool_markup = bool(text and text.strip() and not self.text.strip())
        self.tool_calls = []
        for call in tool_calls or []:
            safe = private_keys.clean(call)
            if safe != call:
                safe["_bad_args"] = "工具参数包含私钥，未执行。请在聊天的 SSH 身份入口操作。"
            self.tool_calls.append(safe)
        self.reasoning = private_keys.text(reasoning)
        # ★ 接口返回的真实用量。**"上下文用了多少"只能从这里拿** ——
        #   估一个数字填进报告，是这套东西里最不该有的东西：
        #   它看起来像测量结果，实际是凭印象写的，而且没人能复核。
        self.usage = usage or {}
        # ★ 为什么要记：`finish_reason == "length"` = 预算被用完，输出可能是残的。
        #   不显形的话，"写了一半"会被当成"写完了"。
        self.finish_reason = finish_reason
        # 只供显式支持断点续写的调用方使用，不把丢失的结束信号伪装成 length 或 stop。
        self.stream_interrupted = False
        self.input_image_urls = None
        self.video_deliveries = ()
        self.recovered_transport = None
        self.provider_state = provider_state if isinstance(provider_state, dict) and provider_state else None

    @property
    def wants_tool(self) -> bool:
        return bool(self.tool_calls)


def assistant_tool_calls(calls, turn: int = 0) -> list[dict]:
    """把 `Reply.tool_calls`（扁平：id/name/args）转成**要回传的** OpenAI 结构。

    ★ 为什么要单独一个函数（2026-10-29）：这个转换原来只写在 `loop/loop.py` 里，
      而 `plan.py`（规划者的循环）自己又写了一遍 —— 写漏了 `type: "function"`
      和 `function` 那层包装，于是第二次调模型时 DeepSeek 回
      422 `messages[2]: missing field 'type'`。
      那个报错**完全指不出**「你的 tool_calls 结构不对」——
      它说的是消息缺字段，看起来像消息格式的问题。

    ★ 结论：**这个转换只能有一处**。两个调用方都从这里拿，谁也别自己拼。
    """
    out = []
    for i, c in enumerate(calls or []):
        if not isinstance(c, dict):
            continue
        _args = c.get("args")
        out.append({
            "id": c.get("id") or "c%d_%d" % (turn, i),
            "type": "function",
            "function": {
                "name": c.get("name"),
                "arguments": (_args if isinstance(_args, str)
                              else json.dumps(_args or {}, ensure_ascii=False)),
            },
            **({"extra_content": c["extra_content"]} if c.get("extra_content") else {}),
        })
    return out


# ───────────────── 流式：解析 + 聚合（纯函数，可离线测） ─────────────────
# ★ 为什么把这两件事从网络代码里拆出来
#   流式的坑（tool_calls 分片拼错、reasoning 丢了、usage 漏了）在真调用里
#   表现为"偶尔少一点内容"，极难复现。拆成吃字符串的纯函数，就能拿一段固定
#   SSE 文本反复验 —— 一贯的做法：把"说不清对错"变成"能跑两遍比结果"。

def sse_payload(raw: bytes):
    """一行 SSE → dict（一个 chunk）/ "DONE" / None（空行、注释、不认识的行）。

    ★ 不认识的行走 None 而不是抛错：真流里有心跳注释（`: keep-alive`）和
      服务端自加的字段。一行看不懂就整轮失败，是最不该的失败方式。
    """
    try:
        s = raw.decode("utf-8", "replace").strip()
    except Exception:
        return None
    if not s or s.startswith(":"):
        return None
    if not s.startswith("data:"):
        return None
    payload = s[5:].strip()
    if payload == "[DONE]":
        return "DONE"
    if not payload:
        return None
    try:
        return json.loads(payload)
    except Exception:
        return None


def _gemini_thinking_config(model: str, effort: str | None) -> dict:
    """构建 Gemini OpenAI 兼容端点所需的 extra_body.google.thinking_config。"""
    slug = model[7:] if model.startswith("models/") else model
    cfg: dict = {"include_thoughts": True}
    if not effort:
        return cfg
    if slug.startswith("gemini-2.5"):
        budget = {"minimal": 1024, "low": 1024, "medium": 8192, "high": 24576}.get(effort)
        if budget is not None:
            cfg["thinking_budget"] = budget
        return cfg
    if effort in {"minimal", "low", "medium", "high", "xhigh"}:
        cfg["thinking_level"] = effort
    return cfg


def _gemini_thinking_config_rejected(body: dict, error: ProviderError) -> bool:
    if not isinstance(body, dict) or "extra_body" not in body:
        return False
    if error.kind != "bad_request" or getattr(error, "status", None) != 400:
        return False
    msg = (str(error) + " " + str(getattr(error, "upstream_detail", "") or "")).lower()
    return any(
        token in msg
        for token in (
            "thinking_config",
            "thinking_level",
            "thinking_budget",
            "include_thoughts",
            "extra_body",
        )
    )


def _first_str(*values) -> str:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return ""


def _extract_tagged_thought(text: str) -> tuple[str, str]:
    """拆分非流式响应中可能包裹的 <thought>...</thought> 思考摘要与正文。"""
    if not text or "<thought>" not in text:
        return "", text
    if not text.lstrip().startswith("<thought>"):
        return "", text
    start = text.find("<thought>") + len("<thought>")
    end = text.find("</thought>", start)
    if end < 0:
        return text[start:], ""
    return text[start:end], text[end + len("</thought>"):]


class StreamAcc:
    """把一串 chunk 攒成一个 Reply。

    ★ tool_calls 在流里是**分片**的：id 可能只来一次，name 可能只来一次，
      arguments 是一段一段拼的（`{"pa` / `th":` / ` "a.md"}`）。
      按 index 归并，不能按出现顺序 —— 同一轮可以有多个工具调用同时流。
      这里拼错的表现是"参数少一截"，而调用照常发出，报错在很远的地方。
    """

    def __init__(self, *, accept_partial=False):
        self.accept_partial = accept_partial
        self.reset()

    def reset(self):
        self._text: list[str] = []
        self._reason: list[str] = []
        # ★ 有些兼容接口（如 Gemini OpenAI 兼容流）会在并行工具调用里把每条都标成
        #   index=0，但分别带上不同的 id。按 (id / 活跃 index 槽位) 归并，避免把多个并行调用粘成一个坏 JSON。
        self._calls: list[dict] = []
        self._calls_by_id: dict[tuple[int, str], dict] = {}
        self._calls_by_index: dict[int, dict] = {}
        self._finish = ""
        self._usage: dict = {}
        self._provider_state: dict | None = None
        self.done = False
        self._in_thought_tag = False
        self._thought_tag_buf = ""

    @staticmethod
    def _trailing_tag_prefix(text: str, tag: str) -> int:
        max_len = min(len(text), len(tag) - 1)
        for size in range(max_len, 0, -1):
            if text.endswith(tag[:size]):
                return size
        return 0

    def _split_content_and_thought(self, text: str, *, google_thought: bool) -> tuple[str, str]:
        """将 Gemini 流式 chunk 中的思考摘要（extra_content.google.thought / <thought>...</thought>）与正文干净分离。"""
        if not text:
            return "", ""
        if google_thought:
            chunk = self._thought_tag_buf + text
            self._thought_tag_buf = ""
            if not self._in_thought_tag and chunk.startswith("<thought>"):
                chunk = chunk[len("<thought>"):]
                self._in_thought_tag = True
            if self._in_thought_tag:
                close_idx = chunk.find("</thought>")
                if close_idx >= 0:
                    self._in_thought_tag = False
                    return chunk[:close_idx], chunk[close_idx + len("</thought>"):]
                keep = self._trailing_tag_prefix(chunk, "</thought>")
                if keep:
                    self._thought_tag_buf = chunk[-keep:]
                    chunk = chunk[:-keep]
                return chunk, ""
            return chunk, ""

        if self._in_thought_tag:
            chunk = self._thought_tag_buf + text
            self._thought_tag_buf = ""
            close_idx = chunk.find("</thought>")
            if close_idx >= 0:
                self._in_thought_tag = False
                return chunk[:close_idx], chunk[close_idx + len("</thought>"):]
            keep = self._trailing_tag_prefix(chunk, "</thought>")
            if keep:
                self._thought_tag_buf = chunk[-keep:]
                chunk = chunk[:-keep]
            return chunk, ""

        # 兼容部分代理在未带 extra_content.google.thought 时于首段使用 <thought>...</thought>
        if not self._text and text.startswith("<thought>"):
            chunk = text[len("<thought>"):]
            self._in_thought_tag = True
            close_idx = chunk.find("</thought>")
            if close_idx >= 0:
                self._in_thought_tag = False
                return chunk[:close_idx], chunk[close_idx + len("</thought>"):]
            keep = self._trailing_tag_prefix(chunk, "</thought>")
            if keep:
                self._thought_tag_buf = chunk[-keep:]
                chunk = chunk[:-keep]
            return chunk, ""
        return "", text

    def empty(self) -> bool:
        return not (self._text or self._reason or self._calls)

    def can_resume_text(self) -> bool:
        return bool(self.accept_partial and self._text and not self._calls)

    @staticmethod
    def _complete_json_object(raw: str) -> bool:
        text = (raw or "").strip()
        if not (text.startswith("{") and text.endswith("}")):
            return False
        try:
            return isinstance(json.loads(text), dict)
        except Exception:
            return False

    def _tool_slot(self, index: int, call_id: str, fn_name: str) -> dict:
        if call_id:
            key = (index, call_id)
            slot = self._calls_by_id.get(key)
            if slot is None:
                current = self._calls_by_index.get(index)
                if not fn_name:
                    # 延迟携带 ID 的尾段（如 A 首段无 ID、中间插了完整 B，随后 A 尾段才带 id-A）：
                    # 仅在同索引恰有唯一一个无 ID 且参数未闭合的槽位时安全归还；若存在多个不可区分的未闭合槽位则明确报错。
                    incomplete_idless = [
                        c for c in self._calls
                        if c["index"] == index and not c["id"] and not self._complete_json_object(c["args"])
                    ]
                    if len(incomplete_idless) == 1:
                        slot = incomplete_idless[0]
                    elif len(incomplete_idless) > 1:
                        raise ProviderError("模型流式工具调用存在多个同索引未闭合的无 ID 片段，无法区分归属", kind="incomplete_stream")
                    elif current is not None and not current["id"]:
                        slot = current
                else:
                    # 新分片自带 call_id 且有函数名：若当前无 ID 槽位已有函数名且已开始参数（或已闭合），
                    # 必属新工具调用，绝不把 B 的函数名与参数粘进 A。
                    if (current is not None and not current["id"]
                            and not (current["name"] and (current["args"] or self._complete_json_object(current["args"])))):
                        slot = current
                if slot is None:
                    slot = {"index": index, "seq": len(self._calls), "id": "", "name": "", "args": ""}
                    self._calls.append(slot)
                slot["id"] = call_id
                self._calls_by_id[key] = slot
            self._calls_by_index[index] = slot
            return slot

        current = self._calls_by_index.get(index)
        if current is not None:
            if fn_name and current["name"] and self._complete_json_object(current["args"]):
                slot = {"index": index, "seq": len(self._calls), "id": "", "name": "", "args": ""}
                self._calls.append(slot)
                self._calls_by_index[index] = slot
                return slot
            # 没有 ID 和函数名的续片只能归给同索引下唯一未闭合的调用。
            # 最新调用也未闭合时，直接拼给它可能让两份合法参数互换。
            if not fn_name and len(self._calls) > len(self._calls_by_index):
                incomplete = [
                    c for c in self._calls
                    if c["index"] == index and not self._complete_json_object(c["args"])
                ]
                if len(incomplete) == 1:
                    self._calls_by_index[index] = incomplete[0]
                    return incomplete[0]
                if len(incomplete) > 1:
                    raise ProviderError("模型流式工具调用存在多个同索引未闭合片段且缺少唯一 ID，无法区分归属", kind="incomplete_stream")
            return current

        slot = {"index": index, "seq": len(self._calls), "id": "", "name": "", "args": ""}
        self._calls.append(slot)
        self._calls_by_index[index] = slot
        return slot

    def feed(self, obj: dict) -> dict:
        """喂一个 chunk，返回这批新增（给 on_delta 用，不重复旧内容）。"""
        if not isinstance(obj, dict):
            raise ProviderError('模型流格式错误', kind='incomplete_stream')
        if obj.get('error'):
            error = obj['error'] if isinstance(obj['error'], dict) else {}
            if details:=_context_limit_error(error):
                failure=ProviderError('上游明确返回上下文超限',kind='context_limit',can_fallback=False)
                failure.context_limit=details
                raise failure
            if _output_limit_rejected(error):
                raise ProviderError("上游拒绝了输出长度", kind="output_limit", can_fallback=False)
            if failure:=_image_failure(error):
                raise failure
            tag = str(error.get('type', '')) + ' ' + str(error.get('code', ''))
            kind = ('auth' if any(s in tag.lower() for s in ('auth', 'api_key')) else
                    'bad_request' if any(s in tag.lower() for s in ('balance', 'quota', 'invalid', 'insufficient')) else
                    'rate_limit' if 'rate' in tag.lower() else 'server')
            raise ProviderError('模型流返回上游错误（%s）' % kind, kind=kind,
                                can_fallback=kind in {'server','rate_limit'})
        add = {"text": "", "reasoning": "", "tool": "", "tool_args": "", "progress": False}
        if obj.get("usage"):
            self._usage = obj["usage"]
        if isinstance(obj.get("_provider_state"), dict) and obj["_provider_state"]:
            self._provider_state = obj["_provider_state"]
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or {}
            extra_content = d.get("extra_content")
            google_extra = extra_content.get("google") if isinstance(extra_content, dict) else None
            is_google_thought = isinstance(google_extra, dict) and google_extra.get("thought") is True
            raw_content = d.get("content") or ""
            thought_from_content, t = self._split_content_and_thought(raw_content, google_thought=is_google_thought)
            if t:
                self._text.append(t)
                add["text"] += t
                add["progress"] = True
            # reasoning_content 是 DeepSeek 的字段名，有的服务端叫 reasoning / thought，Gemini 兼容流走 thought_from_content
            r = thought_from_content + _first_str(d.get("reasoning_content"), d.get("reasoning"), d.get("thought"))
            if r:
                self._reason.append(r)
                add["reasoning"] += r
                add["progress"] = True
            for tc in d.get("tool_calls") or []:
                i = tc.get("index")
                if i is None:
                    i = 0
                fn = tc.get("function") or {}
                call_id = tc.get("id") or ""
                fn_name = fn.get("name") or ""
                slot = self._tool_slot(i, call_id, fn_name)
                if tc.get("extra_content"):
                    slot["extra_content"] = tc["extra_content"]
                if fn_name:
                    slot["name"] += fn_name
                    add["tool"] = slot["name"]
                    add["progress"] = True
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]
                    add["tool_args"] += fn["arguments"]
                    add["progress"] = True
            if ch.get("finish_reason"):
                self._finish = ch["finish_reason"]
                add["progress"] = True
        return add

    def reply(self) -> Reply:
        calls = []
        ordered = sorted(self._calls, key=lambda s: (s["index"], s["seq"]))
        for pos, s in enumerate(ordered):
            raw = s["args"].strip()
            args = {}
            bad = "" if raw else "未收到工具参数"
            if raw:
                try:
                    args = json.loads(raw)
                except Exception as e:
                    # ★ 拼坏的参数不能悄悄变成 {} —— 那会让工具收到空参数还照跑，
                    #   报错在很远的地方。留个记号，让上层能看见。
                    bad = "参数不是合法 JSON（%s）：%s" % (e, raw[:120])
                    args = {"_raw": raw}
            calls.append({"id": s["id"] or ("call_%d" % pos), "name": s["name"], "args": args,
                          **({"_bad_args": bad} if bad else {}),
                          **({"extra_content": s["extra_content"]} if s.get("extra_content") else {})})
        if self._thought_tag_buf:
            self._reason.append(self._thought_tag_buf)
            self._thought_tag_buf = ""
        return Reply(text="".join(self._text), tool_calls=calls,
                     reasoning="".join(self._reason), usage=self._usage,
                     finish_reason=self._finish, provider_state=self._provider_state)


def stream_reply(lines, on_delta=None, acc=None, *, strict=False, observation=None, progress=None) -> Reply:
    """吃一串 SSE 行，吐一个 Reply。on_delta(kind, text) 每批新增回调一次。

    ★ on_delta 在主线程被调用：调用方（CLI）要直接往 stdout 写，
      多线程同时写 stdout 会交错。行由 _iter_lines 运回主线程。

    ★ `acc` 可以由调用方传进来复用：流式中途断了之后，外层要判断
      「已经收到过内容没有」再决定能不能重试 —— 那就得看同一个 acc。
    """
    acc = acc or StreamAcc()
    filters = {kind: private_keys.PrivateKeyFilter() for kind in ("text", "reasoning")}
    prose = tool_markup.ToolTextFilter()
    for raw in lines:
        obj = sse_payload(raw)
        if observation is not None:
            observation.line(raw, obj)
        if obj is None:
            if progress is not None:
                progress.mark_non_progress()
            if observation is not None:
                observation.transport_activity(heartbeat=True)
            continue
        if obj == "DONE":
            acc.done = True
            if progress is not None:
                progress.mark_progress()
            if observation is not None:
                observation.model_progress()
            break
        add = acc.feed(obj)
        if add.get("progress"):
            if progress is not None:
                progress.mark_progress()
            if observation is not None:
                observation.model_progress()
        else:
            if progress is not None:
                progress.mark_non_progress()
            if observation is not None:
                observation.transport_activity(heartbeat=True)
        if on_delta:
            for kind in ("text", "reasoning", "tool"):
                if add[kind]:
                    value = prose.feed(add[kind]) if kind == 'text' else add[kind]
                    safe = filters[kind].feed(value) if kind in filters else value
                    if safe:
                        on_delta(kind, safe)
    if on_delta:
        if tail := filters['text'].feed(prose.finish()):
            on_delta('text', tail)
        for kind, guard in filters.items():
            if tail := guard.finish():
                on_delta(kind, tail)
    reply = acc.reply()
    if observation is not None:
        observation.parsed(reply)
    if strict:
        if reply.only_tool_markup and not reply.wants_tool:
            raise ProviderError('模型只返回了文字形式的工具标记，本次未执行工具。', kind='tool_text', can_fallback=False)
        if reply.finish_reason in ('length', 'max_tokens') and (reply.tool_calls or not reply.text):
            raise ProviderError('模型输出预算不足，未执行残缺调用', kind='budget', can_fallback=False)
        if not (reply.text.strip() or reply.tool_calls):
            raise ProviderError('上游未返回有效模型响应', kind='empty_response')
        if not (acc.done or reply.finish_reason):
            if not acc.can_resume_text():
                raise ProviderError('模型响应在完成之前断开', kind='incomplete_stream')
            reply.stream_interrupted = True
        if any(call.get('_bad_args') or not call.get('name') or not isinstance(call.get('args'), dict)
               for call in reply.tool_calls):
            raise ProviderError('模型工具参数不完整，未执行工具', kind='incomplete_stream')
    return reply


class Provider:
    name = "base"
    # ★ 能不能流式，由 provider 自己声明 —— 不要让调用方去 hasattr 猜。
    #   基类默认 False：加了流式是能力，不是义务，Mock 就没必要实现。
    supports_stream = False

    def chat(self, messages: list[Msg], tools: list[dict], should_stop=None) -> Reply:
        raise NotImplementedError


class MockProvider(Provider):
    """按剧本回放。剧本里每一步是：

        {"tool": "run_check", "args": {...}}      要调工具
        {"text": "我做完了"}                       要收工（**验证器说了算**）

    剧本用完还在被调用 ⇒ 抛错，避免"循环其实没停"被掩盖。
    """
    name = "mock"
    # ★ 刻意**没有** should_stop 实例属性：它曾经是实例属性，
    #   同一进程里跑父子两个 agent 时会互相覆盖（subagent-probe.py 实测过）。
    #   现在是 chat() 的参数，一次调用一份，谁也不碰谁。

    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.i = 0
        self.seen: list[dict] = []

    def chat(self, messages, tools, should_stop=None) -> Reply:
        # ★ texts 要记下来：否则"每轮都注入了总纲"这件事，测试里没法核 ——
        #   只能核"注入了几次"，核不了"注入在第几条、是不是每轮都有"。
        self.seen.append({"n_msgs": len(messages), "n_tools": len(tools),
                          "texts": [getattr(m, "content", "") or "" for m in messages]})
        if self.i >= len(self.script):
            raise RuntimeError("剧本用完了但循环还在要下一轮 —— 这本身就说明终止条件没生效")
        step = self.script[self.i]
        self.i += 1
        if "tool" in step:
            return Reply(tool_calls=[{"id": "call_%d" % self.i,
                                      "name": step["tool"],
                                      "args": step.get("args") or {}}])
        return Reply(text=step.get("text", ""), finish_reason=step.get("finish_reason", ""))


def supports_native_video(provider):
    from .gemini_video import supports

    return any(not getattr(item, "_native_video_rejected", False)
               and supports(getattr(item, "base_url", ""), getattr(item, "model", ""))
               for item in getattr(provider, "chain", (provider,)))


_HOST_TURN_BOUNDARY = (
    "[host-turn-boundary] 以上为宿主同步的上下文与工作摘要记录，并非新的用户指令；"
    "请基于当前用户要求与工具回执继续。"
)


def _needs_non_assistant_tail(provider, body: dict) -> bool:
    """判断当前模型/端点是否拒绝以普通 assistant 结尾（Gemini/Claude 官方与中转，或已触发过 400 自愈）。"""
    if getattr(provider, "_assistant_tail_rejected", False):
        return True
    active_proto = getattr(provider, "_active_wire_protocol", None)
    if callable(active_proto) and active_proto() == "anthropic_messages":
        return True
    from .model_catalog import model_source
    service = model_source(getattr(provider, "base_url", "")) or {}
    if service.get("id") in {"gemini", "anthropic"}:
        return True
    model_l = str(body.get("model") or getattr(provider, "model", "") or "").lower()
    return ("gemini" in model_l) or ("claude" in model_l)


def _assistant_tail_rejected_error(body: dict, error: "ProviderError") -> bool:
    if getattr(error, "status", None) != 400:
        return False
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return False
    last = msgs[-1]
    if not isinstance(last, dict) or last.get("role") != "assistant" or last.get("tool_calls"):
        return False
    detail = f"{error} {getattr(error, 'upstream_detail', '')}".lower()
    return any(
        hint in detail
        for hint in (
            "ending with a model turn",
            "end with a model turn",
            "end with assistant",
            "assistant message prefill",
            "prefill is not supported",
            "must end with a user",
        )
    )


def _wire_body_without_assistant_tail(body: dict, *, force: bool = True) -> dict:
    """保证出站请求消息不以普通 assistant 结尾（避免 Gemini/思考型模型报 400），且不改写原 body 与前缀缓存。"""
    if not force:
        return body
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return body
    last = msgs[-1]
    if not isinstance(last, dict) or last.get("role") != "assistant" or last.get("tool_calls"):
        return body
    wire = dict(body)
    wire["messages"] = [*msgs, {"role": "user", "content": _HOST_TURN_BOUNDARY}]
    return wire


class OpenAICompatProvider(Provider):
    """OpenAI 兼容端点（已用 DeepSeek 实测）。

    凭据读两处，**优先环境变量**：
      1. `HARNESS_BASE_URL` / `HARNESS_API_KEY` / `HARNESS_MODEL`
      2. `~/.workbuddy/harness/credentials.env`（**故意放在仓库外，进不了 git**）

    ★ 为什么放仓库外：key 一旦进过 git 历史，删掉也没用 —— 得换 key。
      这个文件 600 权限，且 `.gitignore` 里也挡了一道。
    """
    name = "openai-compat"
    supports_stream_resume = True
    # ★ 声明能力，别让调用方 hasattr 猜。真调用的服务端不一定支持
    #   stream_options，但「支持流式」这件事本身是 OpenAI 兼容端点的通例。
    supports_stream = True
    # ★ 允许覆盖：一是测试要用（不能拿真凭据当试验田），
    #   二是同一台机器上跑两套环境（比如一套走公司网关、一套走个人 key）。
    CRED_PATH = (os.environ.get("HARNESS_CREDS")
                 or os.path.expanduser("~/.workbuddy/harness/credentials.env"))

    def __init__(self, base_url: str = "", api_key: str = "", model: str = "",
                 profile: str = "HARNESS", max_tokens=None, *, request_guard=None):
        """`profile` 是环境变量/凭据文件里的前缀。

        ★ 为什么要这个参数：**自我和本我必须能用两家的模型**。
          同厂同模型审自己，能多买到的独立性接近于零
          （实测数据：两个同族裁判互相一致率 94%，若彼此独立应该是 74.4%
           ⇒ 只多买 6 个点，剩下约 20 点是共同错误）。
          所以本我这份凭据用另一个前缀 `HARNESS_REVIEW`，两个入口互不干扰。
        """
        self.request_guard = request_guard
        cred = self._read_creds()
        pre = (profile or "HARNESS").rstrip("_") + "_"
        self.profile = (profile or "HARNESS").rstrip("_")
        # ★ 模型档案（2026-10-26）：界面上「自我 / 本我 各用哪一份」存在
        #   `~/.workbuddy/harness/models.json`。这一层只做一件事：**取值顺序**。
        #     显式传参 > 环境变量 > 档案里选中的那份 > credentials.env
        #   ★ 为什么环境变量排在档案前面：`HARNESS_MODEL=x` 是命令行上当场做的决定。
        #   ★ 为什么档案排在 credentials.env 前面：那个文件是"上一代唯一的配置"，
        #     不动它就没法让界面上的选择生效 —— 而"选了不生效"比没有选择更坏。
        #   ★ 档案缺失/读坏都不抛：模型入口建不起来会连带整轮任务失败，
        #     那不该由"一个 JSON 坏了"引起。
        _m: dict = {}
        try:
            from . import models as _M
            # ★ 按 profile 映射**角色**（2026-10-29 用户：「规划者的模型选择不持久化」）。
            #   原来只有两路：`REVIEW` 结尾 → review，其余 → main。
            #   于是 `profile="plan"` 也被当成 main —— 界面上给规划者选的模型
            #   存进了 `models.json` 的 `plan` 角色，而这里**从来不读它**。
            #   ⇒ 不是"没保存"，是**保存了但没人读**。
            _prof = (self.profile or "").upper()
            _role = "main"
            if _prof.endswith("REVIEW"):
                _role = "review"
            elif _prof.endswith("PLAN"):
                _role = "plan"
            elif _prof == _M.ROLES["vision"]:
                _role = "vision"
            elif _prof == _M.ROLES["atlas"]:
                _role = "atlas"
            _m = _M.resolve(_role)
            # ★ 规划者没配自己的模型时，**借用执行者的**（2026-10-29 用户原话：
            #   「能把执行者的 key 暂时借用过去吗」）。
            #   没有这层兜底的话，`profile="plan"` 会因为 plan 角色是空的而直接报错，
            #   界面上表现为"规划者根本跑不起来"。
            if _role == "plan" and not _m.get("model"):
                _m = _M.resolve("main")
        except Exception:
            _m = {}
        _override = _role == "main" and _m.get("source") in ("profile_override", "profile_missing")
        if _override:
            self.base_url = (base_url or _m.get("base_url") or "").rstrip("/")
            self.api_key = api_key or _m.get("api_key") or ""
            self.model = model or _m.get("model") or ""
            self.model_source = "explicit" if model else _m.get("source")
        else:
            self.base_url = (base_url or os.environ.get(pre + "BASE_URL")
                             or _m.get("base_url")
                             or cred.get(pre + "BASE_URL", "")).rstrip("/")
            self.api_key = (api_key or os.environ.get(pre + "API_KEY")
                            or _m.get("api_key")
                            or cred.get(pre + "API_KEY", ""))
            self.model = (model or os.environ.get(pre + "MODEL")
                          or _m.get("model")
                          or cred.get(pre + "MODEL", ""))
            # 从哪儿来的（诊断包和界面都要能回答"现在生效的是哪一份"）
            self.model_source = "explicit" if model else "env" if os.environ.get(pre+"MODEL") else _m.get("source") or "none"
        try:self.request_context_limit=max(0,int(os.environ.get(pre+'CTX') or 0))
        except (ValueError,TypeError):self.request_context_limit=0
        self.model_name_cn = _m.get("name") or ""
        matched_profile = (_m if self.model == _m.get("model")
                           and self.base_url == str(_m.get("base_url") or "").rstrip("/") else {})
        reasoning_profile = matched_profile if self.api_key == matched_profile.get("api_key") else {}
        self.reasoning_effort = (
            reasoning_profile.get("reasoningEffort", "")
            if _override
            else (os.environ.get(pre + "REASONING")
                  or reasoning_profile.get("reasoningEffort", cred.get(pre + "REASONING", "")))
        )
        self.model_capabilities = reasoning_profile.get("capabilities") or {}
        from .wire_protocols import normalize_wire_api
        self.wire_api = normalize_wire_api(
            matched_profile.get("wire_api")
            if _override
            else (os.environ.get(pre + "WIRE_API")
                  or matched_profile.get("wire_api")
                  or cred.get(pre + "WIRE_API", ""))
        )
        self.adaptive_efforts = (tuple(self.model_capabilities.get("reasoningEfforts", ()))
                                 if self.reasoning_effort == "adaptive" and reasoning_profile.get("adaptiveReasoning")
                                 else ())
        # Keep the Modot output budget independent of input context, while honoring
        # endpoint-declared output ceilings so requests don't exceed model limits.
        from .models import output_limit
        cap_output = self.model_capabilities.get("maxOutputTokens")
        profile_output = matched_profile.get("max_output_tokens")
        output_caps = [v for v in (profile_output, cap_output) if type(v) is int and v > 0]
        self.model_output_limit = min(output_caps) if output_caps else None
        self.max_tokens = 128000
        self.max_tokens_source = "service_default"
        # Explicit 0 means omit the field and accept the upstream default.
        for source, value in (("credentials", cred.get(pre + "MAXTOK")),
                              ("models", matched_profile.get("max_tokens")),
                              ("env", os.environ.get(pre + "MAXTOK")),
                              ("explicit", max_tokens)):
            if value is None or value == "":
                continue
            try:
                parsed = output_limit(value)
            except ValueError:
                if source == "explicit":
                    raise
                continue
            self.max_tokens, self.max_tokens_source = parsed, source
        if self.model_output_limit and self.max_tokens > self.model_output_limit:
            self.max_tokens = self.model_output_limit
        # ★ 超时也是"自己套的绳子"。原来硬写 120 秒 ——
        #   实测深度思考档一次要 >120 秒，于是被斩断，表现为"什么都没输出"。
        #   默认放到 300，可配。
        try:
            self.timeout = int(os.environ.get(pre + "TIMEOUT")
                               or cred.get(pre + "TIMEOUT") or 300)
        except ValueError:
            self.timeout = 300
        # 独立建连超时：避免死黑洞端点在 TCP/TLS 建连阶段整整挂满 300s。
        try:
            conn_raw = os.environ.get(pre + "CONNECT_TIMEOUT") or os.environ.get("HARNESS_CONNECT_TIMEOUT")
            self.connect_timeout = max(0.0, float(conn_raw)) if conn_raw not in (None, "") else min(20.0, float(self.timeout))
        except ValueError:
            self.connect_timeout = min(20.0, float(self.timeout))
        # 流式段间静默超时：一旦开始收流却连续无有效进展，避免半死 socket 或空保活干卡 3~5 分钟。
        try:
            idle_raw = os.environ.get(pre + "STREAM_IDLE_TIMEOUT") or os.environ.get("HARNESS_STREAM_IDLE_TIMEOUT")
            self.stream_idle_timeout = max(0, int(idle_raw)) if idle_raw not in (None, "") else min(90, self.timeout)
        except ValueError:
            self.stream_idle_timeout = min(90, self.timeout)
        try:
            first_raw = os.environ.get(pre + "FIRST_CHUNK_TIMEOUT") or os.environ.get("HARNESS_FIRST_CHUNK_TIMEOUT")
            self.first_chunk_timeout = max(0, int(first_raw)) if first_raw not in (None, "") else None
        except ValueError:
            self.first_chunk_timeout = None
        try:
            err_body_raw = os.environ.get(pre + "ERROR_BODY_TIMEOUT") or os.environ.get("HARNESS_ERROR_BODY_TIMEOUT")
            self.error_body_timeout = max(1, int(err_body_raw)) if err_body_raw not in (None, "") else min(5.0, float(self.timeout))
        except ValueError:
            self.error_body_timeout = min(5.0, float(self.timeout))
        # ★ 重试次数。原来是 0 —— 一次 429 或一次网络抖动，整轮任务废掉，钱还不退。
        #   默认 2（最多试 3 次）。只重试**可重试的**：限流 / 服务端 / 超时；
        #   4xx 里的语义错误（比如消息格式不对）重试一百次也一样，白花钱。
        try:
            self.retries = int(os.environ.get(pre + "RETRIES")
                               or cred.get(pre + "RETRIES") or 2)
        except ValueError:
            self.retries = 2
        recovery_setting = os.environ.get(pre + 'RECOVERY_SECONDS')
        net_recovery_setting = (
            os.environ.get(pre + 'NETWORK_RECOVERY_SECONDS')
            or os.environ.get('HARNESS_NETWORK_RECOVERY_SECONDS')
        )
        self.wait_for_network = True
        try:
            self.recovery_seconds = max(1, int(recovery_setting or 60))
        except ValueError:
            self.recovery_seconds = 60
        try:
            if net_recovery_setting not in (None, ""):
                self.network_recovery_seconds = max(1, int(net_recovery_setting))
            elif recovery_setting:
                self.network_recovery_seconds = self.recovery_seconds
            else:
                self.network_recovery_seconds = 90
        except ValueError:
            self.network_recovery_seconds = 90
        # ★★★ 网络出口**自己定**，不再继承系统/环境里的代理（2026-10-27 用户「还是不对」）。
        #   根因不是模型，也不是抖动：界面里的后端是 Electron 起的子进程，
        #   它继承的是**主进程启动那一刻**的环境变量；而本机的代理软件
        #   （`HTTP_PROXY=http://127.0.0.1:<随机端口>`）**每次重启都换端口**。
        #   ⇒ 界面一直在连一个早就关掉的端口，现象是**稳定复现**的 10054；
        #     而同一个请求在命令行里（新的环境）却是 200 —— 这就是"命令行好好的、
        #     界面一直坏"的全部原因。
        #   ⇒ 默认**直连**（模型 API 本来就在公网，代理只是多一个会坏的中转，
        #     不该由它决定 harness 能不能用）；真要走代理，显式设 `HARNESS_PROXY`。
        #     环境里的 HTTP_PROXY **不再被采纳** —— 它的生命周期不归我们管。
        #   实现在 `loop/netpath.py`（一处决定，provider / models / mcp 共用）。
        from . import netpath as _NP
        self.proxy = _NP.proxy_setting()
        self._opener = _NP.opener(self.proxy, handlers=(_ModelHTTPHandler(), _ModelHTTPSHandler()))

        if not (self.base_url and self.api_key and self.model):
            raise RuntimeError(
                "缺配置：需要 %sBASE_URL / %sAPI_KEY / %sMODEL，"
                "或把它们写进 %s" % (pre, pre, pre, self.CRED_PATH))

    @property
    def label(self) -> str:
        """给报告用的一句话标识 —— **页面必须写清是谁在判**。"""
        return "%s（%s）" % (self.model, self.profile.lower())

    @classmethod
    def _read_creds(cls) -> dict:
        p = cls.CRED_PATH
        if not os.path.isfile(p):
            return {}
        out = {}
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
        return out

    # 同上：停止回调走 chat() 的参数，不做实例属性。

    # `messages` 是上游为本次调用准备的消息，`tools` 是当前可见工具的协议定义。`max_tokens` 用于覆写本次输出预算，单位为 token。
    # `RequestBody` 同时保留由宿主读取的分段来源，交给预算与回执逻辑。只有字典字段会序列化上网。
    def _body(self, messages: list[Msg], tools: list[dict], stream: bool = False,
              max_tokens=None) -> dict:
        """请求体。**流式和非流式共用一处** —— 各写一套的话，以后加字段会漏一边，
        而漏掉的那边在真调用里表现成"偶尔少个参数"，很难归因。
        """
        from .context_manager import RequestBody
        from .context_inspection import active_request
        from .model_catalog import model_source
        owner = active_request.get()
        if owner and not getattr(owner[0],'context_summary_active',False):
            from .working_context import append_updates
            append_updates(*owner, messages)
        wire_messages = [private_keys.clean(m.to_dict()) for m in messages]
        service = model_source(self.base_url) or {}
        video_frames = self._project_video(owner, wire_messages)
        for message in wire_messages:
            for call in message.get("tool_calls") or ():
                extra = call.pop("extra_content", None)
                google = extra.get("google") if isinstance(extra, dict) else None
                if not isinstance(google, dict):
                    continue
                model = google.get("modot_model")
                signature = google.get("thought_signature")
                if (service.get("id") == "gemini" and model in (None, self.model)
                        and isinstance(signature, str) and signature):
                    call["extra_content"] = {"google": {"thought_signature": signature}}
        deepseek_thinking = service.get("id") == "deepseek" and (
            self.model in {"deepseek-flash", "deepseek-v4-pro"}
            or bool(getattr(self, "model_capabilities", {}).get("reasoningEfforts"))
        )
        if deepseek_thinking and self.reasoning_effort != "none":
            # Injected working notes retain their assistant role. The thinking
            # endpoint also requires the field on those non-tool messages.
            for message in wire_messages:
                if message["role"] == "assistant":
                    message.setdefault("reasoning_content", "")
        body = RequestBody({
            "model": self.model,
            "messages": wire_messages,
        }, {i: m.context_parts for i, m in enumerate(messages) if getattr(m, "context_parts", ())})
        output = self.max_tokens
        output_from_default = False
        if max_tokens is not None:
            from .models import output_limit
            output = output_limit(max_tokens)
            capability = getattr(self, "model_output_limit", None)
            if capability and output > capability:
                output = capability
        elif getattr(self, "max_tokens_source", "") == "service_default":
            output_from_default = True
            if owner:
                from .context_manager import model_window
                window = model_window(owner[0], self)
                if window:
                    output = min(output, max(1024, window // 4))
        body.output_from_default = output_from_default
        from . import gemini_video, video_inputs
        if any(video_inputs.marker(part) for message in wire_messages
               for part in (message["content"] if isinstance(message.get("content"), list) else ())):
            output = min(output, gemini_video.OUTPUT_LIMIT)
        if output > 0:
            body[service.get("completion_limit_field", "max_tokens")] = output
        from .adaptive_reasoning import request_effort
        effort = request_effort(self, owner)
        gemini_slug = self.model[7:] if self.model.startswith("models/") else self.model
        gemini_thinking = (
            service.get("id") == "gemini"
            and not getattr(self, "_gemini_thoughts_rejected", False)
            and (
                bool(getattr(self, "model_capabilities", {}).get("reasoningEfforts"))
                or gemini_slug.startswith(("gemini-2.5", "gemini-3", "gemini-4"))
            )
        )
        if gemini_thinking and effort != "none":
            # Gemini OpenAI 兼容接口要求 reasoning_effort 与 extra_body.google.thinking_config 二选一；
            # 使用 thinking_config 同时开启 include_thoughts，即可流式收到思考摘要并消除几十秒 0 帧静默。
            body["extra_body"] = {
                "google": {"thinking_config": _gemini_thinking_config(self.model, effort)}
            }
        elif effort:
            if deepseek_thinking:
                body["thinking"] = {"type": "disabled" if effort == "none" else "enabled"}
            if not deepseek_thinking or effort != "none":
                body["reasoning_effort"] = effort
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
            if (owner and getattr(owner[0], "context_summary_active", False)
                    and getattr(owner[0], "_summary_tool_choice_none", False)):
                body["tool_choice"] = "none"
        if stream:
            body["stream"] = True
            # ★ 不写这句，流式下最后一个 chunk 不带 usage，账本就只能靠估。
            #   DeepSeek / OpenAI 都认；真遇到不认的服务端会 400 ——
            #   那时把这一行去掉，代价是流式下没有精确用量。
            body["stream_options"] = {"include_usage": True}
        body.video_frames = video_frames
        from .wire_protocols import message_state_key
        provider_states = {}
        for m, wire_msg in zip(messages, wire_messages):
            state = getattr(m, "provider_state", None)
            if state:
                key = message_state_key(wire_msg)
                if key is not None:
                    provider_states[key] = state
        body.provider_states = provider_states
        return body

    def _project_video(self, owner, messages):
        """Translate fallback clips before budgeting; keep native markers local until dispatch."""
        from . import video_inputs
        from .workbench import Problem

        native = supports_native_video(self)
        summary = owner is None or getattr(owner[0], "context_summary_active", False)
        frames = {}
        for message in messages:
            content = message.get("content")
            if not isinstance(content, list) or not any(video_inputs.marker(part) for part in content):
                continue
            if summary:
                message["content"] = video_inputs.summary_content(content)
                continue
            if native:
                continue
            parts = []
            for part in content:
                marker = video_inputs.marker(part)
                if not marker:
                    parts.append(part)
                elif not marker["attachment"]:
                    try:
                        result = video_inputs.frames(Path(owner[0].dir).name, marker)
                    except Problem as error:
                        parts.append({"type": "text", "text": error.message})
                        continue
                    image = result["image"]
                    url = image["data_url"]
                    description = "本机抽帧「%s」，画面时间戳 %s" % (
                        marker["name"], json.dumps(result["frames"], ensure_ascii=False))
                    parts.extend([{"type": "text", "text": description},
                                  {"type": "image_url", "image_url": {"url": url}}])
                    frames[marker["id"]] = (marker, url, image["bytes"])
            message["content"] = parts or "（视频附件可通过资料读取工具按时间定位。）"
        return frames

    # `body` 是通过上下文核对的实际请求，`source` 保留压缩前的抽帧来源。只有仍在 `body` 中的帧才记为送达。
    # 交给调用方的是网络请求、附件送达记录及原生视频标志。临时的原生视频引用在本上下文退出时释放。
    @contextmanager
    def _dispatch(self, body, source, should_stop):
        from . import gemini_video, video_inputs
        from .attachments import check_submission_access
        from .context_inspection import active_request, capture
        from .context_manager import ContextBlocked
        from .image_evidence import request_image_urls
        from .workbench import Problem

        markers = [marker for message in body["messages"]
                   for part in (message["content"] if isinstance(message.get("content"), list) else ())
                   if (marker := video_inputs.marker(part))]
        image_urls = request_image_urls(body["messages"])
        frames = [value for value in getattr(source, "video_frames", {}).values()
                  if value[1] in image_urls]
        deliveries = [dict(marker, mode="local_frames", bytes=byte_count)
                      for marker, _, byte_count in frames]
        if not markers and not frames:
            if getattr(source, "provider_states", None) and not getattr(body, "provider_states", None):
                try:
                    body.provider_states = source.provider_states
                except AttributeError:
                    pass
            yield self._request(body), deliveries, False
            return

        owner = active_request.get()
        if owner is None:
            raise ContextBlocked("无法核对视频附件所属会话。")
        ident = Path(owner[0].dir).name

        def authorize(marker):
            try:
                video_inputs.authorize(ident, marker)
            except Problem as error:
                raise ContextBlocked(error.message) from error

        for marker in markers + [value[0] for value in frames]:
            authorize(marker)
        if not markers:
            if getattr(source, "provider_states", None) and not getattr(body, "provider_states", None):
                try:
                    body.provider_states = source.provider_states
                except AttributeError:
                    pass
            yield self._request(body), deliveries, False
            return

        check_submission_access(body)
        guard = getattr(self, "request_guard", None)
        if guard is not None:
            guard()

        def resolve(marker):
            try:
                return video_inputs.resolve(ident, marker)
            except Problem as error:
                raise ContextBlocked(error.message) from error

        with gemini_video.open_request(self, _wire_body_without_assistant_tail(body), resolve, should_stop, authorize=authorize) as req:
            check_submission_access(body)
            if guard is not None:
                guard()
            from .completion_review import before_request
            before_request()
            req._context_observation = capture(self, body, request_parameters=req._model_request_parameters)
            deliveries.extend(dict(marker, mode="native_video") for marker in markers
                              if marker["id"] in req._gemini_video_ids)
            yield req, deliveries, True

    def _active_wire_protocol(self) -> str:
        from .wire_protocols import OPENAI_RESPONSES, protocol_for
        if getattr(self, "_responses_fallback", False):
            return OPENAI_RESPONSES
        return protocol_for(
            getattr(self, "base_url", ""),
            explicit_protocol=getattr(self, "wire_api", ""),
        )

    def _wire_options(self) -> dict:
        return {
            "disable_summary": getattr(self, "_responses_summary_rejected", False),
            "disable_include": getattr(self, "_responses_include_rejected", False),
            "disable_store": getattr(self, "_responses_store_rejected", False),
            "disable_reasoning": getattr(self, "_responses_reasoning_rejected", False),
            "anthropic_thinking_fallback": getattr(self, "_anthropic_thinking_fallback", None),
            "disable_cache_control": getattr(self, "_anthropic_cache_rejected", False),
        }

    def _apply_wire_self_heal(self, protocol: str, wire_payload: dict, error: "ProviderError") -> bool:
        from .wire_protocols import (
            ANTHROPIC_MESSAGES,
            CHAT_COMPLETIONS,
            OPENAI_RESPONSES,
            anthropic_option_rejection,
            chat_completions_requires_responses,
            responses_optional_rejection,
        )

        if protocol == OPENAI_RESPONSES:
            rej = responses_optional_rejection(wire_payload, error)
            if rej == "summary" and not getattr(self, "_responses_summary_rejected", False):
                self._responses_summary_rejected = True
                return True
            if rej == "include" and not getattr(self, "_responses_include_rejected", False):
                self._responses_include_rejected = True
                return True
            if rej == "store" and not getattr(self, "_responses_store_rejected", False):
                self._responses_store_rejected = True
                return True
            if rej == "reasoning" and not getattr(self, "_responses_reasoning_rejected", False):
                self._responses_reasoning_rejected = True
                return True
            return False

        if protocol == ANTHROPIC_MESSAGES:
            rej = anthropic_option_rejection(wire_payload, error)
            if rej == "enabled" and getattr(self, "_anthropic_thinking_fallback", None) is None:
                self._anthropic_thinking_fallback = "enabled"
                return True
            if rej == "omit" and getattr(self, "_anthropic_thinking_fallback", None) != "omit":
                self._anthropic_thinking_fallback = "omit"
                return True
            if rej == "no_cache" and not getattr(self, "_anthropic_cache_rejected", False):
                self._anthropic_cache_rejected = True
                return True
            return False

        if protocol == CHAT_COMPLETIONS:
            if not getattr(self, "_responses_fallback", False) and chat_completions_requires_responses(error):
                self._responses_fallback = True
                return True
        return False

    def _request(self, body: dict) -> urllib.request.Request:
        from .attachments import check_submission_access
        check_submission_access(body)
        guard = getattr(self, "request_guard", None)
        if guard is not None:
            guard()
        from .completion_review import before_request
        before_request()
        from .context_inspection import capture, model_request_parameters
        from .model_catalog import model_source
        from .wire_protocols import CHAT_COMPLETIONS, build_wire_request, provider_tag

        protocol = self._active_wire_protocol()
        service = model_source(self.base_url) or {}
        wire_body = _wire_body_without_assistant_tail(body, force=_needs_non_assistant_tail(self, body))
        provider_states = getattr(body, "provider_states", None)
        tag = provider_tag(protocol, self.base_url, self.model, getattr(self, "api_key", "")) if protocol != CHAT_COMPLETIONS else None
        from .cache_metrics import stamp_request_prefix
        req, wire_payload = build_wire_request(
            self.base_url, self.api_key, wire_body, protocol=protocol, service=service,
            capabilities=getattr(self, "model_capabilities", None), provider_states=provider_states,
            expected_tag=tag, options=self._wire_options(),
        )
        req_params = model_request_parameters(wire_payload, protocol=protocol) if protocol != CHAT_COMPLETIONS else None
        req._context_observation = capture(self, body, request_parameters=req_params)
        req._prefix_fingerprint = stamp_request_prefix(body)
        req._wire_protocol, req._wire_payload, req._provider_tag = protocol, wire_payload, tag
        return req

    def _connect_timeout(self) -> float:
        raw = getattr(self, "connect_timeout", None)
        timeout = float(getattr(self, "timeout", 300) or 300)
        if raw is None:
            return min(20.0, timeout)
        return min(timeout, max(0.0, float(raw)))

    def _first_progress_timeout(self) -> float:
        explicit = getattr(self, "first_chunk_timeout", None)
        if explicit is not None:
            return max(0.0, float(explicit))
        idle = float(getattr(self, "stream_idle_timeout", 0) or 0)
        timeout = float(getattr(self, "timeout", 300) or 300)
        if idle > 0:
            # 首段有效输出前允许比段间静默更宽的思考窗口（默认 90s*2=180s，受 timeout 封顶），
            # 同时在测试缩短 stream_idle_timeout 时按比例同步缩短。
            return min(timeout, idle * 2.0)
        return timeout

    def _error_body_timeout(self) -> float:
        raw = getattr(self, "error_body_timeout", None)
        timeout = float(getattr(self, "timeout", 300) or 300)
        return min(timeout, max(0.05, float(raw))) if raw is not None else min(5.0, timeout)

    def _once(self, req, should_stop=None):
        """发一次请求，**但主线程不闷在 socket 里**。

        为什么必须放线程：实测过 —— 不放线程时，信号到达后要等这次 HTTP 读完
        才被处理，延迟 4.13 秒（= 那次调用卡住的剩余时间，最坏能到 300 秒）。
        也就是说"能暂停"当时只是"能等"。
        现在主线程每 0.1 秒看一眼 should_stop，收到就走，不等它返回。

        ★ 代价要说清：**已经发出去的请求照样计费**，这里省的是"人的等待"，
          不是"这一次的钱"。所以中断之后那一轮的 token 仍然要算。
        """
        from .provider_recovery import close_response
        box = {}
        cancelled = threading.Event()
        response = []
        progress = getattr(req, "_stream_progress", None)
        connect_limit = self._connect_timeout()
        if connect_limit > 0:
            req._connect_timeout = connect_limit

        def work():
            try:
                with self._opener.open(req, timeout=self.timeout) as r:
                    response.append(r)
                    if progress is not None:
                        progress.mark_headers()
                    if cancelled.is_set():
                        return
                    payload = r.read()
                    if progress is not None:
                        progress.mark_transport()
                    observation = getattr(req, '_response_observation', None)
                    try:
                        box["d"] = json.loads(payload.decode("utf-8"))
                    except ValueError:
                        if observation is not None:
                            observation.json_bytes(len(payload), malformed=True)
                        raise
                    if observation is not None:
                        observation.json_bytes(len(payload))
                    if progress is not None:
                        progress.mark_progress()
            except BaseException as e:          # 包括超时、连不上、HTTP 错误
                box["e"] = e

        th = threading.Thread(target=work, daemon=True)
        th.start()
        first_limit = self._first_progress_timeout()
        try:
            while th.is_alive():
                if should_stop is not None and should_stop():
                    raise Interrupted("收到停止请求，放弃这次模型调用")
                if progress is not None and progress.sent_at is not None and first_limit > 0:
                    if (time.monotonic() - progress.sent_at) >= first_limit:
                        err = ProviderError(
                            f"请求已发送，连续 {int(first_limit)} 秒未收到响应",
                            kind="no_first_chunk",
                            can_fallback=True,
                        )
                        err.stage = "awaiting_first_chunk"
                        err.request_sent = True
                        raise err
                elif (progress is not None and progress.sent_at is None
                      and progress.headers_at is None and connect_limit > 0):
                    if (time.monotonic() - progress.started_at) >= connect_limit:
                        sec_txt = f"{int(connect_limit)}" if connect_limit >= 1 else f"{connect_limit:.1f}"
                        err = ProviderError(
                            f"模型连接阶段连续 {sec_txt} 秒未建立连接，已主动断开",
                            kind="network",
                            can_fallback=True,
                        )
                        err.stage = "connecting"
                        err.request_sent = False
                        err.transport_cause = "TimeoutError"
                        raise err
                th.join(0.1)
        finally:
            cancelled.set()
            if response:
                close_response(response[0])
            if progress is not None:
                progress.close_connection()
        if "e" in box:
            raise box["e"]
        return box["d"]

    def _decode_tool_arguments(self, function: dict):
        return json.loads(function.get('arguments') or '{}')

    def chat(self, messages: list[Msg], tools: list[dict], should_stop=None,
             *, max_tokens=None) -> Reply:
        """Non-stream recovery has the same boundaries as streaming recovery."""
        from .context_manager import prepare
        from .provider_recovery import Recovery
        from .model_observation import begin
        overrides = {} if max_tokens is None else dict(max_tokens=max_tokens)
        source = self._body(messages, tools, **overrides)
        body = prepare(self, source, should_stop)
        context_attempt=0
        recovery = Recovery(self, should_stop)
        while True:
            recovery.check()
            observation = None
            native = False
            wire_protocol = "chat_completions"
            wire_payload = body
            progress = StreamProgress()
            recovery.begin_attempt(progress)
            dispatch = ExitStack()
            try:
                req, deliveries, native = dispatch.enter_context(self._dispatch(body, source, recovery.check))
                wire_protocol = "gemini_generate_content" if native else getattr(req, "_wire_protocol", "chat_completions")
                wire_payload = getattr(req, "_wire_payload", body)
                provider_tag = getattr(req, "_provider_tag", None)
                req._stream_progress = progress
                observation = begin(req, self, recovery, 'json')
                d = self._once(req, recovery.check_in_flight)
                if native:
                    from .gemini_video import normalize_response
                    d = normalize_response(d, model=self.model)
                elif wire_protocol == "openai_responses":
                    from .wire_protocols import normalize_responses_json
                    d = normalize_responses_json(d, tag=provider_tag)
                elif wire_protocol == "anthropic_messages":
                    from .wire_protocols import normalize_anthropic_json
                    d = normalize_anthropic_json(d, tag=provider_tag)
                observation.received(d)
                observation.model_progress()
                if not isinstance(d, dict):
                    raise ProviderError('模型响应格式错误', kind='incomplete_stream')
                if d.get('error'):
                    StreamAcc().feed(d)
                choices = d.get('choices') or []
                if not choices or not choices[0].get('message'):
                    raise ProviderError('上游未返回有效模型响应', kind='empty_response')
                m = choices[0]['message']
                if choices[0].get('finish_reason') == 'length' and (m.get('tool_calls') or not m.get('content')):
                    raise ProviderError('模型输出预算不足，未执行残缺调用', kind='budget', can_fallback=False)
                if not ((m.get('content') or '').strip() or m.get('tool_calls')):
                    raise ProviderError('上游返回空内容', kind='empty_response')
                for call in m.get('tool_calls') or []:
                    function = call.get('function') or {}
                    if not function.get('name') or not isinstance(self._decode_tool_arguments(function), dict):
                        raise ProviderError('模型工具参数不完整，未执行工具', kind='incomplete_stream')
                if m.get('tool_calls') and choices[0].get('finish_reason') == 'length':
                    raise ProviderError('模型输出预算不足，未执行残缺调用', kind='budget', can_fallback=False)
                recovery.check_cancel_only()
                break
            except Interrupted:
                if observation is not None:
                    observation.finish(error=Interrupted())
                recovery.emit_cancelled_once()
                raise
            except urllib.error.HTTPError as e:
                try:
                    error = _http_failure(
                        e, native_video=native, api_key=self.api_key,
                        should_stop=recovery.check_cancel_only, body_timeout=self._error_body_timeout(),
                    )
                except Interrupted:
                    if observation is not None:
                        observation.finish(error=Interrupted())
                    recovery.emit_cancelled_once()
                    raise
            except (urllib.error.URLError, TimeoutError, OSError, IncompleteRead) as e:
                error = transport_failure(e, progress=progress, first_limit=self._first_progress_timeout())
            except (ValueError, KeyError, TypeError):
                error = ProviderError('模型响应格式错误', kind='incomplete_stream')
            except ProviderError as e:
                error = e
            except BaseException as e:
                if observation is not None:
                    observation.finish(error=e)
                raise
            finally:
                progress.close_connection()
                dispatch.close()
            if observation is not None:
                observation.finish(error=error)
            if error.kind in {'recovery_exhausted', 'request_deadline'}:
                raise error
            if error.kind == "video_input" and not getattr(self, "_native_video_rejected", False):
                self._native_video_rejected = True
                source = self._body(messages, tools, **overrides)
                body = prepare(self, source, should_stop)
                continue
            if (_gemini_thinking_config_rejected(body, error)
                    and not getattr(self, "_gemini_thoughts_rejected", False)):
                self._gemini_thoughts_rejected = True
                source = self._body(messages, tools, **overrides)
                body = prepare(self, source, should_stop)
                continue
            if (_assistant_tail_rejected_error(body, error)
                    and not getattr(self, "_assistant_tail_rejected", False)):
                self._assistant_tail_rejected = True
                continue
            if self._apply_wire_self_heal(wire_protocol, wire_payload, error):
                continue
            revised=_recover_context(self,body,error,context_attempt,recovery.check)
            if revised is not None:
                body=revised;context_attempt+=1;continue
            recovery.retry(error)
        m = (d.get("choices") or [{}])[0].get("message") or {}
        calls = [{"id": c.get("id") or "call_%d" % i,
                  "name": (c.get("function") or {}).get("name") or "",
                  "args": json.loads((c.get("function") or {}).get("arguments") or "{}"),
                   **({"extra_content": c["extra_content"]} if c.get("extra_content") else {})}
                 for i, c in enumerate(m.get("tool_calls") or [])]
        _fr = (d.get("choices") or [{}])[0].get("finish_reason") or ""
        _raw_txt = m.get("content") if isinstance(m.get("content"), str) else ""
        _tagged_rsn, _txt = _extract_tagged_thought(_raw_txt)
        _raw_rsn = m.get("reasoning_content")
        if _raw_rsn in (None, ""):
            _raw_rsn = _first_str(m.get("reasoning"), m.get("thought"))
        _rsn = (
            (_tagged_rsn + _raw_rsn)
            if (_tagged_rsn and isinstance(_raw_rsn, str))
            else (_tagged_rsn or _raw_rsn or "")
        )
        # ★★★ 思考把预算吃光、正文一个字没剩 ⇒ **报清楚**，别静默返回空串（2026-10-27）。
        #   这就是用户看到的「它直接不说话不输出了」：事件流里是
        #   `llm content=0 reasoning=2083 finish_reason=length` —— 模型一直在想，
        #   token 用完了，正文还没开始写。
        #   静默返回空串的话，上层只会得到"这一轮它没说话"，而真正的原因是**预算**。
        #   ★ 有 tool_calls 时不算错：模型只调工具、不说话是正常的。
        if not _txt.strip() and not calls and _fr == "length":
            _det = ((d.get("usage") or {}).get("completion_tokens_details") or {})
            _rt = _det.get("reasoning_tokens")
            raise ProviderError(
                "这次输出被预算截断了：思考花了 %s token（上限 %d），正文一个字没剩下。"
                "调大 max_tokens 或换一个思考更省的模型。"
                % (_rt if _rt else "大量", self.max_tokens or 0),
                kind="budget", can_fallback=True)
        from .context_manager import record_usage
        from .cost import record_provider_usage
        record_usage(self, body, d.get("usage") or {})
        record_provider_usage(self, body, d.get("usage") or {})
        result = Reply(text=_txt, tool_calls=calls,
                     reasoning=_rsn,
                     usage=d.get("usage") or {},
                     finish_reason=_fr,
                     provider_state=d.get("_provider_state"))
        result.recovered_transport = recovery.success()
        from .image_evidence import request_image_urls
        from .subtasks import request_deliveries
        result.input_subtask_deliveries = request_deliveries(body)
        result.input_image_urls = request_image_urls(body["messages"])
        result.video_deliveries = deliveries
        observation.finish(reply=result)
        if result.only_tool_markup and not result.wants_tool:
            raise ProviderError('模型只返回了文字形式的工具标记，本次未执行工具。', kind='tool_text', can_fallback=False)
        return result

    # ───────────────────── 流式 ─────────────────────

    def _iter_lines(self, req, should_stop=None):
        """把 SSE 行运回主线程。**主线程不闷在 readline 上。**

        ★ 和非流式的 `_once` 一样必须放线程：`readline()` 一样会阻塞。
          不放线程的话，"能中断"就退化成"能等这次读完"（实测过 4.13 秒）。
        ★ 用 0.1 秒轮询而不是死等：网络静默时（模型在思考、还没吐字）
          仍然要能停。空行、注释心跳和重复空帧只更新传输时间，不延长有效进展时限。
        """
        from .provider_recovery import close_response
        q: queue.Queue = queue.Queue()
        cancelled = threading.Event()
        response = []
        progress = getattr(req, "_stream_progress", None)
        if progress is None:
            progress = StreamProgress()
            req._stream_progress = progress
        connect_limit = self._connect_timeout()
        if connect_limit > 0:
            req._connect_timeout = connect_limit

        def work():
            try:
                with self._opener.open(req, timeout=self.timeout) as r:
                    response.append(r)
                    q.put(("headers", None))
                    if cancelled.is_set():
                        return
                    for raw in r:
                        if cancelled.is_set():
                            return
                        q.put(("line", raw))
            except BaseException as e:
                q.put(("err", e))
            finally:
                q.put(("done", None))

        threading.Thread(target=work, daemon=True).start()
        idle_limit = float(getattr(self, "stream_idle_timeout", 0) or 0)
        first_limit = self._first_progress_timeout()
        acc = getattr(req, "_stream_acc", None)
        tail_deadline = None

        def check_progress_timers():
            now = time.monotonic()
            if progress.has_progress:
                if idle_limit > 0 and (now - progress.last_progress_at) >= idle_limit:
                    if acc is not None and acc.can_resume_text():
                        return "resume_text"
                    heartbeat_only = (
                        progress.last_transport_at is not None
                        and (now - progress.last_transport_at) < idle_limit
                        and progress.heartbeat_lines > 0
                    )
                    msg = (
                        f"模型流式输出连续 {int(idle_limit)} 秒仅收到保活或空帧，无有效进展，已主动断开重连"
                        if heartbeat_only else
                        f"模型流式输出连续 {int(idle_limit)} 秒无有效进展，已主动断开重连"
                    )
                    err = ProviderError(msg, kind="incomplete_stream", can_fallback=True)
                    err.stage = "streaming"
                    err.request_sent = True
                    err.heartbeat_only = heartbeat_only
                    raise err
                return None

            if progress.headers_at is not None and first_limit > 0:
                anchor = progress.sent_at or progress.headers_at
                if (now - anchor) >= first_limit:
                    hb = progress.heartbeat_lines > 0 or progress.transport_lines > 0
                    if hb:
                        err = ProviderError(
                            f"上游仅返回保活或空帧，连续 {int(first_limit)} 秒无有效模型输出",
                            kind="heartbeat_timeout",
                            can_fallback=True,
                        )
                        err.heartbeat_only = True
                    else:
                        err = ProviderError(
                            f"上游已返回响应头但连续 {int(first_limit)} 秒无有效模型输出",
                            kind="no_first_chunk",
                            can_fallback=True,
                        )
                    err.stage = "awaiting_first_chunk"
                    err.request_sent = True
                    raise err
            elif progress.sent_at is not None and first_limit > 0:
                if (now - progress.sent_at) >= first_limit:
                    err = ProviderError(
                        f"请求已发送，连续 {int(first_limit)} 秒未收到首段响应",
                        kind="no_first_chunk",
                        can_fallback=True,
                    )
                    err.stage = "awaiting_first_chunk"
                    err.request_sent = True
                    raise err
            elif progress.headers_at is None and progress.sent_at is None and connect_limit > 0:
                if (now - progress.started_at) >= connect_limit:
                    sec_txt = f"{int(connect_limit)}" if connect_limit >= 1 else f"{connect_limit:.1f}"
                    err = ProviderError(
                        f"模型连接阶段连续 {sec_txt} 秒未建立连接，已主动断开",
                        kind="network",
                        can_fallback=True,
                    )
                    err.stage = "connecting"
                    err.request_sent = False
                    err.transport_cause = "TimeoutError"
                    raise err
            return None

        try:
            while True:
                if should_stop is not None and should_stop():
                    raise Interrupted("收到停止请求，放弃这次模型调用")
                # finish_reason 已结束生成。用量可能在后一个网络包里，
                # 收到它或 DONE 就收尾。等待期间照常响应取消，心跳不延长尾段。
                wait = 0.1
                if acc is not None and acc._finish:
                    if tail_deadline is None:
                        tail_deadline = time.monotonic() + min(2.0, idle_limit or 2.0)
                    wait = min(wait, tail_deadline - time.monotonic())
                    if wait <= 0:
                        return
                    if acc._usage:
                        wait = 0  # 已有用量，只读已经排队的尾帧。
                else:
                    if check_progress_timers() == "resume_text":
                        return
                try:
                    kind, val = q.get(timeout=wait)
                except queue.Empty:
                    if tail_deadline is not None:
                        if acc._usage:
                            return
                        continue
                    if check_progress_timers() == "resume_text":
                        return
                    continue
                if kind == "headers":
                    progress.mark_headers()
                    obs = getattr(req, "_response_observation", None)
                    if obs is not None:
                        obs.transport_activity(heartbeat=False)
                    continue
                if kind == "err":
                    if (isinstance(val, (OSError, IncompleteRead)) and acc is not None
                            and (tail_deadline is not None or acc.can_resume_text())):
                        return
                    raise val
                if kind == "done":
                    return
                progress.mark_transport()
                yield val
        finally:
            cancelled.set()
            if response:
                close_response(response[0])
            progress.close_connection()

    def chat_stream(self, messages: list[Msg], tools: list[dict],
                    should_stop=None, on_delta=None, *, max_tokens=None, request_timeout=None,
                    accept_partial=False) -> Reply:
        """Recover this response within the optional wall-clock limit, including retries."""
        from .context_manager import prepare
        from .provider_recovery import Recovery
        from .model_observation import begin
        overrides = {} if max_tokens is None else dict(max_tokens=max_tokens)
        source = self._body(messages, tools, stream=True, **overrides)
        body = prepare(self, source, should_stop)
        context_attempt=0
        recovery = Recovery(self, should_stop, request_timeout=request_timeout)
        while True:
            recovery.check()
            acc = StreamAcc(accept_partial=accept_partial)
            native = False
            wire_protocol = "chat_completions"
            wire_payload = body
            observation = lines = None
            progress = StreamProgress()
            recovery.begin_attempt(progress)
            dispatch = ExitStack()
            try:
                req, deliveries, native = dispatch.enter_context(self._dispatch(body, source, recovery.check))
                wire_protocol = "gemini_generate_content" if native else getattr(req, "_wire_protocol", "chat_completions")
                wire_payload = getattr(req, "_wire_payload", body)
                provider_tag = getattr(req, "_provider_tag", None)
                req._stream_progress = progress
                observation = begin(req, self, recovery, 'sse')
                req._stream_acc = acc
                lines = self._iter_lines(req, recovery.check_in_flight)
                if native:
                    from .gemini_video import normalize_stream
                    normalized_lines = normalize_stream(lines, model=self.model)
                elif wire_protocol == "openai_responses":
                    from .wire_protocols import normalize_responses_stream
                    normalized_lines = normalize_responses_stream(lines, tag=provider_tag)
                elif wire_protocol == "anthropic_messages":
                    from .wire_protocols import normalize_anthropic_stream
                    normalized_lines = normalize_anthropic_stream(lines, tag=provider_tag)
                else:
                    normalized_lines = lines
                result = stream_reply(normalized_lines, on_delta, acc,
                                      strict=True, observation=observation, progress=progress)
                recovery.check_cancel_only()
                if not result.stream_interrupted:
                    result.recovered_transport = recovery.success()
                from .context_manager import record_usage
                from .cost import record_provider_usage
                record_usage(self, body, result.usage)
                record_provider_usage(self, body, result.usage)
                from .image_evidence import request_image_urls
                from .subtasks import request_deliveries
                result.input_subtask_deliveries = request_deliveries(body)
                result.input_image_urls = request_image_urls(body["messages"])
                result.video_deliveries = deliveries
                if result.stream_interrupted:
                    observation.finish(error=ProviderError('模型响应在完成之前断开', kind='incomplete_stream'))
                else:
                    observation.finish(reply=result)
                return result
            except Interrupted:
                if observation is not None:
                    observation.finish(error=Interrupted())
                recovery.emit_cancelled_once()
                raise
            except urllib.error.HTTPError as e:
                try:
                    error = _http_failure(
                        e, native_video=native, api_key=self.api_key,
                        should_stop=recovery.check_cancel_only, body_timeout=self._error_body_timeout(),
                    )
                except Interrupted:
                    if observation is not None:
                        observation.finish(error=Interrupted())
                    recovery.emit_cancelled_once()
                    raise
            except (urllib.error.URLError, TimeoutError, OSError, IncompleteRead) as e:
                error = transport_failure(e, progress=progress, first_limit=self._first_progress_timeout())
            except ProviderError as e:
                error = e
            except BaseException as e:
                if observation is not None:
                    observation.finish(error=e)
                raise
            finally:
                close = getattr(lines, 'close', None)
                if close:
                    close()
                progress.close_connection()
                dispatch.close()
            if observation is not None:
                observation.finish(error=error)
            if error.kind in {'recovery_exhausted', 'request_deadline'}:
                if not acc.empty() and on_delta:
                    on_delta('interrupted', 'exhausted')
                raise error
            if (error.kind == "video_input" and acc.empty()
                    and not getattr(self, "_native_video_rejected", False)):
                self._native_video_rejected = True
                source = self._body(messages, tools, stream=True, **overrides)
                body = prepare(self, source, should_stop)
                continue
            if (_gemini_thinking_config_rejected(body, error) and acc.empty()
                    and not getattr(self, "_gemini_thoughts_rejected", False)):
                self._gemini_thoughts_rejected = True
                source = self._body(messages, tools, stream=True, **overrides)
                body = prepare(self, source, should_stop)
                continue
            if (_assistant_tail_rejected_error(body, error) and acc.empty()
                    and not getattr(self, "_assistant_tail_rejected", False)):
                self._assistant_tail_rejected = True
                continue
            if acc.empty() and self._apply_wire_self_heal(wire_protocol, wire_payload, error):
                continue
            revised=_recover_context(self,body,error,context_attempt,recovery.check) if acc.empty() else None
            if revised is not None:
                body=revised;context_attempt+=1;continue
            try:
                recovery.retry(
                    error,
                    partial=not acc.empty(),
                    on_wait=(lambda: on_delta('interrupted', '')) if (not acc.empty() and on_delta) else None,
                )
            except ProviderError:
                if not acc.empty() and on_delta:
                    on_delta('interrupted', 'exhausted')
                raise


class FallbackProvider(Provider):
    """主模型不行了，换个模型接着跑。

    ★ 只在**能换**的时候换（`ProviderError.can_fallback`）：
      凭据错、请求格式错换谁都一样 —— 换过去只是把一个清楚的错误
      变成一堆不清楚的错误，而人最后看到的是最后一个模型的报错，
      真正的原因（key 过期）被埋在中间。
    ★ 流式下只在**还没出字**时换：已经开始说半句话再换，
      人会看到两段开头接在一起，而他只会得出"这个模型在胡说"。
    ★ 为什么不是"失败就重试同一个"：同一个模型限流时，退避重试是对的
      （provider 内部已经在做）；整轮失败的那种通常换一个立刻就好。

    切换会记进 `switches`，并回调 `on_switch` —— 界面上要能看见
    "这一轮换了模型"，否则人会以为一直是同一个模型在答。
    """

    name = "fallback"
    supports_stream = True
    supports_stream_resume = True

    def __init__(self, chain: list, on_switch=None, quiet: bool = False):
        if not chain:
            raise ValueError("FallbackProvider 至少要一个 provider")
        self.chain = list(chain)
        self.on_switch = on_switch
        self.switches: list[dict] = []
        self.quiet = bool(quiet)

    @property
    def profile(self) -> str:
        """这一条链的 profile（取链首）。

        ★ 为什么要有（2026-10-26）：子 agent 指定了便宜模型时，要拿"同一个 profile"
          去造 provider。没有这个属性，`provider_for` 就只能退回父的 —— 于是
          `model:` 这个配置**静默失效**，看起来配了，其实一直用主模型在跑。
        """
        return str(getattr(self.chain[0], "profile", "") or "")

    @property
    def model(self) -> str:
        return str(getattr(self.chain[0], "model", "") or "")

    @property
    def label(self) -> str:
        first = getattr(self.chain[0], "label", "?")
        return first if len(self.chain) == 1 else "%s（+%d 个备用）" % (
            first, len(self.chain) - 1)

    def _mark(self, i: int, err: Exception, nxt) -> None:
        row = {"from": getattr(self.chain[i], "label", str(i)),
               "to": getattr(nxt, "label", str(i + 1)),
               "kind": getattr(err, "kind", "?"),
               "why": str(err)[:240]}
        self.switches.append(row)
        if self.on_switch is not None:
            try:
                self.on_switch(row)
            except Exception:
                pass        # 回调出错不能影响"切过去接着跑"这件事
        if not self.quiet:
            print("⚠ 模型不可用（%s）⇒ 换 %s 接着跑：%s"
                  % (row["kind"], row["to"], row["why"][:110]))

    def chat(self, messages, tools, should_stop=None):
        last = None
        for i, p in enumerate(self.chain):
            try:
                reply = p.chat(messages, tools, should_stop=should_stop)
                if not getattr(reply, "model", ""):
                    reply.model = str(getattr(p, "model", "") or "")
                return reply
            except Interrupted:
                raise                      # 人叫停，不是错误
            except ProviderError as e:
                last = e
                if not e.can_fallback or i == len(self.chain) - 1:
                    raise
                self._mark(i, e, self.chain[i + 1])
            # ★ 认不出的异常**不换**：那说明问题不在模型侧，
            #   换过去只会把它掩盖成另一个看起来像模型错的错误。
        raise last if last is not None else RuntimeError("没有可用的模型")

    def chat_stream(self, messages, tools, should_stop=None, on_delta=None, *, accept_partial=False):
        last = None
        for i, p in enumerate(self.chain):
            got = False
            try:
                def delta(kind, value):
                    nonlocal got
                    got = got or kind in {'text', 'reasoning', 'tool'}
                    if on_delta:
                        on_delta(kind, value)
                options = dict(accept_partial=True) if accept_partial and getattr(p, 'supports_stream_resume', False) else {}
                reply = p.chat_stream(messages, tools, should_stop=should_stop, on_delta=delta, **options)
                if not getattr(reply, "model", ""):
                    reply.model = str(getattr(p, "model", "") or "")
                return reply
            except Interrupted:
                raise
            except ProviderError as e:
                last = e
                # 已经吐过字 = 这一段用户已经看到了，不能从头换一个再说一遍
                if got or not e.can_fallback or i == len(self.chain) - 1:
                    raise
                self._mark(i, e, self.chain[i + 1])
        raise last if last is not None else RuntimeError("没有可用的模型")


def chain_from_env(profile: str = "HARNESS", on_switch=None,
                   quiet: bool = False) -> "Provider":
    """按配置拼一条降级链。**没配备用就原样返回主 provider**（不多包一层）。

    ★ 配置写法（凭据文件或环境变量都行）：
        HARNESS_FALLBACK_MODELS=glm-4-flash,gpt-4o-mini
      它们和主模型**共用同一份 base_url / api_key** —— 最常见的失败是
      "这个模型限流/下线了"，而换个模型比换个供应商容易配得多。

    ★ 没配的时候**不要**返回 FallbackProvider([主])：
      多包一层会让 `prov.label`、类型判断、以及"它到底支不支持流式"
      都多一个间接层，而这一层在没配置时毫无作用。
    """
    raw = ""
    import os as _os
    pre = (profile or "HARNESS").rstrip("_") + "_"
    raw = _os.environ.get(pre + "FALLBACK_MODELS", "")
    if not raw:
        try:
            raw = OpenAICompatProvider._read_creds().get(pre + "FALLBACK_MODELS", "")
        except Exception:
            raw = ""
    models = [m.strip() for m in str(raw).split(",") if m.strip()]
    main = OpenAICompatProvider(profile=profile)
    if main.model_source in ("profile_override", "profile_missing") or not models:
        return main
    chain = [main]
    for m in models:
        if m == main.model:
            continue                    # 和主模型一样就没必要列
        chain.append(OpenAICompatProvider(profile=profile, model=m))
    if len(chain) == 1:
        return main
    return FallbackProvider(chain, on_switch=on_switch, quiet=quiet)
