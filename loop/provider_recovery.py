"""Same-request transport recovery. No task scheduling and no tool replay."""
# 主要引用方包括 `provider.py`。
import socket
import threading
import time
import uuid
from . import observability

_RETRYABLE_KINDS = frozenset({
    'network',
    'server',
    'rate_limit',
    'empty_response',
    'incomplete_stream',
    'no_first_chunk',
    'heartbeat_timeout',
})


def close_response(response):
    if response is None:
        return
    for target in (
        lambda: response.fp.raw._sock,
        lambda: response.fp.fp.raw._sock,  # urllib HTTPError wraps the HTTPResponse
        lambda: response.fp._sock,
        lambda: response.sock,
    ):
        try:
            sock = target()
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
                break
        except (AttributeError, OSError):
            pass
    # close() can wait for a reader lock; never block cancellation on that lock.
    threading.Thread(target=lambda: _close(response), daemon=True).start()


def _close(response):
    try:
        response.close()
    except (OSError, ValueError):
        pass


def public_event(row):
    """Keep the historical HTTP code without overloading the event status."""
    if row.get('act') != 'provider_recovery' or type(row.get('status')) is not int:
        return row
    public = dict(row)
    public.setdefault('httpStatus', public.pop('status'))
    return public


def _error_fields(error, progress=None):
    """Extract safe, redacted stage & transport metadata for events and receipts."""
    fields = {}
    stage = getattr(error, 'stage', None) or (getattr(progress, 'phase', None) if progress is not None else None)
    if isinstance(stage, str) and stage:
        fields['stage'] = stage
    cause = getattr(error, 'transport_cause', None)
    if isinstance(cause, str) and cause:
        fields['transportCause'] = cause
    sent = getattr(error, 'request_sent', None)
    if sent is None and progress is not None:
        sent = progress.sent_at is not None
    if isinstance(sent, bool):
        fields['requestSent'] = sent
    if getattr(error, 'heartbeat_only', False):
        fields['heartbeatOnly'] = True
    if progress is not None:
        snap = progress.snapshot()
        if snap.get('lastTransportAgeMs') is not None:
            fields['lastTransportAgeMs'] = snap['lastTransportAgeMs']
        if snap.get('lastProgressAgeMs') is not None:
            fields['lastProgressAgeMs'] = snap['lastProgressAgeMs']
        if snap.get('heartbeatLines'):
            fields['heartbeatLines'] = snap['heartbeatLines']
        if snap.get('progressEvents'):
            fields['progressEvents'] = snap['progressEvents']
    detail = getattr(error, 'upstream_detail', '') or ''
    if detail:
        fields['detail'] = detail
    return fields


