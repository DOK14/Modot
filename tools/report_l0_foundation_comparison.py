"""Read-only report facts for the frozen Codex/Flash versus native L0 run."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

from tools.analyze_receipt_comparison import load, records
from tools.report_role_history_comparison import usage, assistant_details, codex_usage
from tools.report_light_file_comparison import supplement


def main():
    root = Path(sys.argv[1])
    rows = []
    for folder in sorted((root/'results').glob('*--*--1')):
        group, case, _ = folder.name.split('--')
        result = load(folder/'result.json', {})
        row = dict(group=group, case=case, result=result)
        if group == 'l0':
            events = []
            states = []
            for directory in (folder/'data/runs').glob('app-*'):
                events.extend(records(directory/'events.jsonl'))
                state = load(directory/'session.json', {})
                states.append({k:state.get(k) for k in ('run_id','status','taskInput','executorCompletion')})
            events.sort(key=lambda e:e.get('at',0))
            row.update(roles=usage(events), sessions=states, **assistant_details(folder,events))
            row['turnCosts'] = [supplement(folder,turn) for turn in sorted(folder.glob('turn-*'))
                                if (turn/'execution.json').exists()]
            row['helperCalls'] = sum(row['roles'][role]['requests'] for role in ('planner','reviewer'))
            row['coordinatorLedgers'] = sum(len(list(d.glob('role-runs/*.json'))) for d in (folder/'data/runs').glob('app-*'))
            process = {}
            for turn in row['turnCosts']:
                process.update({p['id']:p for p in turn.get('processes',[])})
            row['processes'] = list(process.values())
            row['preparationSeconds'] = round(sum(sum((p.get('timingsMs') or {}).get(k,0)
                for k in ('profile','runtimeCopy','workspaceCopy','validationAndSpawn')) for p in process.values())/1000,3)
            row['commandSeconds'] = round(sum((p.get('timingsMs') or {}).get('command',0) for p in process.values())/1000,3)
            row['toolErrors'] = dict(sum((Counter(t['toolErrors']) for t in row['turnCosts']),Counter()))
        else:
            row['usage'] = codex_usage(folder)
        rows.append(row)
    audit=load(root/'source-audit.json',{})
    changed=[]
    for name,digest in audit.get('frozen',{}).items():
        for label,base in [('workspace',Path(audit['sourceRoot'])),('frozen',root/'benchmark-core')]:
            if hashlib.sha256((base/name).read_bytes()).hexdigest()!=digest:
                changed.append(label+':'+name)
    output=dict(run=str(root),sourceChanged=changed,rows=rows,
        notes=['Codex is the existing CLI configured for the same Flash, not a desktop UI run.',
               'L0 call attempts and Codex returned token_count events have different counting boundaries.',
               'Preparation is profile+runtimeCopy+workspaceCopy+validationAndSpawn; sourceSync is a child, not added twice.',
               'Normal runtime completion does not imply accepted output or complete test coverage.',
               'One run per case is not a stable win-rate estimate.'])
    (root/'l0-foundation-diagnostics.json').write_text(json.dumps(output,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps(dict(run=str(root),sourceChanged=changed,rows=[dict(group=r['group'],case=r['case'],
        targets=sum(t.get('score',{}).get('targets',0) for t in r['result'].get('turns',[])),
        regressions=sum(t.get('score',{}).get('regressions',0) for t in r['result'].get('turns',[])),
        states=[t['state'] for t in r['result'].get('turns',[])],
        seconds=sum(t['seconds'] for t in r['result'].get('turns',[]))) for r in rows]),ensure_ascii=False))


if __name__=='__main__':
    main()
