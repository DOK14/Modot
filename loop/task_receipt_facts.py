"""Recover authorised read and write receipts without reopening the project files."""

from hashlib import sha256
import json
from pathlib import Path
import re

from . import context_archive, context_evidence, evidence, evidence_ranges, workbench as W
from .code_service import RuntimeView
from .context_manager import fingerprint
from .filelock import read_text
from .tool_results import source_receipt, write_receipt
from .tools import current_call, reset_call, set_call


WRITE_NOTICE = ("中断前已成功的写入，续做时勿重复执行。resourceId 是实际写入目录，"
                "staged=true 表示当时写入沙箱草稿，只有 writeback=published 才已写回，"
                "staged=false 表示直接写入原件。后续修改以当前文件和用户新要求为准")


def visible_writes(writes, previous, bindings):
    """自动建树发生在首个请求之后，逐笔核对实际检出，不借用原目录的读取权限。"""
    from .projects import covers_reads

    for item in writes:
        rid = item.get("resourceId")
        if bindings is None:
            yield item
        elif rid and rid in bindings and (previous or {}).get(rid) in (None, bindings[rid]):
            yield item
        elif not rid and previous is not None and covers_reads(bindings, previous):
            yield item


def _write_resource(directory, action, args, result):
    rid = (result.get("checkout") or {}).get("resourceId") or result.get("resourceId") or args.get("resource_id")
    if rid or not result.get("operationId"):
        return rid
    # 旧记录允许省略目录。用同一会话原操作的实际目标，不按重开时的默认目录猜。
    from . import code_service
    try:
        prior = code_service.operation(directory.name, result["operationId"])
    except W.Problem:
        return None
    if prior["operation"] == "write" and prior["source"].get("actionId") == action["action_id"]:
        return prior["resourceId"]


def _completed_writes(directory, state, dialogue=None):
    """工具按批返回，某一笔的完成事件和原始结果可能比整批回执更早落盘。"""
    from .current_receipts import WRITES

    run = state.get("run_id")
    log = directory / "events.jsonl"
    if not run or not log.exists():
        return
    calls, completed = {}, {}
    with log.open("rb") as stream:
        stream.seek(state.get("writeRunOffset") or 0)
        for line in stream:
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # 跟 Session.events 一样，跳过以往中断留下的半条记录。
            if dialogue is not None and row.get("run_id") == run and row.get("turn") == state.get("turns"):
                dialogue.add(row)
            if (row.get("run_id") != run or row.get("agent_id") or row.get("childId")
                    or row.get("tool") not in WRITES):
                continue
            aid = row.get("action_id")
            # 已入档的批次只需目录线索，不在恢复期间攒下整份文件正文。
            if row.get("turn") != state.get("turns"):
                row["args"] = {"resource_id": (row.get("args") or {}).get("resource_id")}
            if row.get("act") == "action" and row.get("role") == "executor":
                if row.get("state") == "running":
                    calls[aid] = row
                elif row.get("state") == "completed":
                    completed[aid] = row
            elif row.get("act") == "tool" and aid in completed:
                # 旧记录只有整批返回时才写入模型调用编号。
                if row.get("ok") is True:
                    calls[aid] = row
                else:
                    completed.pop(aid)
    for aid, action in completed.items():
        ref = action.get("outputEvidence")
        if not ref or ref.get("state") != "retained" or ref.get("id") != aid or not evidence.ACTION_ID.fullmatch(aid):
            continue
        path = W.file_path({"path": str(directory)}, "evidence-output/" + aid + ".json")
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != ref["hash"]:
            continue
        result = json.loads(raw)
        if result.get("ok") is True:
            yield action, calls.get(aid, {}), result


def _draft_id(revision):
    # stage:<草稿编号>:<修改次数>。同一份草稿里每次编辑都会改变最后一段。
    if isinstance(revision, str) and revision.startswith("stage:"):
        return revision.split(":", 2)[1]


def _attach_writebacks(receipts, state):
    """接回旧草稿后，写回可能发生在新一轮，甚至早于本轮的最终回答。"""
    if state.get("projectWritebackRunId") != state.get("run_id"):
        return
    settled = {}
    for row in state.get("projectWriteback") or ():
        draft = row.get("draftId") or _draft_id(row.get("revision"))
        if draft:
            settled[row["resourceId"], draft] = row
    for item in receipts:
        row = settled.get((item["resourceId"], item.get("draftId")))
        if row:
            status = row["state"]
            if status == "published" and item["path"] not in row["paths"]:
                status = "unchanged"
            item["writeback"] = status


