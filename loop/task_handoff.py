"""A model-selected task's read index. Project it on demand, never into saved chat."""

import json

from . import context_archive, event_index, projects
from .task_input import _clip_middle
from .task_receipt_facts import WRITE_NOTICE, iter_read_facts, visible_writes


def _prior_work(directory, task_id, last_run, current):
    """Task switches interleave runs. Join by recorded task ID, never by nearby text."""
    runs = {last_run, task_id} - {current, None}
    statements = {}
    before = None
    while True:
        rows, _, _ = event_index.page(directory / 'events.jsonl', tail=True, limit=400,
                                      before_position=before)
        if not rows:
            break
        for row in reversed(rows):
            run = row.get('run_id')
            if not run or run == current or row.get('agent_id') or row.get('childId'):
                continue
            if row.get('act') == 'task_input' and row.get('id') == task_id:
                runs.add(run)
                if run == task_id:
                    return runs, statements
            # Tool preludes are public progress reports. Never read private reasoning.
            if (row.get('act') == 'say' and row.get('role') in (None, 'executor')
                    and isinstance(row.get('text'), str) and row['text'].strip()):
                statements.setdefault(run, []).append(row)
        before = rows[0]['sourceOffset']
        if not before:
            break
    return runs, statements


def _progress(facts, statements, directory, root):
    """Quote the next public remark after a read batch once, only with its original scope."""
    seen = set()
    scopes = {}
    allowed = projects.receipt_resources(directory.name)
    for run in dict.fromkeys(f['runId'] for f in facts):
        if run not in statements:
            continue
        final = next((row for row in statements[run] if not row.get('toolPrelude')), None)
        if (final and final['seq'] > min(f['seq'] for f in facts if f['runId'] == run)
                and context_archive._reply_visible(final, directory, allowed, scopes, root)):
            seen.add(final['seq'])
            text, truncated = context_archive.dialogue_source(final)
            yield dict(seq=final['seq'], 当时答复=_clip_middle(text, 800) + ('…' if truncated else ''))
        for fact in facts:
            if fact['runId'] != run:
                continue
            row = next((r for r in reversed(statements[run]) if r['seq'] > fact['seq']), None)
            if (row and row['seq'] not in seen
                    and context_archive._reply_visible(row, directory, allowed, scopes, root)):
                seen.add(row['seq'])
                text, truncated = context_archive.dialogue_source(row)
                yield dict(seq=row['seq'], 说明=_clip_middle(text, 800) + ('…' if truncated else ''))


def _entry(fact):
    row = dict(seq=fact['seq'], action_id=fact['actionId'], evidence_revision=fact['evidenceRevision'],
               path=fact['path'], 文件版本=fact['revision'],
               读取行=[fact['startLine'], fact['endLine']], 当时还有下页=fact['hasMore'])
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
    runs, statements = _prior_work(session.dir, task_id, last_run, session.run_id)
    # Like recent dialogue, give the newest entries priority. Never cut through an ID.
    facts, entries, pending = [], [], []
    parked = {}
    remaining = max_chars
    more = False
    for fact in iter_read_facts(session, root, runs):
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
        line = _json(_entry(fact))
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
    for note in _progress(facts, statements, session.dir, root):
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
