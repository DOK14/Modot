"""Established Flash protocol, native L0, unchanged product bytes, separate API waves."""
import os
from pathlib import Path
import shutil
import sys
import argparse


def main():
    parser=argparse.ArgumentParser(add_help=False)
    parser.add_argument('--context-limit',type=int,choices=[131072,307200],default=307200)
    context_limit=parser.parse_known_args()[0].context_limit
    repo = Path(__file__).resolve().parents[1]
    l0_only = '--l0-only' in sys.argv
    os.environ['MODOT_L0_ONLY_RUN'] = '1' if l0_only else '0'
    os.environ['MODOT_INFORMATION_QUALITY_RUN'] = '1' if '--information-quality' in sys.argv else '0'
    os.environ['MODOT_STRICT_CONTEXT_RUN'] = '1' if '--strict-context' in sys.argv else '0'
    cli = shutil.which('codex')
    if not cli:
        raise SystemExit('Existing Codex CLI unavailable')
    source = Path(os.environ['TEMP']) / 'modot-two-case-e990a8ba.py'
    wrapper = source.read_text(encoding='utf8')
    wrapper = wrapper.replace('HARNESS_CTX="131072"',f'HARNESS_CTX="{context_limit}"')
    # Reuse the already validated prompts, question simulator, deadline owner,
    # candidate sealing and graders. Change the cohort and configuration only.
    old = 'crew=crew,charter="off",modelCalls=120,maxTurns=40,contextLimit=131072,backgroundPlanner=crew=="l3",parallelRoles=crew=="l2"'
    new = f'crew=crew,charter="off",modelCalls=0,maxTurns=0,contextLimit={context_limit},backgroundPlanner=False,parallelRoles=False'
    assert wrapper.count(old) == 1
    wrapper = wrapper.replace(old, new)
    assert wrapper.count('for g in ("codex","l3")') == 1
    wrapper = wrapper.replace('for g in ("codex","l3")', 'for g in ("l0",)' if l0_only else 'for g in ("codex","l0")')
    start = wrapper.index("time_only='''")
    end = wrapper.index("'''", start + len("time_only='''")) + 3
    snapshot = '''
def prepare_time_only():
    import hashlib
    for folder in ('bin', 'loop'):
        shutil.copytree(REPO_PATH/folder, APP/folder, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    frozen = {}
    for folder in ('bin','loop'):
        for path in (REPO_PATH/folder).glob('*.py'):
            name=path.relative_to(REPO_PATH).as_posix()
            digest=hashlib.sha256(path.read_bytes()).hexdigest()
            assert digest==hashlib.sha256((APP/name).read_bytes()).hexdigest(),name
            frozen[name]=digest
    assert 'modelCalls=0,maxTurns=0,contextLimit=307200' in harness_fn
    protocol=json.loads((RUN/'protocol.json').read_text(encoding='utf8'))
    only = os.environ.get('MODOT_L0_ONLY_RUN') == '1'
    information = os.environ.get('MODOT_INFORMATION_QUALITY_RUN') == '1'
    strict = os.environ.get('MODOT_STRICT_CONTEXT_RUN') == '1'
    protocol.update(groups=['l0'] if only else ['codex','l0'],callLimit='unlimited product configuration',
        rootMaxTurns=0,modelCalls=0,productSources=frozen,benchmarkOnlyChanges=[],
        contextLimit=307200,concurrency=2,apiWaves=['l0'] if only else ['codex','l0'],
        baselineRun='run-vs58m5oc' if strict else 'run-rzsyqg0z' if information else 'run-gahqe0hh',executorFoundation=True,helpers=False,
        strictContextLimits=strict,manualContextFloor=307200,compressionTrigger='actual usage or explicit API context error' if strict else 'version-defined',
        toolSlimmingP0P1=True,directCheckP0P1=True,p2Changed=information,informationQualityP0P1P2=information,
        controlRuntime='not run; historical reference only' if only else 'existing Codex CLI',harnessRuntime='current native L0 through existing hidden Electron')
    dump(RUN/'protocol.json',protocol)
    dump(RUN/'source-audit.json',dict(sourceRoot=str(REPO_PATH),frozen=frozen))
'''
    snapshot=snapshot.replace('contextLimit=307200',f'contextLimit={context_limit}').replace('manualContextFloor=307200','manualContextFloor=131072')
    wrapper = wrapper[:start] + 'time_only=' + repr(snapshot) + wrapper[end:]
    marker = 'exec(compile(program,str(source),"exec"))'
    assert wrapper.count(marker) == 1
    tail = '''
lines=program.splitlines()
begin=next(i for i,line in enumerate(lines) if line.startswith('    with concurrent.futures.ThreadPoolExecutor('))
end=next(i for i in range(begin+1,len(lines)) if lines[i].startswith('    print("SUMMARY"'))
block=lines[begin:end]
block[0]=block[0].replace('max_workers=4','max_workers=2')
block=[line.replace('for j in jobs}', 'for j in jobs if j[0] == wave}') for line in block]
waves=('l0',) if os.environ.get('MODOT_L0_ONLY_RUN')=='1' else ('codex','l0')
lines[begin:end]=['    for wave in '+repr(waves)+':']+['    '+line for line in block]
program='\\n'.join(lines)
program=program.replace('benchmark copy removes root turn and call caps','native L0 unlimited configuration; product source unchanged')
if os.environ.get('MODOT_L0_VALIDATE')=='1':
    compile(program,str(source),'exec')
    assert ('for g in ("l0",)' if os.environ.get('MODOT_L0_ONLY_RUN')=='1' else 'for g in ("codex","l0")') in program
    assert 'for wave in '+repr(waves)+':' in program
    assert 'modelCalls=0,maxTurns=0,contextLimit=307200' in program
    print('VALIDATED_NATIVE_L0_PROGRAM',flush=True)
    raise SystemExit(0)
exec(compile(program,str(source),"exec"))
'''
    tail=tail.replace('contextLimit=307200',f'contextLimit={context_limit}')
    wrapper = wrapper.replace(marker, tail)
    os.environ.pop('MODOT_ONLY_RUN', None)
    os.environ.pop('CODEX_REFERENCE_RUN', None)
    sys.argv = [str(source), str(repo), cli]
    exec(compile(wrapper, str(source), 'exec'), dict(__file__=str(source), __name__='__main__'))


if __name__ == '__main__':
    main()