# 模型提供方的一次请求恢复状态。
# `id` 和 `attempt` 关联同一请求的尝试，`deadline` 限定允许继续发起重试的窗口，`stop` 取自运行方的取消信号。
class Recovery:
    def __init__(self, provider, stop, *, request_timeout=None):
        from .context_inspection import active_request
        from .control import StopWatch, path

        self.provider, self.stop = provider, stop
        self.model_name = str(getattr(provider, 'model', '') or '')
        owner = active_request.get()
        directory = getattr(owner[0], 'dir', None) if owner else None
        self.wait_for_network = bool(directory and stop and getattr(provider, 'wait_for_network', False))
        self.boundary_stop = StopWatch(path(directory)) if self.wait_for_network else None
        self.id = uuid.uuid4().hex
        self.started = time.monotonic()
        self.request_deadline = self.started + request_timeout if request_timeout is not None else None
        self.recovery_started = None
        # Once opened by a non-offline upstream/stream failure, retry_deadline never resets to None.
        self.deadline = None
        self.attempt = 0
        self.transient_retries = 0
        self.network_since = None
        self.network_retries = 0
        self.current_progress = None
        self._cancelled_emitted = False
        self._exhausted_emitted = False

    def begin_attempt(self, progress):
        self.current_progress = progress

    def emit(self, state, **fields):
        from .context_inspection import active_request
        owner = active_request.get()
        if owner:
            session, role = owner
            payload = dict(fields)
            if self.model_name and 'modelName' not in payload:
                payload['modelName'] = self.model_name
            if self.recovery_started is not None and 'recoveryElapsedMs' not in payload:
                payload['recoveryElapsedMs'] = round((time.monotonic() - self.recovery_started) * 1000)
            session.emit('provider_recovery', role=role, state=state, requestId=self.id,
                         attempt=self.attempt + 1, elapsedMs=round((time.monotonic() - self.started) * 1000),
                         **payload)

    def emit_cancelled_once(self):
        if self._cancelled_emitted:
            return
        self._cancelled_emitted = True
        extra = {}
        if self.current_progress is not None:
            extra['stage'] = self.current_progress.phase
            extra['requestSent'] = self.current_progress.sent_at is not None
        self.emit('cancelled', **extra)

    def _exhaust(self, message, *, error_kind, http_status=0, partial=False, cause=None, extra=None):
        from .provider import ProviderError
        if not self._exhausted_emitted:
            self._exhausted_emitted = True
            fields = dict(extra or {})
            self.emit('exhausted', errorKind=error_kind, httpStatus=http_status, partial=partial, **fields)
        can_fb = bool(
            not partial
            and (
                (cause is not None and getattr(cause, 'can_fallback', False))
                or error_kind in {
                    'network', 'server', 'rate_limit', 'no_first_chunk',
                    'heartbeat_timeout', 'empty_response', 'recovery_deadline',
                }
            )
        )
        err = ProviderError(message, kind='recovery_exhausted', status=http_status, can_fallback=can_fb)
        err.request_id = self.id
        err.attempt = self.attempt + 1
        err.model_name = self.model_name
        err.cause_kind = error_kind
        err.stage = (extra or {}).get('stage') or (
            self.current_progress.phase if self.current_progress is not None else None
        )
        if cause is not None:
            raise err from cause
        raise err

    def check_cancel_only(self):
        """Enforce user stop and explicit request_timeout without killing in-flight progress."""
        from .provider import Interrupted, ProviderError
        if self.stop and self.stop():
            self.emit_cancelled_once()
            raise Interrupted('收到停止请求，取消模型重连')
        now = time.monotonic()
        if self.request_deadline is not None and now >= self.request_deadline:
            raise ProviderError('模型请求达到调用时限', kind='request_deadline', can_fallback=False)
        return False

    def check_in_flight(self):
        """Poll while a physical HTTP request is in flight.

        Never kill a retry that has already sent the request body or resumed effective output
        solely because the retry-scheduling deadline passed; those requests are bounded by
        stop(), request_deadline, first_chunk_timeout, and stream_idle_timeout.
        """
        self.check_cancel_only()
        now = time.monotonic()
        if self.deadline is not None and now >= self.deadline:
            progress = self.current_progress
            sent_or_streaming = (
                progress is not None and (progress.sent_at is not None or progress.has_progress)
            )
            if not sent_or_streaming:
                extra = {'stage': progress.phase if progress is not None else 'connecting', 'requestSent': False}
                self._exhaust('上游暂不可用，恢复时限已到；进度已保留',
                              error_kind='recovery_deadline', extra=extra)
        return False

    def check(self):
        """Enforce stop, request_deadline, and retry-scheduling deadline between attempts."""
        self.check_cancel_only()
        now = time.monotonic()
        if self.deadline is not None and now >= self.deadline:
            extra = {}
            if self.current_progress is not None:
                extra['stage'] = self.current_progress.phase
                extra['requestSent'] = self.current_progress.sent_at is not None
            self._exhaust('上游暂不可用，恢复时限已到；进度已保留',
                          error_kind='recovery_deadline', extra=extra)
        return False

    def retry(self, error, partial=False, *, on_wait=None):
        from .provider import backoff
        extra = _error_fields(error, self.current_progress)
        # 只重试可恢复的传输/响应问题；鉴权或协议等错误直接交回调用方，不扩大为任务重跑。
        if error.kind not in _RETRYABLE_KINDS:
            if error.kind not in {'recovery_exhausted', 'request_deadline'}:
                self.emit('failed', errorKind=error.kind, httpStatus=error.status, **extra)
            raise error

        now = time.monotonic()
        if self.recovery_started is None:
            self.recovery_started = now
        network = error.kind == 'network'
        if network and self.network_since is None:
            self.network_since = now

        # A peer can drop every POST before sending headers. Keep network backoff,
        # cap offline waits with a finite network_recovery_seconds, and never enter
        # pure_offline_wait on connecting TimeoutError so retries/FallbackProvider trigger promptly.
        connect_timeout_err = (
            network
            and extra.get('stage') == 'connecting'
            and extra.get('transportCause') in {'TimeoutError', 'timeout'}
        )
        pure_offline_wait = (
            network
            and self.wait_for_network
            and self.deadline is None
            and not extra.get('requestSent')
            and not connect_timeout_err
        )
        if pure_offline_wait:
            seconds = getattr(self.provider, 'network_recovery_seconds', None)
            if seconds is None:
                seconds = 90
            if seconds > 0:
                self.deadline = self.network_since + seconds
        else:
            if self.deadline is None:
                self.deadline = now + getattr(self.provider, 'recovery_seconds', 60)
            if now >= self.deadline:
                detail = extra.get('detail', '')
                suffix = f"（{error.kind}：{detail}）" if detail else f"（{error.kind}）"
                self._exhaust('上游暂不可用，恢复时限已到；进度已保留' + suffix,
                              error_kind=error.kind, http_status=error.status,
                              partial=partial, cause=error, extra=extra)
            # 非纯断网的连续上游错误（含 connecting TimeoutError）同时受 retries 次数约束；
            # 若此前流中断后转入网络断开，则由保留下来的 self.deadline 统一封顶。
            bounded_network = network and self.wait_for_network and not connect_timeout_err
            if not bounded_network and self.transient_retries >= max(0, self.provider.retries) + int(network and not connect_timeout_err):
                detail = extra.get('detail', '')
                suffix = f"（{error.kind}：{detail}）" if detail else f"（{error.kind}）"
                self._exhaust('上游暂不可用，自动重连未成功；进度已保留' + suffix,
                              error_kind=error.kind, http_status=error.status,
                              partial=partial, cause=error, extra=extra)

        # Use a bounded exponent even for a long offline wait.
        use_network_backoff = network and self.wait_for_network and not connect_timeout_err
        attempt_idx = self.network_retries if use_network_backoff else self.transient_retries
        delay = max(backoff(min(attempt_idx, 5), cap=30.0 if use_network_backoff else 8.0),
                    getattr(error, 'retry_after', 0))
        if self.deadline is not None and (now + delay) >= self.deadline:
            detail = extra.get('detail', '')
            suffix = f"（{error.kind}：{detail}）" if detail else f"（{error.kind}）"
            self._exhaust('上游暂不可用，恢复时限已到；进度已保留' + suffix,
                          error_kind=error.kind, http_status=error.status,
                          partial=partial, cause=error, extra=extra)

        if on_wait is not None:
            on_wait()
        self.emit('waiting', errorKind=error.kind, httpStatus=error.status,
                  retryAfterSeconds=round(delay, 2), partial=partial, **extra)
        self._wait_retry(delay, use_network_backoff, network)

    @observability.trace_retry
    def _wait_retry(self, delay, use_network_backoff, network):
        from .provider import Interrupted
        end = time.monotonic() + delay
        # 退避也持续响应停止和总恢复期限；等完退避不意味着一定还能发下一次请求。
        while True:
            self.check()
            # Between attempts, a user follow-up can safely take the saved step boundary.
            if use_network_backoff and self.boundary_stop and self.boundary_stop():
                self.emit_cancelled_once()
                raise Interrupted('已保存断线前的请求状态，转入用户要求的下一步')
            if time.monotonic() >= end:
                break
            time.sleep(min(.05, max(0, end - time.monotonic())))
        self.attempt += 1
        self.network_retries += int(network)
        self.transient_retries += int(not use_network_backoff)

    def success(self):
        if self.attempt:
            self.emit('recovered')
        if self.network_since is not None:
            return dict(requestId=self.id, retries=self.network_retries,
                        elapsedMs=round((time.monotonic() - self.network_since) * 1000))
