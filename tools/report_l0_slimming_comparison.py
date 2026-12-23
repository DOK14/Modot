"""Read-only metrics and trace milestones for the P0/P1 repeat; no model calls."""
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from tools.analyze_receipt_comparison import load, records

READ = re.compile(r'(?i)(?:^|[\s;&|])(?:rg|Get-Content|Select-String|Get-ChildItem|type|more|cat|head|tail)\b|\bgit\s+diff\b(?!\s+--check\b)')
PYTHON = re.compile(r'(?i)\bpython(?:\.exe)?[\s\"\']')
CHECK = re.compile(r'(?i)\bpython(?:\.exe)?\s+(?:-m\s+(?:pytest|unittest|compileall|py_compile)|tests[/\\]runtests\.py)|(?:^|[\n;&|])\s*(?:pytest|sphinx-build)\b|\bgit\s+diff\s+--check\b')
PROBE = re.compile(r'(?i)\bassert\b|runpy\.run_path|Sphinx\(|\.build\(|ast\.parse|(?:check|test|verify|probe|repro)[\w.-]*\.py')
MUTATION = re.compile(r'(?i)run_apply_patch\.py|--codex-run-as-apply-patch|apply_patch\.bat|\.write_text\(|\.write_bytes\(|shutil\.rmtree\(|\.unlink\(')


def stamp(event):
    return datetime.fromisoformat(event['timestamp'].replace('Z','+00:00')).timestamp()


def command(payload):
    raw=payload.get('arguments',payload.get('input',''))
    try:
        args=json.loads(raw)
    except (ValueError,TypeError):
        args=raw
    if isinstance(args,dict):
        return args.get('cmd') or args.get('chars') or args.get('command') or ''
    return str(args)


