"""Observed recovery/reuse/ownership evidence. Never infer wins from test volume."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from tools.analyze_receipt_comparison import load, records
from tools.report_runtime_slimming import analyze


def report(root):
    result=analyze(root)
    for row in result['rows']:
        folder=root/'results'/row['case']
        events=[e for p in (folder/'data/runs').glob('app-*/events.jsonl') for e in records(p)]
        recovery=[e for e in events if e.get('act')=='provider_recovery']
        row['recoveryStates']=dict(Counter(e.get('state') for e in recovery))
        row['recoveryErrors']=dict(Counter(e.get('errorKind') for e in recovery if e.get('errorKind')))
        row['repairActivity']=dict(Counter(str(e.get('role'))+':'+str(e.get('state')) for e in events if e.get('act')=='repair_activity'))
        processes=[load(p,{}) for p in (folder/'data/runs/workbench/processes').glob('*.json')]
        row['reuseReasons']=dict(Counter(p.get('timingsMs',{}).get('sourceReuseReason','unrecorded') for p in processes))
        row['checksByRole']=dict(Counter(p.get('source',{}).get('role','executor') for p in processes))
        row['directReuseByRole']=dict(Counter(p.get('source',{}).get('role','executor') for p in processes if p.get('timingsMs',{}).get('sourceDirectReused')))
    audit=load(root/'source-audit.json',{})
    changed=[]
    for name,digest in audit.get('frozen',{}).items():
        if hashlib.sha256((root/'benchmark-core'/name).read_bytes()).hexdigest()!=digest:changed.append(name)
    result['frozenSourceChanges']=changed
    source=Path(audit.get('sourceRoot',Path(__file__).resolve().parents[1]))
    result['workingTreeChangesSinceFreeze']=[name for name,digest in audit.get('frozen',{}).items()
        if hashlib.sha256((source/name).read_bytes()).hexdigest()!=digest]
    result['limits']=['Single real repeat; model decisions vary.',
        'Preparation is cumulative work and overlaps wall time.',
        'Ownership prevents duplicate writes only when the executor supplies the original issue_id.',
        'Completed checks and independently closed defects remain separate.',
        'Provider-reported token usage may omit interrupted requests; it is not a billing total.']
    (root/'recovery-reuse-evidence.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    return result


if __name__=='__main__':
    print(json.dumps(report(Path(sys.argv[1])),ensure_ascii=False,indent=2))
