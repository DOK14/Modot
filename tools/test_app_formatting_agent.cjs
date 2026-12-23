// Real VSIX, Electron workroom and native L0. Only the model is substituted unless --live is set.
const { app, BrowserWindow } = require('electron');
const fs = require('node:fs'),
  path = require('node:path'),
  os = require('node:os'),
  http = require('node:http');
const { execFileSync } = require('node:child_process');
const { randomUUID, createHash } = require('node:crypto');
const assert = require('node:assert/strict');
const archive = path.resolve(process.argv[2]),
  live = process.argv.includes('--live');
const out = fs.mkdtempSync(path.join(os.tmpdir(), 'modot-prettier-accept-'));
const project = path.join(out, 'example'),
  temp = path.join(out, 'temp'),
  file = path.join(project, 'example.js');
const original = 'const disk=1;\n',
  suffix = randomUUID().slice(0, 8);
const draft = 'const draft={name:"剪辑🎬' + suffix + '",items:[1,2]}\n';
const formatted = "const draft = { name: '剪辑🎬" + suffix + "', items: [1, 2] }\n";
const sha256 = '46d22a567b35ebe5bdffd7280457742cd67e65d7e1b250bb775ab2be86479a42';
const id = 'esbenp.prettier-vscode',
  q = JSON.stringify,
  delay = (ms) => new Promise((r) => setTimeout(r, ms));
fs.mkdirSync(project);
fs.mkdirSync(temp);
Object.assign(process.env, {
  TMP: temp,
  TEMP: temp,
  TMPDIR: temp,
  HARNESS_DATA: path.join(out, 'data'),
  HARNESS_USER_DATA: path.join(out, 'profile'),
  HARNESS_START_HIDDEN: '1',
  HARNESS_CREDS: path.join(out, 'credentials'),
  HARNESS_HOOKS: path.join(out, 'hooks'),
  HARNESS_SKILLS: path.join(out, 'skills'),
  HARNESS_HABITS: path.join(out, 'habits'),
  HARNESS_HABITS_INDEX: path.join(out, 'index'),
  HARNESS_REASONING: 'none',
  HARNESS_TIMEOUT: '90',
  HARNESS_CTX: '131072',
});
fs.mkdirSync(process.env.HARNESS_USER_DATA, {recursive:true});
fs.writeFileSync(path.join(process.env.HARNESS_USER_DATA,'display-language.json'),JSON.stringify('zh-CN'));
app.setPath('userData', process.env.HARNESS_USER_DATA);
let disableAction,
  staleCallRejected = false;
let wc,
  web,
  fault,
  child,
  hashes,
  documentId,
  previewId,
  phase = 0,
  revoked = false,
  stage = 0;
const hosts = new Set(),
  checks = [];
