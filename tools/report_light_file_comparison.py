"""Read-only detailed costs for the real frozen Modot/Codex comparison."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

from tools.analyze_receipt_comparison import analyze, load, records, union
from tools.report_receipt_comparison import total


def supplement(folder, turn):
    events=load(turn/'events.json',[])
    directory=next((folder/'data/runs').glob('app-*'),None)
    starts={};counts=Counter();errors=Counter();git=defaultdict(lambda:dict(calls=0,seconds=0,receipts=0))
    intervals=[];model_start={};model_intervals=defaultdict(list);usage_seconds=defaultdict(float)
    processes={};capturing=[];edit_results=[];candidate_events=[]
    for e in events:
        act=e.get('act');role=e.get('role','executor');at=e.get('at',0)
        if act=='context_request':model_start[role]=at
        if act=='llm' and 'executor' in model_start:
            model_intervals['executor'].append((model_start.pop('executor'),at))
        if act=='role_usage':
            usage_seconds[role]+=(e.get('elapsedMs') or 0)/1000
            model_start.pop(role,None)
        if act=='review_candidate':
            candidate_events.append({k:e.get(k) for k in ('at','candidateId','state','verdict','error') if k in e})
        if act!='action':continue
        key=e.get('action_id')
        if e.get('state')=='running':
            starts[key]=e;counts[role+':'+e.get('tool','')]+=1
            continue
        prior=starts.pop(key,None)
        if not prior:continue
        intervals.append((prior['at'],at))
        out=load(directory/'evidence-output'/(key+'.json'),{}) if directory else {}
        if not isinstance(out,dict):continue
        name=prior.get('tool','');args=prior.get('args') or {}
        if out.get('code'):errors[role+':'+name+':'+str(out['code'])]+=1
        costs=out.get('operationCosts')
        if isinstance(costs,dict):
            row=git[role+':'+name];row['calls']+=costs.get('gitProcesses',0)
            row['seconds']+=costs.get('gitSeconds',0);row['receipts']+=1
        if name in {'edit_project_file','write_project_file','undo_own_project_write','restore_project_file'}:
            edit_results.append(dict(role=role,tool=name,ok=out.get('ok'),code=out.get('code'),
                                     path=args.get('relative_path'),seconds=round(at-prior['at'],3),costs=costs))
        if name=='run_project_check' and args.get('capture_changes'):
            capturing.append(dict(role=role,action=key,seconds=round(at-prior['at'],3)))
        for value in (out,out.get('receipt',{})):
            if not isinstance(value,dict):continue
            p=value.get('process') or {}
            if p.get('id'):
                processes[p['id']]=dict(id=p['id'],role=(p.get('source') or {}).get('role',role),
                    argv=p.get('argv'),state=p.get('state'),exitCode=p.get('exitCode'),
                    verification=value.get('verification') or out.get('verification'),timingsMs=p.get('timingsMs'))
    execution=load(turn/'execution.json',{})
    return dict(turn=execution.get('turn'),state=execution.get('state'),seconds=execution.get('seconds'),
                questionClassifications=Counter(r['classification'] for r in execution.get('replies',[])),
                avoidablePauses=sum(bool(r.get('avoidablePause')) for r in execution.get('replies',[])),
                toolCounts=dict(counts),toolErrors=dict(errors),toolActiveUnionSeconds=union(intervals),
                completedExecutorModelIntervalSeconds=union(model_intervals['executor']),
                helperModelResponseSeconds=dict(usage_seconds),unfinishedModelRoles=list(model_start),
                gitCostsWithinReceipts=dict(git),fileOperations=edit_results,writebackCommands=capturing,
                processes=list(processes.values()),candidateEvents=candidate_events,
                executorVerification=[e for e in events if e.get('act')=='executor_verification'],
                publicRunIds=list(dict.fromkeys(e['run_id'] for e in events if e.get('act')=='run_config')),
                endReasons=[e.get('why') for e in events if e.get('act')=='end'],
                stopConfirmed=execution.get('stopConfirmed'),lateActions=execution.get('lateActions'),
                unsettled=execution.get('unsettled'))


def main():
    root=Path(sys.argv[1]).resolve()
    phases=analyze(root)
    rows=[]
    for row in phases['runs']:
        folder=root/'results'/f"{row['group']}--{row['case']}--1"
        value=total(row)
        if row['group']=='l3':
            value['reportedInputLowerBound']=sum(t['rootTokenUsageReported']['input'] +
                sum(v['input'] for v in t.get('assistantTokenUsageReported',{}).values()) for t in row['turns'])
            value['reportedOutputLowerBound']=sum(t['rootTokenUsageReported']['output'] +
                sum(v['output'] for v in t.get('assistantTokenUsageReported',{}).values()) for t in row['turns'])
            value['usageIncompleteCalls']=sum(t['rootTokenUsageReported'].get('unknownCalls',0) +
                sum(v.get('unknownCalls',0) for v in t.get('assistantTokenUsageReported',{}).values()) for t in row['turns'])
        extra=[supplement(folder,t) for t in sorted(folder.glob('turn-*'))] if row['group']=='l3' else []
        rows.append(dict(group=row['group'],case=row['case'],summary=value,supplement=extra,
                         result=row['result'],phaseDetails=row['turns'],codex=row.get('codex')))
    result=dict(run=str(root),rows=rows,notes=[
        'One real repeat per task/group, two user requests each; no win-rate inference.',
        'Role and tool intervals overlap and cannot be added as exclusive wall time.',
        'Executor model intervals are context_request to returned llm; failed/interrupted calls remain incomplete.',
        'Git figures include returned operationCosts only, not every Git process in candidates/scouts/native commands.',
        'Codex cumulative token totals include cached input; Modot missing usage is estimated or explicitly unknown.',
        'File read/write receipt and prompt changed in the slimming batch; not an isolated pure performance A/B.',
    ])
    (root/'light-file-detailed-results.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps([dict(group=r['group'],case=r['case'],**r['summary']) for r in rows],ensure_ascii=False,indent=2))


if __name__=='__main__':main()
