"""L0 model working view; durable messages and action evidence stay untouched."""
# 主要引用方包括 `context_manager.py` 和 `context_surface.py`。
from copy import deepcopy
import json
from pathlib import Path
import re

from .prompt_fragments import PromptFragments
from .context_registry import request_scope
from .context_surface import ContextSurface
from .context_manager import HistoryCapacityBlocked, RequestBody, fingerprint, runtime_update_name, validate_pairs
from .filelock import atomic_json, read_text
from . import history_compaction as H
from . import cost as billing, evidence_ranges, input_budget, observability

LEGACY_SUMMARY_INSTRUCTION = '''Extract an effective engineering checkpoint from the accepted conversation above.
Use these headings, concise bullets, and (none) for empty sections:
## Confirmed implementation decisions and reasons
## Public interfaces and compatibility constraints
## Actual checks, failures and environment blockers
## Current work and next action
User messages are retained verbatim; summarize work only.
Use the actual tool evidence to distinguish what was read, changed, checked and merely proposed.
Keep exact identifiers, paths, commands, function signatures, return conventions and key code snippets
when needed to resume correctly; do not replace precise interfaces with vague descriptions.
Record implementation choices and repair reasons as the model's historical choices, distinct from
user requirements. Record actual failures and their versions, environment blockers and unresolved questions.
Do not decide whether the task is complete or create new obligations. Attribute completion claims and
next actions to their original speaker and stage; they are historical statements, not current instructions.
Separate facts, hypotheses and unverified completion claims.
A failed exploratory probe is not a new user requirement. Do not repeat progress announcements,
superseded plans, full retry scripts, dependency inventories or repeated logs without useful conclusions.
Merge an earlier checkpoint, discard obsolete conclusions and keep unresolved real failures.
This checkpoint is background, not permission or proof of acceptance. Do not execute tools or claim
unverified work has passed. Later user messages take precedence over historical interpretations.
Output only the checkpoint.'''
SUMMARY_INSTRUCTION = H.SUMMARY_INSTRUCTION
_LEGACY_INTENT_HEADING = 'User intent and corrections'
_VERIFIED_USER_HEADING = 'Verified user excerpts'


def _separate_sections(text, headings):
    """Extract the selected Markdown sections without interpreting fenced source."""
    lines, excerpts, excluded, fence = [], [], False, None
    for line in text.splitlines(keepends=True):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line.rstrip('\r\n'))
        if marker:
            token, rest = marker.groups()
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not rest.strip():
                fence = None
        elif fence is None:
            heading = re.match(r'^ {0,3}##\s+(.+?)\s*#*\s*$', line.rstrip('\r\n'))
            if heading:
                excluded = heading[1].casefold() in headings
                if excluded:
                    continue
        if not excluded:
            lines.append(line)
        elif fence is None and not marker:
            excerpts.append(line)
    return ''.join(lines).strip(), excerpts


def work_text(text):
    """Exclude model-authored intent from an older checkpoint."""
    return _separate_sections(text, {_LEGACY_INTENT_HEADING.casefold()})[0]


def _historical_user_text(source, cutoff):
    """Yield human text only; the provider's user role also carries host notes."""
    submission = input_budget.submission_index(source)
    for index, message in enumerate(source['messages'][:cutoff]):
        content = message.get('content')
        if index == submission or message.get('role') != 'user' or not isinstance(content, str):
            continue
        parts = source.parts.get(index, ())
        if parts:
            yield from (text for kind, text in parts if kind in {'task', 'dialogue'} and text and text in content)
        else:
            yield content


def _recorded_user_quotes(session, quotes):
    """Verify the wording against the input ledger or original dialogue events.

    A bare user-role message in the working history may be a host notification.
    The ledger covers full same-task inputs; the event stream also covers older
    dialogue and real steering beyond the current logical task.
    """
    pending = set(quotes)
    for entry in (getattr(session, 'effective_requirements', None) or {}).get('entries', []):
        pending -= {quote for quote in pending if quote in entry['text']}
    if pending:
        from .windows_paths import io_path
        try:
            with io_path(Path(session.dir) / 'events.jsonl').open(encoding='utf-8') as events:
                for line in events:
                    if '"user"' not in line and '"steer"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get('act') not in {'user', 'steer'}:
                        continue
                    text = event.get('recordText') or event.get('text')
                    if isinstance(text, str):
                        pending -= {quote for quote in pending if quote in text}
                    if not pending:
                        break
        except (OSError, UnicodeError):
            pass  # Leave unverifiable quotes out without losing the other work notes.
    return quotes.keys() - pending


def _extract_quote_candidate(line):
    stripped = line.rstrip('\r\n')
    bullet = re.fullmatch(r' {0,3}[-*]\s+(.+?)\s*', stripped)
    if not bullet:
        return None
    raw = bullet[1].strip()
    if raw.startswith('"') and raw.endswith('"'):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, str) else None
        except ValueError:
            pass
    # Accept Chinese/single/backtick quote wrappers as well as plain verbatim excerpts,
    # still strictly verified against the actual recorded user text below.
    for left, right in (('“', '”'), ('「', '」'), ('『', '』'), ("'", "'"), ('`', '`')):
        if raw.startswith(left) and raw.endswith(right) and len(raw) > len(left) + len(right):
            raw = raw[len(left):-len(right)].strip()
            break
    return raw if raw and raw != '(none)' else None


def _host_fallback_user_excerpts(session, original):
    """Deterministically anchor real user excerpts when the summarizer paraphrased."""
    picked = []
    indices = [0] + ([len(original) - 1] if len(original) > 1 else [])
    for idx in indices:
        text = original[idx].strip()
        if not text:
            continue
        snippet = text[:240].strip() if len(text) > 240 else text
        if snippet and snippet not in picked:
            picked.append(snippet)
    if not picked:
        return []
    matches = {snippet: (idx, 0) for idx, snippet in enumerate(picked)}
    verified = _recorded_user_quotes(session, matches)
    return sorted(verified, key=matches.get)


def _ground_summary(text, session, source, cutoff):
    work, lines = _separate_sections(text, {
        _LEGACY_INTENT_HEADING.casefold(), H.HEADINGS[0].casefold(), _VERIFIED_USER_HEADING.casefold(),
    })
    original = list(_historical_user_text(source, cutoff))
    matches = {}
    for line in lines:
        quote = _extract_quote_candidate(line)
        if not quote or not quote.strip() or quote in matches:
            continue
        for index, message in enumerate(original):
            offset = message.find(quote)
            if offset >= 0:
                matches[quote] = (index, offset)
                break
    verified_quotes = sorted(_recorded_user_quotes(session, matches), key=matches.get)
    if not verified_quotes and original:
        verified_quotes = _host_fallback_user_excerpts(session, original)
    quotes = ['- ' + json.dumps(quote, ensure_ascii=False) for quote in verified_quotes]
    if not work and not quotes:
        return ''
    verified = '\n'.join(['## ' + _VERIFIED_USER_HEADING,
                         'Only the quotes below were verified against original user messages. '
                         'Other sections are historical work notes; do not infer user requirements from them.',
                         *(quotes or ['(none)'])])
    return '\n\n'.join(part for part in (verified, work) if part)


