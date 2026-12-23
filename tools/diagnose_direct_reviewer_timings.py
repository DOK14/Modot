"""Replay retained traces only: no model calls, checks, or product mutations."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
from tools.analyze_receipt_comparison import load, records


def timeline(events):
    intervals=[]; actions={}; model=None
    for e in events:
        at=e.get('at',0)
        if e.get('act')=='context_request' and e.get('role')=='executor': model=at
        if e.get('act')=='llm' and model is not None:
            intervals.append((model,at,'executor_model'));model=None
        if e.get('act')=='action' and e.get('role','executor')=='executor':
            key=e.get('action_id')
            if e.get('state')=='running':actions[key]=e
            elif key in actions:
                s=actions.pop(key); intervals.append((s['at'],at,'executor_tool'))
        if e.get('act')=='assistant_wait' and e.get('role')=='reviewer' and e.get('elapsedMs') is not None:
            intervals.append((at-e['elapsedMs']/1000,at,'review_wait'))
    lo=min(e['at'] for e in events);hi=max(e['at'] for e in events)
    cuts=sorted(set([lo,hi]+[max(lo,min(hi,t)) for a,b,_ in intervals for t in (a,b)]))
    parts=Counter()
    for a,b in zip(cuts,cuts[1:]):
        mid=(a+b)/2
        labels={kind for x,y,kind in intervals if x<=mid<y}
        kind=next((k for k in ['executor_tool','executor_model','review_wait'] if k in labels),'other')
        parts[kind]+=b-a
    return {k:round(v,3) for k,v in parts.items()}


def run(root):
    rows=[]
    for folder in sorted((root/'results').glob('l3--django*')):
        app=next((folder/'data/runs').glob('app-*'))
        for turn in sorted(folder.glob('turn-*')):
            events=load(turn/'events.json',[]);starts={};checks=[];models=Counter();reviews=[]
            for e in events:
                if e.get('act')=='context_request':models[e.get('role')]+=1
                if e.get('act')=='review_candidate': reviews.append({k:e.get(k) for k in ['at','state','candidateId','verdict','reason','elapsedMs'] if k in e})
                if e.get('act')!='action':continue
                key=e.get('action_id')
                if e.get('state')=='running':starts[key]=e;continue
                s=starts.get(key,{})
                if s.get('tool') not in ['run_project_check','run_scout_probe']:continue
                o=load(app/'evidence-output'/(key+'.json'),{})
                p=o.get('process') or o.get('receipt',{}).get('process') or {}
                argv=s.get('args',{}).get('argv')
                text=str(o.get('text','') or o.get('output',''))
                checks.append(dict(at=s['at'],end=e['at'],role=s.get('role'),tool=s['tool'],args=s.get('args'),
                    actionId=key,seconds=round(e['at']-s['at'],3),ok=o.get('ok'),code=o.get('code'),error=o.get('error'),
                    verification=o.get('verification'),processId=p.get('id'),timings=p.get('timingsMs'),
                    textTail=text[-1100:],diagnostics=o.get('diagnostics')))
            rows.append(dict(turn=turn.name,execution=load(turn/'execution.json',{}),exclusive=timeline(events),
                models=dict(models),checks=checks,reviews=reviews))
    result=dict(run=str(root),turns=rows,notice='Exclusive partition only for observed root timeline; background workers overlap it. Other includes coordination, snapshots, event gaps and stop bookkeeping, not all idle.')
    (root/'django-cost-diagnosis.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    for r in rows:
        print(json.dumps(dict(turn=r['turn'],seconds=r['execution']['seconds'],exclusive=r['exclusive'],models=r['models']),ensure_ascii=False))
        for c in r['checks']:
            print(json.dumps({k:c[k] for k in ['role','actionId','seconds','ok','code','processId','timings','error']},ensure_ascii=False))
    return result


if __name__=='__main__':
    root=Path(sys.argv[1]).resolve()
    if '--assert-handoff' in sys.argv:
        folder=root/'results/l3--sphinx-doc__sphinx-10673--1'
        app=next((folder/'data/runs').glob('app-*'));events=records(app/'events.jsonl')
        checks=[e for e in events if e.get('act')=='action' and e.get('tool')=='run_repair_check' and e.get('state')=='completed']
        assert checks,'fixture missing actual repair check'
        last=checks[-1]
        requests=[e for e in events if e.get('act')=='context_request' and e.get('role')=='reviewer' and e['at']>last['at']]
        assert requests,'fixture missing continuation'
        names=load(app/'context-requests'/(requests[0]['snapshot_id']+'.json'))['toolNames']
        assert 'publish_repair_patch' in names, 'REPRODUCED: successful repair self-check followed by closing context without publish_repair_patch; available='+str(names)
    else:run(root)
