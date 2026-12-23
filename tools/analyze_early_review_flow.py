"""Read-only attribution of preparation, review identities and blueprint use.

Can inspect a live frozen run; only writes analysis JSON in its run directory.
"""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys

from tools.analyze_receipt_comparison import load, records, union


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def inspect(folder):
    app = next((folder/'data/runs').glob('app-*'), None)
    if app is None:
        return {}
    events = []
    for line in (app/'events.jsonl').read_text(encoding='utf8').splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    base = events[0]['at'] if events else 0
    starts = {}
    actions = []
    processes = {}
    model = defaultdict(lambda: dict(calls=0, seconds=0))
    reviews = {}
    attempts = []
    active_attempts = {}
    prep_times = {}
    blueprints = []
    deliveries = []
    for e in events:
        act = e.get('act')
        cid = e.get('candidateId')
        pid = e.get('preparationId')
        if act == 'role_usage':
            group = ('preparation' if pid else 'review' if e.get('role') == 'reviewer' else e.get('role','executor'))
            row = model[group]
            row['calls'] += 1
            row['seconds'] += (e.get('elapsedMs') or 0)/1000
        if act == 'role_phase' and e.get('role') == 'reviewer' and e.get('state') == 'running':
            if cid:
                reviews.setdefault(cid, {})['started'] = e['at']
                attempt = dict(candidateId=cid, runId=e.get('run_id'), attemptId=e.get('attempt_id'), started=e['at'])
                attempts.append(attempt)
                active_attempts[cid] = attempt
            elif pid:
                prep_times[pid] = dict(started=e['at'])
        if act == 'review_preparation':
            prep_times.setdefault(pid, {}).update(finished=e['at'], state=e.get('state'))
        if act == 'review_candidate':
            row = reviews.setdefault(cid, {})
            if e.get('state') == 'queued':
                row.setdefault('queued', e['at'])
            elif e.get('state') in {'completed','failed','paused','timed_out','superseded'}:
                row.update(finished=e['at'], state=e['state'], verdict=e.get('verdict'))
                if cid in active_attempts:
                    active_attempts.pop(cid).update(finished=e['at'], state=e['state'], verdict=e.get('verdict'))
        if act in {'role_feedback','review_feedback_handled','background_plan_delivery','review_finding'}:
            deliveries.append({k:v for k,v in e.items() if k in {'act','candidateId','findingActionId','itemId','workItemId','planId','decision','delivery','at'}})
        if act != 'action':
            continue
        aid = e.get('action_id')
        if e.get('state') == 'running':
            starts[aid] = e
            continue
        start = starts.pop(aid, None)
        if not start:
            continue
        args = start.get('args') or {}
        result = load(app/'evidence-output'/(aid+'.json'), {})
        if not isinstance(result, dict):
            result = {}
        kind = 'preparation' if start.get('preparationId') else start.get('role','executor')
        process = result.get('process') or (result.get('receipt') or {}).get('process') or {}
        verification = result.get('verification') or {}
        argv = args.get('argv') or []
        row = dict(actionId=aid, seq=start.get('seq'), runId=start.get('run_id'),
                   start=start['at']-base, end=e['at']-base, seconds=round(e['at']-start['at'],3),
                   role=start.get('role','executor'), kind=kind, tool=start.get('tool'),
                   candidateId=start.get('candidateId'), preparationId=start.get('preparationId'),
                   resourceId=args.get('resource_id'), code=result.get('code'), ok=result.get('ok'),
                   verification=verification, processId=process.get('id'), material=args.get('material'),
                   publishedMaterial=result.get('material') if start.get('tool') == 'publish_review_fixture' else None,
                   command=digest(argv) if argv else None, commandLabel=argv[:2],
                   environmentRequested=args.get('environment_id'), environmentActual=process.get('environmentId'),
                   reusedReceipt=result.get('reused') is True, sourceVersion=args.get('source_version','candidate'),
                   timings=process.get('timingsMs') or {})
        actions.append(row)
        if process.get('id') and start.get('tool') in {'run_project_check','run_scout_probe'}:
            old = processes.get(process['id'])
            if old is None or len(json.dumps(row['timings'])) > len(json.dumps(old['timings'])):
                processes[process['id']] = row
        if start.get('tool') == 'update_task_blueprint':
            blueprints.append(dict(at=row['start'], runId=row['runId'], ok=result.get('ok'),
                                   blueprint=result.get('blueprint') or args))
    states = []
    candidates = []
    preparations = []
    investigations = []
    for path in sorted((app/'role-runs').glob('*.json')):
        state = load(path,{})
        if not state.get('runId') or path.stem != state['runId']:
            continue
        states.append(dict(runId=state['runId'], state=state.get('state'), blueprint=state.get('blueprint')))
        for c in state.get('candidates',{}).values():
            timing = reviews.get(c['id'],{})
            candidates.append(dict(stateFile=path.name, id=c['id'], snapshot=c.get('snapshot'), revision=c.get('revision'),
                resourceId=c['resourceId'], unitId=c.get('unitId'), criteria=c.get('criteria'),
                criteriaIdentity=[(i.get('id'),i.get('revision')) for i in c.get('criteria',[])],
                criteriaDigest=digest(c.get('criteria',[])), state=c.get('state'), verdict=c.get('verdict'),
                reason=c.get('reason'), provisional=c.get('provisional'), final=c.get('finalRequested'),
                attempts=c.get('attempts'), queueSeconds=round(timing['started']-timing['queued'],3) if 'started' in timing and 'queued' in timing else None,
                activeSeconds=round(timing['finished']-timing['started'],3) if 'started' in timing and 'finished' in timing else None,
                checks=c.get('checks',{}), findings=c.get('findings',{}), report=c.get('text','')))
        for c in state.get('reviewPreparation',{}).values():
            preparations.append(dict(stateFile=path.name, **{k:c.get(k) for k in ('id','runId','revision','state','text','checks')}))
        for c in state.get('plans',[]):
            investigations.append(dict(stateFile=path.name, **{k:c.get(k) for k in
                ('id','state','question','automatic','blueprintRevision','blocker','needsRecheck','changedPaths','text','deliveredRun','investigationReport')}))
    # Only compare distinct candidate identities, not restored copies of a row.
    distinct = {c['id']:c for c in candidates}
    grouped = defaultdict(list)
    for c in distinct.values():
        grouped[(c['resourceId'],c['revision'],c['unitId'])].append(c)
    duplicate_reviews = []
    for rows in grouped.values():
        if len(rows) < 2:
            continue
        identity_same = len({digest(r['criteriaIdentity']) for r in rows}) == 1
        content_same = len({r['criteriaDigest'] for r in rows}) == 1
        duplicate_reviews.append(dict(revision=rows[0]['revision'], candidateIds=[r['id'] for r in rows],
            sameCriteriaIdentity=identity_same, sameCriteriaContent=content_same,
            classification='same_contract' if content_same else 'identity_text_drift' if identity_same else 'different_contract',
            activeSeconds=sum(r['activeSeconds'] or 0 for r in rows)))
    repeated_commands = []
    groups = defaultdict(list)
    for p in processes.values():
        groups[(p['role'],p['kind'],p['verification'].get('revision'),p['command'],digest(p['material']),p['sourceVersion'])].append(p)
    for rows in groups.values():
        if len(rows)>1:
            repeated_commands.append(dict(role=rows[0]['role'],kind=rows[0]['kind'],revision=rows[0]['verification'].get('revision'),
                command=rows[0]['command'],commandLabel=rows[0]['commandLabel'],processes=[r['processId'] for r in rows],
                environments=[r['environmentActual'] for r in rows],
                workspaceSeconds=sum(r['timings'].get('workspaceCopy',0) for r in rows)/1000))
    process_groups = defaultdict(list)
    for p in processes.values():
        process_groups[p['kind']].append(p)
    costs = {kind:dict(processes=len(rows),explicitEnvironmentCalls=sum(p['environmentRequested'] is not None for p in rows),
        workspaceReused=sum(bool(p['timings'].get('workspaceReused')) for p in rows),
        seconds={k:round(sum(p['timings'].get(k,0) for p in rows)/1000,3) for k in
                 ('runtimeCopy','workspaceCopy','validationAndSpawn','command','cleanup')}) for kind,rows in process_groups.items()}
    material_flow = []
    for a in actions:
        if a.get('publishedMaterial'):
            uses = [r for r in actions if r.get('material') == a['publishedMaterial']]
            material_flow.append(dict(material=a['publishedMaterial'], creator=a['kind'], createdAt=a['start'],
                uses=[dict(kind=r['kind'],tool=r['tool'],at=r['start'],revision=r['verification'].get('revision'),
                           processId=r['processId'],ok=r['ok']) for r in uses]))
    return dict(app=str(app), case=folder.name, states=states, blueprints=blueprints, preparations=preparations,
        investigations=investigations, candidates=candidates, duplicateReviews=duplicate_reviews,
        repeatedCommands=repeated_commands, reviewAttempts=attempts, preparationTimings=prep_times,
        preparationActiveSeconds=union([(p['started'],p['finished']) for p in prep_times.values() if p.get('started') and p.get('finished')]),
        model={k:dict(v,seconds=round(v['seconds'],3)) for k,v in model.items()},
        costs=costs, actions=actions, deliveries=deliveries, materialFlow=material_flow,
        notes=['Live files may be incomplete; partial observations are not final scores.',
               'Same command/code is not automatically redundant: inspect environment state, evidence and new requirements.',
               'Review identity grouping excludes distinct acceptance units; restore rows are not separate reviews.'])


def main():
    root = Path(sys.argv[1]).resolve()
    result = dict(run=str(root), cases=[inspect(folder) for folder in sorted((root/'results').glob('l3--*'))])
    (root/'early-review-flow.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps([dict(case=r.get('case'),blueprints=len(r.get('blueprints',[])),preparations=len(r.get('preparations',[])),
        duplicateReviews=r.get('duplicateReviews'),costs=r.get('costs'),model=r.get('model')) for r in result['cases']],ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
