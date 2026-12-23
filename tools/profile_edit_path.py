"""Profile real edits in an owned fixture; never touches retained benchmark worktrees."""
from collections import defaultdict
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from tools.test_agent_code import AgentCodeTests
from loop import code_service as C, workbench as W, change_history as H
from loop import exclusive_file
from loop.tools import set_call, reset_call


def main():
    test = AgentCodeTests('test_pytest_report_flags_reuse_only_the_same_role_and_environment')
    test.setUp()
    records=[]
    try:
        test.setup_code()
        W.safe_git(test.ws,['switch','-c','agent/edit-profile'])
        from contextlib import ExitStack
        for n in range(6):
            spans=[];stack=[]
            def wrap(label,fn):
                def measured(*args,**kwargs):
                    row=dict(label=label,start=time.perf_counter(),parent=stack[-1] if stack else None)
                    index=len(spans);spans.append(row);stack.append(index)
                    try:return fn(*args,**kwargs)
                    finally:
                        row['seconds']=time.perf_counter()-row.pop('start');stack.pop()
                return measured
            with ExitStack() as patches:
                for module,name in [(W,'git'),(W,'safe_git'),(W,'git_status'),(W,'current_revision'),
                    (W,'save_bytes'),(W,'guard_workspace_writer'),(C,'context_resource'),(H,'prepare'),(H,'finish'),
                    (exclusive_file,'write'),(subprocess,'run')]:
                    patches.enter_context(patch.object(module,name,wrap(module.__name__+'.'+name,getattr(module,name))))
                token=set_call(dict(sessionId=test.t['id'],runId='a'*32,actionId=f'{n:032x}',role='executor'))
                started=time.perf_counter()
                try:
                    result=C.invoke(test.execution_root,'edit',test.r['id'],relative_path='calc.py',
                        expected_revision=W.digest((test.root/'code/calc.py').read_bytes()),
                        old_text='return a-b' if n%2==0 else 'return a+b',new_text='return a+b' if n%2==0 else 'return a-b')
                finally:reset_call(token)
                elapsed=time.perf_counter()-started
            assert result['ok'], result
            summary=defaultdict(lambda:dict(calls=0,inclusiveSeconds=0,exclusiveSeconds=0))
            for i,row in enumerate(spans):
                item=summary[row['label']];item['calls']+=1;item['inclusiveSeconds']+=row['seconds']
                item['exclusiveSeconds']+=row['seconds']-sum(c['seconds'] for c in spans if c['parent']==i)
            records.append(dict(edit=n+1,totalSeconds=elapsed,functions=dict(summary)))
    finally:test.doCleanups()
    out=Path(sys.argv[1]) if len(sys.argv)>1 else Path(os.environ['TEMP'])/'modot-edit-profile.json'
    out.write_text(json.dumps(records,indent=2),encoding='utf8')
    print(json.dumps(records))


if __name__=='__main__':main()