def recover_writes(directory, state, *, dialogue=None):
    """续接提示覆盖本次运行。只为中断的最后一批补齐消息，不复原已压缩的历史。"""
    from .provider import Msg

    task = state.get("taskInput") or {}
    receipts = [dict(item) for item in task.get("resumedWrites") or ()]
    messages = state["msgs"]
    first = task.get("messageStart") or 0
    pending, saved = {}, set()
    for index in range(first, len(messages)):
        message = messages[index]
        if message["role"] == "assistant":
            for call in message.get("tool_calls") or ():
                pending[call["id"]] = index
        elif message["role"] == "tool":
            saved.add(message["tool_call_id"])

    run = state.get("run_id")
    for action, call, result in _completed_writes(directory, state, dialogue):
        aid = action["action_id"]
        args = call.get("args") or {}
        # 自动分配的工作树优先于模型最初请求的目录。
        resource = _write_resource(directory, action, args, result)
        item = dict(actionId=aid, path=result.get("path"), operationId=result.get("operationId"),
                    resourceId=resource, staged=bool(result.get("staged")))
        if item["staged"]:
            item["draftId"] = _draft_id(result.get("projectRevision"))
        receipts.append(item)

        cid = call.get("call_id")
        if not cid or cid in saved or action.get("turn") != state.get("turns"):
            continue
        value = write_receipt(result, args)
        value["_harnessEvidence"] = dict(runId=run, actionId=aid)
        if cid in pending:
            pos = pending[cid] + 1
            while pos < len(messages) and messages[pos]["role"] == "tool":
                pos += 1
        else:
            tool = dict(id=cid, type="function", function=dict(
                name=action["tool"], arguments=json.dumps(args, ensure_ascii=False)))
            messages.append(Msg("assistant", "", tool_calls=[tool]).dump())
            pos = len(messages)
        messages.insert(pos, Msg("tool", json.dumps(value, ensure_ascii=False), tool_call_id=cid).dump())
        saved.add(cid)
    _attach_writebacks(receipts, state)
    return receipts


def _reads(directory, runs, target=None):
    """Release the projection lock before output() checks each original action."""
    if target is None:
        predicate = "tool IN ('inspect_code', 'read_project_resource')"
        params = ()
    else:
        predicate = """tool = 'read_action_evidence' AND position > ?
                       AND json_extract(data, '$.input.action_id') = ?
                       AND json_extract(data, '$.input.run_id') = ?
                       AND coalesce(json_extract(data, '$.input.view'), 'raw') = 'raw'"""
        params = (target['firstPosition'], target['id'], target['runId'])
    before = 2**63 - 1
    while True:
        with evidence.projection(directory) as (db, _):
            rows = db.execute(
                f"""SELECT position, data FROM actions WHERE position < ?
                   AND role = 'executor' AND state = 'completed'
                   AND {predicate}
                   AND run IN (SELECT value FROM json_each(?))
                   ORDER BY position DESC LIMIT 16""", (before, *params, json.dumps(runs)),
            ).fetchall()
        for before, data in rows:
            yield json.loads(data)
        if len(rows) < 16:
            return


def _tool_event(directory, value):
    # Index positions are physical record numbers. Only the tool event owns the
    # original seq and provider call ID, including after a session is reopened.
    with (directory / 'events.jsonl').open('rb') as stream:
        for ref in reversed(value['sourceRefs']):
            stream.seek(ref['offset'])
            event = json.loads(stream.read(ref['bytes']))
            if (event.get('act') == 'tool' and type(event.get('seq')) is int
                    and event.get('action_id') == value['id']
                    and event.get('run_id') == value['runId'] and event.get('tool') == value['tool']
                    and not event.get('agent_id') and not event.get('childId')):
                return event


