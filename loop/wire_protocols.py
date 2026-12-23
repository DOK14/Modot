"""Native wire-protocol adapters for OpenAI Responses API and Anthropic Messages API.

Modot's core loop, context budgeting, compaction, and evidence tracking operate on
canonical Chat Completions structures. This module translates at the outbound HTTP
boundary and normalizes JSON/SSE responses back into the canonical format so all
downstream invariants remain intact while unlocking modern vendor endpoints:

- ``openai_responses``: OpenAI (/v1/responses), Azure OpenAI (/openai/v1/responses),
  xAI Grok (/v1/responses), Perplexity (/v1/responses), and opt-in custom gateways.
- ``anthropic_messages``: Anthropic native (/v1/messages, version 2026-10-21) with
  Adaptive Thinking, output_config.effort, thinking signature round-tripping, and
  native Prompt Caching (cache_control).
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from uuid import uuid4

from .model_catalog import model_source, request_headers

CHAT_COMPLETIONS = "chat_completions"
OPENAI_RESPONSES = "openai_responses"
ANTHROPIC_MESSAGES = "anthropic_messages"
VALID_WIRE_APIS = frozenset((CHAT_COMPLETIONS, OPENAI_RESPONSES, ANTHROPIC_MESSAGES))
ANTHROPIC_DEFAULT_VERSION = "2026-10-21"

_DATA_IMAGE_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$")
_LEGACY_ANTHROPIC_THINKING_RE = re.compile(r"^claude-(?:3-7|sonnet-4-0|opus-4-0|opus-4-1|4-0|4-1)\b", re.I)
_ANTHROPIC_EFFORTS = frozenset(("low", "medium", "high", "xhigh", "max"))
_ANTHROPIC_BUDGET_BY_EFFORT = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 32768,
    "max": 32768,
}


def normalize_wire_api(value) -> str:
    text = str(value or "").strip().lower()
    if text in VALID_WIRE_APIS:
        return text
    if text in ("responses", "openai-responses", "openai_responses"):
        return OPENAI_RESPONSES
    if text in ("anthropic", "messages", "anthropic-messages", "anthropic_messages"):
        return ANTHROPIC_MESSAGES
    if text in ("chat", "chat-completions", "chat_completions", "openai"):
        return CHAT_COMPLETIONS
    return ""


def protocol_for(base_url: str, *, explicit_protocol: str = "", service: dict | None = None) -> str:
    explicit = normalize_wire_api(explicit_protocol)
    if explicit:
        return explicit
    svc = service if service is not None else (model_source(base_url) or {})
    wire = normalize_wire_api(svc.get("wire_api", ""))
    return wire or CHAT_COMPLETIONS


def provider_tag(protocol: str, base_url: str, model: str, api_key: str = "") -> dict:
    """Privacy-safe binding tag preventing cross-endpoint opaque blob replay."""
    from .model_capabilities import binding

    digest = binding({"base_url": base_url or "", "model": model or "", "api_key": api_key or ""})
    return {"protocol": protocol, "binding": digest[:24]}


def message_state_key(message: dict) -> tuple | None:
    """Stable lookup key matching a surviving assistant message to its opaque provider state."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    call_ids = tuple(
        str(call.get("id") or "")
        for call in (message.get("tool_calls") or ())
        if isinstance(call, dict)
    )
    content = message.get("content")
    if isinstance(content, str):
        content_hash = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:16]
    else:
        content_hash = hashlib.sha256(
            json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8", "replace")
        ).hexdigest()[:16]
    return ("assistant", call_ids, content_hash)


