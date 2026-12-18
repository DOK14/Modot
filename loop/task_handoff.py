"""A model-selected task's read index. Project it on demand, never into saved chat."""

import json

from . import context_archive, event_index, projects
from .task_input import _clip_middle
from .task_receipt_facts import WRITE_NOTICE, iter_read_facts, visible_writes


def _prior_work(directory, task_id, last_run, current):
    """Task switches interleave runs. Join by recorded task ID, never by nearby text."""
    runs = {last_run, task_id} - {current, None}
    statements = {}
    run_models = {}
    run_stops = {}
    run_action_counts = {}
    run_last_tool = {}
    before = None
    while True:
        rows, _, _ = event_index.page(directory / 'events.jsonl', tail=True, limit=400,
                                      before_position=before, background_verify=False)
        if not rows:
            break
        for row in reversed(rows):
            run = row.get('run_id')
            if not run or run == current or row.get('agent_id') or row.get('childId'):
                continue
            act = row.get('act')
            if act == 'task_input' and row.get('id') == task_id:
                runs.add(run)
                if run == task_id:
                    return runs, statements, run_models, run_stops, run_action_counts, run_last_tool
            if act in ('say', 'llm') and isinstance(row.get('model'), str) and row['model'].strip():
                run_models.setdefault(run, row['model'].strip())
            elif act == 'model_request_sent' and isinstance(row.get('modelName'), str) and row['modelName'].strip():
                run_models.setdefault(run, row['modelName'].strip())
            elif act == 'action':
                if row.get('state') == 'completed':
                    run_action_counts[run] = run_action_counts.get(run, 0) + 1
                if run not in run_last_tool and isinstance(row.get('tool'), str) and row['tool'].strip():
                    run_last_tool[run] = row['tool'].strip()
            elif act == 'end' and row.get('status') in {'paused', 'interrupted', 'stopped', 'error', 'budget'}:
                if run not in run_stops:
                    run_stops[run] = {
                        'status': row.get('status'),
                        'time': row.get('t') or '',
                    }
            # Tool preludes are public progress reports. Never read private reasoning.
            if (act == 'say' and row.get('role') in (None, 'executor')
                    and isinstance(row.get('text'), str) and row['text'].strip()):
                statements.setdefault(run, []).append(row)
        before = rows[0]['sourceOffset']
        if not before:
            break
    return runs, statements, run_models, run_stops, run_action_counts, run_last_tool


def _progress(facts, statements, run_models, directory, root):
    """Quote the next public remark after a read batch once, only with its original scope."""
    seen = set()
    scopes = {}
    allowed = projects.receipt_resources(directory.name)
    for run in dict.fromkeys(f['runId'] for f in facts):
        if run not in statements:
            continue
        model = run_models.get(run)
        final = next((row for row in statements[run] if not row.get('toolPrelude')), None)
        if (final and final['seq'] > min(f['seq'] for f in facts if f['runId'] == run)
                and context_archive._reply_visible(final, directory, allowed, scopes, root)):
            seen.add(final['seq'])
            text, truncated = context_archive.dialogue_source(final)
            note = dict(seq=final['seq'], 当时答复=_clip_middle(text, 800) + ('…' if truncated else ''))
            reply_model = str(final.get('model') or model or '').strip()
            if reply_model:
                note['模型'] = reply_model
            yield note
        for fact in facts:
            if fact['runId'] != run:
                continue
            row = next((r for r in reversed(statements[run]) if r['seq'] > fact['seq']), None)
            if (row and row['seq'] not in seen
                    and context_archive._reply_visible(row, directory, allowed, scopes, root)):
                seen.add(row['seq'])
                text, truncated = context_archive.dialogue_source(row)
                note = dict(seq=row['seq'], 说明=_clip_middle(text, 800) + ('…' if truncated else ''))
                reply_model = str(row.get('model') or model or '').strip()
                if reply_model:
                    note['模型'] = reply_model
                yield note