def _delivered(directory, run_id):
    """Index only response-backed tool fingerprints in this run's request metadata."""
    signatures = {}
    for path in (directory / 'context-requests').glob(run_id + '-*.json'):
        try:
            snapshot = json.loads(read_text(path))
        except (OSError, ValueError):
            continue
        if (not isinstance(snapshot, dict) or snapshot.get('id') != path.stem
                or snapshot.get('runId') != run_id or snapshot.get('role') != 'executor'
                or snapshot.get('purpose') != 'dialogue'
                or context_evidence.delivery(directory, snapshot)['status'] != 'confirmed'):
            continue
        for result in snapshot.get('results', ()):
            if result.get('actionRunId') == run_id and result.get('callId'):
                call = result.get('actionId'), result['callId']
                versions = signatures.setdefault(call, {})
                checkpoints = versions.setdefault(result.get('version'), [])
                if snapshot.get('checkpointId') and result.get('name') == 'read_action_evidence':
                    checkpoints.append((snapshot['checkpointId'], snapshot['requestVersion']))
    return signatures


def _checkpoint_prefixes(directory, run, checkpoint, version):
    """Keep fingerprints of delivered excerpts only, not the checkpoint text."""
    record = context_archive._archive_record(directory, checkpoint, 'executor')
    candidate = record['candidate']
    if (record.get('runId') != run or record.get('candidateVersion') != version
            or fingerprint(candidate) != version):
        return {}
    prefixes = {}
    for msg in candidate['messages']:
        if msg.get('role') != 'tool' or not isinstance(msg.get('content'), str):
            continue
        try:
            part = json.loads(msg['content'])
        except ValueError:
            continue
        if (not isinstance(part, dict) or not part.get('historicalEvidence') or not part.get('modelExcerpt')
                or not isinstance(part.get('text'), str) or not part['text'] or type(part.get('next')) is not int):
            continue
        ref = part.get('_harnessEvidence') or {}
        if ref.get('runId') == run:
            key = ref.get('actionId'), msg.get('tool_call_id'), fingerprint(msg['content'])
            prefixes[key] = (part['next'], part.get('source'), part.get('evidenceRevision'),
                             part.get('hash'), W.digest(part['text'].encode('utf-8')))
    return prefixes


class _Delivery:
    """Read each relevant run or checkpoint once for this handoff."""
    def __init__(self, directory):
        self.directory = directory
        self.runs = {}
        self.checkpoints = {}

    def sent(self, value, event, wire):
        run = value['runId']
        if run not in self.runs:
            self.runs[run] = _delivered(self.directory, run)
        message = dict(wire, _harnessEvidence=dict(actionId=value['id'], runId=run))
        versions = self.runs[run].get((value['id'], event.get('call_id')), {})
        return fingerprint(json.dumps(message, ensure_ascii=False)) in versions

    def prefixes(self, run, call):
        for signature, refs in self.runs[run].get(call, {}).items():
            for checkpoint, version in refs:
                key = run, checkpoint, version
                if key not in self.checkpoints:
                    try:
                        self.checkpoints[key] = _checkpoint_prefixes(self.directory, *key)
                    except (W.Problem, OSError, ValueError):
                        self.checkpoints[key] = {}
                prefix = self.checkpoints[key].get((*call, signature))
                if prefix:
                    yield prefix

    def segment_end(self, read, event, result, start):
        if self.sent(read, event, result):
            return result['next']
        # Pressure can shorten an adaptive page again after the tool has
        # finished. An empty reminder of a previous cursor supplies no bytes.
        call = read['id'], event.get('call_id')
        data = result['text'].encode('utf-8')
        covered = start
        for end, source, revision, digest, body_hash in self.prefixes(read['runId'], call):
            if (covered < end <= result['next'] and source == result['source']
                    and revision == result['evidenceRevision'] and digest == result['hash']
                    and body_hash == W.digest(data[:end-start])):
                covered = end
        return covered


def _output(directory, value):
    value['conversationId'] = directory.name
    page = evidence.output(directory.name, value['id'], 0, RuntimeView(), page_size=evidence.MAX_OUTPUT)
    if (not page['complete'] or page['hasMore'] or page['evidenceRevision'] != evidence.revision(value)):
        return None
    return page


def _raw_segment(value, page, original, start, output):
    """Recreate a historical raw reply from the authorised original, never from a nested read.

    Adaptive pages had no fixed size. The saved receipt's byte count increases
    monotonically with the UTF-8 prefix; only an exact digest match counts.
    """
    source = dict(conversationId=value['conversationId'], actionId=value['id'], runId=value['runId'],
                  role=value['role'], state=value['state'])
    low, high = 1, min(output['bytes'], len(original) - start)
    while low <= high:
        size = (low + high) // 2
        part = evidence._output_page(original, start, page, complete=True, hash=page['hash'], page_size=size)
        result = dict(ok=True, historicalEvidence=True, source=source, **part)
        encoded = json.dumps(result, ensure_ascii=False).encode('utf-8')
        if len(encoded) == output['bytes']:
            return result if W.digest(encoded) == output['hash'] else None
        if len(encoded) < output['bytes']:
            low = size + 1
        else:
            high = size - 1