def _json_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _stringify_content(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        if parts:
            return "\n".join(parts)
    try:
        return json.dumps(content, ensure_ascii=False)
    except TypeError:
        return str(content)


def _parse_args_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _state_matches(state: dict | None, expected_tag: dict | None, protocol: str) -> bool:
    if not isinstance(state, dict) or state.get("protocol") != protocol:
        return False
    if expected_tag and state.get("binding") and expected_tag.get("binding"):
        return state["binding"] == expected_tag["binding"]
    return True


def _lookup_state(message: dict, provider_states: dict | None) -> dict | None:
    if not provider_states:
        return None
    key = message_state_key(message)
    if key is None:
        return None
    return provider_states.get(key)


# ───────────────────── OpenAI Responses API (/responses) ─────────────────────


def _responses_user_content(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return _stringify_content(content)
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append({"type": "input_text", "text": text})
        elif kind == "image_url":
            img = block.get("image_url")
            url = img.get("url", "") if isinstance(img, dict) else (img if isinstance(img, str) else "")
            if url:
                item = {"type": "input_image", "image_url": url}
                detail = img.get("detail") if isinstance(img, dict) else None
                if detail in ("low", "high", "auto"):
                    item["detail"] = detail
                parts.append(item)
    return parts if parts else ""


def build_responses_body(
    body: dict,
    *,
    service: dict | None = None,
    provider_states: dict | None = None,
    expected_tag: dict | None = None,
    disable_summary: bool = False,
    disable_include: bool = False,
    disable_store: bool = False,
    disable_reasoning: bool = False,
) -> dict:
    """Translate canonical Chat Completions RequestBody into OpenAI Responses API payload."""
    svc_id = (service or {}).get("id", "")
    instructions_parts: list[str] = []
    input_items: list[dict] = []
    seen_call_ids: set[str] = set()
    leading_system = True

    for message in body.get("messages") or ():
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "user"
        content = message.get("content")
        if role in ("system", "developer"):
            text = _stringify_content(content).strip()
            if not text:
                continue
            if leading_system:
                instructions_parts.append(text)
            else:
                input_items.append({"role": "developer", "content": text})
            continue
        leading_system = False

        if role == "user":
            converted = _responses_user_content(content)
            if converted != "":
                input_items.append({"role": "user", "content": converted})
            continue

        if role == "assistant":
            state = _lookup_state(message, provider_states)
            if _state_matches(state, expected_tag, OPENAI_RESPONSES):
                for item in state.get("items") or ():
                    if not isinstance(item, dict) or item.get("type") != "reasoning":
                        continue
                    replayed = {
                        "type": "reasoning",
                        "summary": item.get("summary") if isinstance(item.get("summary"), list) else [],
                    }
                    if isinstance(item.get("id"), str) and item["id"]:
                        replayed["id"] = item["id"]
                    if isinstance(item.get("encrypted_content"), str) and item["encrypted_content"]:
                        replayed["encrypted_content"] = item["encrypted_content"]
                    # Only replay a reasoning item if it actually carries state or summary.
                    if replayed.get("encrypted_content") or replayed.get("summary"):
                        input_items.append(replayed)

            text = _stringify_content(content)
            if text:
                input_items.append({"role": "assistant", "content": text})

            for idx, call in enumerate(message.get("tool_calls") or ()):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                call_id = str(call.get("id") or f"call_{idx}")
                args_raw = fn.get("arguments")
                if isinstance(args_raw, str):
                    args_str = args_raw or "{}"
                else:
                    args_str = json.dumps(args_raw or {}, ensure_ascii=False)
                seen_call_ids.add(call_id)
                input_items.append({
                    "type": "function_call",
                    "call_id": call_id,
                    "name": str(fn.get("name") or ""),
                    "arguments": args_str,
                })
            continue

        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            output_str = _stringify_content(content)
            if call_id and call_id in seen_call_ids:
                input_items.append({
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output_str,
                })
            elif output_str:
                input_items.append({"role": "user", "content": output_str})
            continue

        text = _stringify_content(content)
        if text:
            input_items.append({"role": "user", "content": text})

    payload: dict = {
        "model": body["model"],
        "input": input_items,
    }
    if not disable_store:
        payload["store"] = False
    if instructions_parts:
        payload["instructions"] = "\n\n".join(instructions_parts)

    limit = body.get("max_completion_tokens", body.get("max_tokens"))
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
        payload["max_output_tokens"] = limit

    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort and not disable_reasoning:
        reasoning_cfg: dict = {"effort": effort}
        if effort != "none" and svc_id in ("openai", "azure") and not disable_summary:
            reasoning_cfg["summary"] = "auto"
        payload["reasoning"] = reasoning_cfg

    if not disable_include and svc_id in ("openai", "azure", "grok"):
        payload["include"] = ["reasoning.encrypted_content"]

    tools_out = []
    for tool in body.get("tools") or ():
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        entry: dict = {
            "type": "function",
            "name": fn["name"],
            "description": fn.get("description") or "",
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        }
        if "strict" in fn:
            entry["strict"] = fn["strict"]
        tools_out.append(entry)
    if tools_out:
        payload["tools"] = tools_out
        if body.get("tool_choice") is not None:
            payload["tool_choice"] = body["tool_choice"]

    if body.get("stream"):
        payload["stream"] = True

    return payload


def _normalize_responses_usage(usage) -> dict:
    if not isinstance(usage, dict) or not usage:
        return {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    in_det = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
    out_det = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
    result: dict = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    if in_det:
        result["prompt_tokens_details"] = {"cached_tokens": int(in_det.get("cached_tokens") or 0)}
    if out_det:
        result["completion_tokens_details"] = {"reasoning_tokens": int(out_det.get("reasoning_tokens") or 0)}
    return result


def _responses_reasoning_text(item: dict) -> str:
    parts = []
    for entry in item.get("summary") or ():
        if isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"]:
            parts.append(entry["text"])
        elif isinstance(entry, str) and entry:
            parts.append(entry)
    for entry in item.get("content") or ():
        if isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"]:
            parts.append(entry["text"])
    return "\n".join(parts)


def _capture_reasoning_item(item: dict) -> dict | None:
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return None
    captured: dict = {
        "type": "reasoning",
        "summary": item.get("summary") if isinstance(item.get("summary"), list) else [],
    }
    if isinstance(item.get("id"), str) and item["id"]:
        captured["id"] = item["id"]
    if isinstance(item.get("encrypted_content"), str) and item["encrypted_content"]:
        captured["encrypted_content"] = item["encrypted_content"]
    if captured.get("encrypted_content") or captured.get("summary"):
        return captured
    return None


def _responses_finish_reason(response_obj: dict, has_calls: bool) -> str:
    status = str(response_obj.get("status") or "").lower()
    if status == "incomplete":
        reason = str((response_obj.get("incomplete_details") or {}).get("reason") or "").lower()
        if reason in ("max_output_tokens", "max_tokens", "length"):
            return "length"
        if reason == "content_filter":
            return "content_filter"
        return "stop"
    if status in ("completed", ""):
        return "tool_calls" if has_calls else "stop"
    return status


def normalize_responses_json(response: dict, *, tag: dict | None = None) -> dict:
    """Normalize a non-streaming OpenAI Responses API JSON object into Chat Completions shape."""
    if not isinstance(response, dict):
        return response
    if response.get("error"):
        return {"error": response["error"]}
    if str(response.get("status") or "").lower() == "failed":
        return {"error": response.get("error") or {"type": "server_error", "message": "Response failed"}}

    texts: list[str] = []
    reasonings: list[str] = []
    calls: list[dict] = []
    reasoning_items: list[dict] = []

    for idx, item in enumerate(response.get("output") or ()):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content") or ():
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype in ("output_text", "text") and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif ptype == "refusal" and isinstance(part.get("refusal"), str):
                    texts.append(part["refusal"])
        elif kind == "reasoning":
            rtxt = _responses_reasoning_text(item)
            if rtxt:
                reasonings.append(rtxt)
            if captured := _capture_reasoning_item(item):
                reasoning_items.append(captured)
        elif kind == "function_call":
            raw_args = item.get("arguments")
            if isinstance(raw_args, str):
                args_str = raw_args or "{}"
            else:
                args_str = json.dumps(raw_args or {}, ensure_ascii=False)
            calls.append({
                "id": str(item.get("call_id") or item.get("id") or f"call_{idx}"),
                "type": "function",
                "function": {
                    "name": str(item.get("name") or ""),
                    "arguments": args_str,
                },
            })

    # Fallback: some gateways populate top-level output_text convenience field only.
    if not texts and isinstance(response.get("output_text"), str) and response["output_text"]:
        texts.append(response["output_text"])

    message: dict = {
        "role": "assistant",
        "content": "".join(texts),
    }
    if reasonings:
        message["reasoning_content"] = "\n".join(reasonings)
    if calls:
        message["tool_calls"] = calls

    result: dict = {
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": _responses_finish_reason(response, bool(calls)),
        }],
        "usage": _normalize_responses_usage(response.get("usage")),
    }
    if reasoning_items and tag:
        result["_provider_state"] = {**tag, "items": reasoning_items}
    return result


def normalize_responses_stream(lines, *, tag: dict | None = None):
    """Normalize OpenAI Responses API SSE stream into canonical Chat Completions SSE bytes."""
    from .provider import sse_payload

    call_slots: dict[str, dict] = {}
    next_call_index = 0
    seen_text_items: set[str] = set()
    seen_reasoning_items: set[str] = set()
    reasoning_items: list[dict] = []
    reasoning_ids_captured: set[str] = set()
    emitted_reasoning_any = False
    finished = False

    def emit(obj: dict) -> bytes:
        return b"data: " + _json_bytes(obj) + b"\n"

    def ensure_call_slot(key: str, *, call_id: str = "", name: str = "") -> tuple[dict, bool]:
        nonlocal next_call_index
        slot = call_slots.get(key)
        created = False
        if slot is None:
            slot = {
                "index": next_call_index,
                "id": call_id,
                "name": name,
                "sent_header": False,
                "sent_args": False,
            }
            next_call_index += 1
            call_slots[key] = slot
            created = True
        else:
            if call_id and not slot["id"]:
                slot["id"] = call_id
            if name and not slot["name"]:
                slot["name"] = name
        return slot, created

    def record_reasoning(item: dict):
        captured = _capture_reasoning_item(item)
        if not captured:
            return
        rid = captured.get("id") or ""
        if rid and rid in reasoning_ids_captured:
            return
        if rid:
            reasoning_ids_captured.add(rid)
        reasoning_items.append(captured)

    for raw in lines:
        obj = sse_payload(raw)
        if obj == "DONE":
            if not finished:
                finished = True
                yield b"data: [DONE]\n"
            break
        if not isinstance(obj, dict):
            continue

        etype = str(obj.get("type") or "")

        if etype == "error" or obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            yield emit({"error": err})
            continue

        if etype == "response.failed":
            resp = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            err = resp.get("error") if isinstance(resp.get("error"), dict) else {
                "type": "server_error",
                "message": "Response failed",
            }
            yield emit({"error": err})
            continue

        if etype in ("response.output_text.delta", "response.refusal.delta"):
            delta = obj.get("delta")
            if isinstance(delta, str) and delta:
                item_key = str(obj.get("item_id") or obj.get("output_index", ""))
                seen_text_items.add(item_key)
                yield emit({"choices": [{"index": 0, "delta": {"content": delta}}]})
            continue

        if etype == "response.output_text.done":
            item_key = str(obj.get("item_id") or obj.get("output_index", ""))
            text = obj.get("text")
            if item_key not in seen_text_items and isinstance(text, str) and text:
                seen_text_items.add(item_key)
                yield emit({"choices": [{"index": 0, "delta": {"content": text}}]})
            continue

        if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            delta = obj.get("delta")
            if isinstance(delta, str) and delta:
                item_key = str(obj.get("item_id") or obj.get("output_index", ""))
                seen_reasoning_items.add(item_key)
                emitted_reasoning_any = True
                yield emit({"choices": [{"index": 0, "delta": {"reasoning_content": delta}}]})
            continue

        if etype == "response.reasoning_summary_part.added":
            if emitted_reasoning_any and int(obj.get("summary_index") or 0) > 0:
                yield emit({"choices": [{"index": 0, "delta": {"reasoning_content": "\n"}}]})
            continue

        if etype == "response.output_item.added":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            if item.get("type") == "function_call":
                key = str(item.get("id") or obj.get("output_index", next_call_index))
                call_id = str(item.get("call_id") or item.get("id") or f"call_{next_call_index}")
                name = str(item.get("name") or "")
                slot, _ = ensure_call_slot(key, call_id=call_id, name=name)
                if not slot["sent_header"] and (slot["id"] or slot["name"]):
                    slot["sent_header"] = True
                    yield emit({
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": slot["index"],
                                    "id": slot["id"],
                                    "type": "function",
                                    "function": {"name": slot["name"], "arguments": ""},
                                }]
                            },
                        }]
                    })
            continue

        if etype == "response.function_call_arguments.delta":
            delta = obj.get("delta")
            if isinstance(delta, str) and delta:
                key = str(obj.get("item_id") or obj.get("output_index", 0))
                slot, _ = ensure_call_slot(key)
                slot["sent_args"] = True
                tc: dict = {"index": slot["index"], "function": {"arguments": delta}}
                if not slot["sent_header"] and (slot["id"] or slot["name"]):
                    slot["sent_header"] = True
                    tc["id"] = slot["id"]
                    tc["function"]["name"] = slot["name"]
                yield emit({"choices": [{"index": 0, "delta": {"tool_calls": [tc]}}]})
            continue

        if etype == "response.function_call_arguments.done":
            key = str(obj.get("item_id") or obj.get("output_index", 0))
            slot, _ = ensure_call_slot(key, name=str(obj.get("name") or ""))
            if not slot["sent_args"]:
                args = obj.get("arguments")
                args_str = args if isinstance(args, str) and args else "{}"
                slot["sent_args"] = True
                tc = {"index": slot["index"], "function": {"arguments": args_str}}
                if not slot["sent_header"]:
                    slot["sent_header"] = True
                    tc["id"] = slot["id"] or f"call_{slot['index']}"
                    tc["function"]["name"] = slot["name"]
                yield emit({"choices": [{"index": 0, "delta": {"tool_calls": [tc]}}]})
            continue

        if etype == "response.output_item.done":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            itype = item.get("type")
            item_key = str(item.get("id") or obj.get("output_index", ""))
            if itype == "reasoning":
                record_reasoning(item)
                if item_key not in seen_reasoning_items:
                    rtxt = _responses_reasoning_text(item)
                    if rtxt:
                        seen_reasoning_items.add(item_key)
                        emitted_reasoning_any = True
                        yield emit({"choices": [{"index": 0, "delta": {"reasoning_content": rtxt}}]})
            elif itype == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or f"call_{next_call_index}")
                name = str(item.get("name") or "")
                slot, _ = ensure_call_slot(item_key or call_id, call_id=call_id, name=name)
                if not slot["sent_args"]:
                    raw_args = item.get("arguments")
                    args_str = raw_args if isinstance(raw_args, str) and raw_args else (
                        json.dumps(raw_args, ensure_ascii=False) if isinstance(raw_args, dict) else "{}"
                    )
                    slot["sent_args"] = True
                    tc = {"index": slot["index"], "function": {"arguments": args_str}}
                    if not slot["sent_header"]:
                        slot["sent_header"] = True
                        tc["id"] = slot["id"] or call_id
                        tc["function"]["name"] = slot["name"] or name
                    yield emit({"choices": [{"index": 0, "delta": {"tool_calls": [tc]}}]})
            elif itype == "message" and item_key not in seen_text_items:
                parts = []
                for part in item.get("content") or ():
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                        parts.append(part["text"])
                if parts:
                    seen_text_items.add(item_key)
                    yield emit({"choices": [{"index": 0, "delta": {"content": "".join(parts)}}]})
            continue

        if etype in ("response.completed", "response.incomplete"):
            resp = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            for item in resp.get("output") or ():
                if isinstance(item, dict) and item.get("type") == "reasoning":
                    record_reasoning(item)
            has_calls = bool(call_slots) or any(
                isinstance(item, dict) and item.get("type") == "function_call"
                for item in (resp.get("output") or ())
            )
            if etype == "response.incomplete" and not resp.get("status"):
                resp = {**resp, "status": "incomplete"}
            finish_reason = _responses_finish_reason(resp, has_calls)
            chunk: dict = {
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                "usage": _normalize_responses_usage(resp.get("usage")),
            }
            if reasoning_items and tag:
                chunk["_provider_state"] = {**tag, "items": reasoning_items}
            yield emit(chunk)
            finished = True
            yield b"data: [DONE]\n"
            continue


