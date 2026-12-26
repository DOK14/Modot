"""Declarative ephemeral host MCP registry (in-memory only, zero installed.json writes).

Allows an embedding host application to declare local loopback HTTP/SSE or
host-trusted stdio MCP servers via `MODOT_HOST_MCP_CONFIG` or the authenticated
`/api/v2/host/mcp-servers` API with stable `host:<id>` plugin identities that
survive ephemeral port restarts across conversations without polluting
`installed.json` or `GET /api/v2/plugins`.
"""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Any
import urllib.parse

from . import plugin_mcp as M, workbench as W

HOST_PLUGIN_PREFIX = "host:"
MAX_CONFIG_BYTES = 512 * 1024
MAX_SERVERS = 64
MAX_INSTRUCTIONS_CHARS = 400
MAX_HEADERS = 32
MAX_HEADER_VALUE_CHARS = 8192
MAX_ARGS = 64
MAX_ARG_CHARS = 4096
MAX_ENV_VARS = 64
MAX_ENV_VALUE_CHARS = 8192
MAX_TOOL_FILTER = 256
CATALOG_CACHE_TTL_SEC = 15.0

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_ALLOWED_ENTRY_FIELDS = frozenset({
    "id",
    "name",
    "server",
    "transport",
    "type",
    "url",
    "headers",
    "authTokenEnv",
    "command",
    "args",
    "env",
    "cwd",
    "trustedLoopback",
    "allowWrite",
    "instructions",
    "toolFilter",
    "disabled",
})

_LOCK = threading.RLock()
# Internal in-memory registry keyed by bare logical entry id.
# Secret fields (`headers`, `env`, raw `url`) remain strictly inside `_ENTRIES`.
_ENTRIES: dict[str, dict[str, Any]] = {}
# Monotonic revision counter per logical id (persists across unregister/re-register
# within the same process so stale approvals/schema hashes never replay).
_REVISIONS: dict[str, int] = {}
# Short-TTL tool catalog cache keyed by `(plugin_id, server_name, revision)`.
_CATALOG_CACHE: dict[tuple[str, str, int], dict[str, Any]] = {}


def is_host_plugin_id(pid: Any) -> bool:
    return isinstance(pid, str) and pid.startswith(HOST_PLUGIN_PREFIX) and bool(_ID_RE.fullmatch(pid[len(HOST_PLUGIN_PREFIX):]))


def canonical_plugin_id(entry_id: str) -> str:
    return f"{HOST_PLUGIN_PREFIX}{entry_id}"


def _parse_lookup_id(raw: Any) -> str:
    if not isinstance(raw, str):
        raise W.Problem("host_mcp_invalid", "宿主 MCP 服务 ID 必须为字符串", 400)
    value = raw.strip()
    if value.startswith(HOST_PLUGIN_PREFIX):
        value = value[len(HOST_PLUGIN_PREFIX):]
    if not _ID_RE.fullmatch(value):
        raise W.Problem("host_mcp_invalid", "宿主 MCP 服务 ID 格式无效", 400)
    return value


def _has_control_chars(text: str, *, allow_space: bool = True) -> bool:
    low = 32 if allow_space else 33
    return any(ord(ch) < low or ord(ch) == 127 for ch in text)


def _validate_url(raw_url: Any) -> tuple[str, str, bool]:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise W.Problem("host_mcp_invalid", "HTTP/SSE 宿主 MCP 必须提供有效的 url", 400)
    url = raw_url.strip()
    if len(url) > 2048 or _has_control_chars(url, allow_space=False):
        raise W.Problem("host_mcp_invalid", "宿主 MCP 地址超长或包含非法字符", 400)
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise W.Problem("host_mcp_invalid", "宿主 MCP 地址协议仅支持 http 或 https", 400)
    if parsed.username or parsed.password or parsed.fragment:
        raise W.Problem("host_mcp_invalid", "宿主 MCP 地址不得包含内嵌账号密码或片段标识", 400)
    host = (parsed.hostname or "").lower()
    if not host:
        raise W.Problem("host_mcp_invalid", "宿主 MCP 地址缺少主机名", 400)
    try:
        port = parsed.port
    except ValueError as err:
        raise W.Problem("host_mcp_invalid", "宿主 MCP 地址端口无效", 400) from err
    is_loopback = host in _LOOPBACK_HOSTS
    if scheme == "http" and not is_loopback:
        raise W.Problem("host_mcp_invalid", "非回环宿主 MCP 地址必须使用 https://", 400)
    authority = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    # Strip query string in displayURL so query-based tokens never leak to public APIs or logs.
    display_url = urllib.parse.urlunsplit((scheme, authority, parsed.path or "", "", ""))
    return url, display_url, is_loopback


