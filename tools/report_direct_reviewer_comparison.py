"""Read-only direct-repair and waiting evidence; safe compact live progress."""
from collections import Counter
import json
from pathlib import Path
import sys
import time
from tools.analyze_receipt_comparison import load, records, union


def analyze(root):
    rows = []
    for folder in sorted((root/'results').glob('*--*--1')):
        row = dict(case=folder.name, result=load(folder/'result.json', {}), turns=[])
        for turn in sorted(folder.glob('turn-*')):
            execution = load(turn/'execution.json', {})
            row['turns'].append({k: execution.get(k) for k in ('turn','state','seconds','stopConfirmed','lateActions','unsettled')})
        app = next((folder/'data/runs').glob('app-*'), None)
        if app:
            events = records(app/'events.jsonl')
            starts = [e for e in events if e.get('act')=='action' and e.get('state')=='running']
            row['tools'] = dict(Counter(e.get('role','executor')+':'+e.get('tool','') for e in starts))
            states = [load(p,{}) for p in (app/'role-runs').glob('*.json')]
            states = [s for s in states if s.get('runId') and 'candidates' in s]
            grants, patches = {}, {}
            for state in states:
                grants.update(state.get('assistantRepairs',{}).get('grants',{}))
                patches.update(state.get('assistantRepairs',{}).get('patches',{}))
            row['automaticScopes'] = sum(g.get('mode')=='task' for g in grants.values())
            row['patches'] = [dict(id=p['id'], candidateId=p['candidateId'], paths=[f['path'] for f in p['files']],
                decision=p.get('decision'), application=p.get('application'), checks=len(p.get('checks',{}))) for p in patches.values()]
            waits, intervals = {}, []
            wait_by_phase = Counter()
            for e in events:
                if e.get('act')!='assistant_wait': continue
                key=(e.get('run_id'), e.get('phase'), e.get('role'))
                if e.get('state')=='waiting': waits[key]=e['at']
                if e.get('elapsedMs') is not None:
                    wait_by_phase[e.get('phase','unknown')]+=(e['elapsedMs']/1000)
                    a=waits.pop(key,e['at']-e['elapsedMs']/1000)
                    intervals.append((a,e['at']))
            row['waitSecondsByPhase'] = {k:round(v,3) for k,v in wait_by_phase.items()}
            row['waitUnionSeconds'] = union(intervals)
            row['openWaits'] = [dict(run=k[0],phase=k[1],since=v) for k,v in waits.items()]
            row['earlyCompletionPauses'] = [dict(at=e['at'],why=e.get('why')) for e in events if e.get('act')=='end' and '完整交付声明' in str(e.get('why'))]
            row['lastActivitySecondsAgo'] = round(time.time()-events[-1]['at'],1) if events else None
            row['lastActions'] = [dict(role=e.get('role'),tool=e.get('tool')) for e in starts[-3:]]
            row['lastEnds'] = [dict(status=e.get('status'),why=e.get('why')) for e in events if e.get('act')=='end'][-3:]
        rows.append(row)
    return dict(run=str(root), rows=rows)


if __name__ == '__main__':
    root=Path(sys.argv[1]).resolve()
    result=analyze(root)
    if '--live' not in sys.argv:
        (root/'direct-reviewer-flow.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    for r in result['rows']:
        print(json.dumps({k:v for k,v in r.items() if k not in {'result','tools','patches'}},ensure_ascii=False))
