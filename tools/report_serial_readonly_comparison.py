"""Read-only wall-clock stage accounting for the new serial review mode."""
import json
from pathlib import Path
import sys
from collections import Counter
from tools.report_role_history_comparison import records, load


def main():
    root=Path(sys.argv[1]); rows=[]
    for folder in sorted((root/'results').glob('l3--*--1')):
        turns=[]
        for directory in sorted((folder/'data/runs').glob('app-*')):
            events=records(directory/'events.jsonl')
            runs={e.get('run_id') for e in events if e.get('run_id')}
            for run in runs:
                es=[e for e in events if e.get('run_id')==run]
                starts=[e['at'] for e in es if e.get('act')=='role_phase' and e.get('role')=='executor' and e.get('state')=='running']
                settled=[e['at'] for e in es if e.get('act')=='execution_settled']
                if not starts:continue
                ledger=load(directory/'role-runs'/(run+'.json'),{})
                review=ledger.get('serialReview',{})
                snapshots=[load(f,{}) for f in (directory/'context-requests').glob('*.json')]
                systems={role:len({s['systemVersion'] for s in snapshots if s.get('runId')==run and s.get('role')==role}) for role in ('executor','planner','reviewer')}
                turns.append(dict(runId=run,executorSeconds=round(max(settled)-min(starts),3) if settled else None,
                    readonlyReviewSeconds=round(review['finished']-review['started'],3) if review.get('finished') else None,
                    readonlyReviewState=review.get('state','not_run'),reviewReport=review.get('text'),
                    verification=ledger.get('executorChecks',{}).get('status'),systemVersions=systems,
                    compactions=dict(Counter(e.get('role','executor') for e in es if e.get('act')=='context_compaction' and e.get('state')=='completed'))))
        rows.append(dict(case=folder.name,turns=turns))
    result=dict(rows=rows,notes=['Executor seconds include model/tools and final evidence projection through execution_settled.',
        'Read-only review is serial and included in total request duration, not subtracted to claim a speedup.',
        'Normal end is not proof of test success; use the external scores.'])
    (root/'serial-readonly-stages.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
