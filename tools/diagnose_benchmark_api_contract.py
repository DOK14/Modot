"""Diagnostic only: adapt an unspecified parameter spelling, never alter official scores or patches."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from loop import safe_executor as S, verification_workspace as pool


def main():
    bench=Path(os.environ['LOCALAPPDATA'])/'harness-public-benchmark/expanded-paired-v1'
    run=bench/sys.argv[1]
    sys.path.insert(0,str(bench))
    import expanded_scoring as scoring
    name='django__django-16560';folder=run/'results'/f'l3--{name}--1'
    out=Path(tempfile.mkdtemp(prefix='modot-api-contract-diagnostic-'));work=out/'workspace'
    original_score=hashlib.sha256((run/'comparison.json').read_bytes()).hexdigest()
    shutil.copytree(bench/'source'/name,work,ignore=shutil.ignore_patterns('.git','__pycache__'))
    scoring.patch(work,scoring.ROWS[name]['test_patch'])
    nodes=ast.parse((bench/'run-yl3qhdea/judge_domain_probes.py').read_text(encoding='utf8')).body
    hidden=next(ast.literal_eval(n.value) for n in nodes if isinstance(n,ast.Assign)
                and isinstance(n.targets[0],ast.Name) and n.targets[0].id=='DJANGO')
    (work/'tests/test_multiturn_hidden.py').write_text(hidden,encoding='utf8')
    pattern=r'(?<![\w])violation_error_code(?![\w])'
    changed=[]
    for path in [*(work/p for p in scoring.test_paths(scoring.ROWS[name])),work/'tests/test_multiturn_hidden.py']:
        text=path.read_text(encoding='utf8');adapted=re.sub(pattern,'validation_error_code',text)
        if text!=adapted:
            path.write_text(adapted,encoding='utf8');changed.append(str(path.relative_to(work)))
    seals={t:json.loads((folder/f'turn-{t}/candidate-seal.json').read_text(encoding='utf8')) for t in (1,2)}
    production={p for seal in seals.values() for p in seal['files']}
    report=dict(diagnosticOnly=True,officialScoreUnchanged=True,onlyTestParameterSpellingAdapted=True,
                testFiles=changed,inputSpecifiedCanonicalName=any('violation_error_code' in (folder/f'input-{t}.txt').read_text(encoding='utf8') for t in (1,2)),phases=[])
    fail,regress=scoring.tests(scoring.ROWS[name])
    for turn in (1,2):
        for relative in production:
            source=bench/'source'/name/relative;target=work/relative
            if source.is_file():target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,target)
            else:target.unlink(missing_ok=True)
        seal=seals[turn]
        for relative,digest in seal['files'].items():
            raw=(folder/f'turn-{turn}/candidate-files'/relative).read_bytes()
            assert hashlib.sha256(raw).hexdigest()==digest
            (work/relative).write_bytes(raw)
        selected=([p for p in fail if '.CheckConstraintTests.' in p] if turn==1 else fail)+regress
        commands=[('targets-regressions',['python','-B','tests/runtests.py','--parallel','1','--verbosity','2',*selected])]
        if turn==2:commands.append(('extended',['python','-B','-c',"import os;os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD']='1';import pytest;raise SystemExit(pytest.main(['-q','-p','no:cacheprovider','tests/test_multiturn_hidden.py']))"]))
        for phase,argv in commands:
            process=S.start(argv,cwd=work,merge=True,time_limit=120,defer_cleanup=True,workspace_scope=('api-diagnostic',name),
                populate_workspace=lambda target:S._copy(work,target,incremental=True))
            stdout,_=process.communicate(timeout=130)
            log=f'turn-{turn}-{phase}.log';(out/log).write_bytes(stdout)
            report['phases'].append(dict(turn=turn,phase=phase,exit=process.returncode,log=log))
    assert hashlib.sha256((run/'comparison.json').read_bytes()).hexdigest()==original_score
    (out/'result.json').write_text(json.dumps(report,indent=2),encoding='utf8')
    pool.finish_scope('api-diagnostic',name)
    assert work.resolve().parent==out.resolve() and work.name=='workspace'
    shutil.rmtree(work)
    print(json.dumps(dict(output=str(out),**report)),flush=True)


if __name__=='__main__':main()
