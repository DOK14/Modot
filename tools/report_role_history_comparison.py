"""Read-only usage and assistant-continuity audit; no prompts or credentials exported."""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys

from tools.analyze_receipt_comparison import load, records, union


def usage(events):
    roles = {}
    for role in ('executor','planner','reviewer'):
        requests=[e for e in events if e.get('act')=='model_call_budget' and e.get('role','executor')==role]
        contexts=sum(e.get('act')=='context_request' and e.get('role','executor')==role for e in events)
        returns=[e for e in events if (e.get('act')=='llm' and role=='executor') or
                 (e.get('act')=='role_usage' and e.get('role')==role)]
        known=[e for e in returns if type(e.get('prompt_tokens')) is int]
        cached=[e for e in known if type(e.get('prompt_cache_hit_tokens')) is int]
        inp=sum(e['prompt_tokens'] for e in known)
        cache_in=sum(e['prompt_tokens'] for e in cached)
        hit=sum(e['prompt_cache_hit_tokens'] for e in cached)
        roles[role]=dict(requests=len(requests),contextSnapshots=contexts,returned=len(returns),reportedCalls=len(known),
            missingUsage=max(0,len(requests)-len(known)),input=inp,output=sum(e.get('completion_tokens') or 0 for e in known),
            cachedInput=hit,cacheReportedInput=cache_in,cacheReportedCalls=len(cached),
            cacheHitPercent=round(100*hit/cache_in,3) if cache_in else None,
            toolCalls=sum(e.get('act')=='action' and e.get('state')=='running' and e.get('role','executor')==role for e in events))
    return roles


def assistant_details(folder, events):
    directories=list((folder/'data/runs').glob('app-*'))
    histories=[]; plans=[]; candidates=[]
    for directory in directories:
        for file in (directory/'role-history').glob('*/*.json'):
            r=load(file,{})
            histories.append(dict(id=r.get('id'),role=r.get('role'),runId=r.get('runId'),state=r.get('state'),
                inherited=r.get('inherited',[]),messageCount=len(r.get('messages',[])),
                historicalAssignments=sum('historicalRoleAssignment' in str(m.get('content','')) for m in r.get('messages',[])),
                compressed=any('historicalContext' in str(m.get('content','')) for m in r.get('messages',[])),binding=r.get('binding',{})))
        for file in (directory/'role-runs').glob('*.json'):
            state=load(file,{})
            for r in state.get('plans',[]):
                plans.append({k:r.get(k) for k in ('id','state','question','stamp','requirements','text','investigationReport','expiresAt','usefulSeconds','error')})
            for r in state.get('candidates',{}).values():
                candidates.append({k:r.get(k) for k in ('id','resourceId','revision','state','verdict','reason','error','coverage','criteria')})
    # The same persisted plan may be carried into the next run ledger.
    plans=list({p['id']:p for p in plans}.values())
    candidates=list({p['id']:p for p in candidates}.values())
    checks=[]; prior={}; waits=[]; waiting={}
    for e in events:
        if e.get('act')=='assistant_wait':
            if e.get('state')=='running':waiting[e.get('phase','default')]=e.get('at',0)
            elif e.get('elapsedMs') is not None:
                waits.append((e.get('at',0)-e['elapsedMs']/1000,e.get('at',0)))
                waiting.pop(e.get('phase','default'),None)
        if e.get('act')!='action':continue
        ident=e.get('action_id')
        if e.get('state')=='running':prior[ident]=e;continue
        start=prior.pop(ident,None)
        if not start or start.get('tool') not in {'run_project_check','run_scout_probe','run_repair_check'}:continue
        out=next((load(d/'evidence-output'/(ident+'.json'),{}) for d in directories if (d/'evidence-output'/(ident+'.json')).exists()),{})
        if not isinstance(out,dict):continue
        p=out.get('process') or out.get('receipt',{}).get('process') or {}
        verify=out.get('verification') or out.get('receipt',{}).get('verification') or {}
        args=start.get('args') or {}
        checks.append(dict(actionId=ident,role=start.get('role','executor'),tool=start['tool'],argv=args.get('argv'),
            material=args.get('material'),processId=p.get('id'),revision=verify.get('revision') or p.get('revision'),
            status=verify.get('status'),code=out.get('code'),seconds=round(e.get('at',0)-start.get('at',0),3),
            candidateId=start.get('candidateId')))
    grouped=defaultdict(list)
    for c in checks:
        if c['processId']:
            grouped[(c['role'],c['revision'],json.dumps(c['argv'],sort_keys=True),json.dumps(c['material'],sort_keys=True))].append(c)
    duplicates=[dict(role=k[0],revision=k[1],argv=json.loads(k[2]),actionIds=[c['actionId'] for c in v],
                     processIds=list(dict.fromkeys(c['processId'] for c in v)))
                for k,v in grouped.items() if len({c['processId'] for c in v})>1]
    return dict(histories=histories,plans=plans,candidates=candidates,checks=checks,
        actualCheckProcesses=len({c['processId'] for c in checks if c['processId']}),
        exactSameVersionRepeatedChecks=duplicates,waitSeconds=union(waits),
        compactions=Counter(e.get('role','executor') for e in events if e.get('act')=='context_compaction' and e.get('state')=='completed'))