def _disk_changed(resource_paths, resource_id, rel_path, recorded_revision):
    """客观核对当前授权目录磁盘上的文件版本是否已与当年读取时不同；异常或大文件返回 None。"""
    if not isinstance(recorded_revision, str) or len(recorded_revision) != 64:
        return None
    base = resource_paths.get(resource_id)
    if not base or not isinstance(rel_path, str) or not rel_path:
        return None
    from pathlib import Path
    from . import workbench as W

    try:
        candidate = (Path(base) / rel_path).resolve()
        root_path = Path(base).resolve()
        if root_path != candidate and root_path not in candidate.parents:
            return None
        if not candidate.is_file() or candidate.stat().st_size > 2 * 1024 * 1024:
            return None
        return W.digest(candidate.read_bytes()) != recorded_revision
    except OSError:
        return None


def _entry(fact, *, older_reads=0, disk_changed=None):
    row = dict(seq=fact['seq'], action_id=fact['actionId'], evidence_revision=fact['evidenceRevision'],
               path=fact['path'], 文件版本=fact['revision'],
               读取行=[fact['startLine'], fact['endLine']], 当时还有下页=fact['hasMore'])
    if older_reads > 0:
        row['更早读取次数'] = older_reads
    if disk_changed is True:
        row['当前磁盘已变化'] = True
    if fact['pageDelivery'] == 'confirmed':
        first, last = fact['firstLine'], fact['lastLine']
        row.update(整页送达='已确认', 页首=first if len(first) <= 220 else _clip_middle(first, 220),
                   页末=last if len(last) <= 220 else _clip_middle(last, 220))
    elif fact['startLine'] is not None:
        # A result without delivery gives us a locator, not a reviewed page.
        row.update(整页送达='未确认', 回查范围=dict(
            line=fact['startLine'], line_count=fact['endLine'] - fact['startLine'] + 1))
    else:
        row.update(整页送达='未确认', 说明='本页正文为空')
    return row


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _rows(entries):
    previous = None
    for source, line in reversed(entries):
        if source != previous:
            yield source
            previous = source
        yield line


