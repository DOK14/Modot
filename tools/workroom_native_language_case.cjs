// Companion to accept_workroom_language.cjs. MODOT_ACCEPT_LANGUAGE=c|cpp|rust|python,
// MODOT_ACCEPT_PROJECT points to a real checkout; edits are made only in a fresh copy.
const assert = require('node:assert/strict'),
  fs = require('node:fs'),
  path = require('node:path');
const { createHash } = require('node:crypto');
const samples = {
  python: {
    file: 'entry.py',
    declaration: 'import json\nfrom loop import filelock\n',
    cross: 'filelock.atomic_js',
    want: 'atomic_json',
    signature: 'json.dumps(',
    expected: /obj[\s\S]*ensure_ascii/,
    local: (n) => 'class W:\n    only' + n + ': int = 1\n\nW().only',
  },
  c: {
    file: 'entry.c',
    declaration: '#include "zlib.h"\n',
    cross: 'void probe(void){(void)compressB',
    want: 'compressBound',
    signature: 'void probe(void){(void)compressBound(',
    expected: /compressBound.*sourceLen/,
    local: (n) => 'struct W { int only' + n + '; }; void probe(void){struct W x; x.only',
  },
  cpp: {
    file: 'entry.cpp',
    declaration: '#include <fmt/format.h>\n',
    cross: 'int main(){(void)fmt::formatted_si',
    want: 'formatted_size',
    signature: 'int main(){(void)fmt::format(',
    expected: /format.*fmt/,
    local: (n) => 'struct W { int only' + n + '; }; void probe(){W x; x.only',
  },
  rust: {
    file: 'entry.rs',
    declaration: 'use itoa::Buffer;\n',
    cross: '#[test] fn probe(){let mut b=Buffer::new(); b.for',
    want: 'format',
    signature: '#[test] fn probe(){let mut s=String::new(); s.push_str(',
    expected: /push_str.*str/,
    local: (n) =>
      'struct W { only' + n + ': i32 }\n#[test] fn probe(){let x=W { only' + n + ': 0 }; x.only',
  },
};
function fixture(language, project) {
  const source = process.env.MODOT_ACCEPT_PROJECT,
    s = samples[language];
  assert.ok(source && s, 'provide a project and a known language');
  if (language === 'python') {
    const pkg = path.join(project, 'loop');
    fs.mkdirSync(pkg, { recursive: true });
    for (const name of ['__init__.py', 'filelock.py'])
      fs.copyFileSync(path.join(source, 'loop', name), path.join(pkg, name));
    fs.writeFileSync(path.join(project, s.file), '# disk\n');
    fs.writeFileSync(path.join(project, 'contracts.pyi'), 'def on_disk() -> int: ...\n');
    return;
  }
  fs.cpSync(source, project, {
    recursive: true,
    filter: (f) =>
      ![
        'target',
        '.git',
        '.cache',
        'compile_commands.json',
        'entry.c',
        'entry.cpp',
        'entry.rs',
      ].includes(path.basename(f)),
  });
  fs.writeFileSync(path.join(project, s.file), '// disk\n');
  if (language === 'rust') {
    fs.appendFileSync(
      path.join(project, 'Cargo.toml'),
      '\n[[test]]\nname = "modot_probe_entry"\npath = "entry.rs"\n',
    );
    return;
  }
  const includes = [language === 'c' ? project : path.join(project, 'include')];
  if (process.env.INCLUDE) includes.push(...process.env.INCLUDE.split(';').filter(Boolean));
  const file = path.join(project, s.file);
  fs.writeFileSync(
    path.join(project, 'compile_commands.json'),
    JSON.stringify([
      {
        file,
        directory: project,
        arguments: [
          ...(language === 'c' ? ['clang', '-std=c11'] : ['clang++', '-std=c++17']),
          ...includes.map((s) => '-I' + s),
          '-fsyntax-only',
          file,
        ],
      },
    ]),
  );
}
function evidence(paths) {
  return Object.fromEntries(
    paths.map((p) => [p, createHash('sha256').update(fs.readFileSync(p)).digest('hex')]),
  );
}
function dead(processes) {
  return (
    processes.length > 0 &&
    processes.every((p) => {
      if (!p.exited) return false;
      try {
        process.kill(p.pid, 0);
        return false;
      } catch (e) {
        return e.code === 'ESRCH';
      }
    })
  );
}
async function run({ a, native, project, route, openSecond, closeSecond, report, log, until, sleep }) {
  const s = samples[native],
    plugin = native === 'c' ? 'cpp' : native;
  const comment = native === 'python' ? '#' : '//';
  const disk = comment + ' disk\n';
  const directory = path.join(process.env.HARNESS_DATA, 'runs', 'workbench', 'plugins');
  await a.manage();
  await a.button('安装并启用');
  if (native === 'rust' && process.env.MODOT_ACCEPT_SOURCE === 'managed') {
    await until(
      () =>
        fs.existsSync(directory) &&
        fs.readdirSync(directory).some((n) => n.startsWith('editor-install-')),
      'Rust installation started',
    );
    const start = Date.now();
    await a.api('/api/v2/projects', { name: 'Concurrent project during language download' });
    assert.ok(Date.now() - start < 8000, 'install blocked an unrelated project write');
    log('unrelated project write completed during Rust setup', { milliseconds: Date.now() - start });
  }
  const installed = await until(
    async () => {
      const state = await a.api(route);
      if (state.installed) return state;
      const error = await a.js(
        'document.querySelector(' +
          JSON.stringify('[data-language-plugin="' + plugin + '"] [role=alert]') +
          ')?.textContent',
      );
      return error ? { installError: error } : null;
    },
    'install ' + plugin,
    600000,
  );
  assert.ok(!installed.installError, installed.installError);
  assert.equal(installed.source, process.env.MODOT_ACCEPT_SOURCE || 'system');
  const item = JSON.parse(fs.readFileSync(path.join(directory, 'installed.json'))).editorLanguages[
    plugin
  ];
  const userFiles = [item.server, item.rustc, item.cargo].filter((p) => p && path.isAbsolute(p));
  if (native === 'python') {
    userFiles.push(process.env.HARNESS_PYTHON);
    if (installed.source === 'system')
      userFiles.push(path.join(path.dirname(item.server), 'dist', 'pyright-langserver.js'));
  }
  if (item.sources && path.isAbsolute(item.sources))
    userFiles.push(path.join(item.sources, 'core/src/lib.rs'));
  const before = evidence(userFiles);
  const managed = item.directory && path.join(directory, item.directory);
  if (installed.source === 'system') assert.equal(managed, undefined);
  else assert.ok(managed && fs.statSync(managed).isDirectory());
  assert.equal(report.services.length, 0);
  log('install selected correct ownership and stayed idle', {
    installed,
    managed: !!managed,
    borrowed: userFiles.length,
  });
  await a.click('[aria-label="关闭子插件管理"]');
  await a.nav('工作间');
  await a.open(s.file);
  await a.set(s.declaration + s.cross);
  await a.complete(s.want);
  log('project symbol from a different file', s.want);
  const activeProviders = await a.providers();
  await a.choose(s.want);
  await until(async () => (await a.text()).includes(s.want), 'accept semantic edit');
  await a.set(s.declaration + s.signature);
  log('library signature', await a.signature(s.expected));
  const hovered = s.signature.match(/(\w+)\($/)[1];
  log('library hover', (await a.hover(hovered)).slice(0, 400));
  await a.set(s.local('Alpha'));
  await a.complete('onlyAlpha');
  let b = await openSecond();
  await b.nav('工作间');
  await b.open(s.file);
  assert.equal(await b.text(), disk);
  await b.set(s.local('Beta'));
  await b.complete('onlyBeta');
  assert.ok(!(await b.labels()).includes('onlyAlpha'));
  await a.set(s.local('Alpha') + 'A');
  await a.complete('onlyAlpha');
  assert.ok(!(await a.labels()).includes('onlyBeta'));
  assert.equal(fs.readFileSync(path.join(project, s.file), 'utf8'), disk);
  assert.equal(report.services.filter((p) => !p.exited).length, 2);
  log('same checkout and file, independent semantic results', {
    A: await a.labels(),
    B: await b.labels(),
  });
  if (native === 'python') {
    const windows = [[a, 'onlyAlphaStub', 'onlyBetaStub'], [b, 'onlyBetaStub', 'onlyAlphaStub']];
    for (const [window, name, other] of windows) {
      await window.open('contracts.pyi');
      await window.set('def ' + name + '() -> int: ...\n');
      await window.open(s.file);
      await window.set('import contracts\ncontracts.only');
      await window.complete(name);
      assert.ok(!(await window.labels()).includes(other));
    }
    await a.complete('onlyAlphaStub');
    assert.ok(!(await a.labels()).includes('onlyBetaStub'));
    assert.equal(fs.readFileSync(path.join(project, 'contracts.pyi'), 'utf8'), 'def on_disk() -> int: ...\n');
    log('unsaved Python stub imports are isolated by window', { A: await a.labels(), B: await b.labels() });
  }
  if (installed.source === 'system') {
    const [firstService, secondService] = report.services.filter((p) => !p.exited);
    closeSecond();
    await until(() => dead([secondService]), 'closed window released its service');
    assert.ok(!firstService.exited);
    b = await openSecond();
    await b.nav('工作间');
    await b.open(s.file);
    assert.equal(await b.text(), disk);
    await b.set(s.local('NewWindow'));
    await b.complete('onlyNewWindow');
    assert.equal(report.services.filter((p) => !p.exited).length, 2);
    log('closing a window released only its service; reopened from disk', secondService.pid);
  }
  await b.manage();
  await b.button('停用语言插件');
  await until(
    async () => !(await a.api(route)).enabled && dead(report.services),
    'workers exited after disabling',
  );
  const count = report.services.length;
  await a.set(comment + ' ordinary edit with services stopped\n');
  await a.click('.workroom-save:not(:disabled)');
  await until(
    () => fs.readFileSync(path.join(project, s.file), 'utf8').includes('ordinary edit'),
    'normal save',
  );
  assert.equal(report.services.length, count);
  log('disabled, real processes gone; normal editing saved', count);
  await b.button('启用语言插件');
  await until(async () => (await a.api(route)).enabled, 'enable');
  await until(
    async () => (await a.providers()) === activeProviders,
    'language provider reattached to the other editor',
  );
  await a.set(s.local('AfterEnable'));
  await a.complete('onlyAfterEnable');
  const last = report.services.at(-1);
  assert.ok(!last.exited);
  await b.button('卸载语言插件');
  await until(
    async () =>
      !(await a.api(route)).installed && dead(report.services) && (!managed || !fs.existsSync(managed)),
    'uninstall including disk and processes',
  );
  assert.deepEqual(evidence(userFiles), before);
  await a.set(comment + ' ordinary edit after uninstall');
  await sleep(220);
  assert.equal(await a.text(), comment + ' ordinary edit after uninstall');
  assert.ok(
    report.services.every((p) => p.code === 0 && !p.signal),
    'expected graceful LSP shutdown',
  );
  log('uninstalled, all PIDs exited cleanly, external files retained', {
    sha256: before,
    pids: report.services.map((p) => p.pid),
    managedRemoved: !!managed,
  });
  assert.ok(!report.unexpectedShow && report.windows.every((w) => w.offscreen && !w.visible));
}
module.exports = { fixture, run };
