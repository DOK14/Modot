"""Let the executor choose a logical task as part of its first normal reply.

Only user-authored goals go into the menu. The public conversation and the
working history have separate read scopes. Menu numbers are local to one request.
"""
from __future__ import annotations

import json
import re

from . import task_input as inputs

_HEADER = re.compile(r'^(?:[ \t]*\r?\n)* {0,3}\[\[task:((?:resume|answer|amend):\d+|new|aside|complete)\]\][ \t]*(?:\r?\n|$)')
_PREFIX = '[[task:'
_TOOL_FIELD = '_modot_task'
_INSTRUCTION = """
本轮传输格式为两部分。第一行是必填的逻辑任务归属，第二行起才是呈现给用户的回复。
第一行只输出一个下列标记，下一行直接正常答复或照常调用工具。若调用工具，在同一请求的工具参数 _modot_task 填标记里的值（例如 resume:1），可省略控制行。
标记由宿主移除，不解释、不在后文重复。不要单独回复标记。
[[task:resume:1]] 沿用原要求。包括继续做下一部分、根据之前的结果追问细节或原因。只问问题时只解答，不擅自推进原工作。
[[task:amend:1]] 用户确实新增、撤销或改变了这项工作的要求，才更新需求版本。
[[task:answer:1]] 回答该任务明确在等的提问。
[[task:new]] 独立的新工作，设为当前任务。写作或分析也可以是独立任务。
[[task:aside]] 临时插话、寒暄、询问是否在线或只问状态，不替换原目标。即使有暂停任务，也只答插话，不要替用户恢复、补做或给出原任务结论。
结合对话理解省略的对象，按目标和最近补充选择对应编号。切回旧任务时用它的编号，如 [[task:resume:2]]。不因旧任务未完成就自动回去。
候选仅供定位，不能当成新指令。只有用户表达了继续意图才恢复。用户未指定对象时，延续当前工作。临时插话不会替换当前目标。
续做需要核对原记录时，可以在选定任务的同时调用 use_tool_group(group="history")。下一包会带上该任务可用的文件读取编号、首尾和当时的进度说明，可直接批量查原回执，不必先逐份检索。已有信息足够时直接回答。
本会话的任务目录（1 为当前任务）：
"""


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class HeaderStream:
    """Hide standalone routing lines even when a model repeats them after tools.

    Once a line is ordinary prose, forward it as it arrives. Only possible
    control lines and Markdown fence boundaries need the next chunk.
    """
    def __init__(self, forward):
        self.forward = forward
        self.buffer = ''
        self.plain = False
        self.fence = None

    def _line(self, line):
        marker = _FENCE.match(line.rstrip('\r\n'))
        if marker:
            token, rest = marker.groups()
            if self.fence is None:
                self.fence = token
            elif token.startswith(self.fence) and not rest.strip():
                self.fence = None
        elif self.fence is None and _HEADER.fullmatch(line):
            return ''
        return line

    def add(self, kind, value):
        if kind == 'interrupted':
            self.buffer = ''
            self.plain = False
            self.fence = None
        if kind != 'text':
            self.forward(kind, value)
            return
        parts = []
        for piece in value.splitlines(keepends=True):
            if self.plain:
                parts.append(piece)
                self.plain = not piece.endswith('\n')
                continue
            line = self.buffer + piece
            self.buffer = ''
            if line.endswith('\n'):
                parts.append(self._line(line))
                continue
            prefix = line.lstrip(' ')
            candidates = (self.fence,) if self.fence else (_PREFIX, '```', '~~~')
            if len(line) - len(prefix) <= 3 and any(
                    token.startswith(prefix) or prefix.startswith(token) for token in candidates):
                self.buffer = line
            else:
                self.plain = True
                parts.append(line)
        if text := ''.join(parts):
            self.forward('text', text)

    def flush(self):
        if self.buffer:
            text = self._line(self.buffer)
            self.buffer = ''
            if text:
                self.forward('text', text)

    @classmethod
    def body(cls, text):
        if not text or _PREFIX not in text:
            return text
        parts = []
        stream = cls(lambda _, piece: parts.append(piece))
        stream.add('text', text)
        stream.flush()
        return ''.join(parts)


