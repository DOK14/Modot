"""Replay frozen production patches through current isolation. No model or credential access."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from loop import safe_executor as S, verification_workspace as pool


def main():
    bench = Path(os.environ['LOCALAPPDATA'])/'harness-public-benchmark/expanded-paired-v1'
    sys.path.insert(0,str(bench))
    import expanded_scoring as scoring
    out = Path(sys.argv[1]) if len(sys.argv)>1 else Path(tempfile.mkdtemp(prefix='modot-retained-regression-'))
    out.mkdir(parents=True,exist_ok=True)
    probes = ast.parse((bench/'run-yl3qhdea/judge_domain_probes.py').read_text(encoding='utf8'))
    texts = {node.targets[0].id: ast.literal_eval(node.value) for node in probes.body
             if isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name)
             and node.targets[0].id in {'DJANGO','SPHINX'}}
    interactive = ast.parse((bench/'run_interactive_engineering_10m.py').read_text(encoding='utf8'))
    for node in ast.walk(interactive):
        if isinstance(node,ast.AugAssign) and isinstance(node.target,ast.Subscript) and isinstance(node.target.slice,ast.Constant) and node.target.slice.value=='SPHINX':
            texts['SPHINX'] += ast.literal_eval(node.value)
    reports=[]
    for name, group in [('django__django-16560','l3'),('sphinx-doc__sphinx-10673','codex')]:
        reference = out/name
        shutil.copytree(bench/'source'/name,reference,ignore=shutil.ignore_patterns('.git','__pycache__'))
        scoring.patch(reference,scoring.ROWS[name]['test_patch'])
        (reference/'tests/test_multiturn_hidden.py').write_text(texts['DJANGO' if name.startswith('django') else 'SPHINX'],encoding='utf8')
        for run, engine, expected_pass in [('run-g51rgjas',group,True),('run-c3rt6pz0','l3',False)]:
            old=bench/run/'results'/f'{engine}--{name}--1/turn-2'
            seal=json.loads((old/'candidate-seal.json').read_text(encoding='utf8'))
            frozen={rel:(old/'candidate-files'/rel).read_bytes() if digest else None for rel,digest in seal['files'].items()}
            assert all(raw is None or hashlib.sha256(raw).hexdigest()==seal['files'][rel] for rel,raw in frozen.items())
            # Reset all business files touched by either run before overlaying this seal.
            paths=set(seal['files'])
            other=bench/('run-c3rt6pz0' if run=='run-g51rgjas' else 'run-g51rgjas')/'results'/f'{"l3" if run=="run-g51rgjas" else group}--{name}--1/turn-2/candidate-seal.json'
            paths.update(json.loads(other.read_text(encoding='utf8'))['files'])
            for rel in paths:
                src=bench/'source'/name/rel;dest=reference/rel
                if src.exists():
                    dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(src,dest)
                else:dest.unlink(missing_ok=True)
            for rel,raw in frozen.items():
                dest=reference/rel
                if raw is None:dest.unlink(missing_ok=True)
                else:dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(raw)
            fail,regress=scoring.tests(scoring.ROWS[name])
            commands=[('targets-regressions',fail+regress),('extended',['tests/test_multiturn_hidden.py'])]
            outcomes=[]
            for phase,selectors in commands:
                if name.startswith('django') and phase!='extended':
                    code="import os,sys,runpy;sys.path.insert(0,os.path.abspath('tests'));sys.argv="+repr(['tests/runtests.py','--parallel','1','--verbosity','2',*selectors])+";runpy.run_path('tests/runtests.py',run_name='__main__')"
                else:
                    code="import os;os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD']='1';import pytest;raise SystemExit(pytest.main("+repr(['-q','-p','no:cacheprovider','--assert=plain',*selectors])+'))'
                started=time.monotonic()
                def verify(target):
                    for rel,digest in seal['files'].items():
                        path=target/rel
                        assert (hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)==digest,rel
                proc=S.start(['python','-B','-c',code],cwd=reference,merge=True,time_limit=120,defer_cleanup=True,
                    workspace_scope=('retained-regression',name),
                    populate_workspace=lambda target:S._copy(reference,target,incremental=True),verify_copy=verify)
                stdout,_=proc.communicate(timeout=130)
                label=f'{name}-{run}-{phase}'
                (out/(label+'.log')).write_bytes(stdout)
                outcomes.append(dict(phase=phase,exitCode=proc.returncode,seconds=round(time.monotonic()-started,3),
                                     timings=proc.phase_timings(),log=label+'.log'))
            row=dict(case=name,sourceRun=run,engine=engine,expectedPass=expected_pass,
                     passed=all(x['exitCode']==0 for x in outcomes),outcomes=outcomes)
            reports.append(row)
            (out/'result.json').write_text(json.dumps(reports,indent=2),encoding='utf8')
            print(json.dumps(row),flush=True)
            assert row['passed']==expected_pass, row
        pool.finish_scope('retained-regression',name)
        assert reference.resolve().parent == out.resolve() and reference.name == name
        shutil.rmtree(reference)  # Only this owned copy; preserve logs and frozen originals.
    print(str(out),flush=True)


if __name__=='__main__':main()