def responses_optional_rejection(payload: dict, error) -> str | None:
    """Detect HTTP 400 rejecting optional Responses knobs so the caller can downgrade cleanly."""
    if getattr(error, "kind", "") != "bad_request" or getattr(error, "status", None) not in (400, 422):
        return None
    msg = f"{error} {getattr(error, 'upstream_detail', '')}".lower()
    if "reasoning" in payload and isinstance(payload["reasoning"], dict) and "summary" in payload["reasoning"]:
        if ("summary" in msg or "summaries" in msg) and (
            "reasoning" in msg or "verified" in msg or "unsupported" in msg or "unknown" in msg
        ):
            return "summary"
    if "include" in payload and any(tok in msg for tok in ("encrypted_content", "include")):
        return "include"
    if "store" in payload and "store" in msg and any(tok in msg for tok in ("unknown", "unsupported", "invalid", "not permitted")):
        return "store"
    if "reasoning" in payload and "reasoning" in msg and any(tok in msg for tok in ("unsupported", "not support", "unknown", "extra", "invalid")):
        return "reasoning"
    return None


def chat_completions_requires_responses(error) -> bool:
    """Detect a custom endpoint rejecting /chat/completions because the model requires /responses."""
    if getattr(error, "status", None) not in (400, 404, 422):
        return False
    msg = f"{error} {getattr(error, 'upstream_detail', '')}".lower()
    if "v1/responses" in msg or "responses api" in msg or "/responses" in msg:
        return True
    if "not a chat model" in msg and "responses" in msg:
        return True
    return False