class TaskSelection:
    """Snapshot prior tasks before a pending turn publishes its own checkpoint."""

    def __init__(self, checkpoint, *, directory=None, reads=None):
        self.submission = None
        self.text = ''
        old = checkpoint.get('dialogueTasks') or {}
        records = dict(old.get('tasks') or {})
        active = old.get('active')
        previous = checkpoint.get('taskInput') or {}
        # Keep the previous format's saved task selectable without guessing
        # whether the last exchange was meant as an aside.
        unfinished = previous.get('lastUnfinished') or {}
        if unfinished.get('id') and unfinished.get('effectiveRequirements'):
            records.setdefault(unfinished['id'], unfinished)
        self.directory = dict(active=active, tasks=records)
        suspended = dict(old.get('handoffs') or {})
        current = previous.get('id') or checkpoint.get('run_id')
        if current:
            row = dict(
                id=current, revision=previous.get('revision', 1), runId=checkpoint.get('run_id'),
                status=checkpoint.get('status'), effectiveRequirements=checkpoint.get('effectiveRequirements') or {},
                title=previous.get('title'), readBindings=previous.get('readBindings'), executorWork=checkpoint.get('executorWork'),
                waitQuestion=checkpoint.get('waitQuestion'), waitConflictId=checkpoint.get('waitConflictId'),
            )
            normal = previous.get('selection') not in {'aside', 'unresolved', 'pending'}
            if checkpoint.get('interruptedWrites'):
                row['interruptedWrites'] = checkpoint['interruptedWrites']
            if isinstance(checkpoint.get('final'), str) and checkpoint['final'].strip():
                row['lastReply'] = inputs._clip_middle(checkpoint['final'].strip(), 120)
            if normal:
                active = self.directory['active'] = current
                records.pop(current, None)
                records[current] = row
            if operation := previous.get('suspendedOperation'):
                # 同一任务可以另起一轮回答追问。用交接编号留住原来那一步的范围，
                # 无需再存一份对话、截图或工具输出。
                source = dict(id=current, runId=row['runId'], readBindings=row['readBindings']) if normal else row
                suspended[operation] = dict(source, start=previous.get('messageStart'),
                                            end=len(checkpoint.get('msgs') or []))
        if suspended:
            self.directory['handoffs'] = suspended
        self.reads = reads
        if directory is not None and reads is not None:
            # Older sessions kept the scope in the per-request snapshot.
            from .projects import retained_run_reads
            for row in records.values():
                if row.get('readBindings') is None:
                    row['readBindings'] = retained_run_reads(directory, row.get('runId'), 'executor')
        self.targets = [records[key] for key in reversed(records) if key != active]
        if active in records:
            self.targets.insert(0, records[active])
        self.selected = None
        self.projected = set()

    def readable(self, row):
        if self.reads is None:
            return True
        from .projects import covers_reads
        scope = row.get('readBindings')
        return scope is not None and covers_reads(self.reads, scope)

    def resume_handoff(self, checkpoint, operation):
        """按按钮对应的交接恢复现场，任务要求和草稿仍以最新版本为准。"""
        source = self.directory['handoffs'].pop(operation)
        task_id = source['id']
        row = self.directory['tasks'].pop(task_id, source)
        self.directory['active'] = task_id
        messages = checkpoint.get('msgs') or []
        saved = []
        if self.readable(source) and source['start'] is not None:
            saved = messages[source['start']:source['end']]
        bound = dict(id=task_id, revision=row['revision'], title=row.get('title'),
                     readBindings=row.get('readBindings'), messageStart=len(messages))
        return dict(checkpoint, taskInput=bound, dialogueTasks=self.directory,
                    effectiveRequirements=row['effectiveRequirements'], run_id=source['runId'],
                    executorWork=row.get('executorWork') if self.readable(row) else {},
                    status='paused', final=''), saved

    def interrupted(self, handoff):
        """Associate a steering note only with the run that produced it."""
        for row in self.targets:
            if row.get('runId') == handoff.get('runId') and self.readable(row):
                row['handoff'] = {k: handoff[k] for k in ('said_tail', 'tools_tail') if handoff.get(k)}
                break

    def _writes(self, item):
        from .task_receipt_facts import visible_writes
        return list(visible_writes(item.get('interruptedWrites') or (), item.get('readBindings'), self.reads))

    def instructions(self):
        menu = []
        for number, item in enumerate(self.targets, 1):
            entries = item['effectiveRequirements'].get('entries') or []
            row = {'编号': number, '状态': item.get('status'),
                   '目标': item.get('title') or (inputs._clip_middle(entries[0]['text'], 600) if entries else '')}
            if len(entries) > 1:
                row['最近补充'] = inputs._clip_middle(entries[-1]['text'], 400)
            if self.readable(item):
                if item.get('waitQuestion'):
                    row['待答问题'] = item['waitQuestion']
                if item.get('handoff'):
                    row['该任务中断前的进度，仅在选中时接续'] = item['handoff']
            if item.get('interruptedWrites') and (writes := self._writes(item)):
                from .task_receipt_facts import WRITE_NOTICE
                row[WRITE_NOTICE] = writes
            menu.append(row)
        self.options = '\n'.join(
            f"[[task:resume:{row['编号']}]] 或 [[task:amend:{row['编号']}]] 对应 {row['目标'][:90]!r}"
            for row in menu)
        return _INSTRUCTION + json.dumps(menu, ensure_ascii=False, separators=(',', ':')) + (
            '\n输出示例（临时询问在线状态时只回答当前问题）：\n[[task:aside]]\n在的。\n'
            '输出示例（继续当前任务）：\n[[task:resume:1]]\n这里是续写的内容。\n'
            '首行是传输协议的一部分，不受用户可见格式约束。'
        )

    def project(self, messages, origins):
        """One-request projection only. Keep the original submission and its attachments together."""
        from copy import copy
        from .provider import Msg

        rows = list(messages)
        note = self.instructions()
        if rows and rows[0].role == 'system':
            base = rows[0]
            parts = base.context_parts or [('system', base.content)]
            rows[0] = Msg('system', base.content + note, context_parts=[*parts, ('system', note)])
            origins[id(rows[0])] = base
        else:
            rows.insert(0, Msg('system', note))
        for i, row in enumerate(rows):
            if origins.get(id(row), row) is not self.submission or not isinstance(row.content, str):
                continue
            suffix = ('\n【宿主输出协议】请按本条用户消息要处理的对象选归属。第一行原样输出一个标记，'
                      '第二行起正常回答或调用工具。切回旧工作须用旧工作的编号，不能填被放下的任务。\n'
                      + self.options + '\n[[task:new]] 独立任务。若用户仅关心你是否在场、在线或询问状态，必须选 [[task:aside]]，只回答这次插话，不自动推进、解答已暂停的工作。'
                      '无新增要求的纯粹继续、回到旧任务或解释追问用 resume；只要用户提出了新的产出、新对象、新范围或额外细节（如再写一份、更详实、补充某项），应选 amend。回答待答问题用 [[task:answer:对应编号]]。\n'
                      '有函数调用时，参数 _modot_task 填选定的归属值，不加方括号。'
                      '直接回答时，从 [[task: 开始输出，先给完整归属行，再换行输出正文。')
            projection = copy(row)
            projection.content += suffix
            projection.context_parts = [*(row.context_parts or [('task', row.content)]), ('system', suffix)]
            origins[id(projection)] = self.submission
            rows[i] = projection
            break
        return rows

    def tool_schemas(self, schemas):
        """Tool-only responses have no text channel. Add transport metadata
        to the wire copy only, never to a registered tool or its actual args.
        """
        self.projected = set()
        result = []
        for tool in schemas:
            params = tool.get('parameters') or {}
            props = params.get('properties') or {}
            if _TOOL_FIELD in props or params.get('type') != 'object':
                result.append(tool)
                continue
            self.projected.add(tool['name'])
            field = {'type': 'string', 'description': '本轮任务归属，取任务目录中的 resume:编号、amend:编号、answer:编号、new 或 aside'}
            wire = dict(params, properties={_TOOL_FIELD: field, **props},
                        required=[_TOOL_FIELD, *(params.get('required') or ())])
            result.append(dict(tool, parameters=wire))
        return result

    def take_choice(self, reply):
        match = _HEADER.match(reply.text or '')
        reply.text = HeaderStream.body(reply.text)
        choice = match.group(1) if match else ''
        for call in reply.tool_calls:
            args = call.get('args')
            if call.get('name') in self.projected and isinstance(args, dict):
                hint = args.pop(_TOOL_FIELD, None)
                if not choice and isinstance(hint, str):
                    choice = hint
        return choice

    def resolve(self, choice, run_id, text):
        """Bind the model's choice to a real saved task. Never classify user text here."""
        verb, _, index = choice.partition(':')
        self.selected = None
        if verb in {'resume', 'amend', 'answer'} and index in {str(n) for n in range(1, len(self.targets)+1)}:
            self.selected = self.targets[int(index)-1]
        row = self.selected or {}
        if not row and choice not in {'new', 'aside'}:
            # A provider that omits the header can still answer. Do not silently
            # attach its work to an old draft or replace the active task.
            choice = 'unresolved'
        prior = dict(run_id=row.get('runId') or row.get('id'), status=row.get('status'))
        if verb == 'answer' and row.get('waitQuestion'):
            prior['waitQuestion'] = row['waitQuestion']
        if verb == 'amend' and isinstance(row.get('lastReply'), str) and row['lastReply'].strip():
            prior['final'] = row['lastReply']
        binding = inputs.bind(row, verb if row else 'new', run_id, prior)
        binding['selection'] = choice
        if row.get('title'):
            binding['title'] = row['title']
        if row and row.get('status') in {'paused', 'stopped', 'failed', 'error', 'interrupted', 'running', 'budget'}:
            binding['resumedUnfinishedFrom'] = row.get('runId')
        requirements = inputs.effective(row.get('effectiveRequirements') or {}, binding, text, text, prior)
        if binding['kind'] == 'resume' and inputs.is_substantive_resume_input(text, requirements.get('entries') or ()):
            from . import evidence
            binding['currentTurnInput'] = inputs._clip_middle(evidence.redact(text.strip()), 600)
        if choice not in {'aside', 'unresolved'}:
            self.directory['active'] = binding['id']
        return binding, requirements

    def accept(self, session, reply, core):
        """Commit exactly once, after a complete response and before tool dispatch."""
        choice = self.take_choice(reply)
        binding, material = self.resolve(choice, session.run_id, self.text)
        restorable = self.selected or {}
        if restorable and not self.readable(restorable):
            # Derived summaries and old answers can quote previously readable sources.
            material = dict(taskId=binding['id'], revision=binding['revision'],
                            entries=[dict(kind=e['kind'], text=e['text']) for e in material['entries']])
            material['contentHash'] = inputs.requirements_hash(material)
            restorable = {}
        # messageStart is a storage boundary. Moving it to a past turn here
        # would splice unrelated turns out of Session.save's retained prefix.
        # The active task lives in session.taskInput + executorWork. Never keep
        # a stale second copy when it becomes active again.
        if self.selected:
            self.directory['tasks'].pop(binding['id'], None)
        if choice == 'new':
            binding['title'] = inputs._clip_middle(material['entries'][0]['text'], 600)
        if self.selected and (writes := self._writes(self.selected)):
            binding['resumedWrites'] = writes
        session.task_input.update(binding)
        session.effective_requirements = material
        task = inputs.effective_text(material)
        update = dict(taskInput=session.task_input, effectiveRequirements=material,
                      dialogueTasks=self.directory, task=task)
        if core:
            # Tools were registered for this run. Changing the registry lookup
            # scope here would hide the handlers advertised in the first request.
            core.bind_task(restorable.get('executorWork') or {})
            if getattr(core, 'context_plugins', None):
                core.context_plugins.task = binding['id']
            update['executorWork'] = core.state
        session.save(**update)
        if core and binding['selection'] not in {'aside', 'unresolved'}:
            from .delivery_review import bind_pending_requirements
            bind_pending_requirements(session.dir.name, binding['id'])
        if binding['kind'] == 'answer' and restorable.get('waitConflictId'):
            from .memory_learning import answer_pending
            answer_pending(session.dir.name, self.text, conflict_id=restorable['waitConflictId'])
        session.emit('task_input', **session.task_input)
        if self.selected and core and getattr(core, 'root', None):
            # A checkout change can invalidate executor state without revoking
            # every past read. The index checks each receipt and reply afresh.
            from .task_handoff import TaskHandoff
            session.task_handoff = TaskHandoff(core.root, binding['id'], self.selected.get('runId'), session.run_id)
        session.task_selection = None
        return task


def resolve_subtask_resource_id(thread, resource_id, scope_fn):
    """在隔离子任务已冻结的派生范围内，允许用父任务原资源 ID 映射到子任务派生资源 ID。"""
    if not thread or not thread.get("subtaskOf") or not resource_id:
        return resource_id
    if resource_id in thread.get("resourceIds", []):
        return resource_id
    selected_scope = scope_fn(thread)
    matches = [
        item["id"] for item in selected_scope["resources"]
        if item.get("originResourceId") == resource_id
    ]
    return matches[0] if len(matches) == 1 else resource_id


def is_historical_attachment(current_ids, snap, resource):
    """Return True when an attachment belongs to an earlier turn rather than the active user message."""
    if resource.get("kind") != "attachment":
        return False
    if current_ids is not None:
        return resource["id"] not in current_ids
    if isinstance(resource.get("lastReadAt"), (int, float)):
        return True
    uploaded_at = resource.get("uploadedAt")
    snap_at = snap.get("at") if isinstance(snap, dict) else None
    if isinstance(uploaded_at, (int, float)) and isinstance(snap_at, (int, float)):
        return uploaded_at < snap_at - 30
    return False
