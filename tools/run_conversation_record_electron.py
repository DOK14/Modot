"""Verify a Git tree with the existing hidden Electron and a fresh test profile."""

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile


def fault_points(source):
    """Pause only the isolated copy at the two durable publication boundaries."""
    module = source / 'loop/conversation_record.py'
    code = module.read_text(encoding='utf-8')
    for anchor, phase in [("                with FileLock(W.home() / 'registry.lock', timeout=2):", 'before_publish'),
                          ('                _finish_write(state, pending, _file_stamp(target))', 'after_publish')]:
        if code.count(anchor) != 1:
            raise ValueError('Publication breakpoint must identify one statement')
        code = code.replace(anchor, f'                _acceptance_pause(directory, pending, {phase!r})\n' + anchor)
    module.write_text(code + '''

def _acceptance_pause(directory, pending, phase):
    control = Path(os.environ['HARNESS_TEST_ROOT'])
    request = W.read(control / 'fault-request.json')
    if request.get('phase') == phase and request.get('session') == directory.name:
        atomic_json(control / 'fault-reached.json', dict(phase=phase, pid=os.getpid(), revision=pending['revision']))
        threading.Event().wait(60)
''', encoding='utf-8')


def main():
    import _winapi

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='HEAD')
    parser.add_argument('--dependencies', type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    node, git = shutil.which('node'), shutil.which('git')
    electron = repo/'desktop/node_modules/electron/dist/electron.exe'
    if not node or not git or not electron.is_file():
        parser.error('The existing Electron, Node and Git are required')
    out = Path(tempfile.mkdtemp(prefix='modot-conversation-record-'))
    source = out/'source'
    source.mkdir()
    print(out, flush=True)
    tree = subprocess.check_output([git,'rev-parse','--verify','--end-of-options',args.ref+'^{tree}'], cwd=repo, text=True).strip()
    archive = out/'source.tar'
    subprocess.run([git,'archive','--format=tar','--output='+str(archive),tree,
                    'bin','desktop','harness','loop','tools'],cwd=repo,check=True)
    subprocess.run(['tar.exe','-xf',str(archive),'-C',str(source)],check=True)
    archive.unlink()
    fault_points(source)
    for folder in ('desktop/node_modules','desktop/renderer-v2/node_modules'):
        _winapi.CreateJunction(str((repo/folder).resolve(strict=True)),str(source/folder))
    prefixes = ('HARNESS_', 'PYTHON', 'ELECTRON_', 'GIT_', 'GH_', 'GITHUB_', 'OPENAI_', 'DEEPSEEK_', 'GLM_', 'KIMI_')
    env = {key:value for key,value in os.environ.items() if not key.upper().startswith(prefixes)
           and not key.upper().endswith(('_API_KEY','_AUTH_TOKEN'))}
    env.update(PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
    if args.dependencies:
        deps = str(args.dependencies.resolve(strict=True))
        env.update(PYTHONPATH=deps, HARNESS_WORKBENCH_DEPENDENCIES=deps)
    with (out/'build.log').open('wb') as log:
        for command in (('node_modules/typescript/bin/tsc','--noEmit'),
                        ('node_modules/vite/bin/vite.js','build','--logLevel','error')):
            subprocess.run([node,*command],cwd=source/'desktop/renderer-v2',env=env,stdout=log,
                           stderr=subprocess.STDOUT,check=True,timeout=90)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        port = listener.getsockname()[1]
    profile = out/'profile'
    profile.mkdir()
    (profile/'display-language.json').write_text(json.dumps('zh-CN'), encoding='utf-8')
    data = out/'data'
    env.update(USERPROFILE=str(profile), HARNESS_USER_DATA=str(profile), HARNESS_DATA=str(data),
               HARNESS_MODELS=str(out/'test-models.json'), HARNESS_CREDS=str(out/'no-credentials'),
               HARNESS_HABITS=str(out/'no-habits.md'), HARNESS_HABITS_INDEX=str(out/'no-habits.json'),
               HARNESS_HOOKS=str(out/'no-hooks.json'), HARNESS_TEST_ROOT=str(out), HARNESS_APP=str(source),
               HARNESS_START_HIDDEN='1', HARNESS_UI='v2', HARNESS_PORT=str(port),
               HARNESS_PYTHON=sys.executable, HARNESS_GIT=git)
    with (out/'electron.log').open('wb') as log:
        run = subprocess.run([str(electron),str(source/'tools/accept_conversation_records.cjs')],cwd=source,
                             env=env,stdout=log,stderr=subprocess.STDOUT,timeout=255,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    report = out/'result.json'
    if not report.is_file():
        raise SystemExit('Electron result missing. See '+str(out/'electron.log'))
    result = json.loads(report.read_text(encoding='utf-8'))
    result.update(tree=tree, output=str(out), exitCode=run.returncode)
    report.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'passed':len(result['passed']), 'error':result.get('error'), 'report':str(report)},
                     ensure_ascii=False),flush=True)
    return 1 if run.returncode or result.get('error') or len(result['passed']) != 10 else 0


if __name__ == '__main__':
    raise SystemExit(main())
