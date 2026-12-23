// 隐藏 Electron，真实桌面 IPC、文件服务、原版 VSIX 和独立测试配置。参数为 xabikos 1.8.0 的本地原包。
const { app, BrowserWindow } = require('electron');
const assert = require('node:assert/strict'),
  fs = require('node:fs'),
  path = require('node:path'),
  os = require('node:os');
const net = require('node:net'),
  crypto = require('node:crypto'),
  { pathToFileURL } = require('node:url');
const root = path.resolve(__dirname, '..'),
  vsix = path.resolve(process.argv[2] || 'missing.vsix');
const out = fs.mkdtempSync(path.join(os.tmpdir(), 'modot-editor-check-'));
const checked = [];
Object.assign(process.env, {
  HARNESS_START_HIDDEN: '1',
  HARNESS_DATA: path.join(out, 'data'),
  HARNESS_USER_DATA: path.join(out, 'profile'),
  HARNESS_MODELS: path.join(out, 'models.json'),
  HARNESS_CREDS: path.join(out, 'no-credentials'),
  HARNESS_HOOKS: path.join(out, 'no-hooks'),
});
app.setPath('userData', process.env.HARNESS_USER_DATA);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(fn, label) {
  const end = Date.now() + 24000;
  let error;
  do {
    try {
      const result = await fn();
      if (result) return result;
    } catch (e) {
      error = e;
    }
    await sleep(90);
  } while (Date.now() < end);
  throw Error('Timed out: ' + label + (error ? ' ' + error.message : ''));
}
async function port() {
  const server = net.createServer();
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const value = server.address().port;
  await new Promise((resolve) => server.close(resolve));
  return String(value);
}
async function run() {
  assert.equal(
    crypto.createHash('sha256').update(fs.readFileSync(vsix)).digest('hex'),
    '5c13c2a95cbeb3f2498a3e5d731be52df141628b155e34a5bdb69a437b3883fd',
  );
  process.env.HARNESS_PORT = await port();
  require('../desktop/main.js');
  const win = await waitFor(
    () => BrowserWindow.getAllWindows().find((w) => w.webContents.getURL().includes('renderer-v2')),
    'main window',
  );
  const wc = win.webContents,
    js = (source) => wc.executeJavaScript(source, true),
    q = JSON.stringify;
  const until = (expr, label = expr) => waitFor(() => js(expr), label);
  const click = async (selector) => {
    await until('!!document.querySelector(' + q(selector) + ')');
    await js('document.querySelector(' + q(selector) + ').click()');
  };
  const btn = (label, scope = 'document') =>
    'Array.from((' +
    scope +
    ').querySelectorAll("button")).find(b=>b.getClientRects().length&&b.textContent.trim()===' +
    q(label) +
    ')';
  const button = async (label, scope) => {
    const b = btn(label, scope);
    await until('!!(' + b + ')&&!(' + b + ').disabled', label);
    await js(b + '.click()');
  };
  const post = async (p, body) => {
    const v = await js(
      'window.workbench.request(' +
        JSON.stringify({ path: p, method: 'POST', body, requestId: crypto.randomUUID() }) +
        ')',
    );
    assert.equal(v.status, 200, JSON.stringify(v));
    return v.body;
  };
  const card = '[aria-label="代码工作间应用"]',
    dialog = '[role="dialog"][aria-label="代码工作间的子插件"]';
  const menu = '.workroom-edit-actions summary',
    content = '.cm-content',
    packId = 'xabikos.javascriptsnippets';
  const child = card + ' [data-child-id="' + packId + '"]',
    installFile = 'input[aria-label="选择 VSIX 扩展包"]';
  const text = () => js('document.querySelector(".cm-content").innerText');
  const key = (k, extra = {}) =>
    js(
      'document.activeElement.dispatchEvent(new KeyboardEvent("keydown",' +
        JSON.stringify({ key: k, bubbles: true, cancelable: true, ...extra }) +
        '))',
    );
  const step = (t) => {
    checked.push(t);
    console.log(t);
  };
  wc.debugger.attach('1.3');
  async function upload(file) {
    const { root: dom } = await wc.debugger.sendCommand('DOM.getDocument');
    const { nodeId } = await wc.debugger.sendCommand('DOM.querySelector', {
      nodeId: dom.nodeId,
      selector: installFile,
    });
    await wc.debugger.sendCommand('DOM.setFileInputFiles', { nodeId, files: [file] });
  }
  await click('.surface-navigation [aria-label="插件管理"]');
  await click(card + ' [aria-label="添加工作间子插件"]');
  assert.equal(
    await js('performance.getEntriesByType("resource").some(e=>e.name.includes("/readEditorVsix-"))'),
    false,
  );
  await until('!document.querySelector(' + q(dialog + ' button:nth-of-type(1)') + ')?.disabled');
  await upload(vsix);
  await until('document.querySelector(".editor-pack-preview")?.textContent.includes("43 个可用片段")');
  assert.match(
    await js('document.querySelector(".editor-pack-preview").innerText'),
    /1 个片段使用了当前编辑器未支持的写法/,
  );
  await button('安装子插件');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已安装。")');
  await upload(vsix);
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已安装相同的扩展包。")');
  await click(dialog + ' [aria-label="关闭子插件管理"]');
  await until('!!document.querySelector(' + q(child) + ')');
  await until('document.querySelector(' + q(child + ' img') + ')?.naturalWidth===128');
  step('Original VSIX installed through the catalog and linked to its workroom');
  const bounds = await js(
    '(()=>{const r=document.querySelector(' +
      q(card) +
      ').getBoundingClientRect();return {x:Math.floor(r.x),y:Math.floor(r.y),width:Math.ceil(r.width),height:Math.ceil(r.height)};})()',
  );
  wc.invalidate();
  await js('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)))');
  await sleep(160);
  const page = await wc.capturePage(undefined, { stayHidden: true }),
    width = await js('window.innerWidth');
  fs.writeFileSync(path.join(out, 'application-card.png'), page.resize({ width }).crop(bounds).toPNG());
  const source = path.join(out, 'project');
  fs.mkdirSync(source);
  const file = path.join(source, 'example.js');
  fs.writeFileSync(file, '');
  fs.writeFileSync(path.join(source, 'other.py'), '# Python');
  const project = await post('/api/v2/projects', { name: '编辑器验收' }),
    resource = await post('/api/v2/projects/' + project.id + '/resources', { kind: 'code', path: source });
  await post('/api/v2/projects/' + project.id + '/resources/' + resource.id + '/permission', {
    permission: 'read',
    confirm: true,
  });
  await click(card + ' .workroom-unit-owner');
  const picker = '[aria-label="工作间项目"]';
  await until('!!document.querySelector(' + q(picker + ' option[value="' + project.id + '"]') + ')');
  await js(
    '(()=>{const e=document.querySelector(' +
      q(picker) +
      ');e.value=' +
      q(project.id) +
      ';e.dispatchEvent(new Event("change",{bubbles:true}));})()',
  );
  async function openFile(name) {
    const row =
      'Array.from(document.querySelectorAll(".workbench .file-row")).find(b=>b.textContent.includes(' +
      q(name) +
      '))';
    await until('!!(' + row + ')');
    await js(row + '.click()');
    await until('!!document.querySelector(".cm-content")');
  }
  await openFile('example.js');
  async function editAction(name) {
    await click(menu);
    await button(name, 'document.querySelector(".workroom-edit-menu")');
  }
  await js('document.querySelector(".cm-content").focus()');
  await wc.insertText('imp');
  await editAction('插入代码片段');
  const choice =
    'Array.from(document.querySelectorAll(".cm-tooltip-autocomplete .cm-completionLabel")).find(b=>b.textContent==="imp")';
  await until('!!(' + choice + ')');
  await js(choice + '.dispatchEvent(new MouseEvent("mousedown",{bubbles:true,cancelable:true,button:0}))');
  await until('document.querySelector(".cm-content").innerText.includes("moduleName")');
  assert.equal(fs.readFileSync(file, 'utf8'), '');
  assert.equal(await js('getSelection().toString()'), 'module');
  await key('Tab');
  assert.equal(await js('getSelection().toString()'), 'moduleName');
  await editAction('撤销');
  await until('document.querySelector(".cm-content").innerText.trim()==="imp"');
  await editAction('重做');
  await until('document.querySelector(".cm-content").innerText.includes("import moduleName")');
  await editAction('自动换行');
  await until('!!document.querySelector(".cm-lineWrapping")');
  await editAction('转到行');
  await until('!!document.querySelector(".cm-goto-line input")');
  await key('Escape');
  await editAction('替换');
  await until('!!document.querySelector(".cm-search input[name=replace]")');
  const setField = (name, value) =>
    js(
      '(()=>{const f=document.querySelector(".cm-search input[name=' +
        name +
        ']");f.value=' +
        q(value) +
        ';f.dispatchEvent(new Event("change",{bubbles:true}));})()',
    );
  await setField('search', 'moduleName');
  await setField('replace', 'chosen');
  await click('.cm-search button[name=replaceAll]');
  await until('document.querySelector(".cm-content").innerText.includes("import chosen")');
  await click('.cm-search button[name=close]');
  assert.equal(fs.readFileSync(file, 'utf8'), '');
  await button('保存', 'document.querySelector(".workroom-workspace")');
  await waitFor(() => fs.readFileSync(file, 'utf8').includes('import chosen'), 'explicit disk save');
  step('Numbered snippet fields, undo/redo, wrap, go-to-line, replace and explicit save');
  await openFile('other.py');
  await until('document.querySelector(".cm-content").innerText.includes("Python")');
  await editAction('插入代码片段');
  await sleep(420);
  assert.equal(await js('!!(' + choice + ')'), false);
  await key('Escape');
  await editAction('管理编辑器扩展…');
  await button('JavaScript (ES6) code snippets', 'document.querySelector(' + q(dialog) + ')');
  await button('停用');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已停用。")');
  await click(dialog + ' [aria-label="关闭子插件管理"]');
  await openFile('example.js');
  await until('document.querySelector(".cm-content").innerText.includes("import chosen")');
  await editAction('插入代码片段');
  await sleep(420);
  assert.equal(await js('!!(' + choice + ')'), false);
  await key('Escape');
  await click('.surface-navigation [aria-label="插件管理"]');
  await click(child);
  await button('启用');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已启用。")');
  await click(dialog + ' [aria-label="关闭子插件管理"]');
  wc.reload();
  await waitFor(
    async () => !wc.isLoading() && (await js('!!document.querySelector(".surface-navigation")')),
    'reload',
  );
  await click('.surface-navigation [aria-label="插件管理"]');
  await click(child);
  const { ZipWriter, Uint8ArrayWriter, TextReader } = await import(
    pathToFileURL(path.join(root, 'desktop/renderer-v2/node_modules/@zip.js/zip.js/index-native.js'))
  );
  async function fixture(label, manifest, definitions) {
    const writer = new ZipWriter(new Uint8ArrayWriter(), { useWebWorkers: false });
    await writer.add('extension.vsixmanifest', new TextReader('<PackageManifest/>'), { level: 0 });
    await writer.add(
      'extension/package.json',
      new TextReader(
        JSON.stringify({
          publisher: 'fixture',
          name: 'other',
          version: '1.0.0',
          engines: { vscode: '*' },
          ...manifest,
        }),
      ),
      { level: 0 },
    );
    if (definitions)
      await writer.add('extension/snippets.json', new TextReader(JSON.stringify(definitions)), { level: 0 });
    const bad = path.join(out, label + '.vsix');
    fs.writeFileSync(bad, await writer.close());
    await upload(bad);
  }
  async function rejectPackage(label, manifest, expected) {
    await fixture(label, manifest);
    await until(
      'document.querySelector(' +
        q(dialog + ' [role="alert"]') +
        ')?.textContent.includes(' +
        q(expected) +
        ')',
    );
  }
  await rejectPackage('needs-host', { main: './extension.js' }, '完整的 VS Code 扩展宿主');
  await rejectPackage('outside', { contributes: { snippets: [{ path: '../outside.json' }] } }, '包内');
  await fixture(
    'sibling',
    { contributes: { snippets: [{ language: 'python', path: './snippets.json' }] } },
    { note: { prefix: 'worknote', body: '# note' } },
  );
  await button('安装子插件');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已安装。")');
  await button('JavaScript (ES6) code snippets', 'document.querySelector(' + q(dialog) + ')');
  await button('卸载');
  await button('取消卸载');
  await button('卸载');
  await button('确认卸载');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已卸载。")');
  await click(dialog + ' [aria-label="关闭子插件管理"]');
  await until('!document.querySelector(' + q(child) + ')');
  assert.equal(
    await js('!!document.querySelector(' + q(card + ' [data-child-id="fixture.other"]') + ')'),
    true,
  );
  await click(card + ' [aria-label="添加工作间子插件"]');
  await upload(vsix);
  await button('安装子插件');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已安装。")');
  await button('卸载这组子插件…');
  await button('取消批量卸载');
  await until('document.querySelectorAll(' + q(card + ' [data-child-id]') + ').length === 2');
  await button('卸载这组子插件…');
  // 模拟确认名单打开期间另一个窗口已卸载其中一项，检查当前窗口能否保住名单里的其余项。
  function removeInSeparateConnection(id) {
    return new Promise((resolve, reject) => {
      const open = indexedDB.open('modot-workroom-editor', 1);
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const db = open.result;
        const txn = db.transaction('packs', 'readwrite');
        txn.objectStore('packs').delete(id);
        txn.onabort = () => {
          db.close();
          reject(txn.error);
        };
        txn.oncomplete = () => {
          db.close();
          const changes = new BroadcastChannel('modot-workroom-editor-packs-v1');
          changes.postMessage('changed');
          changes.close();
          resolve(true);
        };
      };
    });
  }
  await js('(' + removeInSeparateConnection.toString() + ')(' + q(packId) + ')');
  await button('确认卸载所列子插件');
  await until(
    'document.querySelector(' + q(dialog + ' [role="alert"]') + ')?.textContent.includes("安装记录已变化")',
  );
  await until('!document.querySelector(' + q(child) + ')');
  assert.equal(
    await js('!!document.querySelector(' + q(card + ' [data-child-id="fixture.other"]') + ')'),
    true,
  );
  await upload(vsix);
  await button('安装子插件');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已安装。")');
  await button('卸载这组子插件…');
  await button('确认卸载所列子插件');
  await until('document.querySelector(' + q(dialog) + ').textContent.includes("已卸载所列子插件。")');
  await click(dialog + ' [aria-label="关闭子插件管理"]');
  await until('!document.querySelector(' + q(card + ' [data-child-id]') + ')');
  step('Cancelled a bulk uninstall, rolled back a stale list, and removed both freshly confirmed packages');
  assert.ok(fs.readFileSync(file, 'utf8').includes('import chosen'));
  assert.equal(win.isVisible(), false);
  step(
    'Language scoping, disable/enable, persistent install, rejection, targeted uninstall and preserved source',
  );
  console.log(JSON.stringify({ out, checked }));
  wc.debugger.detach();
}
run()
  .then(() => app.quit())
  .catch((error) => {
    console.error(error.stack || error);
    console.error(out);
    app.once('quit', () => process.exit(1));
    app.quit();
  });
