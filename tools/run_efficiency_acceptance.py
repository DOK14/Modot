"""Run the edit-recovery checks and retained-patch comparisons against frozen sources."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def main():
    repo=Path(__file__).resolve().parents[1]
    resume='--resume' in sys.argv
    out=(Path(sys.argv[sys.argv.index('--resume')+1]).resolve() if resume else
         Path(os.environ['TEMP'])/('modot-frozen-acceptance-'+datetime.now().strftime('%Y%m%d-%H%M%S')))
    out.mkdir(exist_ok=resume)
    bench=Path(os.environ['LOCALAPPDATA'])/'harness-public-benchmark/expanded-paired-v1'
    env=dict(os.environ,PYTHONUTF8='1',HARNESS_SANDBOX_PYTHON_ROOT=str(bench/'run-c3rt6pz0/python'))
    frozen=(json.loads((out/'frozen.json').read_text(encoding='utf8')) if resume else
            {str(p.relative_to(repo)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (repo/'loop').glob('*.py')})
    if not resume:(out/'frozen.json').write_text(json.dumps(frozen,indent=2),encoding='utf8')
    report=json.loads((out/'result.json').read_text(encoding='utf8')) if resume else dict(output=str(out),gates=[])
    def save():
        (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    def unchanged():
        assert all(hashlib.sha256((repo/p).read_bytes()).hexdigest()==h for p,h in frozen.items()),'Product changed during acceptance'
    def run(name,argv,extra=None,timeout=600):
        old=[row for row in report['gates'] if row['name']==name]
        if old and old[-1]['exit']==0 and not name.startswith('electron-'):
            unchanged();return
        unchanged();start=time.monotonic();print('START',name,flush=True)
        with (out/(name+(f'.{len(old)+1}' if old else '')+'.log')).open('wb') as log:
            p=subprocess.run(argv,cwd=repo,env=dict(env,**(extra or {})),stdout=log,stderr=log,
                             timeout=timeout,creationflags=subprocess.CREATE_NO_WINDOW)
        row=dict(name=name,exit=p.returncode,seconds=round(time.monotonic()-start,3));report['gates'].append(row);save()
        print('DONE',json.dumps(row),flush=True);unchanged();assert p.returncode==0,row
    print(str(out),flush=True);save()
    tests=['efficiency_regressions','receipt_specialists','agent_code',
           'execution_modes','parallel_budget','backend_wait_recovery','delivery_review',
           'permission_safety','subtask_snapshot_reuse','review_closure']
    run('unit-protection',[sys.executable,'-m','unittest',*[f'tools.test_{name}' for name in tests],'-q'])
    run('retained-patches',[sys.executable,'-m','tools.verify_retained_patches',str(out/'retained')])
    name='electron-edit-recovery'
    old=[row for row in report['gates'] if row['name']==name]
    if not (old and old[-1].get('passed')):
        root=out/(name+(f'-attempt{len(old)+1}' if old else ''))
        config=dict(HARNESS_PYTHON=sys.executable,HARNESS_GIT=shutil.which('git'),HARNESS_TEST_ROOT=str(root),
                    HARNESS_TEST_PORT='18889',HARNESS_TEST_EDIT_RECOVERY='1')
        run(name,[str(repo/'desktop/node_modules/electron/dist/electron.exe'),str(repo/'tools/test_conversations_electron.cjs')],config)
        files=list(root.glob('conversation-*/result.json'));assert len(files)==1,files
        value=json.loads(files[0].read_text(encoding='utf8'));assert not value.get('error') and not value.get('errors'),value
        report['gates'][-1].update(passed=len(value['passed']),calls=value['calls'],evidence=str(files[0]));save()
    run('edit-profile',[sys.executable,'-m','tools.profile_edit_path',str(out/'edit-profile.json')])
    report['productUnchanged']=True;save()
    save();print('COMPLETE',str(out),flush=True)


if __name__=='__main__':main()
