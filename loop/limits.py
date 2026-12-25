"""limits.py —— 一次查询模型目录，跨轮次复用端点上报的窗口和输出上限。

★ 为什么要有这个文件（2026-10-28 用户：「那就抬到模型的真实窗口上限，我们本身不去做限制」）
    配置里原来写着 `context_limit: 150000`。这个数**没有任何地方能证明它是对的** ——
    它不是模型说的，是我们某天写进去的。实测问了一次接口：
    自我的模型报 `context_window = 1048576`（1M），我们写的 15 万只有它的 1/7。
    ⇒ 代价不是"少用点"，而是**每 6% 就触发一次压缩**（压缩阈值是窗口的 60%），
      把还很新鲜的上下文反复摘要掉。人看到的是"它怎么老忘事"。

★ 所以这里的规矩
    1. 窗口**以接口上报为准**（`GET /models` 里的 `context_window` /
       `context_length` / `max_context_tokens`，名字各家不一样，都认）；
    2. 接口不报（比如智谱那家不给这个字段）⇒ 退回配置值，并**记一句"这是配置值，不是实测"**；
    3. 永远不猜：拿不到就返回 None，让调用方自己决定怎么降级。

★ 不联网的场合（探针、离线）：`probe_window(..., timeout=0)` 直接返回 None，不抛。
"""
# 主要引用方包括 `context_manager.py` 和 `bin/run-task.py`。
from __future__ import annotations

import http.client
from functools import lru_cache
import json
import threading
import time
import urllib.error
import urllib.request

from . import netpath, paths
from .filelock import FileLock, atomic_json, read_text
from .model_capabilities import binding, find_model
from .model_catalog import request_headers

# 探测失败（网络异常/超时/空目录/未列出模型）的默认短 TTL 负缓存时长（15 分钟）。
NEGATIVE_CACHE_TTL_SEC = 900.0
_STOPPED = object()


class _ProbeStopped(Exception):
    pass

# 各家给窗口用的字段名（都见过，不收白不收）
_TOTAL_FIELDS = ("context_window", "context_length", "max_context_length",
                 "max_context_tokens", "max_model_len")


def _positive_int(v) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    n = int(v)
    return n if 0 < n <= 2**53 - 1 else None


def _pick(item: dict, *, allow_input_hint: bool = True) -> int | None:
    fields = _TOTAL_FIELDS + ("max_input_tokens",) if allow_input_hint else _TOTAL_FIELDS
    for f in fields:
        n = _positive_int(item.get(f))
        if n is not None:
            return n
    # 有些网关把它塞在嵌套里：{"limits": {"context": 128000}} 或 {"top_provider": {"context_length": ...}}
    nested_fields = fields + ("context", "window")
    if allow_input_hint:
        nested_fields += ("max_tokens",)
    for container in ("top_provider", "limits", "capabilities"):
        lim = item.get(container)
        if isinstance(lim, dict):
            for f in nested_fields:
                n = _positive_int(lim.get(f))
                if n is not None:
                    return n
    return None


def _output_limit(item):
    for source in (item, item.get("top_provider"), item.get("limits")):
        if isinstance(source, dict):
            for field in ("max_output_tokens", "max_completion_tokens", "outputTokenLimit", "output_tokens"):
                if value := _positive_int(source.get(field)):
                    return value
    return None


def catalogue_limits(item, capabilities=None):
    """自动与手动探测共用同一份解析。手动探测还可能拿到厂商补充的能力。"""
    caps = capabilities or {}
    total = caps.get("totalContextTokens")
    # 旧网关有时只报输入提示。是否采纳要按本轮已保存的能力决定。
    return dict(total=total or _pick(item, allow_input_hint=False),
                withHint=total or _pick(item),
                output=caps.get("maxOutputTokens") or _output_limit(item))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def endpoint_opener():
    """手动连接与自动探测共用聊天的代理选择，凭据只发往选定端点。"""
    return netpath.opener(handlers=(_NoRedirect(),))


def _open_catalogue(request, timeout):
    return endpoint_opener().open(request, timeout=timeout)


