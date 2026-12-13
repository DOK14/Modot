"""Let the main model choose its next request's effort during an existing tool call."""
from contextlib import contextmanager
from contextvars import ContextVar


_HINT = "modot_next_effort"
_requested = ContextVar("modot_executor_effort", default=None)


def request_effort(provider, owner):
    """Only an opted-in executor uses the hint. Endpoint defaults remain implicit."""
    if provider.reasoning_effort != "adaptive":
        return provider.reasoning_effort
    if not owner or owner[1] != "executor" or getattr(owner[0], "context_summary_active", False):
        return None
    value = _requested.get()
    if value in provider.adaptive_efforts:
        return value


class NextEffort:
    """One plan per run, never mutate the registered tools or shared connection."""

    def __init__(self, provider):
        primary = getattr(provider, "chain", [provider])[0]
        self.choices = getattr(primary, "adaptive_efforts", ())
        self.next = None
        self.projected = set()

    def schemas(self, tools):
        self.projected.clear()
        result = []
        hint = dict(type="string", enum=list(self.choices),
                    description="按收到结果后下一步的难度选思考档。简单回查用低档，复杂判断用高档。同批填相同值。")
        for tool in tools:
            params = tool.get("parameters") or {}
            props = params.get("properties") or {}
            if params.get("type") != "object" or _HINT in props or tool.get("strict"):
                result.append(tool)
                continue
            self.projected.add(tool["name"])
            # Ask explicitly on the wire. The host consumes the hint before
            # tool validation, so a missing hint never blocks the real call.
            result.append(dict(tool, parameters=dict(params, properties={**props, _HINT: hint},
                               required=[*(params.get("required") or ()), _HINT])))
        return result

    @contextmanager
    def request(self):
        token = _requested.set(self.next)
        try:
            yield
        finally:
            _requested.reset(token)

    def accept(self, reply):
        self.next = None
        for call in reply.tool_calls or ():
            args = call.get("args")
            if call.get("name") in self.projected and isinstance(args, dict):
                choice = args.pop(_HINT, None)
                if self.next is None and choice in self.choices:
                    self.next = choice
