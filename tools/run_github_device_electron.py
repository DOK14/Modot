"""Run the GitHub Device Flow fixture in hidden Electron on a Git tree snapshot."""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile


def configure_fixture(source):
    # Replace transport destinations only in this isolated test copy.
    oauth = source / 'loop/plugin_connections.py'
    code = oauth.read_text(encoding='utf-8')
    marker = '\n_flows={}'
    if code.count(marker) != 1:
        raise ValueError('Cannot wire the GitHub device fixture')
    oauth.write_text(code.replace(marker, '''
fixture = os.environ['HARNESS_GITHUB_FIXTURE_ORIGIN']
GITHUB_DEVICE_CODE = fixture + '/github/device-code'
GITHUB_DEVICE_VERIFY = fixture + '/github/device'
GITHUB_TOKEN = fixture + '/github/device-token'
GITHUB_APP_CLIENT_ID = 'Iv23fixtureModot'
GITHUB_API = fixture + '/github/api'
GITHUB_WEB = fixture + '/github'
''' + marker), encoding='utf-8')

    mcp = source / 'loop/plugin_mcp.py'
    code = mcp.read_text(encoding='utf-8')
    marker = '        self.url=url;'
    if code.count(marker) != 1:
        raise ValueError('Cannot wire the GitHub MCP fixture')
    mcp.write_text(code.replace(marker, '''        import os
        if url == GITHUB_RESOURCE:
            url = os.environ['HARNESS_GITHUB_FIXTURE_ORIGIN'] + '/github/mcp'
''' + marker), encoding='utf-8')


def main():
    import _winapi

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='HEAD', help='Git commit or tree to test')
    parser.add_argument('--dependencies', type=Path, help='Additional Python packages, if needed')
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    git = shutil.which('git')
    node = shutil.which('node')
    electron = repo / 'desktop/node_modules/electron/dist/electron.exe'
    if not git or not node or not electron.is_file():
        parser.error('Git, Node and the existing desktop Electron dependencies are required')

    output = Path(tempfile.mkdtemp(prefix='modot-github-device-'))
    source = output / 'source'
    source.mkdir()
    print(output, flush=True)
    tree = subprocess.check_output([git, 'rev-parse', '--verify', '--end-of-options', args.ref+'^{tree}'],
                                   cwd=repo, text=True).strip()
    archive = output / 'source.tar'
    subprocess.run([git, 'archive', '--format=tar', '--output='+str(archive), tree,
                    'bin', 'desktop', 'harness', 'loop', 'tools'], cwd=repo, check=True)
    subprocess.run(['tar.exe', '-xf', str(archive), '-C', str(source)], check=True)
    archive.unlink()
    configure_fixture(source)
    for folder in ('desktop/node_modules', 'desktop/renderer-v2/node_modules'):
        _winapi.CreateJunction(str((repo/folder).resolve(strict=True)), str(source/folder))

    prefixes = ('HARNESS_', 'PYTHON', 'ELECTRON_', 'GIT_', 'GH_', 'GITHUB_', 'OPENAI_', 'DEEPSEEK_', 'GLM_', 'KIMI_')
    env = {k:v for k,v in os.environ.items()
           if not k.upper().startswith(prefixes) and not k.upper().endswith(('_API_KEY', '_AUTH_TOKEN'))}
    profile = output / 'profile'
    profile.mkdir()
    env.update(USERPROFILE=str(profile), PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
    if args.dependencies:
        deps = str(args.dependencies.resolve(strict=True))
        env.update(PYTHONPATH=deps, HARNESS_WORKBENCH_DEPENDENCIES=deps, HARNESS_TEST_DEPENDENCIES=deps)
    renderer = source / 'desktop/renderer-v2'
    with (output/'build.log').open('wb') as log:
        for command in (('node_modules/typescript/bin/tsc', '--noEmit'),
                        ('node_modules/vite/bin/vite.js', 'build', '--logLevel', 'error')):
            subprocess.run([node, *command], cwd=renderer, env=env, stdout=log, stderr=subprocess.STDOUT,
                           check=True, timeout=90)

    with socket.socket() as tcp:
        tcp.bind(('127.0.0.1', 0))
        port = tcp.getsockname()[1]
    env.update(HARNESS_TEST_GITHUB_DEVICE='1', HARNESS_PYTHON=sys.executable, HARNESS_GIT=git,
               HARNESS_TEST_ROOT=str(output/'electron'), HARNESS_TEST_PORT=str(port))
    with (output/'electron.log').open('wb') as log:
        run = subprocess.run([str(electron), str(source/'tools/test_conversations_electron.cjs')],
                             cwd=source, env=env, stdout=log, stderr=subprocess.STDOUT,
                             timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
    reports = list((output/'electron').glob('conversation-*/result.json'))
    if len(reports) != 1:
        raise SystemExit(f'Electron acceptance report missing or ambiguous in {output}')
    report = json.loads(reports[0].read_text(encoding='utf-8'))
    if run.returncode or report.get('error') or report.get('errors'):
        raise SystemExit(f'Electron acceptance failed. See {reports[0]}')
    print(json.dumps({'passed':len(report['passed']), 'report':str(reports[0])}), flush=True)


if __name__ == '__main__':
    main()