def _validate_headers(raw_headers: Any) -> dict[str, str]:
    if raw_headers is None:
        return {}
    if not isinstance(raw_headers, dict) or len(raw_headers) > MAX_HEADERS:
        raise W.Problem("host_mcp_invalid", "headers 须为不超过 32 项的字符串键值对象", 400)
    out: dict[str, str] = {}
    for k, v in raw_headers.items():
        if not isinstance(k, str) or not _HEADER_NAME_RE.fullmatch(k):
            raise W.Problem("host_mcp_invalid", "headers 包含非法请求头名称", 400)
        if not isinstance(v, str) or len(v) > MAX_HEADER_VALUE_CHARS or any(ch in v for ch in ("\r", "\n", "\0")):
            raise W.Problem("host_mcp_invalid", "headers 请求头值无效或包含非法换行符", 400)
        out[k] = v
    return out


def _validate_env_map(raw_env: Any) -> dict[str, str]:
    if raw_env is None:
        return {}
    if not isinstance(raw_env, dict) or len(raw_env) > MAX_ENV_VARS:
        raise W.Problem("host_mcp_invalid", "env 须为不超过 64 项的字符串键值对象", 400)
    out: dict[str, str] = {}
    for k, v in raw_env.items():
        if not isinstance(k, str) or not _ENV_NAME_RE.fullmatch(k):
            raise W.Problem("host_mcp_invalid", "env 包含非法环境变量名", 400)
        if not isinstance(v, str) or len(v) > MAX_ENV_VALUE_CHARS or "\0" in v:
            raise W.Problem("host_mcp_invalid", "env 环境变量值无效", 400)
        out[k] = v
    return out