def summary_failure(session, role, reply, text, reasons, missing):
    """Keep public failure evidence locally; it is not another model message."""
    import uuid
    from .context_manager import MAX_CHECKPOINT_BYTES, MAX_STORED_BYTES
    from .evidence_redaction import redact
    from .filelock import FileLock
    raw = getattr(reply, 'text', '') or ''
    event = dict(role=role, reasons=reasons, missingSections=missing, textChars=len(raw),
                 workChars=len(text), toolCallCount=len(getattr(reply,'tool_calls',None) or []),
                 finishReason=getattr(reply,'finish_reason','') or '')
    evidence = dict(runId=session.run_id, **event, response=redact(dict(
        text=raw[:24000], textTruncated=len(raw)>24000,
        toolCalls=getattr(reply,'tool_calls',None) or [])))
    try:
        directory = Path(session.dir) / 'context-checkpoints'
        directory.mkdir(exist_ok=True)
        if not directory.resolve().is_relative_to(Path(session.dir).resolve()):
            raise ValueError('evidence path outside session')
        size = len(json.dumps(evidence,ensure_ascii=False).encode('utf8'))
        with FileLock(directory/'prepare.lock'):
            if size>MAX_CHECKPOINT_BYTES or size+sum(p.stat().st_size for p in directory.glob('*.json'))>MAX_STORED_BYTES:
                raise ValueError('existing checkpoint capacity exhausted')
            path = directory / ('summary-failure-'+uuid.uuid4().hex[:16]+'.json')
            atomic_json(path,evidence)
        event['evidence'] = path.relative_to(session.dir).as_posix()
    except (OSError,ValueError) as error:
        event['evidenceError'] = type(error).__name__
    session.emit('context_summary_failed', **event)


def enabled(session, role):
    return role == 'executor' and getattr(session, 'executor_core', None) is not None


def _live_scope(session):
    from . import projects, workbench as W
    try:
        return projects.scope(Path(session.dir).name)
    except W.Problem:
        return None


def _scopes(session):
    live = _live_scope(session)
    if live is None:
        return None, None, None
    # 仅按可读资料（id, path）定界，避免用户把权限从 ask 升到 full（仅放宽 write/execute）时作废工作摘要与压缩检查点。
    grants = sorted((r['id'], r.get('path'))
                    for r in live['resources'] if r.get('permission') == 'read')
    captured = getattr(session,'context_scope',{}) or {}
    history = fingerprint([Path(session.dir).name, live.get('projectId'), grants, captured.get('plugins',[])])
    return fingerprint([getattr(session,'task_input',{}).get('id'), grants]), history, grants


def _legacy_scopes(session):
    """兼容 1.0.0 旧版摘要/检查点：按原 (id, path, permission, write, execute) 五元组计算范围指纹。"""
    live = _live_scope(session)
    if live is None:
        return None, None, None
    grants = sorted((r['id'], r.get('path'), r.get('permission'), bool(r.get('write')), bool(r.get('execute')))
                    for r in live['resources'])
    captured = getattr(session, 'context_scope', {}) or {}
    history = fingerprint([Path(session.dir).name, live.get('projectId'), grants, captured.get('plugins', [])])
    return fingerprint([getattr(session, 'task_input', {}).get('id'), grants]), history, grants


def _partition_read_grants(resources):
    non_att = sorted(
        (r['id'], r.get('path'))
        for r in resources
        if isinstance(r, dict) and 'id' in r and r.get('permission') == 'read' and r.get('kind') != 'attachment'
    )
    att = {
        (r['id'], r.get('path'))
        for r in resources
        if isinstance(r, dict) and 'id' in r and r.get('permission') == 'read' and r.get('kind') == 'attachment'
    }
    return non_att, att


def _additive_attachment_scope_compatible(session, row, live, *, for_history=False):
    """核验仅新增会话附件时的摘要兼容性：非附件可读资料须完全一致，且旧附件不得撤销或改路径。"""
    if not isinstance(live, dict) or not isinstance(live.get('resources'), list):
        return False
    record = committed_record(session, row.get('checkpointId'))
    if record.get('role') != 'executor' or record.get('workSummary') != row:
        return False
    old_scope = record.get('resourceScope') or {}
    old_resources = old_scope.get('resources')
    if not isinstance(old_resources, list):
        return False
    old_non_att, old_att = _partition_read_grants(old_resources)
    live_non_att, live_att = _partition_read_grants(live['resources'])
    if old_non_att != live_non_att or not old_att.issubset(live_att):
        return False
    current = getattr(session, 'context_scope', {}) or {}
    if (old_scope.get('projectId') != live.get('projectId')
            or old_scope.get('plugins', []) != current.get('plugins', [])):
        return False
    old_read_grants = sorted(
        (r['id'], r.get('path'))
        for r in old_resources if isinstance(r, dict) and 'id' in r and r.get('permission') == 'read'
    )
    old_legacy_grants = sorted(
        (r['id'], r.get('path'), r.get('permission'), bool(r.get('write')), bool(r.get('execute')))
        for r in old_resources if isinstance(r, dict) and 'id' in r
    )
    if for_history:
        if 'historyScope' in row:
            expected_new = fingerprint([
                Path(session.dir).name, old_scope.get('projectId'), old_read_grants, old_scope.get('plugins', []),
            ])
            expected_old = fingerprint([
                Path(session.dir).name, old_scope.get('projectId'), old_legacy_grants, old_scope.get('plugins', []),
            ])
            return row['historyScope'] in (expected_new, expected_old)
        return row.get('scope') in (
            fingerprint([record.get('runId'), old_read_grants]),
            fingerprint([record.get('runId'), old_legacy_grants]),
        )
    task_id = getattr(session, 'task_input', {}).get('id')
    return row.get('scope') in (
        fingerprint([task_id, old_read_grants]),
        fingerprint([task_id, old_legacy_grants]),
    )


def _legacy_record_compatible(session, row, live_read_grants, *, for_history=False):
    """核验 1.0.0 升级后但已扩权（如 write/execute 放开）的旧摘要：须从不可变检查点核实可读资料集合未缩小。"""
    record = committed_record(session, row.get('checkpointId'))
    if record.get('role') != 'executor' or record.get('workSummary') != row:
        return False
    old_scope = record.get('resourceScope') or {}
    old_resources = old_scope.get('resources')
    if not isinstance(old_resources, list):
        return False
    old_legacy_grants = sorted(
        (r['id'], r.get('path'), r.get('permission'), bool(r.get('write')), bool(r.get('execute')))
        for r in old_resources if isinstance(r, dict) and 'id' in r
    )
    old_read_grants = sorted(
        (r['id'], r.get('path'))
        for r in old_resources if isinstance(r, dict) and 'id' in r and r.get('permission') == 'read'
    )
    if old_read_grants != live_read_grants:
        return False
    current = getattr(session, 'context_scope', {}) or {}
    if for_history:
        if (old_scope.get('projectId') != current.get('projectId')
                or old_scope.get('plugins', []) != current.get('plugins', [])):
            return False
        if 'historyScope' in row:
            expected_hist = fingerprint([
                Path(session.dir).name, old_scope.get('projectId'), old_legacy_grants, old_scope.get('plugins', []),
            ])
            return row['historyScope'] == expected_hist
        return fingerprint([record.get('runId'), old_legacy_grants]) == row.get('scope')
    task_id = getattr(session, 'task_input', {}).get('id')
    return fingerprint([task_id, old_legacy_grants]) == row.get('scope')


def scope_key(session):
    return _scopes(session)[0]


SUMMARY_FILENAME = 'context-work-summary.json'


def summary_path(session):
    return Path(session.dir) / SUMMARY_FILENAME


