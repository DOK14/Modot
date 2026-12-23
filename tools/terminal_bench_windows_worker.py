"""Windows trial transport for the unchanged upstream evaluator assertions.

Only submitted evaluator/model/data inputs enter each AppContainer. Hidden oracle
and tests stay in the host verifier. This is not the upstream Linux rewardkit.
"""
from pathlib import Path
import json
import os
import shutil
import sys
import tempfile
import time

HERE=Path(__file__).resolve().parent
REPO=HERE.parent
sys.path.insert(0,str(REPO))
from loop import safe_executor

def runtime_environment(task_file):
    """Host runner selects a pinned manifest before either process is started."""
    import tomllib
    task=tomllib.loads(Path(task_file).read_text(encoding='utf8'))
    agent=task['environment']['memory_mb']
    verifier=task['verifier']['environment']['memory_mb']
    if type(agent) is not int or agent<=0 or type(verifier) is not int or verifier<=0:
        raise ValueError('Task memory_mb must be a positive integer')
    if agent!=verifier:
        raise ValueError('This shared-profile Windows trial requires matching declared agent/verifier memory')
    return dict(HARNESS_CHECK_PYTHON_UTF8='1',HARNESS_CHECK_MEMORY_MIB=str(agent))

def run_evaluator(data_path,out_path,batch_size,padding_side,batch_mode,cache_dir=None,timeout=90.0):
    artifact=Path(os.environ['MODOT_TERMINAL_ARTIFACT']).resolve()
    cache=cache_dir or out_path.parent/'cache'
    cache.mkdir(exist_ok=True,parents=True)
    scratch=out_path.parent/'private-staging';scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='worker-',dir=scratch) as temporary:
        root=Path(temporary)
        shutil.copytree(artifact/'evalbench',root/'evalbench')
        shutil.copytree(artifact/'model',root/'model')
        (root/'input.jsonl').write_bytes(data_path.read_bytes())
        shutil.copytree(cache,root/'incoming-cache')
        # The evaluator output and cache live in the existing writable scratch
        # allowance. The submitted package and input remain read-only.
        arguments=['evalbench/evaluate.py','--data','input.jsonl','--out','.harness-check/result.json',
            '--batch-size',str(batch_size),'--padding-side',padding_side,'--batch-mode',batch_mode,
            '--model-dir','model','--cache-dir','__PRIVATE_CACHE__']
        code=("import os,runpy,shutil,sys; "
              "os.environ['OMP_NUM_THREADS']='1'; os.environ['OPENBLAS_NUM_THREADS']='1'; os.environ['PYTHONHASHSEED']='0'; "
              "scratch=os.path.join(os.path.dirname(os.getcwd()),'scratch'); "
              "cache=os.path.join(scratch,'cache'); shutil.copytree('incoming-cache',cache,dirs_exist_ok=True); "
              f"sys.argv={arguments!r}; sys.argv[sys.argv.index('--out')+1]=os.path.join(scratch,'result.json'); "
              "sys.argv[sys.argv.index('--cache-dir')+1]=cache; runpy.run_path('evalbench/evaluate.py',run_name='__main__')")
        def retain(work):
            work=Path(work)
            private=work.parent/'scratch'
            output=private/'result.json'
            assert not output.is_symlink() and output.resolve().is_relative_to(private.resolve())
            raw=output.read_bytes();assert len(raw)<=64*1024*1024
            cache_root=private/'cache'
            if cache_root.exists():
                total=0
                for source in cache_root.rglob('*'):
                    assert not source.is_symlink() and source.resolve().is_relative_to(cache_root.resolve())
                    if source.is_file():
                        total+=source.stat().st_size;assert total<256*1024*1024
                        target=cache/source.relative_to(cache_root)
                        target.parent.mkdir(exist_ok=True,parents=True);target.write_bytes(source.read_bytes())
            return raw.decode('utf8')
        started=time.monotonic()
        process=safe_executor.start(['python','-X','utf8','-c',code],cwd=str(root),env=dict(os.environ),
            readonly_source=True,time_limit=timeout,retain_output=retain,defer_cleanup=True,
            workspace_scope=(str(artifact),'task:terminal-windows-verifier','evaluator'),
            **safe_executor.check_options())
        stdout,stderr=process.communicate(timeout=timeout+30)
        status=process.wait(timeout=timeout+30)
        measurement=dict(seconds=round(time.monotonic()-started,3),exitCode=status,
            isolation=process.isolation,timings=process.phase_timings(),batchSize=batch_size,
            paddingSide=padding_side,batchMode=batch_mode,timeout=timeout,
            executionEnvironment=process.execution_environment)
        with Path(os.environ['MODOT_TERMINAL_WORKER_LOG']).open('a',encoding='utf8') as handle:
            handle.write(json.dumps(measurement)+'\n')
        assert status==0,stderr.decode('utf8','replace')[-4000:]
        assert isinstance(process.retained_output,str),process.retained_output
        parsed=json.loads(process.retained_output)
        out_path.write_text(json.dumps(parsed),encoding='utf8')
        return parsed
