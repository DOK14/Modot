"""Shared context setup. The calling test owns its temporary directory and patches."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from loop.provider import Msg, OpenAICompatProvider


def fixture_input_tokens(body):
    """Declared tokenizer of the local fixture, not a production token estimate."""
    return (len(json.dumps(body, ensure_ascii=False)) + 1) // 2


def checkpoint_fixture(case):
    root = Path(case.enterContext(tempfile.TemporaryDirectory()))
    events = []
    session = SimpleNamespace(
        dir=root, run_id="a" * 32, request_context_limit=50000,
        emit=lambda act, **kw: events.append(dict(act=act, **kw)),
    )
    provider = OpenAICompatProvider(base_url="http://127.0.0.1:1/v1",
                                    api_key="not-in-archive", model="fixture")
    provider.max_tokens = 1024
    provider.count_input_tokens = fixture_input_tokens
    return SimpleNamespace(root=root, events=events, session=session, provider=provider)


def projection_fixture(case):
    fixture = checkpoint_fixture(case)
    fixture.session.executor_core = object()
    fixture.session.task_input = dict(id="task")
    case.enterContext(patch("loop.projects.scope", return_value=dict(resources=[])))
    return fixture


def group(ident, text, script="old_script_body", public="依据已读接口准备修改"):
    """Pair a check call with its failure receipt using the same action ID."""
    function = dict(name="run_project_check", arguments=json.dumps(dict(script=script)))
    call = dict(id=ident, type="function", function=function)
    receipt = dict(ok=False, text=text, error="actual business failure",
                   _harnessEvidence=dict(actionId=ident))
    return [Msg("assistant", public, tool_calls=[call]),
            Msg("tool", json.dumps(receipt), tool_call_id=ident)]