def codex_usage(folder):
    # Duplicate token_count notifications do not represent another model call.
    seen=set(); returned=0; totals={}; tool_calls=0
    for file in sorted((folder/'codex-home').rglob('rollout-*.jsonl')):
        for r in records(file):
            p=r.get('payload',{})
            if r.get('type')=='response_item' and p.get('type') in {'function_call','custom_tool_call'}:tool_calls+=1
            if p.get('type')!='token_count':continue
            value=(p.get('info') or {}).get('total_token_usage') or {}
            signature=json.dumps(value,sort_keys=True)
            if not value or signature in seen:continue
            seen.add(signature);returned+=1;totals=value
    inp=totals.get('input_tokens',0);hit=totals.get('cached_input_tokens',0)
    return dict(returnedUsageEvents=returned,input=inp,output=totals.get('output_tokens',0),cachedInput=hit,
                cacheHitPercent=round(100*hit/inp,3) if inp else None,toolCalls=tool_calls,
                missingUsage='in-flight or failed requests without token_count are not measurable here')


def main():
    root=Path(sys.argv[1]); result=[]
    for folder in sorted((root/'results').glob('*--*--1')):
        group,case,_=folder.name.split('--');row=dict(group=group,case=case,result=load(folder/'result.json',{}))
        if group=='l3':
            events=[]
            for d in sorted((folder/'data/runs').glob('app-*')):events.extend(records(d/'events.jsonl'))
            events.sort(key=lambda e:e.get('at',0))
            row.update(roles=usage(events),**assistant_details(folder,events))
        else:row['usage']=codex_usage(folder)
        result.append(row)
    audit=load(root/'source-audit.json',{})
    changed=[name for name,digest in audit.get('frozen',{}).items()
             if hashlib.sha256((Path(audit['sourceRoot'])/name).read_bytes()).hexdigest()!=digest]
    output=dict(run=str(root),sourceChanged=changed,rows=result,
        notes=['Model call attempts use model_call_budget, excluding HTTP-layer retries; Codex counts deduplicated returned token_count events.',
               'Cache rate is cached input / input tokens on requests reporting cache usage, not average request percentages.',
               'Exact repeated command and revision are a diagnostic signal, not proof of unnecessary verification.',
               'Archive inheritance proves context continuity, not that the model correctly used every prior conclusion.'])
    (root/'role-history-model-audit.json').write_text(json.dumps(output,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps([dict(group=r['group'],case=r['case'],roles=r.get('roles'),usage=r.get('usage'),
        histories=len(r.get('histories',[])),plans=len(r.get('plans',[])),waitSeconds=r.get('waitSeconds')) for r in result],ensure_ascii=False,indent=2))


if __name__=='__main__':main()