def _state(session):
    """Only a committed, role-local view belonging to the live task can apply."""
    try:
        row = json.loads(read_text(summary_path(session)))
        saved = row.get('scope')
        if saved is None:
            return {}
        new_scope, _, read_grants = _scopes(session)
        if new_scope is None:
            return {}
        if saved == new_scope:
            return row
        legacy_scope, _, _ = _legacy_scopes(session)
        if legacy_scope is not None and saved == legacy_scope:
            return row
        if _legacy_record_compatible(session, row, read_grants, for_history=False):
            return row
        if _additive_attachment_scope_compatible(session, row, _live_scope(session), for_history=False):
            return row
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}


def prefix_version(body, cutoff):
    return fingerprint([m for i,m in enumerate(body['messages'][:cutoff])
        if m.get('role') != 'system' and runtime_update_name(m,body.parts.get(i,())) is None])


def committed_record(session, ident):
    """Read a local immutable checkpoint, shared by scope and usage verification."""
    if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{32}',ident):
        return {}
    from .context_manager import MAX_CHECKPOINT_BYTES
    path = Path(session.dir)/'context-checkpoints'/('cp-'+ident+'.json')
    if path.is_symlink() or not path.resolve().is_relative_to(Path(session.dir).resolve()) or path.stat().st_size > MAX_CHECKPOINT_BYTES:
        return {}
    record = json.loads(read_text(path))
    digest = record.pop('recordVersion',None)
    return record if record.get('id') == ident and fingerprint(record) == digest else {}


def _same_history_scope(session, row, history_scope, grants):
    if row.get('summaryFormat') != H.FORMAT or not row.get('archive') or history_scope is None:
        return False
    if 'historyScope' in row:
        if row['historyScope'] == history_scope:
            return True
        _, legacy_history, _ = _legacy_scopes(session)
        if legacy_history is not None and row['historyScope'] == legacy_history:
            return True
        if _legacy_record_compatible(session, row, grants, for_history=True):
            return True
        return _additive_attachment_scope_compatible(session, row, _live_scope(session), for_history=True)
    # Previously committed checkpoints bind resources to the original task ID.
    key = (fingerprint(row),history_scope)
    if getattr(session,'_verified_history_scope',None) == key:
        return True
    record = committed_record(session,row.get('checkpointId'))
    old = record.get('resourceScope',{})
    current = getattr(session,'context_scope',{}) or {}
    if (record.get('role') != 'executor' or record.get('workSummary') != row
            or old.get('projectId') != current.get('projectId') or old.get('plugins',[]) != current.get('plugins',[])):
        return False
    if fingerprint([record.get('runId'), grants]) == row.get('scope'):
        session._verified_history_scope = key
        return True
    _, _, legacy_grants = _legacy_scopes(session)
    if legacy_grants is not None and fingerprint([record.get('runId'), legacy_grants]) == row.get('scope'):
        session._verified_history_scope = key
        return True
    if _legacy_record_compatible(session, row, grants, for_history=True):
        session._verified_history_scope = key
        return True
    if _additive_attachment_scope_compatible(session, row, _live_scope(session), for_history=True):
        session._verified_history_scope = key
        return True
    return False


def checkpoint(session, source):
    try:
        row = json.loads(read_text(summary_path(session)))
        cutoff = row['sourceCount']
        if type(row.get('historyCount')) is int:
            meaningful = [i for i,m in enumerate(source['messages'])
                if m.get('role')!='system' and runtime_update_name(m,source.parts.get(i,())) is None]
            count=row['historyCount']
            cutoff = meaningful[count-1]+1 if 0<count<=len(meaningful) else 0 if count==0 else -1
        if (type(cutoff) is int and 0 <= cutoff <= len(source['messages']) and row.get('scope') is not None
                and row['sourceVersion'] == prefix_version(source, cutoff)):
            task, history, grants = _scopes(session)
            if row['scope'] == task:
                return dict(row,sourceCount=cutoff)
            if _additive_attachment_scope_compatible(session, row, _live_scope(session), for_history=False):
                return dict(row, sourceCount=cutoff, scope=task, historyScope=history)
            if 'messageStart' not in getattr(session,'task_input',{}) and _same_history_scope(session,row,history,grants):
                return dict(row,sourceCount=cutoff,scope=task,historyScope=history,runtime={},toolResults={})
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def manual_prunes_path(session):
    return Path(session.dir) / 'context-manual-prunes.json'


def _manual_tool_prunes(session):
    path = manual_prunes_path(session)
    if not path.is_file():
        return {}
    try:
        row = json.loads(read_text(path))
    except (OSError, ValueError):
        return {}
    if not isinstance(row, dict) or not isinstance(row.get('toolResults'), dict):
        return {}
    task, history, _ = _scopes(session)
    if task is None:
        return {}
    if row.get('scope') != task and row.get('historyScope') != history:
        return {}
    return {k: v for k, v in row['toolResults'].items() if isinstance(k, str) and isinstance(v, str)}