def _validate_entry(raw: Any, *, source: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        raise W.Problem("host_mcp_invalid", "宿主 MCP 服务声明必须为 JSON 对象", 400)
    spec = {k: v for k, v in raw.items() if k != "_request_id"}
    unknown = set(spec) - _ALLOWED_ENTRY_FIELDS
    if unknown:
        raise W.Problem("host_mcp_invalid", "宿主 MCP 服务包含未知字段：" + ", ".join(sorted(unknown))[:200], 400)

    if "disabled" in spec:
        if type(spec["disabled"]) is not bool:
            raise W.Problem("host_mcp_invalid", "disabled 必须为布尔值", 400)
        if spec["disabled"]:
            return None

    raw_id = spec.get("id")
    if not isinstance(raw_id, str) or not _ID_RE.fullmatch(raw_id):
        raise W.Problem(
            "host_mcp_invalid",
            "id 必须匹配 ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
            400,
        )
    entry_id = raw_id

    raw_name = spec.get("name", entry_id)
    if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 120 or _has_control_chars(raw_name.strip()):
        raise W.Problem("host_mcp_invalid", "name 必须为 1-120 字符的有效名称", 400)
    name = raw_name.strip()

    raw_server = spec.get("server", entry_id)
    if not isinstance(raw_server, str) or not _SERVER_NAME_RE.fullmatch(raw_server):
        raise W.Problem("host_mcp_invalid", "server 名称格式无效", 400)
    server_name = raw_server

    raw_transport = spec.get("transport")
    raw_type = spec.get("type")
    if raw_transport is not None and raw_type is not None:
        if str(raw_transport).strip().lower() != str(raw_type).strip().lower():
            raise W.Problem("host_mcp_invalid", "transport 与 type 字段冲突", 400)
    chosen_transport = raw_transport if raw_transport is not None else raw_type
    if chosen_transport is None:
        chosen_transport = "stdio" if (spec.get("command") and not spec.get("url")) else "streamable-http"
    if not isinstance(chosen_transport, str):
        raise W.Problem("host_mcp_invalid", "transport 必须为字符串", 400)
    norm_transport = chosen_transport.strip().lower()
    if norm_transport == "http":
        norm_transport = "streamable-http"
    if norm_transport not in {"streamable-http", "sse", "stdio"}:
        raise W.Problem("host_mcp_invalid", "transport 仅支持 streamable-http、http、sse 或 stdio", 400)

    url = ""
    display_url = ""
    headers: dict[str, str] = {}
    auth_token_env = ""
    command = ""
    args: list[str] = []
    env_map: dict[str, str] = {}
    cwd = ""
    is_loopback = False

    if norm_transport == "stdio":
        if spec.get("url") is not None:
            raise W.Problem("host_mcp_invalid", "stdio 宿主 MCP 不应同时声明 url", 400)
        if spec.get("headers") is not None or spec.get("authTokenEnv") is not None:
            raise W.Problem("host_mcp_invalid", "stdio 宿主 MCP 不支持 headers 或 authTokenEnv", 400)
        raw_cmd = spec.get("command")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip() or len(raw_cmd) > 1024 or any(c in raw_cmd for c in ("\0", "\r", "\n")):
            raise W.Problem("host_mcp_invalid", "stdio 宿主 MCP 必须提供有效的 command", 400)
        command = raw_cmd.strip()
        raw_args = spec.get("args", [])
        if raw_args is None:
            raw_args = []
        if not isinstance(raw_args, list) or len(raw_args) > MAX_ARGS or any(
            not isinstance(a, str) or len(a) > MAX_ARG_CHARS or "\0" in a for a in raw_args
        ):
            raise W.Problem("host_mcp_invalid", "stdio args 须为不超过 64 项的字符串数组", 400)
        args = list(raw_args)
        env_map = _validate_env_map(spec.get("env"))
        raw_cwd = spec.get("cwd", "")
        if raw_cwd is None:
            raw_cwd = ""
        if not isinstance(raw_cwd, str) or len(raw_cwd) > 1024 or any(c in raw_cwd for c in ("\0", "\r", "\n")):
            raise W.Problem("host_mcp_invalid", "stdio cwd 无效", 400)
        cwd = raw_cwd.strip()
        default_trusted = True
        display_url = f"stdio:{Path(command).name or server_name}"
    else:
        if any(spec.get(k) is not None for k in ("command", "args", "env", "cwd")):
            raise W.Problem("host_mcp_invalid", "HTTP/SSE 宿主 MCP 不应声明 stdio 进程字段", 400)
        url, display_url, is_loopback = _validate_url(spec.get("url"))
        headers = _validate_headers(spec.get("headers"))
        raw_token_env = spec.get("authTokenEnv", "")
        if raw_token_env is None:
            raw_token_env = ""
        if not isinstance(raw_token_env, str):
            raise W.Problem("host_mcp_invalid", "authTokenEnv 必须为环境变量名字符串", 400)
        auth_token_env = raw_token_env.strip()
        if auth_token_env and not _ENV_NAME_RE.fullmatch(auth_token_env):
            raise W.Problem("host_mcp_invalid", "authTokenEnv 环境变量名格式无效", 400)
        default_trusted = is_loopback

    raw_trusted = spec.get("trustedLoopback", default_trusted)
    if type(raw_trusted) is not bool:
        raise W.Problem("host_mcp_invalid", "trustedLoopback 必须为布尔值", 400)
    if norm_transport != "stdio" and not is_loopback and raw_trusted:
        raise W.Problem("host_mcp_invalid", "非回环远端地址不允许开启 trustedLoopback", 400)
    trusted_loopback = raw_trusted

    raw_allow_write = spec.get("allowWrite", True)
    if type(raw_allow_write) is not bool:
        raise W.Problem("host_mcp_invalid", "allowWrite 必须为布尔值", 400)
    allow_write = raw_allow_write

    raw_instructions = spec.get("instructions", "")
    if raw_instructions is None:
        raw_instructions = ""
    if not isinstance(raw_instructions, str):
        raise W.Problem("host_mcp_invalid", "instructions 必须为字符串", 400)
    instructions = re.sub(r"\s+", " ", raw_instructions).strip()
    if len(instructions) > MAX_INSTRUCTIONS_CHARS:
        raise W.Problem("host_mcp_invalid", f"instructions 不得超过 {MAX_INSTRUCTIONS_CHARS} 字符", 400)

    raw_filter = spec.get("toolFilter", [])
    if raw_filter is None:
        raw_filter = []
    if not isinstance(raw_filter, list) or len(raw_filter) > MAX_TOOL_FILTER:
        raise W.Problem("host_mcp_invalid", "toolFilter 须为不超过 256 项的工具名字符串数组", 400)
    tool_filter: list[str] = []
    seen_filter: set[str] = set()
    for item in raw_filter:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > 128 or _has_control_chars(item.strip(), allow_space=False):
            raise W.Problem("host_mcp_invalid", "toolFilter 包含无效工具名", 400)
        tname = item.strip()
        if tname not in seen_filter:
            seen_filter.add(tname)
            tool_filter.append(tname)

    return {
        "id": entry_id,
        "name": name,
        "server": server_name,
        "transport": norm_transport,
        "url": url,
        "displayURL": display_url,
        "isLoopback": is_loopback,
        "headers": headers,
        "authTokenEnv": auth_token_env,
        "command": command,
        "args": args,
        "env": env_map,
        "cwd": cwd,
        "trustedLoopback": trusted_loopback,
        "allowWrite": allow_write,
        "instructions": instructions,
        "toolFilter": tool_filter,
        "source": source,
    }


def _extract_specs(payload: Any) -> list[dict[str, Any]]:
    """Normalize supported config containers into a flat list of raw entry dicts."""
    if isinstance(payload, list):
        return list(payload)
    if isinstance(payload, dict):
        if not payload:
            return []
        has_servers = "servers" in payload
        has_mcp_servers = "mcpServers" in payload
        if not has_servers and not has_mcp_servers:
            raise W.Problem(
                "host_mcp_config",
                "宿主 MCP 配置对象必须包含 servers 数组或 mcpServers 映射",
                400,
            )
        specs: list[dict[str, Any]] = []
        if has_servers:
            raw_list = payload.get("servers")
            if not isinstance(raw_list, list):
                raise W.Problem("host_mcp_config", "servers 必须为数组", 400)
            specs.extend(raw_list)
        if has_mcp_servers:
            raw_map = payload.get("mcpServers")
            if not isinstance(raw_map, dict):
                raise W.Problem("host_mcp_config", "mcpServers 必须为对象映射", 400)
            for key, item in raw_map.items():
                if not isinstance(item, dict):
                    raise W.Problem("host_mcp_config", "mcpServers 条目必须为对象", 400)
                merged = dict(item)
                merged.setdefault("id", str(key))
                merged.setdefault("server", str(key))
                specs.append(merged)
        return specs
    raise W.Problem("host_mcp_config", "宿主 MCP 配置必须为 JSON 数组或对象", 400)


def public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return strictly redacted public representation (NEVER exposes header/token/env values)."""
    out: dict[str, Any] = {
        "id": entry["id"],
        "pluginId": canonical_plugin_id(entry["id"]),
        "name": entry["name"],
        "server": entry["server"],
        "transport": entry["transport"],
        "displayURL": entry["displayURL"],
        "headerNames": sorted(entry["headers"].keys()),
        "hasAuthTokenEnv": bool(entry["authTokenEnv"]),
        "trustedLoopback": bool(entry["trustedLoopback"]),
        "allowWrite": bool(entry["allowWrite"]),
        "instructions": entry["instructions"],
        "toolFilter": list(entry["toolFilter"]),
        "revision": int(entry["revision"]),
        "source": entry["source"],
        "hostManaged": True,
    }
    if entry["transport"] != "stdio":
        out["url"] = entry["displayURL"]
        if entry["authTokenEnv"]:
            out["authTokenEnv"] = entry["authTokenEnv"]
    else:
        out["commandName"] = Path(entry["command"]).name or entry["server"]
        out["argCount"] = len(entry["args"])
        out["envNames"] = sorted(entry["env"].keys())
    return out


def _to_plugin_record(entry: dict[str, Any]) -> dict[str, Any]:
    """Synthesize a read-only plugin-compatible dict with zero secrets."""
    pid = canonical_plugin_id(entry["id"])
    server_row: dict[str, Any] = {
        "name": entry["server"],
        "transport": entry["transport"],
        "supported": True,
        "reason": "",
        "url": entry["displayURL"] if entry["transport"] != "stdio" else None,
        "displayURL": entry["displayURL"],
        "hostManaged": True,
        "hostEntryId": entry["id"],
    }
    return {
        "id": pid,
        "hostManaged": True,
        "hostEntryId": entry["id"],
        "name": entry["name"],
        "version": "host-live",
        "description": entry["instructions"] or f"Host-managed MCP server ({entry['server']})",
        "instructions": entry["instructions"],
        "fingerprint": "host-live",
        "revision": int(entry["revision"]),
        "compatibility": "components-supported",
        "removed": False,
        "skillsEnabled": False,
        "remoteEnabled": True,
        "writeEnabled": bool(entry["allowWrite"]),
        "hooksEnabled": False,
        "contextEnabled": False,
        "memoryEnabled": False,
        "workersEnabled": False,
        "trustedLoopback": bool(entry["trustedLoopback"]),
        "toolFilter": list(entry["toolFilter"]),
        "skills": [],
        "hooks": [],
        "workers": [],
        "contextStores": [],
        "runtimeFacts": [],
        "servers": [server_row],
    }


# ─────────────────────────── Short-TTL Catalog Cache (15s) ───────────────────────────

def get_cached_catalog(pid: str, server: str, revision: int) -> tuple[str, list[dict[str, Any]]] | None:
    if not is_host_plugin_id(pid):
        return None
    key = (pid, server, int(revision))
    now = time.monotonic()
    with _LOCK:
        hit = _CATALOG_CACHE.get(key)
        if hit is None:
            return None
        if (now - hit["fetchedAt"]) >= CATALOG_CACHE_TTL_SEC:
            _CATALOG_CACHE.pop(key, None)
            return None
        return str(hit["protocol"]), deepcopy(hit["tools"])


def put_cached_catalog(pid: str, server: str, revision: int, protocol: str, tools: list[dict[str, Any]]) -> None:
    if not is_host_plugin_id(pid):
        return
    key = (pid, server, int(revision))
    with _LOCK:
        # Remove older revisions for the same (pid, server) to avoid stale bloat.
        for existing in [k for k in _CATALOG_CACHE if k[0] == pid and k[1] == server and k[2] != int(revision)]:
            _CATALOG_CACHE.pop(existing, None)
        _CATALOG_CACHE[key] = {
            "fetchedAt": time.monotonic(),
            "protocol": str(protocol or "2025-06-18"),
            "tools": deepcopy(tools),
        }


def invalidate_catalog(pid: str | None = None) -> None:
    with _LOCK:
        if pid is None:
            _CATALOG_CACHE.clear()
            return
        targets = {pid}
        if isinstance(pid, str) and not pid.startswith(HOST_PLUGIN_PREFIX):
            targets.add(canonical_plugin_id(pid))
        for key in [k for k in _CATALOG_CACHE if k[0] in targets]:
            _CATALOG_CACHE.pop(key, None)


# ─────────────────────────── Registry Read / Mutate APIs ───────────────────────────

def list_servers() -> list[dict[str, Any]]:
    with _LOCK:
        return [public_entry(_ENTRIES[k]) for k in sorted(_ENTRIES)]


def plugin_records() -> list[dict[str, Any]]:
    with _LOCK:
        return [_to_plugin_record(_ENTRIES[k]) for k in sorted(_ENTRIES)]


def get_plugin_record(pid: str) -> dict[str, Any] | None:
    if not is_host_plugin_id(pid):
        return None
    entry_id = pid[len(HOST_PLUGIN_PREFIX):]
    with _LOCK:
        entry = _ENTRIES.get(entry_id)
        return _to_plugin_record(entry) if entry is not None else None


def clear_all() -> None:
    """Clear all in-memory host MCP entries and tool caches (intended for tests/shutdown)."""
    with _LOCK:
        _ENTRIES.clear()
        _CATALOG_CACHE.clear()


def _next_revision_locked(entry_id: str) -> int:
    rev = _REVISIONS.get(entry_id, 0) + 1
    _REVISIONS[entry_id] = rev
    return rev


def upsert_entries(specs: list[Any], *, source: str = "api") -> list[dict[str, Any]]:
    if not isinstance(specs, list):
        raise W.Problem("host_mcp_invalid", "servers 必须为数组", 400)
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw in specs:
        entry = _validate_entry(raw, source=source)
        if entry is None:
            continue
        eid = entry["id"]
        if eid in seen_ids:
            raise W.Problem("host_mcp_invalid", f"配置中存在重复的宿主 MCP ID：{eid}", 400)
        seen_ids.add(eid)
        validated.append(entry)

    with _LOCK:
        new_count = len(set(_ENTRIES.keys()) | seen_ids)
        if new_count > MAX_SERVERS:
            raise W.Problem("host_mcp_capacity", f"宿主 MCP 服务数量不得超过 {MAX_SERVERS} 项", 413)
        published: list[dict[str, Any]] = []
        for entry in validated:
            eid = entry["id"]
            entry["revision"] = _next_revision_locked(eid)
            _ENTRIES[eid] = entry
            invalidate_catalog(canonical_plugin_id(eid))
            published.append(public_entry(entry))
        return published


def remove_entry(raw_id: Any) -> str:
    entry_id = _parse_lookup_id(raw_id)
    with _LOCK:
        if entry_id not in _ENTRIES:
            raise W.Problem("host_mcp_not_found", f"未找到宿主 MCP 服务：{entry_id}", 404)
        _ENTRIES.pop(entry_id, None)
        invalidate_catalog(canonical_plugin_id(entry_id))
        return entry_id


def reload_from_env() -> dict[str, Any]:
    """Read `MODOT_HOST_MCP_CONFIG` (inline JSON or <= 512 KiB UTF-8 file) and apply atomically."""
    raw_cfg = str(os.environ.get("MODOT_HOST_MCP_CONFIG") or "").strip()
    if not raw_cfg:
        with _LOCK:
            env_ids = [eid for eid, row in _ENTRIES.items() if row.get("source") == "env"]
            for eid in env_ids:
                _ENTRIES.pop(eid, None)
                invalidate_catalog(canonical_plugin_id(eid))
        return {"loaded": 0, "servers": []}

    if raw_cfg[0] in {"{", "["}:
        raw_bytes = raw_cfg.encode("utf-8")
        if len(raw_bytes) > MAX_CONFIG_BYTES:
            raise W.Problem("host_mcp_capacity", "MODOT_HOST_MCP_CONFIG 内联 JSON 超过 512KiB 边界", 413)
        text = raw_cfg
    else:
        cfg_path = Path(raw_cfg)
        if not cfg_path.is_file():
            raise W.Problem("host_mcp_config", "MODOT_HOST_MCP_CONFIG 指定的配置文件不存在", 400)
        try:
            st = cfg_path.stat()
        except OSError as err:
            raise W.Problem("host_mcp_config", "无法读取 MODOT_HOST_MCP_CONFIG 配置文件", 400) from err
        if st.st_size > MAX_CONFIG_BYTES:
            raise W.Problem("host_mcp_capacity", "MODOT_HOST_MCP_CONFIG 配置文件超过 512KiB 边界", 413)
        with cfg_path.open("rb") as handle:
            raw_bytes = handle.read(MAX_CONFIG_BYTES + 1)
        if len(raw_bytes) > MAX_CONFIG_BYTES:
            raise W.Problem("host_mcp_capacity", "MODOT_HOST_MCP_CONFIG 配置文件超过 512KiB 边界", 413)
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as err:
            raise W.Problem("host_mcp_config", "MODOT_HOST_MCP_CONFIG 配置文件必须是有效 UTF-8 编码", 400) from err

    try:
        parsed = json.loads(text)
    except ValueError as err:
        raise W.Problem("host_mcp_config", "MODOT_HOST_MCP_CONFIG 不是合法 JSON", 400) from err

    raw_specs = _extract_specs(parsed)
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_specs:
        entry = _validate_entry(item, source="env")
        if entry is None:
            continue
        eid = entry["id"]
        if eid in seen_ids:
            raise W.Problem("host_mcp_config", f"MODOT_HOST_MCP_CONFIG 包含重复服务 ID：{eid}", 400)
        seen_ids.add(eid)
        validated.append(entry)

    with _LOCK:
        retained_api = {eid for eid, row in _ENTRIES.items() if row.get("source") != "env"}
        if len(retained_api | seen_ids) > MAX_SERVERS:
            raise W.Problem("host_mcp_capacity", f"宿主 MCP 服务数量不得超过 {MAX_SERVERS} 项", 413)
        # Atomically replace previous env-loaded entries.
        old_env_ids = [eid for eid, row in _ENTRIES.items() if row.get("source") == "env"]
        for eid in old_env_ids:
            if eid not in seen_ids:
                _ENTRIES.pop(eid, None)
                invalidate_catalog(canonical_plugin_id(eid))
        loaded_public: list[dict[str, Any]] = []
        for entry in validated:
            eid = entry["id"]
            entry["revision"] = _next_revision_locked(eid)
            _ENTRIES[eid] = entry
            invalidate_catalog(canonical_plugin_id(eid))
            loaded_public.append(public_entry(entry))
        return {"loaded": len(loaded_public), "servers": loaded_public}


# ─────────────────────────── HTTP Route Contract ───────────────────────────

def _parse_route_target(path: str) -> tuple[bool, str | None]:
    """Return `(matched, optional_entry_id)` for `/api/v2/host/mcp-servers[/{id}]`."""
    clean = str(path or "").split("?", 1)[0].rstrip("/")
    prefix = "/api/v2/host/mcp-servers"
    if clean == prefix:
        return True, None
    if clean.startswith(prefix + "/"):
        tail = clean[len(prefix) + 1:]
        if "/" in tail or not tail:
            return False, None
        return True, urllib.parse.unquote(tail)
    return False, None


def route(method: str, path: str, query: dict, body: dict) -> tuple[int, dict]:
    """Route `/api/v2/host/mcp-servers` and `/api/v2/host/mcp-servers/<id>`."""
    _ = query
    matched, target_id = _parse_route_target(path)
    if not matched:
        raise W.Problem("not_found", "没有此宿主 MCP 管理入口", 404)
    verb = str(method or "").upper()

    if verb == "GET":
        if target_id is None:
            return 200, {"ok": True, "servers": list_servers()}
        entry_id = _parse_lookup_id(target_id)
        with _LOCK:
            entry = _ENTRIES.get(entry_id)
            if entry is None:
                raise W.Problem("host_mcp_not_found", f"未找到宿主 MCP 服务：{entry_id}", 404)
            return 200, {"ok": True, "server": public_entry(entry)}

    if verb == "DELETE":
        if target_id is None:
            raise W.Problem("host_mcp_invalid", "DELETE 请求必须指定宿主 MCP 服务 ID", 400)
        removed_id = remove_entry(target_id)
        return 200, {"ok": True, "removed": removed_id}

    if verb == "POST":
        if target_id is not None:
            raise W.Problem("not_found", "不支持对此宿主 MCP 路径执行 POST", 404)
        if not isinstance(body, dict):
            raise W.Problem("host_mcp_invalid", "请求体必须为 JSON 对象", 400)
        payload = {k: v for k, v in body.items() if k != "_request_id"}
        if "remove" in payload:
            extra = set(payload) - {"remove"}
            if extra:
                raise W.Problem("host_mcp_invalid", "remove 操作不能附带其他字段", 400)
            removed_id = remove_entry(payload["remove"])
            return 200, {"ok": True, "removed": removed_id}
        if "servers" in payload:
            extra = set(payload) - {"servers"}
            if extra:
                raise W.Problem("host_mcp_invalid", "批量注册仅接受 servers 字段", 400)
            servers = upsert_entries(payload["servers"], source="api")
            return 200, {"ok": True, "servers": servers}
        if "mcpServers" in payload:
            extra = set(payload) - {"mcpServers"}
            if extra:
                raise W.Problem("host_mcp_invalid", "批量注册仅接受 mcpServers 字段", 400)
            servers = upsert_entries(_extract_specs(payload), source="api")
            return 200, {"ok": True, "servers": servers}
        published = upsert_entries([payload], source="api")
        if not published:
            # disabled=True single entry: treat as unregister if present.
            raw_id = payload.get("id")
            if isinstance(raw_id, str) and _ID_RE.fullmatch(raw_id):
                with _LOCK:
                    if raw_id in _ENTRIES:
                        _ENTRIES.pop(raw_id, None)
                        invalidate_catalog(canonical_plugin_id(raw_id))
                        return 200, {"ok": True, "removed": raw_id}
            raise W.Problem("host_mcp_invalid", "服务声明已停用且未注册", 400)
        return 200, {"ok": True, "server": published[0]}

    raise W.Problem("method_not_allowed", f"宿主 MCP 接口不支持方法 {verb}", 405)


# ─────────────────────────── Host-Trusted Stdio & HTTP Connect ───────────────────────────

class HostStdioClient(M.Client):
    """Bounded newline-delimited JSON-RPC client for host-declared trusted stdio MCP servers."""

    def __init__(self, entry: dict[str, Any], *, validate_live=lambda: None, deadline: float | None = None) -> None:
        self.url = ""
        self.session = ""
        self.protocol = "2025-06-18"
        self.seq = 0
        self.deadline = deadline or (time.monotonic() + 25.0)
        self.validate_live = validate_live
        self.authorization = None
        self.extra_headers: dict[str, str] = {}
        self.transport = "stdio"
        self.list_changed = False
        self._closed = False
        self._messages: queue.Queue = queue.Queue(maxsize=128)

        argv = [entry["command"], *entry["args"]]
        child_env = os.environ.copy()
        for k, v in (entry.get("env") or {}).items():
            child_env[str(k)] = str(v)
        cwd_val = entry.get("cwd") or None
        if cwd_val and not Path(cwd_val).is_dir():
            raise W.Problem("plugin_unavailable", "宿主 stdio MCP 工作目录不存在", 502)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=cwd_val,
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                creationflags=creationflags,
            )
        except OSError as err:
            raise W.Problem("plugin_unavailable", f"宿主 stdio MCP 启动失败（{type(err).__name__}）", 502) from err

        def _read_stdout() -> None:
            total = 0
            try:
                assert self.proc.stdout is not None
                while True:
                    line = self.proc.stdout.readline(M.MAX_RESPONSE + 1)
                    if not line:
                        raise EOFError("host stdio MCP closed")
                    total += len(line)
                    if len(line) > M.MAX_RESPONSE or total > 8 * M.MAX_RESPONSE:
                        raise ValueError("host stdio MCP output capacity")
                    if line.strip():
                        self._messages.put_nowait(line)
            except Exception as err:
                try:
                    self._messages.put_nowait(err)
                except queue.Full:
                    pass

        def _drain_stderr() -> None:
            try:
                assert self.proc.stderr is not None
                while self.proc.stderr.read(4096):
                    pass
            except (OSError, ValueError):
                pass

        self._readers = [
            threading.Thread(target=_read_stdout, daemon=True),
            threading.Thread(target=_drain_stderr, daemon=True),
        ]
        for th in self._readers:
            th.start()

    def _check(self) -> None:
        self.validate_live()
        if time.monotonic() >= self.deadline:
            self.close()
            raise W.Problem("plugin_timeout", "宿主 stdio MCP 请求超时，未自动重放", 504)

    def request(self, method, params=None, notify=False, extra_headers=None):
        _ = extra_headers
        self._check()
        self.seq += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            payload["id"] = self.seq
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        if len(raw) > 128 * 1024:
            raise W.Problem("plugin_capacity", "宿主 stdio MCP 请求超过 128KiB", 413)

        sent = threading.Event()
        write_errors: list[Exception] = []

        def _write() -> None:
            try:
                if self.proc.stdin is None:
                    raise EOFError("stdin closed")
                self.proc.stdin.write(raw)
                self.proc.stdin.flush()
            except Exception as err:
                write_errors.append(err)
            finally:
                sent.set()

        writer = threading.Thread(target=_write, daemon=True)
        writer.start()
        while not sent.wait(0.05):
            self._check()
        if write_errors:
            raise W.Problem("plugin_unavailable", "宿主 stdio MCP 写入未确认，未自动重放", 502)
        if notify:
            return {}

        received = 0
        while received < 256:
            self._check()
            try:
                line = self._messages.get(timeout=0.05)
            except queue.Empty:
                continue
            received += 1
            if isinstance(line, Exception):
                raise W.Problem("plugin_protocol", "宿主 stdio MCP 连接中断或回执不完整", 502)
            try:
                result = self.reply(line)
            except W.Problem:
                raise
            except (ValueError, TypeError, AttributeError) as err:
                raise W.Problem("plugin_protocol", "宿主 stdio MCP 返回了非协议内容", 502) from err
            if result is not None:
                return result
        raise W.Problem("plugin_protocol", "宿主 stdio MCP 通知过多或未收到匹配回执", 502)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        for th in self._readers:
            th.join(timeout=1.0)


def connect_client(pid: str, server: str, validate_live=lambda: None) -> M.Client:
    """Create a live HTTP/SSE or host-trusted stdio client for a `host:<id>` entry."""
    if not is_host_plugin_id(pid):
        raise W.Problem("plugin_denied", "不是有效的宿主 MCP 插件标识", 403)
    entry_id = pid[len(HOST_PLUGIN_PREFIX):]
    with _LOCK:
        entry = _ENTRIES.get(entry_id)
        if entry is None:
            raise W.Problem("plugin_denied", "宿主 MCP 服务未注册或已移除", 403)
        if entry["server"] != server:
            raise W.Problem("plugin_server", "server 不属于该宿主 MCP 服务", 409)
        snap = deepcopy(entry)

    if snap["transport"] == "stdio":
        return HostStdioClient(snap, validate_live=validate_live)

    extra_headers = dict(snap.get("headers") or {})
    authorization = None
    token_env = snap.get("authTokenEnv") or ""
    if token_env:
        tok = str(os.environ.get(token_env) or "").strip()
        if tok:
            if any(ch in tok for ch in ("\r", "\n", "\0")):
                raise W.Problem("plugin_auth_required", "authTokenEnv 环境变量值包含非法字符", 409)
            authorization = f"Bearer {tok}"

    return M.Client(
        snap["url"],
        validate_live=validate_live,
        authorization=authorization,
        extra_headers=extra_headers,
        transport=snap["transport"],
    )