def _replayed(directory, runs, value, page, delivered):
    """Count only confirmed raw bytes of the already authorised original page."""
    original = page['text'].encode('utf-8')
    spans = []
    for row in _reads(directory, runs, target=value):
        try:
            read = evidence.detail(directory.name, row['id'], RuntimeView(), verify_owner=True)
            output = read.get('output') or {}
            if (output.get('state') != 'retained' or output.get('id') != read['id']
                    or type(output.get('bytes')) is not int or not output.get('hash')):
                continue
            event = _tool_event(directory, read)
            start = read['input'].get('after', 0)
            if type(start) is not int or start < 0:
                continue
            result = _raw_segment(value, page, original, start, output)
        except (W.Problem, OSError, ValueError):
            continue
        if event and result:
            end = delivered.segment_end(read, event, result, start)
            if start == 0 and end == len(original):
                return True
            if end > start:
                spans.append((start, end))
    # Overlapping retries cannot fill a hole. Order by byte cursor, not reply time.
    covered = 0
    for start, end in sorted(spans):
        if start > covered:
            return False
        covered = max(covered, end)
    return covered == len(original)


def _fact(directory, root, value, scopes, delivered, runs):
    evidence.check_history_scope(directory.name, root, value, scopes=scopes, archive_dir=directory)
    page = _output(directory, value)
    if not page:
        return None
    raw = json.loads(page['text'])
    # Directory listings, scan progress and attachment text without source
    # coordinates are not versioned code reads.
    if (not isinstance(raw, dict) or not raw.get('text') or not raw.get('revision')
            or not raw.get('path') or type(raw.get('startLine')) is not int):
        return None
    event = _tool_event(directory, value)
    if not event:
        return None
    # check_history_scope already resolved old, automatically selected directories
    # against the saved code page. Never infer one from today's workspace.
    source = value['runId'], value['id'], raw['path'], raw['revision']
    resource_id = (value['impact'].get('resourceId') or value['input'].get('resource_id')
                   or scopes.get('codePages', {}).get(source))
    excerpt = evidence_ranges.select(value, raw, view='bookends')
    first, separator, last = excerpt['text'].partition('\n')

    # Match the complete model-facing page, not just its action ID. A clipped
    # file can still have one fully delivered page. A sameAs pointer cannot.
    wire = source_receipt(raw, value['input'])
    confirmed = (delivered.sent(value, event, wire)
                 or _replayed(directory, runs, value, page, delivered))
    return dict(actionId=value['id'], runId=value['runId'], tool=value['tool'],
                resourceId=resource_id, seq=event['seq'], completed=True,
                evidenceRevision=page['evidenceRevision'], path=excerpt['path'], revision=excerpt['revision'],
                startLine=excerpt['startLine'], endLine=excerpt['endLine'], hasMore=excerpt['hasMore'],
                firstLine=first, lastLine=last if separator else first,
                pageDelivery='confirmed' if confirmed else 'unconfirmed')


def iter_read_facts(session, root, run_ids):
    """Yield recent reads first. The caller selects runs belonging to the logical task.

    'confirmed' proves the exact page reached the model, not that the model
    finished reviewing the file. Missing or inaccessible evidence contributes no text.
    """
    directory = Path(session.dir)
    runs = [run for run in run_ids if isinstance(run, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', run)]
    if not runs or not getattr(session, 'run_id', None):
        return
    owner = current_call() or dict(sessionId=directory.name, runId=session.run_id, role='executor')
    if (owner.get('sessionId') != directory.name or owner.get('runId') != session.run_id
            or owner.get('role', 'executor') != 'executor'):
        return
    token = set_call(owner)
    try:
        _, _, archive = context_archive._owned_history(root)
        if directory.resolve() != archive.resolve():
            return
    except W.Problem:
        return
    finally:
        reset_call(token)

    scopes, delivered = {}, _Delivery(archive)
    for value in _reads(archive, runs):
        token = set_call(owner)
        try:
            fact = _fact(archive, root, value, scopes, delivered, runs)
        except (W.Problem, OSError, ValueError):
            continue
        finally:
            reset_call(token)
        if fact:
            yield fact
