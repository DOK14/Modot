// Run with the existing Electron binary. The real renderer, backend, preload and TypeScript service are exercised.
const { app, BrowserWindow, ipcMain } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs'),
  os = require('node:os'),
  path = require('node:path');
const { randomUUID } = require('node:crypto');
const Module = require('node:module');
const root = path.resolve(__dirname, '..'),
  desk = path.join(root, 'desktop'),
  front = path.join(desk, 'renderer-v2');
const native = process.env.MODOT_ACCEPT_LANGUAGE;
const plugin = native === 'c' || native === 'cpp' ? 'cpp' : native || 'typescript';
const nativeCase = native ? require('./workroom_native_language_case.cjs') : null;
const out = fs.mkdtempSync(
  path.join(process.env.MODOT_LANGUAGE_CASES || os.tmpdir(), plugin + '-electron-'),
);
const project = path.join(out, 'renderer-v2'),
  report = { electron: process.versions.electron, checks: [], threads: [], services: [], windows: [] };
const log = (label, detail) => {
  report.checks.push({ label, detail });
  console.log(label, JSON.stringify(detail));
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = JSON.stringify;
async function until(read, label, ms = 32000) {
  const end = Date.now() + ms;
  let last;
  do {
    try {
      const value = await read();
      if (value) return value;
    } catch (e) {
      last = e.message;
    }
    await sleep(100);
  } while (Date.now() < end);
  throw Error('Timeout ' + label + (last ? ' ' + last : ''));
}
function fixture() {
  fs.mkdirSync(project);
  fs.cpSync(path.join(front, 'src'), path.join(project, 'src'), { recursive: true });
  for (const file of ['package.json', 'tsconfig.json'])
    fs.copyFileSync(path.join(front, file), path.join(project, file));
  for (const name of [
    '@codemirror/view',
    '@codemirror/state',
    'style-mod',
    'w3c-keyname',
    '@marijn/find-cluster-break',
  ]) {
    if (fs.existsSync(path.join(front, 'node_modules', name)))
      fs.cpSync(path.join(front, 'node_modules', name), path.join(project, 'node_modules', name), {
        recursive: true,
        dereference: true,
      });
  }
  fs.writeFileSync(path.join(project, 'entry.ts'), '// TS on disk\n');
  fs.writeFileSync(path.join(project, 'assist.js'), '// JS on disk\n');
  fs.writeFileSync(path.join(project, 'shared.ts'), 'export const diskOnly=1;\n');
}
const compiled = Module.prototype._compile,
  main = path.join(desk, 'main.js');
Module.prototype._compile = function (src, file) {
  if (file === main) src = src.replace('webPreferences: {', 'webPreferences: {offscreen:true,');
  return compiled.call(this, src, file);
};
const originalLoad = Module._load;
Module._load = function (id, parent, ...rest) {
  const obj = originalLoad.call(this, id, parent, ...rest);
  if (id === 'node:worker_threads' && parent?.filename.endsWith('workroom-language.cjs')) {
    return {
      ...obj,
      Worker: class extends obj.Worker {
        constructor(file, options) {
          super(file, options);
          const r = { id: this.threadId, online: false, exited: false };
          report.threads.push(r);
          this.on('online', () => {
            r.online = true;
          });
          this.once('exit', (c) => {
            r.exited = true;
            r.code = c;
          });
        }
      },
    };
  }
  if (id === 'node:child_process' && parent?.filename.endsWith('native-language-client.cjs')) {
    return {
      ...obj,
      spawn(exe, args, opts) {
        const child = obj.spawn(exe, args, opts);
        const record = { executable: exe, pid: child.pid, exited: false };
        report.services.push(record);
        child.once('close', (code, signal) => Object.assign(record, { exited: true, code, signal }));
        return child;
      },
    };
  }
  return obj;
};
// The desktop currently creates one shell. Bind a second genuine renderer to its own production
// origin check, sharing the same browser storage, backend and project. Only the test dispatches IPC by window.
const bridgeFile = require.resolve(path.join(desk, 'bridge-v2.cjs')),
  install = require(bridgeFile);
const primary = new Map(),
  secondary = new Map(),
  nativeHandle = ipcMain.handle.bind(ipcMain);
let second, options, first, collecting;
ipcMain.handle = (name, fn) => {
  if (!collecting) return nativeHandle(name, fn);
  collecting.set(name, fn);
  if (collecting === primary)
    nativeHandle(name, (event, ...args) => {
      const table =
        second && !second.isDestroyed() && event.sender === second.webContents ? secondary : primary;
      return table.get(name)(event, ...args);
    });
};
function bind(opts, table) {
  collecting = table;
  try {
    return install(opts);
  } finally {
    collecting = null;
  }
}
require.cache[bridgeFile].exports = (opts) => {
  options = opts;
  return bind(opts, primary);
};
app.on('browser-window-created', (_, win) => {
  report.windows.push({ offscreen: win.webContents.isOffscreen(), visible: win.isVisible() });
  win.on('show', () => {
    report.unexpectedShow = true;
    win.hide();
  });
});
const route = '/api/v2/plugins/applications/code-workroom/languages/' + plugin;
const editor = 'document.querySelector(".workroom-text-editor .cm-content")';
const view = editor + '?.cmTile?.root?.view';
function ui(win) {
  const wc = win.webContents,
    js = (code) => wc.executeJavaScript(code, true);
  async function api(url, body) {
    const r = await js(
      'window.workbench.request(' +
        q({
          path: url,
          method: body ? 'POST' : 'GET',
          body,
          requestId: body ? randomUUID() : undefined,
        }) +
        ')',
    );
    assert.ok([200, 201, 202].includes(r.status), url + ' ' + q(r));
    return r.body;
  }
  async function click(selector) {
    const expr = 'document.querySelector(' + q(selector) + ')';
    await until(() => js('!!' + expr), selector);
    await js(expr + '.click()');
  }
  async function buttonReady(label) {
    const expr =
      '[...document.querySelectorAll(' +
      q('[data-language-plugin="' + plugin + '"] button') +
      ')].find(x=>!x.disabled&&x.textContent===' +
      q(label) +
      ')';
    await until(() => js('!!(' + expr + ')'), label);
    return expr;
  }
  async function button(label) {
    const expr = await buttonReady(label);
    await js('(' + expr + ').click()');
  }
  const nav = (n) => click('.surface-navigation [aria-label="' + n + '"]');
  async function manage() {
    await nav('插件管理');
    await click('[aria-label="添加工作间子插件"]');
  }
  async function open(file) {
    const expr =
      '[...document.querySelectorAll(".workbench .file-row")].find(x=>x.textContent.trim()===' +
      q(file) +
      '||x.textContent.trim().endsWith(' +
      q(file) +
      '))';
    await until(() => js('!!(' + expr + ')'), 'file ' + file);
    await js('(' + expr + ').click()');
    await until(
      () =>
        js(
          '!!(' +
            view +
            ')&&document.querySelector(".editor-tabs [aria-current=page]")?.title.split("/").pop()===' +
            q(file),
        ),
      file + ' tab',
    );
  }
  const text = () => js(view + '?.state.doc.toString()');
  async function set(text) {
    await js(
      '(()=>{const v=' +
        view +
        ';v.focus();v.dispatch({changes:{from:0,to:v.state.doc.length,insert:' +
        q(text) +
        '},selection:{anchor:' +
        text.length +
        '},userEvent:"input.type"});return true})()',
    );
    await until(async () => (await js(view + '.state.doc.toString()')) === text, 'draft');
  }
  async function key(key, params = {}) {
    await js(
      '(()=>{const e=' +
        editor +
        ';e.focus();e.dispatchEvent(new KeyboardEvent("keydown",{key:' +
        q(key) +
        ',bubbles:true,cancelable:true,...' +
        q(params) +
        '}));return true})()',
    );
  }
  const labels = () =>
    js(
      '[...document.querySelectorAll(".cm-tooltip-autocomplete .cm-completionLabel")].map(e=>e.textContent)',
    );
  async function complete(label) {
    await key(' ', { code: 'Space', ctrlKey: true, keyCode: 32 });
    await until(async () => (await labels()).includes(label), 'completion ' + label);
  }
  async function choose(label) {
    const expr =
      '[...document.querySelectorAll(".cm-tooltip-autocomplete li")].find(x=>x.querySelector(".cm-completionLabel")?.textContent===' +
      q(label) +
      ')';
    await js(
      '(()=>{const e=' +
        expr +
        ';for(const type of ["mousedown","mouseup","click"]) e.dispatchEvent(new MouseEvent(type,{bubbles:true,cancelable:true}));return true})()',
    );
  }
  async function signature(rx) {
    await key(' ', { code: 'Space', ctrlKey: true, shiftKey: true, keyCode: 32 });
    return until(async () => {
      const s = await js('document.querySelector(".workroom-signature")?.textContent||""');
      return rx.test(s) && s;
    }, 'signature ' + rx);
  }
  async function hover(symbol) {
    const point = await js(
      `(() => {
        const v = ${view}, name = ${q(symbol)};
        const pos = v.state.doc.toString().lastIndexOf(name);
        if (pos < 0) return null;
        const box = v.coordsAtPos(pos + Math.min(2, name.length - 1));
        return box && { x: Math.round(box.left), y: Math.round((box.top + box.bottom) / 2) };
      })()`,
    );
    assert.ok(point, symbol + ' is visible');
    wc.sendInputEvent({ type: 'mouseMove', x: 1, y: 1 });
    wc.sendInputEvent({ type: 'mouseMove', ...point });
    return until(async () => {
      const info = await js('document.querySelector(".workroom-symbol-hover")?.textContent || ""');
      return info.includes(symbol) && info.length > symbol.length && info;
    }, 'symbol hover ' + symbol);
  }
  return {
    js,
    providers: () => js(view + '.state.languageDataAt("autocomplete",0).length'),
    api,
    nav,
    manage,
    button,
    buttonReady,
    open,
    text,
    set,
    key,
    complete,
    choose,
    signature,
    hover,
    click,
    labels,
  };
}
async function openSecond() {
  second = new BrowserWindow({
    show: false,
    width: 1260,
    height: 830,
    titleBarStyle: 'hidden',
    titleBarOverlay: true,
    webPreferences: {
      offscreen: true,
      backgroundThrottling: false,
      contextIsolation: true,
      sandbox: true,
      preload: path.join(desk, 'preload-v2.cjs'),
    },
  });
  bind({ ...options, getWindow: () => second }, secondary);
  await second.loadURL(first.webContents.getURL());
  const b = ui(second);
  await until(() => b.js('!!document.querySelector(".surface-navigation")'), 'second shell');
  return b;
}
async function run() {
  if (nativeCase) nativeCase.fixture(native, project);
  else fixture();
  Object.assign(process.env, {
    HARNESS_DATA: path.join(out, 'data'),
    HARNESS_USER_DATA: path.join(out, 'profile'),
    HARNESS_START_HIDDEN: '1',
    HARNESS_MODELS: path.join(out, 'models.json'),
    HARNESS_CREDS: path.join(out, 'empty.env'),
    HARNESS_CTX: '131072',
  });
  app.setPath('userData', process.env.HARNESS_USER_DATA);
  require(main);
  first = await until(
    () => BrowserWindow.getAllWindows().find((w) => w.webContents.getURL().includes('renderer-v2')),
    'main window',
    60000,
  );
  const a = ui(first);
  await until(() => a.js('!!document.querySelector(".surface-navigation")'), 'shell');
  const p = await a.api('/api/v2/projects', { name: 'Modot renderer language acceptance' }),
    rr = '/api/v2/projects/' + p.id + '/resources';
  const resource = await a.api(rr, { kind: 'code', path: project });
  await a.api(rr + '/' + resource.id + '/permission', {
    permission: 'read',
    execute: false,
    write: false,
    confirm: true,
  });
  const t = await a.api('/api/v2/conversations/threads', { title: '语言工程验收', projectId: p.id });
  await a.api('/api/v2/conversations/threads/' + t.id + '/scope', {
    projectId: p.id,
    resourceIds: [resource.id],
  });
  await a.js('localStorage.setItem("workbench-v2-conversation-selected",' + q(q(t.id)) + ')');
  await first.webContents.reload();
  await until(() => a.js('!!document.querySelector(".surface-navigation")'), 'reloaded');
  if (nativeCase)
    return nativeCase.run({
      a,
      native,
      project,
      route,
      openSecond,
      closeSecond: () => second.destroy(),
      report,
      log,
      until,
      sleep,
    });
  await a.manage();
  await a.button('安装并启用');
  await until(async () => (await a.api(route)).enabled, 'install', 60000);
  const installed = await a.api(route);
  const plugins = path.join(process.env.HARNESS_DATA, 'runs', 'workbench', 'plugins');
  const payload = path.join(
    plugins,
    fs.readdirSync(plugins).find((n) => /^editor-ts-[a-f0-9]{32}$/.test(n)),
  );
  const bytes = fs
    .readdirSync(payload, { recursive: true })
    .map((n) => fs.statSync(path.join(payload, n)))
    .filter((s) => s.isFile())
    .reduce((a, s) => a + s.size, 0);
  report.installedBytes = bytes;
  assert.equal(report.threads.length, 0);
  log('installed on demand; no idle worker', installed);
  await a.click('[aria-label="关闭子插件管理"]');
  await a.nav('工作间');
  await a.open('entry.ts');
  await a.set('snippetTempl');
  await a.complete('snippetTemplate');
  await a.choose('snippetTemplate');
  const imported = await until(async () => {
    const s = await a.text();
    return /import.*snippetTemplate.*editorSnippets/.test(s) && s;
  }, 'accepted auto-import');
  log('cross-file completion inserts the existing renderer export and import into the draft', imported);
  await a.set('import { EditorView } from "@codemirror/view";\nEditorView.findFromDOM(');
  log('installed library signature', await a.signature(/findFromDOM.*HTMLElement.*EditorView/));
  await a.open('assist.js');
  await a.set('const message = "Modot";\nmessage.toUpperC');
  await a.complete('toUpperCase');
  await a.set('const message = "Modot";\nmessage.slice(');
  log('JavaScript member completion and library signature', await a.signature(/slice.*start.*end/));
  await a.open('shared.ts');
  await a.set('export function onlyAlpha(name: string) { return name; }\n');
  await a.open('entry.ts');
  await a.set('import * as shared from "./shared";\nshared.only');
  await a.complete('onlyAlpha');
  const b = await openSecond();
  await b.nav('工作间');
  await b.open('shared.ts');
  assert.equal(await b.text(), 'export const diskOnly=1;\n');
  await b.set('export function onlyBeta(count: number) { return count; }\n');
  await b.open('entry.ts');
  assert.equal(await b.text(), '// TS on disk\n');
  await b.set('import * as shared from "./shared";\nshared.only');
  await b.complete('onlyBeta');
  assert.ok(!(await b.labels()).includes('onlyAlpha'));
  await a.set('import * as shared from "./shared";\nshared.onlyA');
  await a.complete('onlyAlpha');
  assert.ok(!(await a.labels()).includes('onlyBeta'));
  assert.equal(fs.readFileSync(path.join(project, 'shared.ts'), 'utf8'), 'export const diskOnly=1;\n');
  log('two native windows see independent unsaved exports; disk unchanged', {
    a: await a.labels(),
    b: await b.labels(),
  });
  await b.manage();
  await b.button('停用语言插件');
  await until(
    async () => !(await a.api(route)).enabled && report.threads.every((x) => x.exited),
    'all workers exited',
  );
  const before = report.threads.length;
  await a.set('// plain edit after disabling\nconst alive = 1;\n');
  await a.key(' ', { code: 'Space', ctrlKey: true, keyCode: 32 });
  await sleep(450);
  assert.equal(report.threads.length, before);
  await a.click('.workroom-save:not(:disabled)');
  await until(
    () => fs.readFileSync(path.join(project, 'entry.ts'), 'utf8').includes('const alive = 1;'),
    'normal save while disabled',
  );
  log(
    'disabled from other window, workers exited and normal editing remained available',
    await a.text(),
  );
  await b.click('[aria-label="关闭子插件管理"]');
  await b.nav('工作间');
  await b.open('entry.ts');
  assert.ok((await b.text()).includes('shared.only'));
  await b.click('.workroom-save:not(:disabled)');
  await until(
    () => b.js('!!document.querySelector(".file-feedback[role=alert]")'),
    'stale save reported',
  );
  assert.ok(fs.readFileSync(path.join(project, 'entry.ts'), 'utf8').includes('const alive = 1;'));
  assert.ok((await b.text()).includes('shared.only'));
  log(
    'stale second-window save preserved the saved file and its own draft',
    await b.js('document.querySelector(".file-feedback").textContent'),
  );
  await b.manage();
  await b.button('启用语言插件');
  await until(async () => (await a.api(route)).enabled, 'enabled');
  await a.set('import * as shared from "./shared";\nshared.onlyAl');
  await a.complete('onlyAlpha');
  await b.button('卸载语言插件');
  await until(
    async () => !(await a.api(route)).installed && report.threads.every((x) => x.exited),
    'uninstalled',
  );
  // Windows can finish releasing a retired compiler after the registry and UI reflect removal.
  await b.buttonReady('安装并启用');
  await until(
    () => fs.existsSync(plugins) && !fs.readdirSync(plugins).some((n) => /^editor-ts-/.test(n)),
    'managed compiler removed',
  );
  await a.set('// plain after uninstall');
  assert.equal(await a.text(), '// plain after uninstall');
  log('re-enabled then uninstalled; payload and active worker removed', await a.api(route));
  assert.ok(!report.unexpectedShow && report.windows.every((w) => w.offscreen && !w.visible));
}
const hardStop = setTimeout(() => finish(Error('total acceptance deadline')), native ? 900000 : 220000);
let done = false;
function finish(error) {
  if (done) return;
  done = true;
  clearTimeout(hardStop);
  report.success = !error;
  if (error) {
    report.error = error.stack;
    console.error(report.error);
  }
  fs.writeFileSync(path.join(out, 'result.json'), q(report, null, 2));
  console.log('Evidence ' + out);
  process.exitCode = error ? 1 : 0;
  if (second && !second.isDestroyed()) second.destroy();
  app.quit();
}
run().then(() => finish(), finish);
