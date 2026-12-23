"""Read-only action/operation timing audit. It never edits retained candidates."""
from collections import Counter, defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(sys.argv[1]) if len(sys.argv)>1 else Path(os.environ['LOCALAPPDATA'])/'harness-public-benchmark/expanded-paired-v1/run-c3rt6pz0'


def load(path):
    return json.loads(path.read_text(encoding='utf8'))


def main():
    report = {}
    for folder in sorted((ROOT/'results').glob('*--*--1')):
        result = dict(editActions=[], finalDiff={})
        patch = (folder/'turn-2/candidate.patch').read_text(encoding='utf8',errors='replace')
        path = None
        for line in patch.splitlines():
            if line.startswith('diff --git '):
                path = line.split(' b/',1)[-1]
                result['finalDiff'].setdefault(path,dict(added=0,removed=0))
            elif path and line.startswith('+') and not line.startswith('+++'):
                result['finalDiff'][path]['added']+=1
            elif path and line.startswith('-') and not line.startswith('---'):
                result['finalDiff'][path]['removed']+=1
        if folder.name.startswith('l3--'):
            dbpath=folder/'data/runs/workbench/code-operations.sqlite3'
            if not dbpath.exists():
                dbpath=next((folder/'data/runs/workbench').glob('*operations*.sqlite3'))
            with sqlite3.connect(dbpath.as_uri()+'?mode=ro',uri=True) as db:
                ops={row['id']:row for raw, in db.execute('select data from operations') if (row:=json.loads(raw)).get('operation')=='write'}
            hpath=folder/'data/runs/workbench/change-history.sqlite3'
            with sqlite3.connect(hpath.as_uri()+'?mode=ro',uri=True) as db:
                changes={row['id']:row for raw, in db.execute('select data from changes') if (row:=json.loads(raw)).get('operation')=='write'}
            for turn in sorted(folder.glob('turn-*')):
                events=load(turn/'events.json')
                starts={e['action_id']:e for e in events if e.get('act')=='action' and e.get('state')=='running'}
                for end in events:
                    start=starts.get(end.get('action_id'))
                    if not start or end.get('act')!='action' or end.get('state')=='running' or start.get('role','executor')!='executor':continue
                    if start['tool'] not in {'edit_project_file','write_project_file','restore_project_file','undo_own_project_write'}:continue
                    op=next((op for op in ops.values() if op['source'].get('actionId')==start['action_id']),None)
                    args=start.get('args',{})
                    row=dict(turn=turn.name,action=start['action_id'],tool=start['tool'],path=args.get('relative_path'),
                             state=end['state'],seconds=end['at']-start['at'],
                             proposedChars=sum(len(args.get(k,'')) for k in ('old_text','new_text','text')))
                    if op:
                        h=changes.get(op['id'])
                        row['operationSeconds']=op.get('finished',end['at'])-op['started']
                        row['preOperationSeconds']=op['started']-start['at']
                        if h:
                            row['prepareHistorySeconds']=h['started']-op['started']
                            row['writeAndVersionAndAfterHistorySeconds']=h.get('finished',end['at'])-h['started']
                            row['afterHistorySeconds']=end['at']-h.get('finished',end['at'])
                    result['editActions'].append(row)
        else:
            starts={}
            for file in (folder/'codex-home/sessions').rglob('*.jsonl'):
                for line in file.read_text(encoding='utf8').splitlines():
                    e=json.loads(line);p=e.get('payload',{})
                    if e.get('type')!='response_item':continue
                    if p.get('type') in {'function_call','custom_tool_call'}:
                        raw=str(p.get('arguments',p.get('input','')))
                        try:
                            parsed=json.loads(raw)
                            if isinstance(parsed,dict):raw=str(parsed.get('cmd',parsed.get('code',raw)))
                        except ValueError:pass
                        if 'apply_patch' in p.get('name','') or re.search(r'apply_patch|write_text\(|write_bytes\(|WriteAll(?:Text|Lines)|Set-Content|Out-File',raw,re.I):
                            starts[p.get('call_id')]=(e,p,raw)
                    elif p.get('type') in {'function_call_output','custom_tool_call_output'} and p.get('call_id') in starts:
                        start,call,raw=starts.pop(p['call_id'])
                        at=lambda v:datetime.fromisoformat(v.replace('Z','+00:00')).timestamp()
                        status=re.search(r'(?:Process exited with code|Exit code:)\s*(-?\d+)',str(p.get('output','')))
                        state=('completed' if int(status[1])==0 else 'failed') if status else 'unknown'
                        result['editActions'].append(dict(tool=call['name'],seconds=at(e['timestamp'])-at(start['timestamp']),
                            state=state,proposedChars=len(raw),patchFiles=re.findall(r'\*\*\* (?:Update|Add|Delete) File: ([^\n]+)',raw)))
        rows=result['editActions']; result['editSummary']=dict(calls=len(rows),seconds=sum(r['seconds'] for r in rows),
            failures=sum(r.get('state')=='failed' for r in rows),
            unknownOutcomes=sum(r.get('state')=='unknown' for r in rows),
            byTool=dict(Counter(r['tool'] for r in rows)),
            byPath={str(path):round(sum(r['seconds'] for r in rows if r.get('path')==path),3) for path in {r.get('path') for r in rows}},
            phases={k:round(sum(r.get(k,0) for r in rows),3) for k in ['preOperationSeconds','prepareHistorySeconds','writeAndVersionAndAfterHistorySeconds','afterHistorySeconds']})
        report[folder.name]=result
        print(folder.name,json.dumps(result['editSummary'],ensure_ascii=False))
        print('slowest',json.dumps(sorted(rows,key=lambda r:r['seconds'],reverse=True)[:4],ensure_ascii=False))
        print('diff',json.dumps(result['finalDiff'],ensure_ascii=False))
    (ROOT/'edit-overhead-audit.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')


if __name__=='__main__':
    main()
