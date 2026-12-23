"""Read-only preparation and finalization evidence; no prompts or credentials."""
from collections import Counter
import json
from pathlib import Path
import sys
from tools.analyze_receipt_comparison import load, records


def analyze(root):
    rows=[]
    for folder in sorted((root/'results').glob('l3--*')):
        apps=list((folder/'data/runs').glob('app-*'))
        events=[e for app in apps for e in records(app/'events.jsonl')]
        processes=[load(p,{}) for p in (folder/'data/runs/workbench/processes').glob('*.json')]
        processes=[p for p in processes if p.get('timingsMs')]
        reused=[p for p in processes if p['timingsMs'].get('sourceDirectReused')]
        by_role={}
        for role in ('executor','reviewer','planner'):
            group=[p for p in processes if p.get('source',{}).get('role','executor')==role]
            by_role[role]=dict(checks=len(group),
                preparationSeconds=round(sum(p['timingsMs'].get('workspaceCopy',0)+p['timingsMs'].get('runtimeCopy',0) for p in group)/1000,3),
                commandSeconds=round(sum(p['timingsMs'].get('command',0) for p in group)/1000,3))
        rows.append(dict(case=folder.name, processTotals=by_role,
            sourceDirectReuse=len(reused), reusedSourcePreparationMs=[p['timingsMs'].get('workspaceCopy') for p in reused],
            legacyLimitDenials=sum(e.get('state')=='cancelled_before_start' and 'verification_scope' in str(e) for e in events),
            closingWindows=sum(e.get('act')=='review_conclusion_window' for e in events),
            patchSubmissions=sum(e.get('tool')=='publish_repair_patch' and e.get('state')=='completed' for e in events),
            stops=[dict(status=e.get('status'),why=e.get('why')) for e in events if e.get('act')=='end']))
    return dict(run=str(root), rows=rows, note='Preparation is cumulative role work, overlaps wall time; reuse counts only protected versioned source.')


if __name__=='__main__':
    root=Path(sys.argv[1])
    result=analyze(root)
    if '--live' not in sys.argv:
        (root/'runtime-slimming-evidence.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