# ───────────────────── Anthropic Messages API (/messages) ─────────────────────


def _anthropic_user_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict] = []
    for part in content or ():
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            img = part.get("image_url")
            url = img.get("url", "") if isinstance(img, dict) else (img if isinstance(img, str) else "")
            if not url:
                continue
            match = _DATA_IMAGE_RE.fullmatch(url)
            if match:
                blocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": match.group(1),
                        "data": re.sub(r"\s+", "", match.group(2)),
                    },
                })
            elif url.startswith(("http://", "https://")):
                blocks.append({
                    "type": "image",
                    "source": {"type": "url", "url": url},
                })
    return blocks


def _map_anthropic_effort(effort: str) -> str:
    value = str(effort or "").strip().lower()
    if value == "minimal":
        return "low"
    if value == "ultra":
        return "max"
    return value if value in _ANTHROPIC_EFFORTS else "high"


def _apply_anthropic_cache_breakpoint(blocks: list[dict]) -> None:
    """Attach ephemeral cache_control to the last cacheable block in a list."""
    for block in reversed(blocks):
        if isinstance(block, dict) and block.get("type") not in ("thinking", "redacted_thinking"):
            block["cache_control"] = {"type": "ephemeral"}
            return


def build_anthropic_body(
    body: dict,
    *,
    capabilities: dict | None = None,
    provider_states: dict | None = None,
    expected_tag: dict | None = None,
    thinking_fallback: str | None = None,
    disable_cache_control: bool = False,
) -> dict:
    """Translate canonical Chat Completions RequestBody into Anthropic Messages API (2026-10-21)."""
    system_blocks: list[dict] = []
    messages: list[dict] = []
    last_assistant_tool_ids: set[str] = set()

    def push(role: str, blocks: list[dict]):
        nonlocal last_assistant_tool_ids
        if not blocks:
            return
        if role == "assistant":
            last_assistant_tool_ids = {
                str(b["id"]) for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")
            }
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
            if role == "assistant":
                last_assistant_tool_ids |= {
                    str(b["id"])
                    for b in messages[-1]["content"]
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")
                }
        else:
            messages.append({"role": role, "content": list(blocks)})

    for message in body.get("messages") or ():
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "user"
        content = message.get("content")
        if role in ("system", "developer"):
            text = _stringify_content(content).strip()
            if text:
                system_blocks.append({"type": "text", "text": text})
            continue

        if role == "user":
            blocks = _anthropic_user_blocks(content)
            if blocks:
                push("user", blocks)
            continue

        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            output_str = _stringify_content(content)
            if call_id and call_id in last_assistant_tool_ids:
                push("user", [{
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": output_str,
                }])
            elif output_str:
                push("user", [{"type": "text", "text": output_str}])
            continue

        if role == "assistant":
            blocks: list[dict] = []
            state = _lookup_state(message, provider_states)
            if _state_matches(state, expected_tag, ANTHROPIC_MESSAGES):
                for block in state.get("blocks") or ():
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking" and isinstance(block.get("signature"), str) and block["signature"]:
                        blocks.append({
                            "type": "thinking",
                            "thinking": str(block.get("thinking") or ""),
                            "signature": block["signature"],
                        })
                    elif btype == "redacted_thinking" and isinstance(block.get("data"), str) and block["data"]:
                        blocks.append({
                            "type": "redacted_thinking",
                            "data": block["data"],
                        })
            text = _stringify_content(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for idx, call in enumerate(message.get("tool_calls") or ()):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(call.get("id") or f"toolu_{idx}"),
                    "name": str(fn.get("name") or ""),
                    "input": _parse_args_dict(fn.get("arguments")),
                })
            if blocks:
                push("assistant", blocks)
            continue

        text = _stringify_content(content)
        if text:
            push("user", [{"type": "text", "text": text}])

    if not messages:
        messages.append({"role": "user", "content": [{"type": "text", "text": "Continue."}]})
    elif messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "[conversation-start]"}]})

    limit = body.get("max_completion_tokens", body.get("max_tokens"))
    max_tokens = limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else 16384

    payload: dict = {
        "model": body["model"],
        "max_tokens": max_tokens,
        "messages": messages,
    }

    if system_blocks:
        if not disable_cache_control:
            _apply_anthropic_cache_breakpoint(system_blocks)
        payload["system"] = system_blocks

    tools_out = []
    for tool in body.get("tools") or ():
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        tools_out.append({
            "name": fn["name"],
            "description": fn.get("description") or "",
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    if tools_out:
        if not disable_cache_control:
            tools_out[-1]["cache_control"] = {"type": "ephemeral"}
        payload["tools"] = tools_out
        if body.get("tool_choice") == "none":
            payload["tool_choice"] = {"type": "none"}

    # Cache multi-turn conversation prefix right before the latest user message.
    if not disable_cache_control and len(messages) >= 3:
        _apply_anthropic_cache_breakpoint(messages[-2]["content"])

    effort = body.get("reasoning_effort")
    caps = capabilities or {}
    model_id = str(body.get("model") or "")
    legacy_only = bool(
        thinking_fallback == "enabled"
        or (caps.get("thinkingAdaptive") is False and caps.get("thinkingEnabled") is True)
        or (caps.get("thinkingAdaptive") is None and _LEGACY_ANTHROPIC_THINKING_RE.match(model_id))
    )

    if thinking_fallback != "omit":
        if effort == "none":
            payload["thinking"] = {"type": "disabled"}
        elif isinstance(effort, str) and effort:
            if legacy_only:
                desired = _ANTHROPIC_BUDGET_BY_EFFORT.get(effort, 8192)
                if max_tokens > 2048:
                    budget = min(desired, max_tokens - 1024)
                    payload["thinking"] = {"type": "enabled", "budget_tokens": max(1024, budget)}
            else:
                payload["thinking"] = {"type": "adaptive"}
                payload["output_config"] = {"effort": _map_anthropic_effort(effort)}
        elif thinking_fallback is None and caps.get("thinkingAdaptive") is True:
            payload["thinking"] = {"type": "adaptive"}

    if body.get("stream"):
        payload["stream"] = True

    return payload


def _normalize_anthropic_usage(usage) -> dict:
    if not isinstance(usage, dict) or not usage:
        return {}
    base_input = int(usage.get("input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_create = int(usage.get("cache_creation_input_tokens") or 0)
    prompt = base_input + cache_read + cache_create
    completion = int(usage.get("output_tokens") or 0)
    result: dict = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cache_read or cache_create:
        details = {"cached_tokens": cache_read}
        if cache_create:
            details["cache_creation_tokens"] = cache_create
        result["prompt_tokens_details"] = details
    return result


def _anthropic_finish_reason(stop_reason: str | None, has_calls: bool) -> str:
    reason = str(stop_reason or "").lower()
    if reason == "tool_use":
        return "tool_calls"
    if reason in ("max_tokens", "model_context_window_exceeded"):
        return "length"
    if reason == "refusal":
        return "content_filter"
    if reason in ("end_turn", "stop_sequence", "pause_turn"):
        return "tool_calls" if has_calls else "stop"
    return reason


def normalize_anthropic_json(response: dict, *, tag: dict | None = None) -> dict:
    """Normalize a non-streaming Anthropic Messages JSON object into Chat Completions shape."""
    if not isinstance(response, dict):
        return response
    if response.get("type") == "error" or response.get("error"):
        return {"error": response.get("error") or response}

    texts: list[str] = []
    reasonings: list[str] = []
    calls: list[dict] = []
    thinking_blocks: list[dict] = []

    for idx, block in enumerate(response.get("content") or ()):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif btype == "thinking":
            ttext = block.get("thinking")
            if isinstance(ttext, str) and ttext:
                reasonings.append(ttext)
            sig = block.get("signature")
            if isinstance(sig, str) and sig:
                thinking_blocks.append({
                    "type": "thinking",
                    "thinking": ttext if isinstance(ttext, str) else "",
                    "signature": sig,
                })
        elif btype == "redacted_thinking":
            data = block.get("data")
            if isinstance(data, str) and data:
                thinking_blocks.append({"type": "redacted_thinking", "data": data})
        elif btype == "tool_use":
            calls.append({
                "id": str(block.get("id") or f"toolu_{idx}"),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") if isinstance(block.get("input"), dict) else {}, ensure_ascii=False),
                },
            })

    message: dict = {
        "role": "assistant",
        "content": "".join(texts),
    }
    if reasonings:
        message["reasoning_content"] = "\n".join(reasonings)
    if calls:
        message["tool_calls"] = calls

    result: dict = {
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": _anthropic_finish_reason(response.get("stop_reason"), bool(calls)),
        }],
        "usage": _normalize_anthropic_usage(response.get("usage")),
    }
    if thinking_blocks and tag:
        result["_provider_state"] = {**tag, "blocks": thinking_blocks}
    return result


def normalize_anthropic_stream(lines, *, tag: dict | None = None):
    """Normalize Anthropic Messages SSE stream into canonical Chat Completions SSE bytes."""
    from .provider import sse_payload

    usage_acc: dict = {}
    stop_reason: str = ""
    blocks: dict[int, dict] = {}
    next_tool_index = 0
    thinking_blocks: list[dict] = []
    saw_tool_call = False
    finished = False

    def emit(obj: dict) -> bytes:
        return b"data: " + _json_bytes(obj) + b"\n"

    for raw in lines:
        obj = sse_payload(raw)
        if obj == "DONE":
            if not finished:
                finished = True
                yield b"data: [DONE]\n"
            break
        if not isinstance(obj, dict):
            continue

        etype = str(obj.get("type") or "")

        if etype == "ping":
            continue

        if etype == "error" or obj.get("error"):
            yield emit({"error": obj.get("error") or obj})
            continue

        if etype == "message_start":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if isinstance(msg.get("usage"), dict):
                usage_acc.update(msg["usage"])
            continue

        if etype == "content_block_start":
            index = int(obj.get("index") if obj.get("index") is not None else len(blocks))
            cb = obj.get("content_block") if isinstance(obj.get("content_block"), dict) else {}
            cb_type = cb.get("type")
            if cb_type == "thinking":
                init_thinking = cb.get("thinking") if isinstance(cb.get("thinking"), str) else ""
                init_sig = cb.get("signature") if isinstance(cb.get("signature"), str) else ""
                blocks[index] = {"type": "thinking", "thinking": [init_thinking] if init_thinking else [], "signature": [init_sig] if init_sig else []}
                if init_thinking:
                    yield emit({"choices": [{"index": 0, "delta": {"reasoning_content": init_thinking}}]})
            elif cb_type == "redacted_thinking":
                data = cb.get("data")
                blocks[index] = {"type": "redacted_thinking"}
                if isinstance(data, str) and data:
                    thinking_blocks.append({"type": "redacted_thinking", "data": data})
            elif cb_type == "text":
                blocks[index] = {"type": "text"}
                init_text = cb.get("text")
                if isinstance(init_text, str) and init_text:
                    yield emit({"choices": [{"index": 0, "delta": {"content": init_text}}]})
            elif cb_type == "tool_use":
                tool_idx = next_tool_index
                next_tool_index += 1
                saw_tool_call = True
                call_id = str(cb.get("id") or f"toolu_{uuid4().hex[:12]}")
                name = str(cb.get("name") or "")
                init_input = cb.get("input") if isinstance(cb.get("input"), dict) else {}
                blocks[index] = {
                    "type": "tool_use",
                    "tool_index": tool_idx,
                    "id": call_id,
                    "name": name,
                    "init_input": init_input,
                    "saw_json": False,
                }
                yield emit({
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": tool_idx,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": ""},
                            }]
                        },
                    }]
                })
            continue

        if etype == "content_block_delta":
            index = int(obj.get("index") if obj.get("index") is not None else 0)
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            dtype = delta.get("type")
            slot = blocks.get(index)
            if dtype == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    yield emit({"choices": [{"index": 0, "delta": {"content": text}}]})
            elif dtype == "thinking_delta":
                thought = delta.get("thinking")
                if isinstance(thought, str) and thought:
                    if slot and slot.get("type") == "thinking":
                        slot["thinking"].append(thought)
                    yield emit({"choices": [{"index": 0, "delta": {"reasoning_content": thought}}]})
            elif dtype == "signature_delta":
                sig = delta.get("signature")
                if isinstance(sig, str) and sig and slot and slot.get("type") == "thinking":
                    slot["signature"].append(sig)
            elif dtype == "input_json_delta":
                partial = delta.get("partial_json")
                if isinstance(partial, str) and partial and slot and slot.get("type") == "tool_use":
                    slot["saw_json"] = True
                    yield emit({
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": slot["tool_index"],
                                    "function": {"arguments": partial},
                                }]
                            },
                        }]
                    })
            continue

        if etype == "content_block_stop":
            index = int(obj.get("index") if obj.get("index") is not None else 0)
            slot = blocks.get(index)
            if not slot:
                continue
            if slot.get("type") == "thinking":
                sig = "".join(slot["signature"])
                if sig:
                    thinking_blocks.append({
                        "type": "thinking",
                        "thinking": "".join(slot["thinking"]),
                        "signature": sig,
                    })
            elif slot.get("type") == "tool_use" and not slot.get("saw_json"):
                # Anthropic frequently omits input_json_delta for parameterless tools ({}).
                fallback_json = json.dumps(slot.get("init_input") or {}, ensure_ascii=False)
                slot["saw_json"] = True
                yield emit({
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": slot["tool_index"],
                                "function": {"arguments": fallback_json},
                            }]
                        },
                    }]
                })
            continue

        if etype == "message_delta":
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                stop_reason = str(delta["stop_reason"])
            if isinstance(obj.get("usage"), dict):
                usage_acc.update(obj["usage"])
            continue

        if etype == "message_stop":
            finish_reason = _anthropic_finish_reason(stop_reason, saw_tool_call) or ("tool_calls" if saw_tool_call else "stop")
            chunk: dict = {
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                "usage": _normalize_anthropic_usage(usage_acc),
            }
            if thinking_blocks and tag:
                chunk["_provider_state"] = {**tag, "blocks": thinking_blocks}
            yield emit(chunk)
            finished = True
            yield b"data: [DONE]\n"
            continue