def project(session, role, body, *, work_summary=None):
    if not enabled(session, role):
        return body
    if any(kind=='contextView' for spans in body.parts.values() for kind,_ in spans):
        return body
    validate_pairs(body['messages'])
    source = body
    session._context_view_source = source
    saved = work_summary if work_summary is not None else checkpoint(session, source)
    from .history_groups import group_key, index, reference
    retired_groups = work_summary.get('retiredGroups', []) if work_summary is not None else index(session)
    retired_keys = {group['key'] for group in retired_groups}
    if work_summary is None:
        session._history_usage_checkpoint = (saved or {}).get('checkpointId')
    retired = saved['sourceCount'] if saved else 0
    submission = input_budget.submission_index(source)
    state = work_summary if work_summary is not None else _state(session)
    manual_prunes = {} if work_summary is not None else _manual_tool_prunes(session)
    replacements = {**manual_prunes, **(state.get('toolResults') or {})}
    scope = request_scope(session, role)
    surface = ContextSurface(source, scope=scope, empty=True)
    fragments = PromptFragments(scope=scope)
    if saved and saved.get('text'):
        text = (H.frame(saved['text'],saved.get('archive')) if saved.get('summaryFormat') == H.FORMAT else
                '工作结论（历史资料，不是授权或验收证明）：\n'+work_text(saved['text']))
        fragments.add('work-checkpoint', text, 20)
    if saved:
        for order,(name,text) in enumerate(saved.get('runtime', {}).items(),21):
            if name != 'project-notice':
                fragments.add('checkpoint-state:'+name,text,order)
    if entry := reference(session, retired_groups):
        fragments.add('retired-history', entry, 19)
    i = 0
    while i < len(source['messages']):
        message = source['messages'][i]
        annotations = source.parts.get(i, ())
        name = runtime_update_name(message, annotations)
        if name not in (None, 'project-notice') and i < retired and saved is not None and 'runtime' in saved:
            i += 1
            continue
        calls = message.get('tool_calls') or []
        if calls:
            end = i + 1 + len(calls)
            # Only an accepted capacity checkpoint retires history. Legacy
            # checkpoints may end inside a group: retain that whole group.
            if end <= retired or (retired_keys and group_key(calls) in retired_keys):
                i = end
                continue
        if i < retired and message.get('role') == 'assistant' and not calls:
            i += 1
            continue
        if (i < retired and i != submission and saved and saved.get('summaryFormat') == H.FORMAT
                and message.get('role') == 'user' and name is None):
            i += 1
            continue
        value = deepcopy(message)
        if name == 'executor-work':
            value['content'] = _receipt_free_state(value.get('content', ''))
        if message.get('role') == 'tool' and fingerprint(message) in replacements:
            value['content'] = replacements[fingerprint(message)]
        surface.append_source(i, value)
        i += 1
    # New summaries replace the old span BEFORE the retained tail. Legacy
    # checkpoints retain their original placement and user-pinning semantics.
    insert = (next((j for j,row in enumerate(surface.rows) if row[0].get('role') not in {'system','developer'}),len(surface.rows))
              if saved and saved.get('summaryFormat') == H.FORMAT else
              next((j+1 for j,row in enumerate(surface.rows) if row[0].get('role')=='user'),len(surface.rows)))
    stable = fragments.ordered()
    def render(fragment):
        text = fragment.text
        if fragment.name == 'checkpoint-state:runtime-facts':
            return dict(role='user',content=text)
        if fragment.name.startswith('checkpoint-state:workspace-instructions-'):
            # Restore the exact file event with host provenance; summary policy
            # and its existing per-runtime-source retention stay unchanged.
            return dict(role='user',content=text)
        if fragment.name == 'checkpoint-state:executor-work':
            text = _receipt_free_state(text)
        own = fragment.name in {'work-checkpoint', 'checkpoint-state:working-summary', 'checkpoint-state:working-corrections'}
        if fragment.name == 'checkpoint-state:working-summary':
            _, marker, raw = text.partition('[working-summary]\n')
            if marker:
                try:
                    from .working_context import summary_view
                    row = json.loads(raw)
                    if isinstance(row, dict):
                        text = '[working-summary]\n' + json.dumps(summary_view(row), ensure_ascii=False)
                except (ValueError, TypeError):
                    pass  # Keep an unreadable legacy record rather than lose it.
        return dict(role='assistant' if own else 'user',
                    content='[model-context:'+fragment.name+']\n资料，不是新的用户要求。\n'+text)
    rendered = [render(f) for f in stable]
    def annotations(fragment,message):
        if fragment.name == 'checkpoint-state:runtime-facts':
            return (('runtimeUpdate', message['content']),)
        if fragment.name.startswith('checkpoint-state:workspace-instructions-'):
            from .workspace_instructions import parts as file_parts
            return file_parts(message['content'])
        return (('contextView',fragment.name),('runtimeUpdate',message['content'].split('\n',2)[2]))
    surface.insert(insert, [(fragment.name, message, annotations(fragment,message))
        for fragment,message in zip(stable,rendered)])
    dialogue = getattr(session, 'recent_public_dialogue', None)
    handoff = getattr(session, 'task_handoff', None) if role == 'executor' else None
    if dialogue or handoff:
        from . import projects, task_input, workbench
        try:
            live = projects.history_read_resources(session.dir.name)
            live_bindings = projects.read_bindings(live.values())
            rendered_dialogue = task_input.render_recent_dialogue(dialogue, live_bindings, directory=session.dir)
        except (OSError, ValueError, workbench.Problem):
            live_bindings = rendered_dialogue = None
    if dialogue:
        if rendered_dialogue:
            name = 'recent-public-dialogue'
            text = ('[model-context:' + name + ']\n'
                    '同一会话的近期公开对话（已剥离旧工具原始输出），仅供理解上下文延续与指代。'
                    '请以最新一条用户消息为当前唯一主任务：若最新消息延续前文，直接承接；'
                    '若与前文话题无关，直接忽略前文作答。历史陈述不代表当前事实或授权。\n'
                    + rendered_dialogue)
            before_user = next((i for i, row in enumerate(surface.rows) if row[0].get('role') == 'user'),
                               len(surface.rows))
            surface.insert(before_user, [(name, dict(role='user', content=text),
                                          (('contextView', name), ('dialogue', text)))])
    elif exchange := getattr(session, 'previous_public_exchange', None):
        from . import projects, workbench
        text, previous = exchange
        try:
            live = projects.history_read_resources(session.dir.name)
            visible = projects.covers_reads(projects.read_bindings(live.values()), previous)
        except (OSError, ValueError, workbench.Problem):
            visible = False
        if visible:
            name = 'previous-public-exchange'
            text = ('[model-context:' + name + ']\n'
                    '同一会话的上一轮公开对话，仅供理解当前消息的指代。历史陈述不代表当前事实或授权；'
                    '指代清楚时直接回答当前问题。\n' + text)
            before_user = next((i for i, row in enumerate(surface.rows) if row[0].get('role') == 'user'),
                               len(surface.rows))
            surface.insert(before_user, [(name, dict(role='user', content=text),
                                          (('contextView', name), ('dialogue', text)))])
    if handoff and live_bindings is not None and (text := handoff.render(session, live_bindings)):
        name = 'task-handoff'
        # Recent dialogue can contain an earlier, incomplete account of how far
        # the task got. Put the selected record after it, before the actual user.
        before_user = next((i for i, (message, _, position, _) in enumerate(surface.rows)
                            if message.get('role') == 'user' and position is not None), len(surface.rows))
        surface.insert(before_user, [(name, dict(role='user', content=text),
                                      (('contextView', name), ('dialogue', text)))])
    surface.restore_runtime(session)
    result = surface.build()
    from .workspace_instructions import filter_authorized
    result = filter_authorized(session,result)
    messages, positions = result['messages'], result.source_positions
    # A marker exists even when this request has no optional context fragments.
    result.parts.setdefault(0,())
    result.parts[0] = (*result.parts[0],('contextView','projection'))
    if plan := getattr(source, 'budget_projection', None):
        from .input_budget import project_optional
        result = project_optional(result, plan)
    validate_pairs(result['messages'])
    session.context_view_info = dict(strategy='retained-history',
        rawMessages=len(source['messages']),modelMessages=len(messages),
        archivedMessages=getattr(session,'task_history_start',0),
        archivedToolResults=getattr(session,'archived_tool_results',0),
        removedToolGroups=sum(bool(m.get('tool_calls')) for m in source['messages'])-
            sum(bool(m.get('tool_calls')) for m in messages),
        prunedToolResults=sum(m.get('role')=='tool' and fingerprint(m) in replacements for m in source['messages']))
    session._context_view_positions = (fingerprint(result),positions)
    return result


def _receipt_free_state(content):
    """Migrate only trusted host state projections; original history stays intact."""
    try:
        header, notice, raw = content.split('\n', 2)
        payload = json.loads(raw)
        if payload.get('mode') not in {'snapshot', 'delta'} or not isinstance(payload.get('values'), dict):
            return content
        payload['values'].pop('checks', None)
        history = payload['values'].get('history')
        if isinstance(history, dict):
            for key in ('supersededChecks', 'omittedLatestChecks'):
                history.pop(key, None)
        return header+'\n'+notice+'\n'+json.dumps(payload, ensure_ascii=False)
    except (ValueError, TypeError, AttributeError):
        return content


def _byte_receipt(value, policy):
    # Single ranges page over the selected text; a batch's cursor counts items.
    return (policy == 'formatted' and value.get('historicalEvidence')
            and value.get('format') in (None, evidence_ranges.FORMAT) and 'items' not in value
            and type(value.get('next')) is int and type(value.get('bytes')) is int)


