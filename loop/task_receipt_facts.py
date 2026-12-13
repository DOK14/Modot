"""Recover authorised source-page facts for the selected task, without reopening its files."""

import json
from pathlib import Path
import re

from . import context_archive, context_evidence, evidence, evidence_ranges, workbench as W
from .code_service import RuntimeView
from .context_manager import fingerprint
from .filelock import read_text
from .tool_results import source_receipt
from .tools import current_call, reset_call, set_call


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