function observe() {
  const dirs = fs.readdirSync(temp).filter((p) => p.startsWith('modot-app-format-'));
  for (const p of dirs)
    try {
      hosts.add(JSON.parse(fs.readFileSync(path.join(temp, p, 'request.json'))).hostPid);
    } catch (e) {
      if (e.code !== 'ENOENT') throw e;
    }
  return dirs.length;
}
async function until(read, label, ms = 35000) {
  const end = Date.now() + ms;
  do {
    if (fault) throw fault;
    observe();
    const result = await read();
    if (result) return result;
    await delay(100);
  } while (Date.now() < end);
  throw Error('Timed out: ' + label);
}
function pass(label) {
  checks.push(label);
  console.log(label);
}
async function listen(server) {
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return server.address().port;
}
async function fixture(body) {
  const call = (name, args) => {
    assert.ok(
      body.tools.some((t) => t.function.name === name),
      name,
    );
    return {
      tool_calls: [
        { index: 0, id: 'call_' + randomUUID(), type: 'function', function: { name, arguments: q(args) } },
      ],
    };
  };
  const record = body.messages.filter((m) => m.role === 'tool').at(-1);
  const value = record && JSON.parse(record.content);
  if (phase === 2) {
    if (stage++ === 0) return call('use_tool_group', { group: 'plugins' });
    assert.ok(!body.tools.some((t) => t.function.name === 'call_plugin_tool'));
    revoked = true;
    return { content: '格式化子插件已停用。' };
  }
  const use = (tool, args) =>
    call('call_plugin_tool', {
      plugin_id: child.packageId,
      server: 'app-tools',
      tool,
      schema_hash: hashes[tool],
      arguments: args,
    });
  if (stage === 0) {
    stage++;
    return call('use_tool_group', { group: 'plugins' });
  }
  if (stage === 1) {
    stage++;
    return call('list_plugins', {});
  }
  if (stage === 2) {
    stage++;
    assert.ok(value.plugins.some((p) => p.id === child.packageId));
    return call('inspect_plugin_tools', { plugin_id: child.packageId, server: 'app-tools' });
  }
  if (stage === 3) {
    stage++;
    hashes = Object.fromEntries(value.tools.map((t) => [t.spec.name, t.schema_hash]));
    return use('current_document', {});
  }
  if (phase === 3 && stage === 4) {
    stage++;
    await disableAction();
    return use('preview_format', { document_id: JSON.parse(value.result.content[0].text).documentId });
  }
  if (phase === 3 && stage === 5) {
    assert.match(q(value), /plugin_denied|授权已变化|未在本轮启用/);
    staleCallRejected = true;
    return { content: '本轮旧工具在停用后被拒绝。' };
  }
  const data = JSON.parse(value.result.content[0].text);
  if (stage === 4) {
    stage++;
    documentId = data.documentId;
    return use('preview_format', { document_id: documentId });
  }
  if (stage === 5) {
    stage++;
    previewId = data.previewId;
  }
  if (data.state === 'running') return use('read_format_preview', { preview_id: previewId });
  assert.equal(data.state, 'ready', q(data));
  assert.ok(data.diff.includes(formatted.trim()));
  return { content: '已预览 ' + suffix + ' 的格式变化，等待工作间确认。\n\n```diff\n' + data.diff + '```' };
}
async function run() {
  assert.equal(createHash('sha256').update(fs.readFileSync(archive)).digest('hex'), sha256);
  fs.writeFileSync(file, original);
  fs.writeFileSync(path.join(project, 'other.js'), '// other\n');
  fs.writeFileSync(path.join(project, '.prettierrc'), '{"singleQuote":true,"semi":false}');
  fs.mkdirSync(path.join(project,'src'));
  const timeline=['{','  "name": "片头剪辑",','  "fps": 24,','  "clips": [',
    '    {"id":"intro","from":0,"to":72},','    {"id":"title","from":72,"to":120}','  ],','  "export": {',
    '    "width":1920, "height":1080','  }','}',''].join('\n');
  const timelinePath = path.join(project, 'src/timeline.json');
  const savedTimeline = timeline.replace('片头剪辑','片头初稿');
  fs.writeFileSync(timelinePath, savedTimeline);
  fs.writeFileSync(path.join(project,'src/export.json'),'{"codec":"h264"}\n');
  fs.writeFileSync(path.join(project,'README.md'),'# Timeline Kit\n');
  execFileSync(process.env.HARNESS_GIT || 'git', ['init', '-q', project]);
  const port = http.createServer();
  process.env.HARNESS_PORT = String(await listen(port));
  await new Promise((r) => port.close(r));
  if (!live) {
    web = http.createServer(async (req, res) => {
      if (req.method === 'GET') return res.end(q({ data: [{ id: 'format-fixture' }] }));
      try {
        let body = '';
        for await (const c of req) body += c;
        const delta = await fixture(JSON.parse(body));
        res.writeHead(200, { 'Content-Type': 'text/event-stream' });
        res.end(
          'data: ' +
            q({ choices: [{ index: 0, delta, finish_reason: delta.tool_calls ? 'tool_calls' : 'stop' }] }) +
            '\n\ndata: [DONE]\n\n',
        );
      } catch (e) {
        fault = e;
        res.end();
      }
    });
    Object.assign(process.env, {
      HARNESS_MODELS: path.join(out, 'models.json'),
      HARNESS_BASE_URL: 'http://127.0.0.1:' + (await listen(web)) + '/v1',
      HARNESS_API_KEY: 'local-fixture',
      HARNESS_MODEL: 'format-fixture',
    });
  }
  require('../desktop/main.js');
  const win = await until(
    () => BrowserWindow.getAllWindows().find((w) => w.webContents.getURL().includes('renderer-v2')),
    'desktop',
  );
  wc = win.webContents;
  const js = (s) => wc.executeJavaScript(s, true);
  const rpc = (route, body) =>
    js(
      'window.workbench.request(' +
        q({ path: route, method: body ? 'POST' : 'GET', body, requestId: body ? randomUUID() : undefined }) +
        ')',
    );
  const api = async (route, body) => {
    const r = await rpc(route, body);
    assert.ok([200, 202].includes(r.status), route + ' ' + q(r.body));
    return r.body;
  };
  const click = async (selector) => {
    await until(() => js('!!document.querySelector(' + q(selector) + ')'), selector);
    await js('document.querySelector(' + q(selector) + ').click()');
  };
  const button = async (label, selector = 'button') => {
    const expr =
      'Array.from(document.querySelectorAll(' +
      q(selector) +
      ')).find(b=>b.textContent.trim()===' +
      q(label) +
      '&&!b.disabled)';
    await until(() => js('!!(' + expr + ')'), label);
    await js('(' + expr + ').click()');
  };
  const editorSelector = '.workroom-text-editor .cm-content';
  // CodeMirror puts each line in its own element, so include the line breaks in draft assertions.
  const editorText = () => js(`
    Array.from(document.querySelectorAll(${q(editorSelector + ' .cm-line')}),
      (line) => line.textContent).join('\\n')
  `);
  const expectDraft = (text, label) => until(async () => (await editorText()) === text, label);
  const edit = async (text) => {
    const previous = await editorText();
    await until(async () => {
      const focused = await js(`(() => {
        const editor = document.querySelector(${q(editorSelector)});
        editor?.focus();
        return !!editor && document.activeElement === editor;
      })()`);
      if (!focused) return false;
      if (!previous) return true;
      wc.sendInputEvent({ type: 'keyDown', keyCode: 'A', modifiers: ['control'] });
      wc.sendInputEvent({ type: 'keyUp', keyCode: 'A', modifiers: ['control'] });
      return js(`(() => {
        const editor = document.querySelector(${q(editorSelector)});
        const selection = window.getSelection();
        return !!editor && !!selection && editor.contains(selection.anchorNode) && editor.contains(selection.focusNode)
          && selection.toString().replace(/\\r\\n/g, '\\n').trimEnd() === ${q(previous.trimEnd())};
      })()`);
    }, 'select complete editor draft', 4000);
    await wc.insertText(text);
    await expectDraft(text, 'exact editor draft');
  };
  const disk = () => fs.readFileSync(file, 'utf8');
  const catalog = '/api/v2/plugins/applications/code-workroom/children',
    slot = 'vscode.formatting/1';
  const nav = name => click('.surface-navigation [aria-label="' + name + '"]');
  const expectWorkroomNavigation = async () => {
    const controls = [
      ...['对话', '工作间', '记忆', '插件管理', '查看插件应用', '设置']
        .map(label => '.application-shell > .surface-navigation [aria-label="' + label + '"]'),
      ...['file', 'view', 'help']
        .map(id => '.application-titlebar > nav [data-app-menu="' + id + '"]'),
    ];
    await until(() => js(`
      document.querySelector('.application-shell[data-workroom-open="true"]') &&
      ${q(controls)}.every(selector => {
        const control = document.querySelector(selector);
        const rect = control?.getBoundingClientRect();
        return rect?.width > 0 && rect.height > 0 &&
          control.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
      })
    `), 'permanent workroom application rail and title menus');
    const viewMenu = '.application-titlebar [data-app-menu="view"]';
    await click(viewMenu);
    await until(() => js('!!document.querySelector(\'.application-titlebar [aria-label="视图菜单"]\')?.getClientRects().length'),
      'open workroom view menu');
    await click(viewMenu);
  };
  const writeInput=async (selector,value)=>{
    await until(()=>js('!!document.querySelector('+q(selector)+')?.getClientRects().length'),selector);
    await js('document.querySelector('+q(selector)+').focus()');
    wc.sendInputEvent({type:'keyDown',keyCode:'A',modifiers:['control']});
    wc.sendInputEvent({type:'keyUp',keyCode:'A',modifiers:['control']});
    await wc.insertText(value);
    await until(()=>js('document.querySelector('+q(selector)+').value==='+q(value)),'typed '+selector);
    await js('(()=>{const input=document.querySelector('+q(selector)+');input.setSelectionRange(input.value.length,input.value.length)})()');
  };
  const capture=async name=>{
    let timer;
    const frame=async()=>{
      // Hidden Electron windows can return the previous surface on the first capture.
      const options={stayHidden:true,stayAwake:true};
      wc.invalidate();
      await wc.capturePage(undefined,options);
      await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))');
      return wc.capturePage(undefined,options);
    };
    const shot=await Promise.race([frame(),
      new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('No Electron frame for '+name)),12000);})
    ]).finally(()=>clearTimeout(timer));
    assert.ok(!shot.isEmpty(),'captured '+name);
    fs.writeFileSync(path.join(out,name+'.png'),shot.toPNG());
    console.log('Captured '+name);
  };
  const openChat=async()=>{
    if(await js('!!document.querySelector(".workroom-chat-drawer")?.hidden'))await click('[aria-label="工作间会话"]');
    await until(()=>js('!!document.querySelector(".workroom-chat-drawer #agent-composer")?.getClientRects().length'),'main input in the right pane');
  };
  const card = '[aria-label="代码工作间应用"]',
    details = card + ' [data-child-id="' + id + '"]';
  await nav('插件管理');
  await click(card + ' [aria-label="添加工作间子插件"]');
  wc.debugger.attach('1.3');
  const dom = await wc.debugger.sendCommand('DOM.getDocument');
  const { nodeId } = await wc.debugger.sendCommand('DOM.querySelector', {
    nodeId: dom.root.nodeId,
    selector: 'input[aria-label="选择 VSIX 扩展包"]',
  });
  await wc.debugger.sendCommand('DOM.setFileInputFiles', { nodeId, files: [archive] });
  await button('安装格式化子插件');
  child = await until(
    async () => (await api(catalog)).children.find((p) => p.extensionId === id),
    'installed',
  );
  assert.equal(child.sha256, sha256);
  assert.equal(child.enabled, false);
  assert.equal((await api(catalog)).slots[slot].available, true);
  await button('启用格式化工具');
  await until(async () => (await api(catalog)).children[0]?.canRun, 'enabled');
  await click('[aria-label="关闭子插件管理"]');
  assert.equal(hosts.size, 0);
  pass('Card installed the pinned original disabled; enabling started no host');
  const p = await api('/api/v2/projects', { name: 'timeline-kit' }),
    r = await api('/api/v2/projects/' + p.id + '/resources', { kind: 'code', path: project });
  await api('/api/v2/projects/' + p.id + '/resources/' + r.id + '/permission', {
    permission: 'read',
    execute: true,
    write: false,
    confirm: true,
  });
  const perm = await api('/api/v2/permissions');
  await api('/api/v2/permissions', { mode: 'full', expectedRevision: perm.revision, confirm: true });
  const thread = await api('/api/v2/conversations/threads', { title: 'Prettier 验收', projectId: p.id });
  const route = '/api/v2/conversations/threads/' + thread.id;
  await api(route + '/scope', { projectId: p.id, resourceIds: [r.id] });
  const config = (await api(route + '/execution')).next;
  await api(route + '/execution', {
    expectedRevision: config.revision,
    crew: 'l0',
    charter: 'off',
    maxTurns: 28,
    modelCalls: 28,
    contextLimit: 131072,
  });
  // Reload as a user returning to their selected conversation; all subsequent edits use the visible workroom.
  await js('localStorage.setItem("workbench-v2-conversation-selected",' + q(q(thread.id)) + ')');
  wc.reload();
  await until(
    () =>
      js('document.readyState==="complete" && !!document.querySelector(".surface-navigation")').catch(
        () => false,
      ),
    'reload',
  );
  await nav('工作间');
  const openFile = async (name) => {
    const expr =
      'Array.from(document.querySelectorAll(".workbench .file-row")).find(b=>b.textContent.includes(' +
      q(name) +
      '))';
    await until(() => js('!!(' + expr + ')'), name);
    await js('(' + expr + ').click()');
    await until(() => js('document.querySelector(".editor-tabs [aria-current=page]")?.title.split("/").pop()==='+q(name)+
      ' && !!document.querySelector(".workroom-text-editor .cm-content")'), 'opened '+name);
  };
  const diff = () => js('document.querySelector(".workroom-format-review pre")?.textContent||""');
  const preview = async () => {
    await button('格式化当前文件…');
    await until(async () => (await diff()).length > 0, 'review');
  };
  await click('.workbench .file-row[title="src"][aria-expanded="false"]');
  await openFile('timeline.json');
  await edit(timeline);
  const expectAlignedLines = (size) => until(() => js(`
    (() => {
      const editor = document.querySelector('.workroom-text-editor .cm-scroller');
      if (!editor?.getClientRects().length) return false;
      const style = getComputedStyle(editor);
      const lines = Array.from(editor.querySelectorAll('.cm-content .cm-line'));
      const numbers = new Map(Array.from(editor.querySelectorAll('.cm-lineNumbers .cm-gutterElement'))
        .filter(line => line.getBoundingClientRect().height > 0).map(line => [line.textContent.trim(), line]));
      return parseFloat(style.fontSize) === ${size} && style.fontFamily.includes('Cascadia Code') &&
        Math.abs(parseFloat(style.lineHeight) / ${size} - 1.52) < 0.01 &&
        lines.length === ${timeline.split('\n').length} && lines.every((line, index) => {
          const number = numbers.get(String(index + 1));
          return number && Math.abs(line.getBoundingClientRect().top - number.getBoundingClientRect().top) < 1;
        });
    })()
  `), 'timeline line numbers aligned with every line at ' + size + 'px', 4500);
  const setCodeSize = async (from, to) => {
    await nav('设置');
    const slider = '.settings-page input[aria-label="代码字号"]';
    const number = 'Number(document.querySelector(' + q(slider) + ')?.value)';
    await until(() => js(number + '===' + from), 'code size before adjustment');
    await js('document.querySelector(' + q(slider) + ').focus()');
    const step = Math.sign(to - from);
    const keyCode = step > 0 ? 'Right' : 'Left';
    for (let size = from; size !== to; size += step) {
      wc.sendInputEvent({ type: 'keyDown', keyCode });
      wc.sendInputEvent({ type: 'keyUp', keyCode });
      await until(() => js(number + '===' + (size + step)), 'code-size slider moved');
    }
    await click('.settings-page .tool-title > button');
  };
  await expectAlignedLines(12);
  for (const [from, to] of [[12, 16], [16, 12]]) {
    await setCodeSize(from, to);
    await expectAlignedLines(to);
    await expectDraft(timeline, 'exact unsaved timeline after code-size adjustment');
    assert.equal(fs.readFileSync(timelinePath, 'utf8'), savedTimeline);
  }
  pass('Appearance code-size changes kept every timeline line aligned and preserved the exact unsaved draft');
  await js("document.querySelector('.file-row[title=\"src/export.json\"]').click();document.querySelector('.file-row[title=\"src/timeline.json\"]').click()");
  await until(()=>js("!!document.querySelector('.editor-tabs [title=\"src/export.json\"]')"),'background file opened');
  assert.equal(await js('document.querySelector(".editor-tabs [aria-current=page]").title'),'src/timeline.json');
  for(const name of ['export.json','README.md','.prettierrc']) await openFile(name);
  await openFile('timeline.json');
  await openChat();
  await expectWorkroomNavigation();
  await writeInput('.workroom-input-host #agent-composer','格式化当前文件，先给我看差异。');
  await capture('workroom');
  assert.ok(await js('window.acceptanceMainInput=document.querySelector(".workroom-chat-drawer #agent-composer");!!window.acceptanceMainInput'));
  assert.ok(await js('!document.querySelector(".editor-area #agent-composer") && !document.querySelector(".workroom-question")'));
  await click('[aria-label="收起工作间会话"]');
  await click('[aria-label="展开运行区"]');
  await until(()=>js('!!document.querySelector(".workroom-run-controls")?.getClientRects().length'),'debug area available with chat closed');
  await click('[aria-label="收起运行区"]');
  pass('The debug panel opened independently with the conversation collapsed');
  await capture('editor');
  await openChat();
  assert.ok(fs.readFileSync(path.join(project,'src/timeline.json'),'utf8').includes('片头初稿'));
  await click('[aria-label="附上当前文件或选区"]');
  await until(()=>js('document.querySelector(".workroom-input-host #agent-composer")?.value.includes("src/timeline.json")'),'reference added to same main draft without leaving workroom');
  await openFile('example.js');
  await edit(draft);
  const unsentMessage = '待发送草稿 ' + suffix;
  await writeInput('.workroom-input-host #agent-composer', unsentMessage);
  await click('.workroom-chat-drawer [aria-label="在对话页打开"]');
  assert.ok(await js('document.querySelector("[data-surface=agent] #agent-composer")===window.acceptanceMainInput'));
  assert.equal(await js('document.querySelector("#agent-composer").value'), unsentMessage);

  const scheduleEntry = '[data-builtin-app="schedules"]';
  await until(() => js(`!!document.querySelector(${q(scheduleEntry)})?.getClientRects().length`),
    'schedule navigation in the application rail');
  await click(scheduleEntry);
  await until(() => js(`(() => {
    const heading = document.querySelector('.scheduled-tasks-preview #schedule-heading');
    return heading?.textContent.trim() === '定时任务' && !!heading.getClientRects().length;
  })()`), 'visible scheduled tasks page');
  await until(() => js('!!document.querySelector(".scheduled-tasks-preview .schedule-preview-list .schedule-preview-primary:enabled")'),
    'schedule list loaded and new plan is available');
  const schedules = await api('/api/v2/scheduled-tasks');
  assert.deepEqual(schedules.plans, [], 'the isolated profile starts without schedules');
  await capture('scheduled-tasks');

  await nav('工作间');
  await openChat();
  assert.ok(await js('document.querySelector(".workroom-chat-drawer #agent-composer")===window.acceptanceMainInput'));
  assert.equal(await js('document.querySelector(".workroom-input-host #agent-composer").value'), unsentMessage);
  await expectDraft(draft, 'exact source draft after leaving the schedule page');
  assert.equal(disk(), original);
  pass('Returned from the loaded scheduled tasks page with the same main composer, unsent message and exact code draft');
  const originalSize=win.getContentSize();
  win.setContentSize(720,660);
  await until(()=>js('matchMedia("(max-width:900px)").matches'),'narrow window');
  await expectWorkroomNavigation();
  for(const [trigger,popup] of [['#mset','.composer-model-popover'],['#cgatesel','.composer-permissions-menu'],['#ctxbtn','.context-popover']]){
    await click('.workroom-input-host '+trigger);
    await until(()=>js('(()=>{const pane=document.querySelector(".workroom-chat-drawer").getBoundingClientRect();'+
      'const rect=document.querySelector('+q('.workroom-input-host '+popup)+')?.getBoundingClientRect();'+
      'return rect?.width>0&&rect.left>=pane.left-1&&rect.right<=pane.right+1})()'),'visible and contained '+popup);
    if (trigger==='#ctxbtn') {
      assert.ok(await js('!document.querySelector(".workroom-input-host .context-request-picker select")'),
        'a new workroom conversation has no legacy role choices');
    }
    await click('.workroom-input-host '+trigger);
  }
  win.setContentSize(...originalSize);
  pass('The application rail and top menus remain visible and usable in the workroom at both window sizes');
  pass('The same model, permission and context controls opened inside the narrow right pane');
  await delay(1300);
  await preview();
  assert.ok((await diff()).includes(formatted.trim()));
  assert.equal(disk(), original);
  await button('放弃预览');
  await expectDraft(draft, 'discarded preview preserves the exact draft');
  assert.equal(disk(), original);
  pass(
    'Original provider previewed the unsaved draft with project preferences; dismiss preserved disk and draft',
  );
  await preview();
  const laterDraft = 'const later={x:99}\n';
  await edit(laterDraft);
  await until(() => js('!document.querySelector(".workroom-format-review")'), 'old preview withdrawn');
  assert.equal(disk(), original);
  await preview();
  assert.ok((await diff()).includes('+const later = { x: 99 }'));
  await openFile('other.js');
  await expectDraft('// other\n', 'switched file');
  assert.equal(await diff(), '');
  await openFile('example.js');
  await expectDraft(laterDraft, 'exact draft retained after a file switch');
  pass('Typing invalidated the old diff; changing tabs preserved each draft');
  const priorTyping = new Set(hosts);
  await button('格式化当前文件…');
  const typingPid = await until(() => [...hosts].find((pid) => !priorTyping.has(pid)), 'host before typing');
  const stillTypingDraft = 'const stillTyping={fresh:true}\n';
  await edit(stillTypingDraft);
  await until(() => {
    try {
      process.kill(typingPid, 0);
      return false;
    } catch (e) {
      return e.code === 'ESRCH';
    }
  }, 'typing discarded the running preview');
  assert.equal(await diff(), '');
  assert.equal(disk(), original);
  await expectDraft(stillTypingDraft, 'exact draft retained after an interrupted preview');
  pass('Typing while the provider was running preserved newer input and discarded the old host result');
  await edit(draft);
  await delay(1400);
  let approvals = 0;
  async function turn(prompt) {
    const f = path.join(out, 'data/runs', thread.id, 'session.json');
    const old = fs.existsSync(f) ? JSON.parse(fs.readFileSync(f)).run_id : null;
    await nav('工作间');
    await openChat();
    await writeInput('.workroom-input-host #agent-composer',prompt);
    await button('', '.workroom-input-host #go');
    if(phase===1){
      await click('[aria-label="收起工作间会话"]');
      await until(()=>js('document.querySelector(".workroom-chat-toggle")?.textContent.includes("待批准")'),'pending approval in collapsed workroom',live?180000:50000);
      assert.ok(await js('document.querySelector(".workroom-chat-drawer").hidden'));
      await openChat();
      await until(()=>js('!!document.querySelector(".workroom-approval-host .composer-approval")'),'approval in right drawer');
      await capture('approval');
      await click('[aria-label="收起工作间会话"]');
      assert.equal((await api(route+'/progress')).runtime.active,true);
      await openChat();
      await until(()=>js('!!document.querySelector(".workroom-approval-host .composer-approval pre")?.textContent.includes("preview_format")'),'verified approval details');
      assert.ok((await js('document.querySelector(".workroom-approval-host pre").textContent')).includes(child.packageId));
      assert.equal(observe(),0);
      await button('批准这一次','.workroom-approval-host button');
      approvals++;
      await click('[aria-label="收起工作间会话"]');
      assert.equal(disk(),original);
      pass('Right-side main composer sent the instruction; reopening the same pending run allowed a one-time approval');
    }
    return until(
      async () => {
        for (const item of (await api('/api/v2/permissions')).requests.filter((v) => v.state === 'pending')) {
          const d = await api('/api/v2/permissions/' + item.id);
          assert.equal(d.action.pluginId, child.packageId);
          assert.equal(d.action.tool, 'preview_format');
          assert.ok(d.action.destination.includes(file));
          assert.equal(observe(), 0);
          if(phase!==1) throw Error('Unexpected extra approval for '+item.id);
        }
        const v = (await api(route + '/progress')).runtime;
        if (
          v &&
          !v.active &&
          v.run_id &&
          v.run_id !== old &&
          ['completed', 'failed', 'interrupted'].includes(v.state)
        ) {
          const s = JSON.parse(fs.readFileSync(f));
          return s.run_id === v.run_id ? s : null;
        }
      },
      'native L0 turn',
      live ? 240000 : 85000,
    );
  }
  phase = 1;
  const answer = await turn(
    '请只用工作间的 esbenp.prettier-vscode 子插件，格式化当前打开的未保存草稿，读取最终预览，举出草稿里的名称字符串和一项实际差异。留给我在工作间确认和保存。不要用文件工具或命令行。',
  );
  const records = answer.msgs
    .filter((m) => m.role === 'tool')
    .flatMap((m) => {
      try {
        return [JSON.parse(m.content)];
      } catch {
        return [];
      }
    });
  const facts = records
    .filter((v) => v.pluginId === child.packageId && v.result?.content)
    .map((v) => [v.tool, JSON.parse(v.result.content[0].text)]);
  const got = facts.find(([t, v]) => t === 'read_format_preview' && v.state === 'ready')?.[1];
  assert.ok(got?.diff.includes(formatted.trim()), q(facts));
  assert.ok(answer.final.includes(suffix), answer.final);
  assert.equal(approvals, 1);
  assert.equal(got.provider, id);
  assert.equal(got.language, 'javascript');
  assert.equal(disk(), original);
  assert.equal(await until(diff, 'same Agent diff in editor'), got.diff);
  assert.ok(await js('document.querySelector(".workroom-chat-drawer").hidden'));
  await openChat();
  await until(()=>js('document.querySelector(".workroom-conversation-feed")?.textContent.includes('+q(suffix)+')'),'actual response in the reopened drawer');
  if(!live)assert.ok(await js('(()=>{const block=document.querySelector(".workroom-conversation-feed .message-code-block");'+
    'if(!block||document.querySelector(".workroom-conversation-feed").textContent.includes("接下来会执行这批工具操作"))return false;'+
    'const style=getComputedStyle(block);return style.getPropertyValue("--code-surface").trim()!==""&&style.backgroundColor!==style.color})()'));
  await capture('diff');
  await click('.workroom-input-host #ctxbtn');
  await until(()=>js('!!document.querySelector(".workroom-input-host .context-usage-bar")'),
    'actual native L0 context usage in the workroom');
  assert.ok(await js('!document.querySelector(".workroom-input-host .context-request-picker select")'),
    'the actual native L0 request has no legacy role choices');
  assert.ok(await js('!/(执行者|规划者|测试者)/.test(document.querySelector(".workroom-input-host .context-request-picker")?.textContent||"")'));
  await click('.workroom-input-host #ctxbtn');
  pass('The shared compact context view shows actual native L0 usage without legacy role choices');
  pass('The approved run finished with the right pane closed; reopening displayed its reply beside the real diff');
  pass(
    'Native L0 called the selected extension after approval and read the same draft diff shown to the user',
  );
  await button('应用到草稿');
  await expectDraft(formatted, 'accepted draft');
  assert.equal(disk(), original);
  await click('.workroom-edit-actions summary');
  await button('撤销', '.workroom-edit-menu button');
  await expectDraft(draft, 'undo restores the exact unsaved draft');
  assert.equal(disk(), original);
  await click('.workroom-edit-actions summary');
  await button('重做', '.workroom-edit-menu button');
  await expectDraft(formatted, 'redo restores formatted draft');
  await button('保存', '.editor-toolbar button');
  await until(() => disk() === formatted, 'separate ordinary save');
  await button('格式化当前文件…');
  await until(
    () => js('document.querySelector(".workroom-format-review")?.textContent.includes("扩展未给出修改")'),
    'no changes',
  );
  await button('关闭预览');
  pass('Acceptance only changed the draft; normal save persisted it; formatting again had no changes');
  await edit('const conflict={x:1}\n');
  await delay(1300);
  await preview();
  await button('应用到草稿');
  await until(
    () => js('document.querySelector(".cm-content")?.textContent.includes("const conflict = { x: 1 }")'),
    'conflict draft',
  );
  fs.writeFileSync(file, '// changed outside\n');
  await button('保存', '.editor-toolbar button');
  await until(() => js('!!document.querySelector(".conflict-dialog")'), 'disk conflict');
  assert.equal(disk(), '// changed outside\n');
  await button('继续比较，稍后处理');
  pass('A concurrent disk write survived an attempted save');
  disableAction = async () => {
    await nav('插件管理');
    await click(details);
    await button('停用格式化工具');
    await until(async () => !(await api(catalog)).children[0].enabled, 'disabled');
    await click('[aria-label="关闭子插件管理"]');
  };
  await edit('const cancel={p:[3,2]}\n');
  await delay(1300);
  const prior = new Set(hosts);
  await button('格式化当前文件…');
  const interruptedPid = await until(() => [...hosts].find((pid) => !prior.has(pid)), 'format host started');
  await disableAction();
  await until(() => {
    try {
      process.kill(interruptedPid, 0);
      return false;
    } catch (e) {
      return e.code === 'ESRCH';
    }
  }, 'interrupted host exited');
  assert.equal(disk(), '// changed outside\n');
  pass('Disabling during a real native preview terminated its host and preserved disk');
  await click(details);
  await button('启用格式化工具');
  await click('[aria-label="关闭子插件管理"]');
  await nav('工作间');
  await preview();
  assert.ok((await diff()).includes('+const cancel = { p: [3, 2] }'));
  const openPreview = await js(
    `(()=>{const el=document.querySelector('.workroom-format-review');return {documentId:el.dataset.documentId,previewId:el.id.slice('format-review-'.length)};})()`,
  );
  const editorRoute =
    '/api/v2/plugins/applications/code-workroom/formatting/' + openPreview.documentId.split('.')[0] + '/';
  assert.equal((await api(editorRoute + 'review')).previewId, openPreview.previewId);
  if (live) await disableAction();
  else {
    phase = 3;
    stage = 0;
    await turn('核对当前文档，并尝试申请格式化。');
    assert.ok(staleCallRejected); // The authenticated L0 tried its captured schema after revocation.
  }
  const oldApply = await rpc(editorRoute + 'accept', {
    documentId: openPreview.documentId,
    previewId: openPreview.previewId,
  });
  assert.ok([403, 409].includes(oldApply.status));
  assert.equal(disk(), '// changed outside\n');
  phase = 2;
  stage = 0;
  const withdrawn = await turn(
    '刚才已停用 Prettier。请查当前轮实际的插件工具目录，说明现在能否再次调用它。不要安装或启用插件。',
  );
  if (live) {
    const rows = withdrawn.msgs
      .filter((m) => m.role === 'tool')
      .flatMap((m) => {
        try {
          const v = JSON.parse(m.content);
          return v._harnessEvidence?.runId === withdrawn.run_id ? [v] : [];
        } catch {
          return [];
        }
      });
    assert.ok(
      rows.some(
        (v) =>
          (v.group === 'plugins' && !v.tools.includes('call_plugin_tool')) ||
          (v.scope === 'current_run_enabled' && !v.plugins.some((p) => p.id === child.packageId)),
      ),
      withdrawn.final,
    );
  } else assert.ok(revoked);
  assert.equal(approvals, 1);
  await until(() => !observe(), 'host shutdown');
  for (const pid of hosts)
    assert.throws(
      () => process.kill(pid, 0),
      (e) => e.code === 'ESRCH',
    );
  pass('Disabling withdrew the tools on the next native turn and refused an old acceptance');
  fs.writeFileSync(
    path.join(out, 'verification.json'),
    JSON.stringify(
      {
        checks,
        model: answer.model,
        extension: id,
        version: child.version,
        sha256,
        approvals,
        hostCount: hosts.size,
        allHostsExited: true,
        revokedHost: interruptedPid,
        staleCallRejected: live ? undefined : staleCallRejected,
        oldPreviewDenied: oldApply.body.code,
        agentDiff: got.diff,
        provider: got.provider,
        language: got.language,
        agentAnswer: answer.final,
        mainThread:thread.id, sameComposerNode:true, completedWithDrawerClosed:true,
        visitedScheduledTasks: true,
        draftsSurvivedScheduleNavigation: true,
        afterDisable: withdrawn.final,
      },
      null,
      2,
    ),
  );
  console.log('VERIFIED ' + out);
}
run()
  .catch(async (error) => {
    console.error(error.stack, out);
    if (wc)
      try {
        fs.writeFileSync(
          path.join(out, 'visible.txt'),
          await wc.executeJavaScript('document.body.innerText'),
        );
      } catch {}
    process.exitCode = 1;
  })
  .finally(() => {
    web?.close();
    app.quit();
  });