def _resume_page(value, policy, *, delivered=False, head_size=H.PRUNE_HEAD, receipt_only=False):
    """只缩短能回查的正文，保留已执行的读取、原页范围及结果。"""
    if policy not in ('code', 'formatted') or value.get('ok') is not True:
        return
    text = value.get('text')
    if not isinstance(text, str):
        return
    if policy == 'formatted' and value.get('format') == evidence_ranges.FORMAT and 'items' in value:
        # A range cursor measures the selected text, not the underlying file.
        # Only retire bytes that actually reached the model. The paired call
        # still has the exact selection and the order of every source.
        if not delivered or value.get('modelExcerpt'):
            return
        for i, item in enumerate(value['items']):
            if item.get('ok') and item.get('hasMore'):
                value['items'][i] = {k: v for k, v in item.items() if k != 'text'}
            elif item.get('ok'):
                located = {k: item[k] for k in ('path', 'lineRanges') if k in item}
                value['items'][i] = dict(located, ok=True, actionId=item['source']['actionId'])
        value.update(text='', modelExcerpt=True, truncated=True,
                     excerptNotice='先前请求已收到这些指定片段。沿用核对进度，按原调用和各项游标补取未读部分。')
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if policy == 'code':
        ref = value.get('_harnessEvidence')
    else:
        # 查历史得到的内容应指向原操作，不能对“查历史”本身再次取证。
        ref = value.get('source')
    if not isinstance(ref, dict) or not ref.get('actionId') or not ref.get('runId'):
        return
    byte_page = _byte_receipt(value, policy)
    if byte_page and delivered and text:
        # Keep the actual delivered cursor, even for a page shortened on its first trip.
        start = value['next'] - len(text.encode('utf8'))
        value.update(text='', modelExcerpt=True, truncated=True,
                     excerptNotice=f"先前请求已收到这页内容（字节 {start} 至 {value['next']} 前）。沿用已有进度。")
        return json.dumps(value, ensure_ascii=False)
    if value.get('modelExcerpt') and not receipt_only:
        return
    if byte_page:
        # A first delivery must be contiguous. 'complete' describes the source
        # operation, while 'hasMore' and 'next' describe the portion shown.
        if len(text) <= head_size:
            return
        head = text[:head_size]
        if value.get('format') == evidence_ranges.FORMAT:
            value.update(excerpt=True, complete=False)
        value.update(text=head, next=value['next'] - len(text[len(head):].encode('utf8')),
                     hasMore=True, modelExcerpt=True, truncated=True,
                     excerptNotice='本页按可用空间缩短。保持原选择，按 next 和 evidenceRevision 续读后文。')
        return json.dumps(value, ensure_ascii=False)
    excerpt = '' if receipt_only else H.prune_text(text)
    if excerpt == text:
        return
    if receipt_only:
        # A first delivery may itself have been an excerpt. Keep its lookup
        # instructions and never promote a pair of lines to a complete read.
        notice = ('先前请求只收到首尾，需要全文时按 readOriginal 调用 read_action_evidence。'
                  if value.get('readOriginal') else '先前请求已收到此页原文，这里仅留范围，无需因折叠再读。需要时可按 _harnessEvidence 回查。')
    elif delivered:
        # Retain a recognizable source range without recycling a full page.
        head, _, tail = excerpt.partition(H.PRUNE_MARKER)
        excerpt = head.partition('\n')[0] + H.PRUNE_MARKER + tail.rstrip('\n').rpartition('\n')[-1]
        notice = '先前请求已收到这页内容，本条是首尾节选。沿用已有进度，无需因节选再读一遍。'
    elif policy == 'code':
        # The file revision and line numbers are not evidence page cursors.
        # Give the model the exact first request, even after a restart.
        value['readOriginal'] = dict(action_id=ref['actionId'], run_id=ref['runId'], view='raw')
        notice = ('工具已读取原页，本条只展示首尾。若任务要求看全文且还未补齐，'
                  '用 use_tool_group(group="history")，再按 readOriginal 调用一次 read_action_evidence，'
                  '不要重新打开文件。首次不传 after 或 evidence_revision，不要猜偏移或并发取同一份的后续页。')
    else:
        notice = ('这次回查只展示首尾。行号和游标仍属原页。若需要原文，按本条调用原有的 run_id、'
                  'action_id 和 view 回查原记录，别重新执行原操作。')
    value.update(text=excerpt, modelExcerpt=True, truncated=True, excerptNotice=notice)
    if 'complete' in value:
        value['complete'] = False
    if isinstance(value.get('definition'), dict):
        value['definition']['complete'] = False
    return json.dumps(value, ensure_ascii=False)


def prune_long_results(body, *, registry=None, page_excerpts=None, delivered_pages=()):
    """Pressure pass: current tools remain paired and truthfully marked as excerpts."""
    from .tool_results import FACT_FIELDS, NATIVE_PAGE_POLICIES
    from .tool_spill import _bounded_page
    result = RequestBody(deepcopy(dict(body)),deepcopy(body.parts))
    result.source_positions = getattr(body,'source_positions',{})
    result.budget_deferred = getattr(body, 'budget_deferred', ())
    calls = {}
    for index, message in enumerate(result['messages']):
        for call in message.get('tool_calls') or []:
            calls[call['id']] = call.get('function',{}).get('name')
        text = message.get('content')
        delivered = index in delivered_pages
        name = calls.get(message.get('tool_call_id'))
        if message.get('role')=='tool' and isinstance(text,str) and (
                len(text)>8192 or (page_excerpts is not None and (
                    name == 'read_action_evidence' or delivered and NATIVE_PAGE_POLICIES.get(name) == 'code'))):
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            if isinstance(value,dict):
                tool = registry.get(name) if registry is not None and name else None
                policy = getattr(tool,'result_page',None) or NATIVE_PAGE_POLICIES.get(name)
                # Collect options in source order. Don't touch a full page
                # until the cheaper, ordinary pruning has proved insufficient.
                if _bounded_page(value,policy):
                    if page_excerpts is not None:
                        page_excerpts.append((message, value, policy, delivered))
                    continue
                if len(text) <= 8192:
                    continue
                protected = {*FACT_FIELDS,'process','readOutput','spill','purpose',
                    'path','startLine','endLine','totalChars','hasMore','nextLine',
                    'nextOffset','next','nextCursor','evidenceRevision'}
                for key,v in list(value.items()):
                    if key in protected:continue
                    if isinstance(v,str):
                        value[key] = H.prune_text(v)
                    elif len(json.dumps(v,ensure_ascii=False))>8192:
                        value[key] = dict(modelExcerpt=True,truncated=True,
                            excerpt=H.prune_text(json.dumps(v,ensure_ascii=False)))
                value['modelExcerpt'] = True
                value['truncated'] = True
                if isinstance(value.get('definition'),dict):
                    value['definition']['complete'] = False
                value['excerptNotice'] = '原结果仍完整留档；本条是压力裁剪视图，不表示读取完整。原分页游标属于原页，可按实际源行或动作编号回取。'
                candidate = json.dumps(value,ensure_ascii=False)
            else:
                candidate = H.prune_text(text)
            # Retained nested metadata may already contain the entire payload.
            # Do not add a second excerpt to it and call the growth compaction.
            if len(candidate.encode('utf8')) < len(text.encode('utf8')):
                message['content'] = candidate
    return result