def summarize(root, diagnostic=None):
    if diagnostic is None:
        diagnostic=load(root/'l0-foundation-diagnostics.json',{})
    rows=[]
    for base in diagnostic.get('rows',[]):
        folder=root/'results'/f"{base['group']}--{base['case']}--1"
        source_prefix='django/' if base['case'].startswith('django__') else 'sphinx/'
        counts=Counter();turns=[];details=[]
        if base['group']=='l0':
            directories=list((folder/'data/runs').glob('app-*'))
            for n in (1,2):
                p=folder/f'turn-{n}/events.json'
                if not p.exists():continue
                ev=load(p,[])
                origin=next((e['at'] for e in ev if e.get('act')=='user'),ev[0]['at'])
                ends={e.get('action_id'):e for e in ev if e.get('act')=='action' and e.get('state')!='running'}
                first=None;reads=checks=0;errors=Counter()
                for e in ev:
                    if e.get('act')!='action' or e.get('state')!='running':continue
                    name=e.get('tool','');args=e.get('args') or {}
                    counts[name]+=1
                    reads+=name in {'read_project_resource','search_project_code','inspect_code'}
                    checks+=name=='run_project_check'
                    out=next((load(d/'evidence-output'/(e['action_id']+'.json'),{}) for d in directories
                              if (d/'evidence-output'/(e['action_id']+'.json')).exists()),{})
                    if not isinstance(out,dict):out={}
                    if out.get('code'):errors[name+':'+out['code']]+=1
                    path=args.get('relative_path','').replace('\\','/')
                    source=path.endswith('.py') and path.startswith(source_prefix)
                    if name in {'edit_project_file','write_project_file'} and source and out.get('ok') is True and out.get('revision')!=out.get('previousRevision'):
                        event=dict(turn=n,seconds=round(e['at']-origin,3),path=path,actionId=e['action_id'],
                                   resultSeconds=round(ends.get(e['action_id'],e)['at']-origin,3))
                        details.append(dict(type='successful_source_write',**event))
                        first=first or event
                    if name in {'run_project_check','record_delivery_evidence'}:
                        details.append(dict(type=name,turn=n,seconds=round(e['at']-origin,3),actionId=e['action_id'],
                            code=out.get('code'),ok=out.get('ok'),operation=(args.get('payload') or {}).get('operation'),
                            verification=out.get('verification'),argv=args.get('argv')))
                turns.append(dict(turn=n,readRequests=reads,checkRequests=checks,firstSuccessfulSourceWrite=first,errors=dict(errors)))
            registry=load(folder/'data/runs/workbench/registry.json',{})
            children=[dict(id=k,binding=v.get('subtaskOf')) for k,v in registry.get('threads',{}).items() if v.get('subtaskOf')]
            token=base['roles']['executor']
            costs=dict(preparationSeconds=base['preparationSeconds'],commandSeconds=base['commandSeconds'],
                       helperCalls=base['helperCalls'],actualCheckProcesses=base['actualCheckProcesses'],
                       coordinatorLedgers=base['coordinatorLedgers'],children=children)
        else:
            ev=[]
            for file in sorted((folder/'codex-home').rglob('rollout-*.jsonl')):ev.extend(records(file))
            major=[]
            for e in ev:
                p=e.get('payload',{})
                if e.get('type')=='response_item' and p.get('type')=='message' and p.get('role')=='user':
                    text='\n'.join(c.get('text','') for c in p.get('content',[]))
                    if 'Work only in this checkout.' in text:major.append(stamp(e))
            origins=list(dict.fromkeys(major))[:2]
            byturn={n:Counter() for n in (1,2)}
            replies={e.get('payload',{}).get('call_id'):e.get('payload',{}).get('output','') for e in ev
                     if e.get('type')=='response_item' and e.get('payload',{}).get('type') in {'function_call_output','custom_tool_call_output'}}
            first_patches={}
            for e in ev:
                p=e.get('payload',{});kind=p.get('type')
                if e.get('type')!='response_item' or kind not in {'function_call','custom_tool_call'}:continue
                at=stamp(e);n=2 if len(origins)>1 and at>=origins[1] else 1
                name=p.get('name','');cmd=command(p);counts[name]+=1
                # An assertion inside an editing or cleanup script is not a test run.
                read=bool(READ.search(cmd));check=bool(CHECK.search(cmd) or not MUTATION.search(cmd) and PYTHON.search(cmd) and PROBE.search(cmd))
                byturn[n]['readRequests']+=read;byturn[n]['checkRequests']+=check
                output=re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]','',str(replies.get(p.get('call_id'),'')))
                if 'Success. Updated the following files:' in output:
                    paths=re.findall(r'(?:^|\n)\s*[AM]\s+([^\r\n]+)',output)
                    source=[path.strip().replace('\\','/') for path in paths if path.strip().endswith('.py')
                            and path.strip().replace('\\','/').startswith(source_prefix)]
                    if source:
                        milestone=dict(seconds=round(at-(origins[n-1] if len(origins)>=n else stamp(ev[0])),3),
                                       paths=source,callId=p.get('call_id'))
                        first_patches.setdefault(n,milestone)
                        details.append(dict(type='confirmed_source_patch',turn=n,**milestone))
                if read or check:
                    # Only local task commands are retained; no environment/credentials exported.
                    details.append(dict(type='codex_tool',turn=n,seconds=round(at-(origins[n-1] if len(origins)>=n else stamp(ev[0])),3),
                        tool=name,callId=p.get('call_id'),read=read,check=check,command=cmd))
            turns=[dict(turn=n,**byturn[n],firstConfirmedSourcePatch=first_patches.get(n)) for n in (1,2)]
            token=base['usage'];costs={}
        result=base['result'];rt=result.get('turns',[])
        rows.append(dict(group=base['group'],case=base['case'],turnMetrics=turns,toolCounts=dict(counts),costs=costs,
            readRequests=sum(t.get('readRequests',0) for t in turns),checkRequests=sum(t.get('checkRequests',0) for t in turns),
            tokens=token,states=[t['state'] for t in rt],seconds=round(sum(t['seconds'] for t in rt),2),
            targets=sum(t.get('score',{}).get('targets',0) for t in rt),
            targetExpected=sum(t.get('score',{}).get('targetExpected',0) for t in rt),
            regressions=sum(t.get('score',{}).get('regressions',0) for t in rt),
            regressionExpected=sum(t.get('score',{}).get('regressionExpected',0) for t in rt),
            hidden=rt[-1].get('extended') if rt else None,details=details))
    return dict(run=str(root),sourceChanged=diagnostic.get('sourceChanged'),rows=rows,
        notes=['Read/check counts are attempted requests, not atomic equal-cost operations.',
               'Modot reads include directory inspect requests; Codex read/check shell classification may overlap.',
               'Codex check attempts are shell invocations containing tests/probes; a bundle may contain several commands.',
               'A successful source write is not proof of effective behavior; inspect its patch and check receipts.',
               'Input includes cached tokens; failed/in-flight unreported usage is not zero.',
               'No claims about stable win rate from one repeat per task/group.'])


if __name__=='__main__':
    root=Path(sys.argv[1]);result=summarize(root)
    (root/'slimming-comparison-metrics.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps([{k:r[k] for k in ('group','case','targets','regressions','readRequests','checkRequests','states','seconds')} for r in result['rows']],ensure_ascii=False))
