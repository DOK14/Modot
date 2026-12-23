"""Fixed Django tree: replay old preparation versus delta preparation. No LLM."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

from loop import safe_executor as S, verification_workspace as pool


def legacy(root, target, lease, *, source_revision, readonly_source, trusted_source,
           populate_workspace, source_guard, validate, verify_copy, sid):
    """The three expensive operations in the retained trace, in original order."""
    started = time.monotonic()
    S._copy(root, target, trusted=trusted_source, incremental=bool(lease and lease['reused']))
    copied = time.monotonic()
    S._acl(target, sid, 'RX')
    permitted = time.monotonic()
    sizes = [p.stat().st_size for p in target.rglob('*') if p.is_file()]
    lease.update(preparedSource=(str(root), source_revision), protectedBytes=sum(sizes), protectedFiles=len(sizes))
    lease['sourceTimings'] = dict(sourceSync=round((copied-started)*1000),
        sourcePermissions=round((permitted-copied)*1000),
        sourceAccounting=round((time.monotonic()-permitted)*1000))
    return False


def main():
    source = Path(sys.argv[1]).resolve()
    output = Path(sys.argv[2]).resolve()
    output.mkdir(parents=True, exist_ok=True)
    os.environ.update(PYTHONUTF8='1', HARNESS_DATA=str(output/'data'),
                      HARNESS_SANDBOX_PYTHON_ROOT=str(Path(sys.executable).parent))
    results=[]
    with tempfile.TemporaryDirectory(prefix='modot-delta-source-') as temp:
        root=Path(temp)/'django'
        shutil.copytree(source,root,ignore=shutil.ignore_patterns('.git','__pycache__','.venv'))
        file=root/'django/db/models/constraints.py'
        original=file.read_bytes()
        for mode in ('old-preparation-replay','delta'):
            scope=('whole-repo-fixed',mode,str(root))
            try:
                for i in range(4):
                    file.write_bytes(original+f'\n# fixed preparation revision {i}\n'.encode())
                    start=time.monotonic()
                    with patch.object(S,'_prepare_source',legacy) if mode.startswith('old') else nullcontext():
                        proc=S.start(['python','-c',f"import django; from pathlib import Path; assert 'revision {i}' in Path('django/db/models/constraints.py').read_text(encoding='utf8'); print(django.get_version())"],
                            cwd=root,readonly_source=True,trusted_source=True,defer_cleanup=True,
                            workspace_scope=scope,source_revision=f'fixed-{i}')
                        stdout,stderr=proc.communicate(timeout=60)
                    assert proc.returncode==0,(stdout,stderr)
                    # The process family must be released before attempting reuse.
                    until=time.monotonic()+5
                    while any(r['scope']==scope and r['busy'] for r in pool._leases):
                        assert time.monotonic()<until
                        time.sleep(.01)
                    result=dict(mode=mode,step=i,cold=i==0,seconds=round(time.monotonic()-start,3),timings=proc.startup_timings)
                    results.append(result)
                    (output/'result.json').write_text(json.dumps(results,indent=2),encoding='utf8')
                    print(json.dumps(result),flush=True)
            finally:
                pool.finish_scope(scope[0],scope[1])
    print('DONE',output,flush=True)


if __name__=='__main__': main()