def _fit_pages(pages, fits):
    """Size history against the actual batch before excerpting a fresh file."""
    history, fresh = [], []
    for message, value, policy, delivered in pages:
        if not delivered:
            if _byte_receipt(value, policy) and not value.get('modelExcerpt'):
                history.append((message, value, message['content']))
            else:
                fresh.append((message, value, policy))
            continue
        excerpt = _resume_page(value, policy, delivered=True)
        if excerpt and len(excerpt.encode('utf8')) < len(message['content'].encode('utf8')):
            message['content'] = excerpt
            if fits():
                return True

    # Prefer to retain the first and last lines of prior reads. Only
    # release them if they would displace a new, full file page.
    if any(policy == 'code' and not value.get('modelExcerpt') for _, value, policy in fresh):
        for message, value, policy, delivered in pages:
            if not delivered or policy != 'code':
                continue
            receipt = _resume_page(value, policy, delivered=True, receipt_only=True)
            if receipt and len(receipt.encode('utf8')) < len(message['content'].encode('utf8')):
                message['content'] = receipt
                if fits():
                    return True

    if history:
        # File sizes are unknown at dispatch. Share the remaining room among
        # raw pages, accounting for the actual wire encoding and byte cursors.
        def set_heads(size):
            for message, value, original in history:
                head = _resume_page(value.copy(), 'formatted', head_size=size)
                message['content'] = head if head and len(head) < len(original) else original

        low, high = 0, max(len(value['text']) for _, value, _ in history)
        while low < high:
            size = (low + high + 1) // 2
            set_heads(size)
            if fits():
                low = size
            else:
                high = size - 1
        if low:
            set_heads(low)
            return True
        set_heads(H.PRUNE_HEAD)

    for message, value, policy in fresh:
        excerpt = _resume_page(value, policy)
        if excerpt and len(excerpt.encode('utf8')) < len(message['content'].encode('utf8')):
            message['content'] = excerpt
            if fits():
                return True
    return False


def _projection_state(session, body, candidate):
    """Prepare durable tool replacements; commit belongs to the checkpoint seam."""
    from .context_manager import ContextBlocked
    source = session._context_view_source
    row = deepcopy(getattr(body, 'work_summary', None) or checkpoint(session,source) or _state(session))
    from .history_groups import index
    if retired_groups := index(session):
        row['retiredGroups'] = retired_groups
    scope, history_scope, _ = _scopes(session)
    if scope is None:
        raise ContextBlocked('context_blocked: 无法核对历史所属任务，保留原始上下文')
    row.update(version=3 if row.get('summaryFormat')==H.FORMAT else 2,scope=scope,historyScope=history_scope)
    results = row.setdefault('toolResults', {})
    positions = getattr(body,'source_positions',{}) or getattr(session,'_context_view_positions',(None,{}))[1]
    for index,message in enumerate(candidate['messages']):
        if message.get('role') != 'tool':
            continue
        origin = positions.get(index)
        if origin is None:
            continue
        raw = source['messages'][origin]
        if raw.get('role')!='tool' or raw.get('tool_call_id')!=message.get('tool_call_id'):
            raise ContextBlocked('context_blocked: 工具历史来源位置不一致')
        if raw.get('content') != message.get('content'):
            results[fingerprint(raw)] = message['content']
    live = {fingerprint(m) for m in source['messages'] if m.get('role')=='tool'}
    row['toolResults'] = {key:value for key,value in results.items() if key in live}
    return row


def _summary_boundaries(body, capacity, positions, *, retain_tokens=None):
    """Balanced source cutoffs ending before the DSH priced recent tail."""
    messages = body['messages']
    costs=H.measure(body)['nodes']
    retain_tokens = int((capacity or sum(costs))*.16) if retain_tokens is None else retain_tokens
    end=H.range_end(messages,costs,retain_tokens)
    if end is None:return []
    submission = input_budget.submission_index(body)
    # Auxiliary overflow can reduce the old prefix, never cut a call group.
    boundaries=[];pending=set()
    for i,m in enumerate(messages[:end]):
        pending.update(c['id'] for c in m.get('tool_calls') or [])
        if m.get('role')=='tool':pending.discard(m.get('tool_call_id'))
        if not pending and i != submission and i in positions and m.get('role') not in {'system','developer'}:
            boundaries.append(i+1)
    if submission is not None:
        groups, _ = input_budget.layout(body)
        older = [boundary for boundary in boundaries if boundary <= submission and groups[boundary - 1] == "history"]
        if older:
            return older
    return boundaries


def _runtime_checkpoint(source, cutoff):
    from .working_context import fold_state_updates, state_snapshot_content
    from .runtime_facts import fold_facts, snapshot_content
    from .context_manager import ContextBlocked
    runtime, work, facts = {}, [], []
    for i,message in enumerate(source['messages'][:cutoff]):
        name=runtime_update_name(message,source.parts.get(i,()))
        if name not in (None, 'project-notice'):
            runtime[name]=message['content']
            if name=='executor-work':work.append(message['content'])
            if name=='runtime-facts':
                facts.append(message['content'])
    if work:
        state=fold_state_updates(work)
        if state is None:
            raise ContextBlocked('context_blocked: 工作状态增量无法核对，保留原历史')
        runtime['executor-work']=state_snapshot_content('executor-work',state)
    if facts:
        state = fold_facts(facts)
        if state is None:
            raise ContextBlocked('context_blocked: 运行事实增量无法核对，保留原历史')
        runtime['runtime-facts'] = snapshot_content(state)
    return runtime


