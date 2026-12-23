"""Read-only trace supplement for the unchanged Flash two-task protocol."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from tools.analyze_receipt_comparison import load, records
from tools.report_direct_reviewer_comparison import analyze


def report(root):
    result=analyze(root)
    for row in result['rows']:
        folder=root/'results'/row['case']
        app=next((folder/'data/runs').glob('app-*'),None)
        if app is None:
            continue
        events=records(app/'events.jsonl')
        processes=[load(p,{}) for p in (folder/'data/runs/workbench/processes').glob('*.json')]
        processes=[p for p in processes if p.get('kind')=='check' and p.get('timingsMs')]
        by_role={}
        signatures=Counter()
        for role in ('executor','reviewer','planner'):
            selected=[p for p in processes if p.get('source',{}).get('role','executor')==role]
            by_role[role]=dict(checks=len(selected),directReuse=sum(bool(p['timingsMs'].get('sourceDirectReused')) for p in selected),
                preparationSeconds=round(sum(p['timingsMs'].get('workspaceCopy',0)+p['timingsMs'].get('runtimeCopy',0) for p in selected)/1000,3),
                commandSeconds=round(sum(p['timingsMs'].get('command',0) for p in selected)/1000,3),
                components={key:round(sum(p['timingsMs'].get(key,0) for p in selected)/1000,3)
                    for key in ('profile','runtimeCopy','sourceSync','materialStage','sourcePermissions','sourceAccounting','cleanup')})
        for p in processes:
            signatures[(p.get('source',{}).get('role','executor'),p.get('revision'),json.dumps(p.get('argv'),ensure_ascii=False))]+=1
        row['checksByRole']=by_role
        row['sourceReuseReasons']=dict(Counter(p['timingsMs'].get('sourceReuseReason','unrecorded') for p in processes))
        row['sourceReuseFallbacks']=dict(Counter(p['timingsMs'].get('reuseFallback','none') for p in processes))
        row['sourceModes']=dict(Counter(p['timingsMs'].get('sourceMode','unrecorded') for p in processes))
        row['checkProcesses']=[dict(id=p['id'],role=p.get('source',{}).get('role','executor'),
            actionId=p.get('source',{}).get('actionId'),revision=p.get('revision'),
            argv=p.get('argv'),state=p.get('state'),timingsMs=p['timingsMs']) for p in processes]
        row['repeatedRoleVersionCommand']=[dict(role=k[0],revision=k[1],argv=json.loads(k[2]),processes=n)
            for k,n in signatures.items() if n>1]
        starts={e['action_id']:e for e in events if e.get('act')=='action' and e.get('state')=='running'}
        fixes=[]
        for ident,e in starts.items():
            if e.get('tool') not in {'edit_repair_file','run_repair_check','publish_repair_patch','apply_assistant_patch',
                                     'verify_candidate_code_defect','edit_project_file','write_project_file'}:
                continue
            out=load(app/'evidence-output'/(ident+'.json'),{})
            args=e.get('args',{})
            fixes.append(dict(actionId=ident,role=e.get('role','executor'),tool=e['tool'],at=e.get('at'),
                path=args.get('relative_path'),itemId=args.get('item_id') or args.get('issue_id'),
                ok=out.get('ok'),code=out.get('code'),patchId=out.get('patchId'),verification=out.get('verification')))
        row['repairActions']=fixes
        row['preventedDuplicateRepairs']=sum(r.get('code') in {'repair_already_on_main','repair_pending_verification','repair_in_progress'} for r in fixes)
        row['patchHandoffs']=[]
        for e in events:
            if e.get('act')!='assistant_patch_ready':continue
            context=next((v for v in events if v.get('act')=='context_request'
                and v.get('role')=='executor' and v['at']>e['at']),None)
            applied=next((v for v in events if v.get('act')=='assistant_patch_applied'
                and v.get('patchId')==e.get('patchId')),None)
            row['patchHandoffs'].append(dict(patchId=e.get('patchId'),readyAt=e['at'],
                nextExecutorContextAt=context['at'] if context else None,
                nextExecutorContextSeconds=round(context['at']-e['at'],3) if context else None,
                appliedSeconds=round(applied['at']-e['at'],3) if applied else None,
                notice='Context timing is recorded; metadata snapshots do not retain full prompt text.'))
        row['roleRuns']=[]
        for file in sorted((app/'role-runs').glob('*.json'),key=lambda p:p.stat().st_mtime):
            state=load(file,{})
            if not state.get('runId') or 'candidates' not in state:continue
            row['roleRuns'].append(dict(runId=state['runId'],completion=state.get('completion'),
                defects=[{k:item.get(k) for k in ('id','text','state','revision','candidateId','repair','verifiedCandidateId','verifiedRevision','verifiedActionId')}
                    for item in state.get('workQueue',{}).get('items',{}).values() if item.get('kind')=='defect']))
    audit=load(root/'source-audit.json',{})
    result['frozenSourceChanges']=[name for name,digest in audit.get('frozen',{}).items()
        if hashlib.sha256((root/'benchmark-core'/name).read_bytes()).hexdigest()!=digest]
    result['notes']=['Processes count actual isolated checks, not cached tool receipts.',
        'Preparation sums runtimeCopy+workspaceCopy; profile/spawn/cleanup and candidate sealing are separate, not zero.',
        'A repeated role/version/command is a diagnostic lead, not automatically redundant work.',
        'Sequential generations of a defect must be read together; independent verification is distinct from edit success.',
        'Compare one repeat only; no causal or stable win-rate inference.']
    (root/'review-slimming-evidence.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps([dict(case=r['case'],checksByRole=r.get('checksByRole'),wait=r.get('waitSecondsByPhase'),
        prevented=r.get('preventedDuplicateRepairs'),patches=r.get('patches')) for r in result['rows']],ensure_ascii=False,indent=2))
    return result


if __name__=='__main__':report(Path(sys.argv[1]))