def catalogue_items(body):
    if isinstance(body, dict):
        body = body.get('data') or body.get('models', body.get('data'))
        if isinstance(body, dict):
            body = list(body.values())
    return body if isinstance(body, list) else None


def _fetch(base_url, api_key, model, timeout, *, should_stop=None):
    """一次目录请求读出两项上限。未查到模型与已查到但未公布限额分开处理。"""
    if should_stop is not None and should_stop():
        return _STOPPED
    headers = dict(request_headers(base_url, api_key or ""), Accept="application/json")
    req = urllib.request.Request(base_url.rstrip("/") + "/models", headers=headers)

    def _run_request():
        try:
            with _open_catalogue(req, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            error.close()
            return None
        except (OSError, ValueError, http.client.HTTPException):
            return None

    if should_stop is None:
        body = _run_request()
    else:
        box: dict = {}
        done = threading.Event()
        opened: list = []

        def _worker():
            try:
                with _open_catalogue(req, timeout=timeout) as response:
                    opened.append(response)
                    if should_stop():
                        box["stopped"] = True
                        return
                    box["body"] = json.loads(response.read())
            except urllib.error.HTTPError as error:
                error.close()
                box["body"] = None
            except (OSError, ValueError, http.client.HTTPException):
                box["body"] = None
            finally:
                done.set()

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        while not done.is_set():
            if should_stop():
                if opened:
                    try:
                        from .provider_recovery import close_response
                        close_response(opened[0])
                    except Exception:
                        pass
                return _STOPPED
            done.wait(0.05)
        if box.get("stopped") or should_stop():
            return _STOPPED
        body = box.get("body")

    if body is None:
        return None
    items = catalogue_items(body)
    if not items:
        return None
    item = find_model(items, model)
    return catalogue_limits(item) if item else None


def _cache_path(route):
    return paths.data_root() / "runs" / "_model-limits" / (binding(route) + ".json")


@lru_cache(maxsize=4)
def _pending(root, account):
    """只在设置进程暂存最近目录的额度。账号使用现有摘要，不保留地址或密钥。"""
    return {}


def stage_catalogue(base, key, items, names, capabilities):
    # 用户拉取目录时未必选定了模型，不能为整份目录逐条写入磁盘。
    rows = {}
    listed = set(names)
    for item in items:
        if not isinstance(item, dict):
            continue
        model = item.get('id') or item.get('name')
        if isinstance(model, str) and model in listed and model not in rows:
            rows[model] = catalogue_limits(item, capabilities.get(model))
    account = binding(dict(base_url=base, api_key=key))
    _pending(paths.data_root(), account)['rows'] = rows


def remember_selection(route):
    """保存档案后，只有用户真正选用的、同一端点和账号的模型才交给运行进程。"""
    account = binding(dict(base_url=route['base_url'], api_key=route['api_key']))
    row = _pending(paths.data_root(), account).get('rows', {}).get(route['model'])
    if row is not None and _read(_cache_path(route)) is None:
        remember_limits(route, row)


def _read(path, *, allow_negative: bool = False):
    try:
        row = json.loads(read_text(path))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    if row.keys() == {"total", "withHint", "output"}:
        if all(v is None or (type(v) is int and v > 0) for v in row.values()):
            return row
    if allow_negative and row.get("negative") is True:
        expires_at = row.get("expiresAt")
        if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
            if time.time() < float(expires_at):
                return {"total": None, "withHint": None, "output": None, "negative": True, "expiresAt": float(expires_at)}
    return None


def _store(path, row):
    try:
        atomic_json(path, row)
    except OSError:
        # 缓存不可写时，本轮仍使用已拿到的目录结果。
        pass


def effective_capabilities(route):
    """手动探测的档案可能比拒绝后重查的目录旧。只收紧端点上限，不更改用户选项。"""
    caps = route["capabilities"]
    cached = _read(_cache_path(route))
    if not cached:
        return caps
    narrowed = {}
    for name, field in (("totalContextTokens", "total"), ("maxOutputTokens", "output")):
        if caps.get(name) and cached[field] and cached[field] < caps[name]:
            narrowed[name] = cached[field]
    return {**caps, **narrowed}


def remember_limits(route, row):
    """手动探测已保存时同步当前连接，避免继续套用刷新前的自动探测结果。"""
    path = _cache_path(route)
    try:
        with FileLock(path.with_suffix(".lock"), timeout=20):
            atomic_json(path, row)
    except OSError:
        # 档案已经保存成功，缓存写入不改变设置页的保存结果。
        pass


def remember_smaller_window(provider, previous, window):
    """只更新刚被服务拒绝的总窗口，不把单次可用的剩余空间当成输出上限。"""
    path = _cache_path(dict(base_url=provider.base_url, model=provider.model,
                            api_key=getattr(provider, "api_key", "")))
    if not path.exists():
        return
    try:
        with FileLock(path.with_suffix(".lock"), timeout=3):
            row = _read(path)
            if row and row["total"] == previous:
                _store(path, dict(row, total=window, withHint=window))
    except OSError:
        # 当前请求仍可以按新窗口重算。
        pass


def _catalogue(base_url, api_key, model, timeout, *, rejected_output=None,
               negative_ttl: float = 0.0, should_stop=None):
    allow_negative = bool(negative_ttl and negative_ttl > 0 and not rejected_output)

    def usable(row):
        # 并发会话可能已经更新了上限。锁内再核对，只让第一个收到拒绝的请求回源。
        if row is None:
            return False
        if row.get("negative"):
            return allow_negative
        return (not rejected_output or
                (row["output"] is not None and row["output"] < rejected_output))

    path = _cache_path(dict(base_url=base_url, model=model, api_key=api_key))
    row = _read(path, allow_negative=allow_negative)
    if usable(row):
        return row
    if should_stop is not None and should_stop():
        return None
    # 每轮是不同的进程。只串行化同一连接的首次请求，等锁的进程复用先到的结果（含负缓存）。
    def _check_stop():
        if should_stop is not None and should_stop():
            raise _ProbeStopped()

    lock = FileLock(path.with_suffix(".lock"), timeout=timeout, check=_check_stop if should_stop is not None else None)
    try:
        acquired = lock.acquire()
    except _ProbeStopped:
        return None
    except OSError:
        res = _fetch(base_url, api_key, model, timeout, should_stop=should_stop)
        return None if res is _STOPPED else res
    if not acquired:
        return _read(path, allow_negative=allow_negative)
    try:
        row = _read(path, allow_negative=allow_negative)
        if not usable(row):
            if should_stop is not None and should_stop():
                return None
            fetched = _fetch(base_url, api_key, model, timeout, should_stop=should_stop)
            if fetched is _STOPPED:
                return None
            row = fetched
            if row is not None:
                _store(path, row)
            elif allow_negative:
                _store(path, {
                    "total": None,
                    "withHint": None,
                    "output": None,
                    "negative": True,
                    "expiresAt": time.time() + float(negative_ttl),
                })
        return row
    finally:
        lock.release()


def probe_limits(base_url: str, api_key: str, model: str, timeout: float = 20.0, *,
                 allow_input_hint: bool = True, rejected_output: int | None = None,
                 negative_ttl: float = 0.0, should_stop=None) -> tuple[int | None, int | None]:
    """只复用端点数据，不保存用户选定的窗口、输出预留或压缩门槛。"""
    if not (base_url and model) or not timeout:
        return None, None
    row = _catalogue(
        base_url, api_key, model, timeout,
        rejected_output=rejected_output, negative_ttl=negative_ttl, should_stop=should_stop,
    )
    if row is None:
        return None, None
    return row["withHint" if allow_input_hint else "total"], row["output"]


def probe_window(base_url: str, api_key: str, model: str,
                 timeout: float = 20.0, *, allow_input_hint: bool = True,
                 negative_ttl: float = 0.0, should_stop=None) -> int | None:
    return probe_limits(
        base_url, api_key, model, timeout,
        allow_input_hint=allow_input_hint, negative_ttl=negative_ttl, should_stop=should_stop,
    )[0]
