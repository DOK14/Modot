"""Interpret endpoint-declared model limits and controls for direct connections."""

from hashlib import sha256
import json
from urllib.parse import urlsplit

from .model_catalog import model_source

_EFFORTS = frozenset(("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"))
_LIMIT_FIELDS = ("totalContextTokens", "maxInputTokens", "maxOutputTokens")
_DISCOVERY_FAMILIES = frozenset((
    "deepseek",
    "anthropic",
    "perplexity",
    "grok",
    "gemini",
    "mistral",
    "openrouter",
    "groq",
    "together",
    "fireworks",
    "siliconflow",
    "ollama",
    "lmstudio",
))


_GEMINI_STANDARD_EFFORTS = ("low", "medium", "high")
# Use the documented model IDs when the native catalog only reports thinking=true.
# https://aistudio.google.com/docs/openai#thinking
# https://aistudio.google.com/docs/thinking#thinking-levels
_GEMINI_EFFORTS_BY_MODEL = {
    "gemini-2.5-flash": ("none", *_GEMINI_STANDARD_EFFORTS),
    "gemini-2.5-flash-lite": ("none", *_GEMINI_STANDARD_EFFORTS),
    "gemini-2.5-pro": _GEMINI_STANDARD_EFFORTS,
    "gemini-3-flash-preview": ("minimal", *_GEMINI_STANDARD_EFFORTS),
    "gemini-3-pro-preview": ("low", "high"),
    "gemini-3.1-flash-lite": ("minimal", *_GEMINI_STANDARD_EFFORTS),
    "gemini-3.1-pro-preview": _GEMINI_STANDARD_EFFORTS,
    "gemini-3.5-flash-lite": ("minimal", *_GEMINI_STANDARD_EFFORTS),
    "gemini-3.6-flash": ("minimal", *_GEMINI_STANDARD_EFFORTS),
    "gemini-3.8-flash": _GEMINI_STANDARD_EFFORTS,
    "gemini-4-argon": _GEMINI_STANDARD_EFFORTS,
    "gemini-4-carbon": _GEMINI_STANDARD_EFFORTS,
    "gemini-4-hydrogen": (*_GEMINI_STANDARD_EFFORTS, "xhigh"),
    "gemini-4-neon": (*_GEMINI_STANDARD_EFFORTS, "xhigh"),
}


def family(base_url):
    source = model_source(base_url) or {}
    kind = source.get("id")
    if kind in _DISCOVERY_FAMILIES:
        return kind
    # The documented regional xAI endpoint has its own model availability.
    try:
        url = urlsplit(base_url)
        if (url.scheme == "https" and url.hostname == "us.api.x.ai" and url.port in (None, 443)
                and url.path.rstrip("/") == "/v1" and not
                (url.username or url.password or url.query or url.fragment)):
            return "grok"
    except (TypeError, ValueError):
        pass
    return ""


def binding(route):
    """Local identity. Its inputs and hash do not leave the backend."""
    parts = [route.get("base_url", "").rstrip("/"), route.get("model", ""), route.get("api_key", "")]
    return sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def _limits(values):
    return {name: value for name, value in values.items()
            if type(value) is int and 0 < value <= 2**53 - 1}


def _pick_int(mapping, *keys):
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if type(value) is int and 0 < value <= 2**53 - 1:
            return value
    return None


def _reasoning(values, default):
    if not isinstance(values, list):
        return {}
    choices = list(dict.fromkeys(value for value in values
                                 if isinstance(value, str) and value in _EFFORTS))
    if not choices:
        return {}
    result = {"reasoningEfforts": choices}
    if default in choices:
        result["defaultReasoningEffort"] = default
    return result


def public(value):
    """Allow only recognized metadata fields, even when loading a local profile."""
    if not isinstance(value, dict) or value.get("source") != "endpoint":
        return {}
    caps = _limits({name: value.get(name) for name in _LIMIT_FIELDS})
    caps.update(_reasoning(value.get("reasoningEfforts"), value.get("defaultReasoningEffort")))
    for flag in ("thinkingAdaptive", "thinkingEnabled"):
        if type(value.get(flag)) is bool:
            caps[flag] = value[flag]
    return {"source": "endpoint", **caps} if caps else {}


def _gemini_reasoning(item):
    """结合 Gemini 原生目录的 thinking 标记，推导出兼容接口支持的思考档。"""
    effort = item.get("effort")
    if isinstance(effort, dict):
        explicit = _reasoning(effort.get("supported_levels"), effort.get("default_level"))
        if explicit:
            return explicit
    caps = item.get("capabilities")
    if isinstance(caps, dict):
        explicit = _reasoning(caps.get("reasoning_effort"), caps.get("default_reasoning_effort"))
        if explicit:
            return explicit
    if item.get("thinking") is not True:
        return {}
    raw_name = str(item.get("name") or item.get("id") or "").strip()
    slug = raw_name[7:] if raw_name.startswith("models/") else raw_name
    efforts = _GEMINI_EFFORTS_BY_MODEL.get(slug)
    return {"reasoningEfforts": list(efforts)} if efforts else {}


