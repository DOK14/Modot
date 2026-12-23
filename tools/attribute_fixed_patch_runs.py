"""Read-only attribution of controlled Electron runs and retained real model checks."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import sys


def load(p, default=None):
    return json.loads(p.read_text(encoding='utf8')) if p.exists() else default


def lines(p):
    return [json.loads(s) for s in p.read_text(encoding='utf8').splitlines() if s.strip()] if p.exists() else []


def observed_checks(directory, events):
    rows=[]
    for e in events:
        if e.get('act')!='action' or e.get('state')!='running' or e.get('tool') not in {'run_project_check','run_scout_probe'}:continue
        key=e['action_id'];o=load(directory/'evidence-output'/(key+'.json'),{})
        value=o.get('receipt',o);p=value.get('process') or {};source=p.get('source') or {}
        t=(value.get('timingsMs') or o.get('timingsMs') or {}).get('sandbox') or p.get('timingsMs') or {}
        rows.append(dict(action=key,role=e.get('role','executor'),tool=e['tool'],at=e['at'],argv=e.get('args',{}).get('argv'),
            run=e.get('run_id'),candidate=e.get('candidateId'),revision=(value.get('verification') or {}).get('revision'),
            scopeReason=e.get('args',{}).get('scope_reason'),purpose=e.get('args',{}).get('purpose','acceptance'),
            material=e.get('args',{}).get('material'),environment=value.get('environment'),
            process=p.get('id'),started=bool(p.get('id')) and source.get('runId') in {None,e.get('run_id')} and source.get('actionId') in {None,key},
            processSourceAction=source.get('actionId'),status=(value.get('verification') or {}).get('status'),
            code=o.get('code'),runtimeMs=t.get('runtimeCopy',0),workspaceMs=t.get('workspaceCopy',0),commandMs=t.get('command',0),
            workspaceReused=t.get('workspaceReused'),candidateDirect=t.get('candidateDirect'),
            diagnostics=value.get('diagnostics') or o.get('diagnostics')))
    return rows


def main():
    out=Path(sys.argv[1]);reports=[]
    for case in load(out/'result.json',[]):
        if case['exit']!=0:continue
        result=case['result'];directory=Path(result['directory']);folder=directory.parents[2]
        events=lines(directory/'events.jsonl');traces=lines(folder/'trace.jsonl');ends=[t for t in traces if t['edge']=='end']
        checks=observed_checks(directory,events);started=[c for c in checks if c['started']]
        ledger=load(folder/'role-state.json',{})
        git=[t for t in ends if t['label']=='git'];invokes=[t for t in ends if t['label']=='invoke']
        # Root git() represents one actual subprocess; safe_git's config subprocesses
        # also go through it. Never count nested safe_git and git twice.
        spans={t['id']:t for t in ends}
        publications=[]
        for t in ends:
            if t['label']=='publish':
                parents=[];p=spans.get(t.get('parent'))
                while p:parents.append(p['label']);p=spans.get(p.get('parent'))
                publications.append(dict(candidateRevision=t.get('revision'),reason=t.get('reason'),final=t.get('final'),
                    provisional=t.get('provisional'),chain=parents,seconds=t['seconds']))
        rows=dict(label=case['label'],attempt=case.get('attempt',case['label']),version=result['version'],scenario=result['scenario'],
            seconds=result.get('seconds'),state=result.get('runtime',{}).get('state'),patchMatch=result.get('patchMatch'),
            rootRequests=sum(r.get('kind')=='request' and r.get('role')=='executor' for r in load(folder/'fixture-actions.json',[])),
            processes=len(started),processesByRole=dict(Counter(c['role'] for c in started)),
            checksRequestedByRole=dict(Counter(c['role'] for c in checks)),
            gitProcesses=len(git),editGitProcesses=sum(sum(t['label']=='git' and t.get('action')==i.get('action') for t in ends) for i in invokes if i.get('operation')=='edit' or i.get('operation')=='write'),
            editSeconds=sum(t['seconds'] for t in invokes if t.get('operation') in {'edit','write'}),
            runtimeSeconds=sum(c['runtimeMs'] for c in started)/1000,
            workspaceSeconds=sum(c['workspaceMs'] for c in started)/1000,
            commandSeconds=sum(c['commandMs'] for c in started)/1000,
            preparedSourceSeconds=sum(t['seconds'] for t in ends if t['label']=='_prepared_source'),
            deliveryWaitSeconds=sum(e.get('elapsedMs',0) for e in events if e.get('act')=='assistant_wait' and e.get('phase')=='delivery')/1000,
            continuationCount=sum(e.get('act')=='execution_continuation' for e in events),
            candidates=[{k:r.get(k) for k in ['id','revision','state','attempts','verdict','reason','finalRequested']} for r in ledger.get('candidates',{}).values()],
            publications=publications,checks=checks)
        reports.append(rows)
    (out/'controlled-attribution.json').write_text(json.dumps(reports,ensure_ascii=False,indent=2),encoding='utf8')
    bench=Path(os.environ['LOCALAPPDATA'])/'harness-public-benchmark/expanded-paired-v1';history=[];waits=[]
    for run in ['run-c3rt6pz0','run-t28g8nsp']:
        for case in (bench/run/'results').glob('l3--*'):
            directory=next((case/'data/runs').glob('app-*'))
            for turn in sorted(case.glob('turn-*')):
                events=load(turn/'events.json',[]);checks=observed_checks(directory,events)
                state=load(directory/'role-runs'/(next((e['run_id'] for e in events if e.get('run_id')),'' )+'.json'),{})
                review_events=[e for e in events if e.get('act')=='review_candidate' or e.get('act')=='role_phase' and e.get('role')=='reviewer']
                for e in events:
                    if e.get('act')=='assistant_wait' and e.get('phase')=='delivery':
                        start=e['at']-e.get('elapsedMs',0)/1000
                        waits.append(dict(sourceRun=run,case=case.name,turn=turn.name,start=start,end=e['at'],seconds=e['elapsedMs']/1000,
                            reviewEvents=[r for r in review_events if start<=r['at']<=e['at']],
                            reviewChecks=[c['action'] for c in checks if c['role']=='reviewer' and start<=c['at']<=e['at']]))
                for c in checks:
                    c.update(sourceRun=run,case=case.name,turn=turn.name,trigger='model tool call: '+c['role'])
                    candidate=state.get('candidates',{}).get(c.get('candidate'),{})
                    c['candidateOrigin']={k:candidate.get(k) for k in ['reason','attempts','state','finalRequested']}
                    prior=[r for r in checks if r['at']<c['at'] and r['role']==c['role'] and r.get('revision')==c.get('revision')]
                    c['sameVersionPriorChecks']=len(prior)
                    c['exactSameArgvPriorActions']=[r['action'] for r in prior if r.get('argv')==c.get('argv')]
                    c['sameInputPriorActions']=[r['action'] for r in prior if r.get('argv')==c.get('argv')
                        and r.get('material')==c.get('material') and r.get('environment')==c.get('environment')]
                    history.append(c)
    (out/'retained-command-lineage.json').write_text(json.dumps(history,ensure_ascii=False,indent=2),encoding='utf8')
    (out/'retained-delivery-waits.json').write_text(json.dumps(waits,ensure_ascii=False,indent=2),encoding='utf8')
    for row in reports:print(json.dumps({k:v for k,v in row.items() if k not in {'checks','publications','candidates'}},ensure_ascii=False))
    for key in sorted({(r['sourceRun'],r['case']) for r in history}):
        rows=[r for r in history if (r['sourceRun'],r['case'])==key and r['started']]
        print('HISTORY',key,'processes',len(rows),dict(Counter(r['role'] for r in rows)),
              'runtime',round(sum(r['runtimeMs'] for r in rows)/1000,3),'workspace',round(sum(r['workspaceMs'] for r in rows)/1000,3))


if __name__=='__main__':main()