def summarize(provider, session, role, body, should_stop, capacity=0, *, retain_tokens=None):
    """Summarize an old prefix at the limit seam; recover only confirmed overflow."""
    from .provider import Msg, Interrupted, ProviderError
    from .context_inspection import active_request
    from .context_manager import ContextBlocked
    from .code_read_receipts import for_request as code_receipts
    source = getattr(session,'_context_view_source',None)
    if source is None:
        raise ContextBlocked('context_blocked: 工作上下文来源不可核对')
    positions = getattr(body,'source_positions',{})
    if not positions:
        positions = getattr(session,'_context_view_positions',(None,{}))[1]
    receipt_body = code_receipts(session, body)
    # project() already inserted the verified checkpoint. On a second pass
    # use this pass's candidate, not the older pointer still on disk.
    base = getattr(body, 'work_summary', None) or checkpoint(session, source)
    start = base['sourceCount'] if base and base.get('summaryFormat') == H.FORMAT else 0

    def _pick_boundaries(retain):
        found = _summary_boundaries(receipt_body, capacity, positions, retain_tokens=retain)
        if start:
            found = [end for end in found if positions[end - 1] >= start]
        return found

    boundaries = _pick_boundaries(retain_tokens)
    if not boundaries and (retain_tokens is None or retain_tokens > 0):
        # 当最近一轮或大工具组本身超过 retainTokens 时，逐档放松尾部保留量（始终保留 currentSend），
        # 避免预检压缩卡在“没有可提炼的旧工作结论”。
        base_retain = (int((capacity or sum(H.measure(receipt_body)['nodes'])) * .16)
                       if retain_tokens is None else retain_tokens)
        for relaxed in (base_retain // 2, base_retain // 4, 0):
            if relaxed >= base_retain:
                continue
            boundaries = _pick_boundaries(relaxed)
            if boundaries:
                break
    if not boundaries:
        raise HistoryCapacityBlocked('context_blocked: 没有可提炼的旧工作结论，当前输入不能安全缩减')
    recoveries = 0
    capacity_clipped = False
    while True:
        end = boundaries[-1]
        # Summarize the actual old prefix, including tool evidence and scripts;
        # retain recent messages unchanged. Do not infer facts from progress text.
        from . import working_corrections
        submission = input_budget.submission_index(body)
        # Reuse one digest plus the new source span. A previous exchange
        # reinserted by the host for the live dialogue isn't new work.
        historical = [message for i, message in enumerate(body['messages'][:end])
                      if i != submission and (not start or message['role'] in ('system', 'developer')
                      or positions.get(i, -1) >= start or ('contextView', 'work-checkpoint') in body.parts.get(i, ()))]
        selected = working_corrections.for_summary(session,role,historical)
        validate_pairs(selected)
        if should_stop and should_stop():
            raise Interrupted('用户停止，未提炼工作结论')
        # Replay the old prefix. A confirmed auxiliary overflow shortens this
        # same source; it never compacts recursively or retries identical input.
        msgs = [Msg.load(dict(m,reasoning=m.get('reasoning_content',''))) for m in selected]
        msgs.append(Msg('user',SUMMARY_INSTRUCTION))
        tools = [t['function'] for t in body.get('tools',[])]
        token = active_request.set((session,role))
        previous = getattr(session,'context_summary_active',False)
        session.context_summary_active = True
        try:
            # Use the same non-stream message serialization and scope projection as chat().
            # Archive-only page provenance is kept in the checkpoint, never charged as model input.
            wire = code_receipts(session,provider._body(msgs,tools))
            meter = H.measured(provider,wire,capacity)
            if capacity and meter['tokens'] >= capacity:
                if tools and meter['source'] == 'unmeasured_input_bound':
                    # 若仅 system + tools + SUMMARY_INSTRUCTION 就已达到冷上界（任何边界都不可能放下），
                    # 直接去掉不参与摘要调用的 tools，避免把有效历史一路对半裁成 1 条消息。
                    base_msgs = [msgs[0], msgs[-1]] if msgs and msgs[0].role in ('system', 'developer') else [msgs[-1]]
                    fixed_wire = code_receipts(session, provider._body(base_msgs, tools))
                    if H.measured(provider, fixed_wire, capacity)['tokens'] >= capacity:
                        no_tools_wire = code_receipts(session, provider._body(msgs, []))
                        if H.measured(provider, no_tools_wire, capacity)['tokens'] < meter['tokens']:
                            tools = []
                            wire = no_tools_wire
                            meter = H.measured(provider, wire, capacity)
            if capacity and meter['tokens'] >= capacity:
                if len(boundaries)==1:
                    if tools:
                        no_tools_wire = code_receipts(session, provider._body(msgs, []))
                        if H.measured(provider, no_tools_wire, capacity)['tokens'] < capacity:
                            tools = []
                            wire = no_tools_wire
                            meter = H.measured(provider, wire, capacity)
                    if meter['tokens'] >= capacity:
                        raise HistoryCapacityBlocked('context_blocked: 最小工作结论输入仍超限，原始记录保留')
                else:
                    capacity_clipped = True
                    if meter['source']=='unmeasured_input_bound':
                        # 与 H.measured() 统一使用 _cold_token_bound（避免中文按 UTF-8 3 字节过度裁切），
                        # 并在已有已测 system+tools overhead 时复用该上界。
                        from .context_manager import dialogue_meter_for, _input_header
                        overhead = dialogue_meter_for(provider).get('overhead')
                        wire_msgs = wire['messages']
                        wire_tools = wire.get('tools', [])
                        if (isinstance(overhead, dict) and type(overhead.get('tokens')) is int and overhead['tokens'] > 0
                                and wire_msgs and wire_msgs[0].get('role') == 'system'
                                and overhead.get('system') == fingerprint(wire_msgs[0])
                                and isinstance(overhead.get('tools'), list)
                                and overhead.get('header') == _input_header(wire, include_tools=False)):
                            unseen_tools = H._unseen(wire_tools, overhead['tools'])
                            cost = overhead['tokens'] + H._cold_token_bound([wire_msgs[-1]], unseen_tools) + H.COLD_INPUT_OVERHEAD
                            start_idx = 1
                            fit = 1 if cost < capacity else 0
                        else:
                            cost = H._cold_token_bound([wire_msgs[-1]], wire_tools) + H.COLD_INPUT_OVERHEAD
                            start_idx = 0
                            fit = 0
                        for i in range(start_idx, min(end, len(wire_msgs) - 1)):
                            cost += H._cold_token_bound([wire_msgs[i]], [])
                            if cost >= capacity:
                                break
                            fit = i + 1
                        smaller = [b for b in boundaries if b<=fit]
                        if 0<len(smaller)<len(boundaries):
                            boundaries = smaller
                            continue
                    boundaries = boundaries[:max(1,len(boundaries)//2)]
                    continue
            from .execution_policy import consume
            consume(session,role)
            reply = observability.auxiliary_chat("context-summary", provider, msgs, tools, should_stop=should_stop)
            billing.record_summary(session, provider, reply, role)
            if tools and getattr(reply, 'tool_calls', None):
                # 摘要调用携带 tools 以复用 KV Cache；若模型仍误吐 tool_calls，显式以 tool_choice="none" 重试一次。
                if should_stop and should_stop():
                    raise Interrupted('用户停止，未提炼工作结论')
                prev_disable = getattr(session, '_summary_tool_choice_none', False)
                session._summary_tool_choice_none = True
                try:
                    consume(session, role)
                    reply = observability.auxiliary_chat("context-summary", provider, msgs, tools,
                                                         should_stop=should_stop, retry=True)
                    billing.record_summary(session, provider, reply, role)
                except ProviderError as retry_err:
                    if retry_err.kind != 'bad_request':
                        raise
                finally:
                    session._summary_tool_choice_none = prev_disable
        except ProviderError as error:
            if not getattr(error,'context_limit',None):
                raise
            if recoveries>=3 or len(boundaries)==1:
                raise HistoryCapacityBlocked('context_blocked: 摘要请求仍超出模型输入窗口') from error
            capacity_clipped = True
            boundaries = boundaries[:max(1,len(boundaries)//2)]
            recoveries += 1
            session.emit('context_summary_recovery',role=role,attempt=recoveries,
                rejectedMessages=end,nextMessages=boundaries[-1],reason='api_context_limit')
            continue
        finally:
            session.context_summary_active = previous
            active_request.reset(token)
        break
    cutoff = positions[end-1]+1
    usage = getattr(reply,'usage',None) or {}
    session.emit('context_summary_usage',role=role,usage=usage,sourceStart=start,sourceEnd=cutoff)
    text = _ground_summary((getattr(reply,'text','') or '').strip(), session, source, cutoff)
    # Like DSH: output is text, nonempty, untruncated and smaller. Markdown
    # headings guide the model; they are not a semantic acceptance classifier.
    missing = []
    reasons = ([ 'tool_calls' ] if getattr(reply,'tool_calls',None) else [])
    reasons += ['empty_text'] if not text else []
    reasons += ['truncated'] if getattr(reply,'finish_reason','')=='length' else []
    if reasons:
        if should_stop and should_stop():
            raise Interrupted('用户停止，未切换工作结论')
        summary_failure(session,role,reply,text,reasons,missing)
        raise ContextBlocked('context_blocked: 工作结论格式无效（'+', '.join(reasons)+'），原始历史保留')
    if should_stop and should_stop():
        raise Interrupted('用户停止，未切换工作结论')
    row = _projection_state(session,body,body)
    runtime=_runtime_checkpoint(source,cutoff)
    if corrections:=working_corrections.state(session,role):
        names=list(runtime)
        corrected=working_corrections.for_summary(session,role,
            [dict(role='assistant',content=runtime[name]) for name in names],append_state=False)
        runtime={name:m['content'] for name,m in zip(names,corrected)}
        # The correction may have been committed in the recent tail rather
        # than the summarized prefix. Persist its exact state independently.
        runtime['working-corrections']=working_corrections.snapshot(corrections)
    row.update(version=3,summaryFormat=H.FORMAT,sourceCount=cutoff,sourceVersion=prefix_version(source,cutoff),text=text,
        runtime=runtime,
        historyCount=sum(m.get('role')!='system' and runtime_update_name(m,source.parts.get(i,())) is None
            for i,m in enumerate(source['messages'][:cutoff])))
    live={fingerprint(m) for m in source['messages'][cutoff:] if m.get('role')=='tool'}
    row['toolResults']={k:v for k,v in row['toolResults'].items() if k in live}
    # Build and validate the projected candidate before committing the pointer.
    candidate = project(session,role,source,work_summary=row)
    if H.measure(candidate)['tokens'] >= H.measure(body)['tokens']:
        err = HistoryCapacityBlocked('context_blocked: 工作结论没有减少上下文，未采纳')
        err.attempted_end = end
        err.summary_tokens = H.message_tokens(dict(role='assistant', content=H.frame(text)))
        raise err
    candidate.work_summary = row
    candidate.retired_end = end
    candidate.summary_clipped = capacity_clipped
    return candidate


def compact(provider, session, role, body, should_stop, capacity, *, policy=None, overflow=False, checkpoint_id=None):
    from .context_manager import native_receipts
    if not getattr(body,'source_positions',None):
        body.source_positions = getattr(session,'_context_view_positions',(None,{}))[1]
    from .context_manager import dialogue_meter_for
    # Match the wire version (without private page metadata), not merely a
    # repeated call id. Newly returned pages have no prior delivery record.
    meter = dialogue_meter_for(provider)
    seen = set(meter.get('deliveredPages', meter.get('messages', ())))
    delivered = {i for i, message in enumerate(native_receipts(session, body)['messages'])
                 if message['role'] == 'tool' and fingerprint(message) in seen} if seen else set()
    pages = []
    trimmed = prune_long_results(body,registry=getattr(getattr(session,'executor_core',None),'registry',None),
                                 page_excerpts=pages, delivered_pages=delivered)
    changed = fingerprint(trimmed) != fingerprint(body)
    policy = policy or H.policy(session,provider,body,capacity)
    measurement = H.measured(provider,native_receipts(session,trimmed),capacity)
    previous = getattr(session,'_context_prune_version',None)
    strategy = None
    if changed and previous != fingerprint(body) and measurement['tokens'] < (policy['threshold'] or capacity):
        strategy = 'tool-result-prune'
    elif pages and (overflow or measurement['tokens'] >= (policy['threshold'] or capacity)):
        def fits():
            wire = native_receipts(session, trimmed)
            tokens = H.measured(provider, wire, capacity)['tokens']
            return input_budget.fits_after_compaction(wire, tokens, policy, capacity)
        if _fit_pages(pages, fits):
            strategy = 'resume-from-receipts'
    if strategy:
        result = trimmed
        result.work_summary = _projection_state(session,body,trimmed)
        session.context_view_info = dict(getattr(session,'context_view_info',{}),
            modelMessages=len(result['messages']),
            prunedToolResults=sum(m.get('role')=='tool' and fingerprint(m) in result.work_summary['toolResults']
                for m in session._context_view_source['messages']))
    else:
        initial_retain = 0 if overflow else policy['retainTokens']
        try:
            result = summarize(provider, session, role, trimmed, should_stop, capacity, retain_tokens=initial_retain)
        except HistoryCapacityBlocked as err:
            if initial_retain <= 0:
                raise
            # 仅当放宽到 retain_tokens=0 确实能覆盖更多历史消息且可摘要前缀大于本次摘要开销时才重试，
            # 避免对膨胀无收益摘要或相同前缀重复调用模型。
            attempted_end = getattr(err, 'attempted_end', None)
            if attempted_end is not None:
                receipt_trimmed = native_receipts(session, trimmed)
                positions = getattr(trimmed, 'source_positions', None) or getattr(session, '_context_view_positions', (None, {}))[1]
                wider = _summary_boundaries(receipt_trimmed, capacity, positions, retain_tokens=0)
                if not wider or wider[-1] <= attempted_end:
                    raise
                summary_tokens = getattr(err, 'summary_tokens', 0)
                first_idx = 1 if receipt_trimmed['messages'] and receipt_trimmed['messages'][0].get('role') in ('system', 'developer') else 0
                wider_tokens = sum(H.measure(receipt_trimmed)['nodes'][first_idx:wider[-1]])
                if summary_tokens and wider_tokens <= summary_tokens:
                    raise
            result = summarize(provider, session, role, trimmed, should_stop, capacity, retain_tokens=0)
        strategy = 'effective-work-checkpoint'
        # Ordinarily one convergence retry suffices. A cold byte bound or a long
        # uncompacted history can require several disjoint spans. Each must retire
        # further canonical history; never publish an intermediate pointer or replay a tool.
        measured = H.measured(provider, native_receipts(session, result), capacity)
        retries = 0
        while not input_budget.fits_after_compaction(result, measured['tokens'], policy, capacity):
            clipped = bool(getattr(result, 'summary_clipped', False))
            max_retries = 6 if (clipped or measured['source'] == 'unmeasured_input_bound') else 2
            if retries >= max_retries:
                raise HistoryCapacityBlocked('context_blocked: 两次历史摘要后仍超过 DSH 触发阈值，原始记录保留')
            previous_cut = result.work_summary['sourceCount']
            next_retain = (policy['retainTokens']
                           if (clipped and not overflow and measured['source'] != 'unmeasured_input_bound' and retries == 0)
                           else 0)
            result = summarize(provider, session, role, result, should_stop, capacity, retain_tokens=next_retain)
            if result.work_summary['sourceCount'] <= previous_cut:
                raise HistoryCapacityBlocked('context_blocked: 历史切口没有前移，原始记录保留')
            retries += 1
            measured = H.measured(provider, native_receipts(session, result), capacity)
    return _handoff(session, role, body, result, policy, strategy, checkpoint_id)


def _handoff(session, role, body, result, policy, strategy, checkpoint_id):
    cutoff = getattr(result,'work_summary',{}).get('sourceCount',0) if strategy=='effective-work-checkpoint' else 0
    positions=getattr(body,'source_positions',{})
    retired=max((i+1 for i,origin in positions.items() if origin<cutoff),default=0)
    submission = input_budget.submission_index(body)
    users=[i for i,m in enumerate(body['messages'][:retired]) if i != submission and m['role']=='user'
           and runtime_update_name(m,body.parts.get(i,())) is None]
    if retired and checkpoint_id:
        result.work_summary['archive']=dict(checkpoint_id=checkpoint_id,
            first_message_index=next((i for i,m in enumerate(body['messages'][:retired])
                                      if i != submission and m['role'] not in {'system','developer'}),0),
            end_message_index=retired,user_message_indices=users)
        row=result.work_summary
        result=project(session,role,session._context_view_source,work_summary=row)
        result.work_summary=row
    return result,dict(version=5,summaryFormat=H.FORMAT,policy=policy,strategy=strategy,sourceIndices=[],
        retiredUserIndices=users,
        runtimeStateIndices=[i for i,m in enumerate(body['messages']) if runtime_update_name(m,body.parts.get(i,())) is not None],historicalActions=[],
        userMessages=[dict(index=i,hash=fingerprint(m)) for i,m in enumerate(body['messages']) if m['role']=='user'],
        instructionHashes=[fingerprint(m) for m in body['messages'] if m['role'] in {'system','developer'}],
        preserved=('原始需求与动作存档不变。按检查点可回取原文，模型视图标明节选。'
                   if strategy == 'resume-from-receipts' else
                   '原始需求与动作存档不变，可按检查点原文回取；模型视图为历史检查点、当前上下文与原样最近历史。'))