def anthropic_option_rejection(payload: dict, error) -> str | None:
    """Detect HTTP 400 rejecting adaptive thinking, budget thinking, or cache_control."""
    if getattr(error, "kind", "") != "bad_request" or getattr(error, "status", None) not in (400, 422):
        return None
    msg = f"{error} {getattr(error, 'upstream_detail', '')}".lower()
    thinking = payload.get("thinking") if isinstance(payload.get("thinking"), dict) else {}
    if thinking.get("type") == "adaptive" or "output_config" in payload:
        if any(tok in msg for tok in ("adaptive", "output_config", "effort")):
            return "enabled"
    if "thinking" in payload and any(tok in msg for tok in ("thinking", "budget_tokens")):
        return "omit"
    if "cache_control" in msg:
        return "no_cache"
    return None


# ───────────────────── Shared Outbound Request Builders ─────────────────────


def build_wire_request(
    base_url: str,
    api_key: str,
    body: dict,
    *,
    protocol: str,
    service: dict | None = None,
    capabilities: dict | None = None,
    provider_states: dict | None = None,
    expected_tag: dict | None = None,
    options: dict | None = None,
) -> tuple[urllib.request.Request, dict]:
    """Construct the outbound HTTP request and wire payload for any supported protocol."""
    opts = options or {}
    clean_base = base_url.rstrip("/")
    headers = {"Content-Type": "application/json", **request_headers(clean_base, api_key, wire_api=protocol)}

    if protocol == OPENAI_RESPONSES:
        wire_payload = build_responses_body(
            body,
            service=service,
            provider_states=provider_states,
            expected_tag=expected_tag,
            disable_summary=bool(opts.get("disable_summary")),
            disable_include=bool(opts.get("disable_include")),
            disable_store=bool(opts.get("disable_store")),
            disable_reasoning=bool(opts.get("disable_reasoning")),
        )
        url = clean_base + "/responses"
    elif protocol == ANTHROPIC_MESSAGES:
        wire_payload = build_anthropic_body(
            body,
            capabilities=capabilities,
            provider_states=provider_states,
            expected_tag=expected_tag,
            thinking_fallback=opts.get("anthropic_thinking_fallback"),
            disable_cache_control=bool(opts.get("disable_cache_control")),
        )
        url = clean_base + "/messages"
    else:
        wire_payload = body
        url = clean_base + "/chat/completions"

    req = urllib.request.Request(
        url,
        data=json.dumps(wire_payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
    )
    return req, wire_payload


def build_test_chat_request(base_url: str, api_key: str, model: str, *, wire_api: str = "") -> tuple[urllib.request.Request, str]:
    """Build a minimal streaming probe request matching the endpoint's active protocol."""
    service = model_source(base_url) or {}
    protocol = protocol_for(base_url, explicit_protocol=wire_api, service=service)
    canonical = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply only OK."}],
        "stream": True,
    }
    if protocol == CHAT_COMPLETIONS:
        canonical["stream_options"] = {"include_usage": True}
        canonical[service.get("completion_limit_field", "max_tokens")] = 128
    else:
        canonical[service.get("completion_limit_field", "max_tokens")] = 128
    req, _ = build_wire_request(
        base_url,
        api_key,
        canonical,
        protocol=protocol,
        service=service,
        options={"disable_cache_control": True, "disable_include": True},
    )
    return req, protocol