def _index(session, root, task_id, last_run, bindings, *, max_chars=6000):
    runs, statements, run_models, run_stops, run_action_counts, run_last_tool = _prior_work(
        session.dir, task_id, last_run, session.run_id
    )
    # 同一授权资源下同一路径若被多轮反复读取不同版本或同一行段，默认保留最新已确认记录，旧读取折成计数以减少噪声。
    raw_facts = list(iter_read_facts(session, root, runs))
    kept_facts = []
    confirmed_by_path = {}
    confirmed_spans = set()
    older_counts = {}
    for fact in raw_facts:
        if fact['pageDelivery'] == 'confirmed':
            path_key = (fact['resourceId'], fact['path'])
            span_key = (fact['resourceId'], fact['path'], fact['startLine'], fact['endLine'])
            prev_rev = confirmed_by_path.get(path_key)
            if prev_rev is not None and (prev_rev != fact['revision'] or span_key in confirmed_spans):
                older_counts[path_key] = older_counts.get(path_key, 0) + 1
                continue
            confirmed_by_path.setdefault(path_key, fact['revision'])
            confirmed_spans.add(span_key)
        kept_facts.append(fact)

    resource_paths = {
        rid: r.get('path')
        for rid, r in projects.receipt_resources(session.dir.name).items()
        if rid in bindings and isinstance(r.get('path'), str)
    }

    # Like recent dialogue, give the newest entries priority. Never cut through an ID.
    facts, entries, pending = [], [], []
    parked = {}
    remaining = max_chars
    more = False
    emitted_older_note = set()
    for fact in kept_facts:
        target = entries if fact['pageDelivery'] == 'confirmed' else pending
        # Keep same-named files from different checkouts distinct without
        # advertising a parked directory ID to the current execution tools.
        origin = dict(run_id=fact['runId'])
        resource = fact['resourceId']
        if resource in bindings:
            origin['resource_id'] = resource
        else:
            number = parked.setdefault(resource, len(parked) + 1)
            origin['来源'] = f'历史检出 {number}（仅回执，非当前目录）'
        source = '以下记录共用 ' + _json(origin)
        path_key = (resource, fact['path'])
        older = 0
        if fact['pageDelivery'] == 'confirmed' and path_key not in emitted_older_note:
            older = older_counts.get(path_key, 0)
            emitted_older_note.add(path_key)
        changed = _disk_changed(resource_paths, resource, fact['path'], fact['revision']) if resource in bindings else None
        line = _json(_entry(fact, older_reads=older, disk_changed=changed))
        size = len(line) + 1
        if not target or target[-1][0] != source:
            size += len(source) + 1
        if size > remaining and facts:
            more = True
            break
        facts.append(fact)
        target.append((source, line))
        remaining -= size
    if not facts:
        return ''
    lines = [
        '[model-context:task-handoff]',
        f'已自动查到所选任务的 {len(facts)} 条读取记录。action_id 就是原始读取编号，evidence_revision 是回执版本，'
        '同轮的 run_id 可放在 items 外。可直接批量回查，无需再搜索这些编号。'
        '以下是历史资料，不是新要求或授权。读取均已执行，行号、版本、首末片段来自当时的回执，'
        '不代表当前磁盘。整页送达指该页原文曾进入有回复的模型请求，不等于完成核对。未确认时不要当作已看完。',
        *_rows(entries),
    ]
    if more:
        lines.append('此处只列近期读取，更早记录可用 search_conversation_history 查询。')
    for note in _progress(facts, statements, run_models, session.dir, root):
        if remaining <= 0:
            break
        label = '模型当时的进度说明（未经独立验证）'
        line = label + _json(note)
        if '当时答复' in note and len(line) > remaining:
            # Retain the result before older intermediate progress reports.
            room = len(note['当时答复']) - (len(line) - remaining) - 1
            if room > 0:
                note['当时答复'] = _clip_middle(note['当时答复'], room)
                line = label + _json(note)
        if len(line) <= remaining:
            lines.append(line)
            remaining -= len(line) + 1
    # 客观记录中途停止/报错轮次的停点锚点（纯宿主事件事实，不代替模型做完成判断）。
    unconfirmed_by_run = {}
    for fact in facts:
        if fact['pageDelivery'] != 'confirmed':
            unconfirmed_by_run[fact['runId']] = unconfirmed_by_run.get(fact['runId'], 0) + 1
    for run in dict.fromkeys(f['runId'] for f in facts):
        stop_info = run_stops.get(run)
        if not stop_info or remaining <= 0:
            continue
        has_final_reply = any(not row.get('toolPrelude') for row in statements.get(run, ()))
        if has_final_reply:
            continue
        anchor = {
            'run_id': run,
            '状态': stop_info['status'],
            '已完成动作数': run_action_counts.get(run, 0),
        }
        if stop_info.get('time'):
            anchor['时间'] = stop_info['time']
        if run_models.get(run):
            anchor['模型'] = run_models[run]
        if run_last_tool.get(run):
            anchor['最后动作'] = run_last_tool[run]
        if unconfirmed_by_run.get(run):
            anchor['未确认读取数'] = unconfirmed_by_run[run]
        line = '中断轮次客观记录：' + _json(anchor)
        if len(line) <= remaining:
            lines.append(line)
            remaining -= len(line) + 1
    if pending:
        lines.extend(['工具已执行、尚未确认交给模型的原页（本轮开始时）：', *_rows(pending)])
        lines.append('若原任务要求核对这些页的全部内容，仍需从原回执补齐未核实的行。'
                     '只查开头或首尾不能证明中间内容；未核实时应说清缺口。以本轮后续回执为准。')
    lines.append('仅补取需要的部分，无需重开文件。read_action_evidence 的 items 可批量取 '
                 'view=bookends 首尾、lines 指定行或 search 搜索。整页原文可用单份 raw。')
    return '\n'.join(lines)


class TaskHandoff:
    """Keep the prior-run prefix stable during tool calls; a new scope invalidates it."""

    def __init__(self, root, task_id, last_run, run_id):
        self.root = root
        self.task_id = task_id
        self.last_run = last_run
        self.run_id = run_id
        self.bindings = None
        self.text = ''

    def render(self, session, bindings):
        if session.run_id != self.run_id or session.task_input['id'] != self.task_id:
            return ''
        if bindings != self.bindings:
            self.text = _index(session, self.root, self.task_id, self.last_run, bindings)
            # 首包任务目录在选中任务后撤下。加载工具、核对文件时仍需要上一笔写入的状态。
            if prior := session.task_input.get('resumedWrites'):
                writes = list(visible_writes(prior, session.task_input.get('readBindings'), bindings))
                if writes:
                    self.text = '\n'.join(filter(None, (self.text, WRITE_NOTICE, _json(writes))))
            self.bindings = dict(bindings)
        return self.text
