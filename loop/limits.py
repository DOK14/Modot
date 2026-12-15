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
import json
import urllib.error
import urllib.request

from . import paths
from .filelock import FileLock, atomic_json, read_text
from .model_capabilities import binding, find_model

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


def _fetch(base_url, api_key, model, timeout):
    """一次目录请求读出两项上限。未查到模型与已查到但未公布限额分开处理。"""
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/models", headers={
            "Authorization": "Bearer " + (api_key or ""), "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = json.loads(response.read())
    except urllib.error.HTTPError as error:
        error.close()
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if not isinstance(body, dict):
        return None
    items = body.get("data") or body.get("models")
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        return None
    item = find_model(items, model)
    return catalogue_limits(item) if item else None


def _cache_path(route):
    return paths.data_root() / "runs" / "_model-limits" / (binding(route) + ".json")


def _read(path):
    try:
        row = json.loads(read_text(path))
    except (OSError, ValueError):
        return None
    if isinstance(row, dict) and row.keys() == {"total", "withHint", "output"}:
        if all(v is None or (type(v) is int and v > 0) for v in row.values()):
            return row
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


def _catalogue(base_url, api_key, model, timeout, *, rejected_output=None):
    def usable(row):
        # 并发会话可能已经更新了上限。锁内再核对，只让第一个收到拒绝的请求回源。
        return row is not None and (not rejected_output or
                                    (row["output"] is not None and row["output"] < rejected_output))

    path = _cache_path(dict(base_url=base_url, model=model, api_key=api_key))
    row = _read(path)
    if usable(row):
        return row
    # 每轮是不同的进程。只串行化同一连接的首次请求，等锁的进程复用先到的结果。
    lock = FileLock(path.with_suffix(".lock"), timeout=timeout)
    try:
        acquired = lock.acquire()
    except OSError:
        return _fetch(base_url, api_key, model, timeout)
    if not acquired:
        return _read(path)
    try:
        row = _read(path)
        if not usable(row):
            row = _fetch(base_url, api_key, model, timeout)
            if row is not None:
                _store(path, row)
        return row
    finally:
        lock.release()


def probe_limits(base_url: str, api_key: str, model: str, timeout: float = 20.0, *,
                 allow_input_hint: bool = True, rejected_output: int | None = None) -> tuple[int | None, int | None]:
    """只复用端点数据，不保存用户选定的窗口、输出预留或压缩门槛。"""
    if not (base_url and model) or not timeout:
        return None, None
    row = _catalogue(base_url, api_key, model, timeout, rejected_output=rejected_output)
    if row is None:
        return None, None
    return row["withHint" if allow_input_hint else "total"], row["output"]


def probe_window(base_url: str, api_key: str, model: str,
                 timeout: float = 20.0, *, allow_input_hint: bool = True) -> int | None:
    return probe_limits(base_url, api_key, model, timeout, allow_input_hint=allow_input_hint)[0]