def from_model(kind, item):
    """Each total, input and output limit retains its endpoint-defined semantics."""
    if (kind != "custom" and kind not in _DISCOVERY_FAMILIES) or not isinstance(item, dict):
        return {}
    if kind == "deepseek":
        effort = item.get("effort")
        effort = effort if isinstance(effort, dict) else {}
        reasoning = _reasoning(effort.get("supported_levels"), effort.get("default_level"))
        if reasoning and "none" not in reasoning["reasoningEfforts"]:
            # DeepSeek Chat Completions supports a separate switch for disabling thinking.
            reasoning["reasoningEfforts"].insert(0, "none")
        context = item.get("context_window")
        max_input = item.get("max_input_tokens")
        max_output = item.get("max_output_tokens")
    elif kind == "grok":
        effort = item.get("capabilities")
        effort = effort if isinstance(effort, dict) else {}
        reasoning = _reasoning(effort.get("reasoning_effort"), effort.get("default_reasoning_effort"))
        context = _pick_int(item, "context_length", "context_window")
        max_input = _pick_int(item, "max_input_tokens", "max_prompt_length")
        max_output = _pick_int(item, "max_output_tokens", "max_completion_tokens")
    elif kind == "anthropic":
        caps_obj = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        effort_obj = caps_obj.get("effort") if isinstance(caps_obj.get("effort"), dict) else {}
        thinking_obj = caps_obj.get("thinking") if isinstance(caps_obj.get("thinking"), dict) else {}
        thinking_types = thinking_obj.get("types") if isinstance(thinking_obj.get("types"), dict) else {}
        levels = effort_obj.get("levels") if isinstance(effort_obj.get("levels"), list) else []
        reasoning = _reasoning(levels, effort_obj.get("default_level") or effort_obj.get("default"))
        extra_flags = {}
        adaptive_info = thinking_types.get("adaptive") if isinstance(thinking_types.get("adaptive"), dict) else {}
        enabled_info = thinking_types.get("enabled") if isinstance(thinking_types.get("enabled"), dict) else {}
        if type(adaptive_info.get("supported")) is bool:
            extra_flags["thinkingAdaptive"] = adaptive_info["supported"]
        if type(enabled_info.get("supported")) is bool:
            extra_flags["thinkingEnabled"] = enabled_info["supported"]
        if reasoning and thinking_obj.get("supported") is True and "none" not in reasoning["reasoningEfforts"]:
            reasoning["reasoningEfforts"].insert(0, "none")
        context = _pick_int(item, "context_window", "context_length")
        max_input = _pick_int(item, "max_input_tokens")
        max_output = _pick_int(item, "max_output_tokens", "max_tokens")
        limits = _limits(dict(totalContextTokens=context, maxInputTokens=max_input,
                              maxOutputTokens=max_output))
        return {"source": "endpoint", **limits, **reasoning, **extra_flags} if (limits or reasoning or extra_flags) else {}
    elif kind == "gemini":
        reasoning = _gemini_reasoning(item)
        nested = item.get("limits") if isinstance(item.get("limits"), dict) else {}
        context = (
            _pick_int(item, "context_window", "context_length", "max_context_length", "max_context_tokens")
            or _pick_int(nested, "context_window", "context_length", "context")
        )
        max_input = (
            _pick_int(item, "inputTokenLimit", "input_token_limit", "max_input_tokens", "max_prompt_tokens")
            or _pick_int(nested, "max_input_tokens", "input")
        )
        max_output = (
            _pick_int(item, "outputTokenLimit", "output_token_limit", "max_output_tokens", "max_completion_tokens")
            or _pick_int(nested, "max_output_tokens", "output")
        )
    else:
        reasoning = {}
        top = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
        nested = item.get("limits") if isinstance(item.get("limits"), dict) else {}
        context = (
            _pick_int(item, "context_window", "context_length", "max_context_length",
                      "max_context_tokens", "max_model_len")
            or _pick_int(top, "context_length", "context_window")
            or _pick_int(nested, "context_window", "context_length", "context")
        )
        max_input = (
            _pick_int(item, "max_input_tokens", "inputTokenLimit", "input_token_limit", "max_prompt_tokens")
            or _pick_int(nested, "max_input_tokens", "input")
        )
        max_output = (
            _pick_int(item, "max_output_tokens", "max_completion_tokens", "outputTokenLimit", "output_token_limit")
            or _pick_int(top, "max_completion_tokens", "max_output_tokens")
            or _pick_int(nested, "max_output_tokens", "output")
        )
    limits = _limits(dict(totalContextTokens=context, maxInputTokens=max_input,
                          maxOutputTokens=max_output))
    return {"source": "endpoint", **limits, **reasoning} if limits or reasoning else {}


def find_model(items, model):
    rows = [row for row in items if isinstance(row, dict)]
    for row in rows:
        if row.get("id") == model:
            return row
    matches = [row for row in rows if isinstance(row.get("aliases"), list) and model in row["aliases"]]
    if len(matches) == 1:
        return matches[0]
    for row in rows:
        if row.get("name") == model:
            return row
    if isinstance(model, str) and model:
        alternate = model[7:] if model.startswith("models/") else "models/" + model
        prefixed = [row for row in rows if row.get("id") == alternate or row.get("name") == alternate]
        if len(prefixed) == 1:
            return prefixed[0]
    return {}


def selection(record):
    """Saved reasoning follows its endpoint, and a removed choice uses the endpoint default."""
    caps = public(record.get("capabilities"))
    value = record.get("reasoningEffort")
    result = {"capabilities": caps} if caps else {}
    efforts = caps.get("reasoningEfforts", ())
    # Adaptive is a Modot preference. Keep the endpoint's advertised levels intact.
    if len(efforts) >= 2 and family(record.get("base_url", "")) == "grok":
        result["adaptiveReasoning"] = True
    if isinstance(value, str) and (not value or value in efforts
                                   or (value == "adaptive" and result.get("adaptiveReasoning"))):
        result["reasoningEffort"] = value
    return result
