// Hidden Electron, real IPC and backend, deterministic local model responses.
const assert = require('node:assert/strict');
const cp = require('node:child_process');
const {randomUUID, createHash} = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {app, ipcMain} = require('electron');
const {wait} = require('./electron_cdp.cjs');

const out = process.env.HARNESS_TEST_ROOT;
const data = process.env.HARNESS_DATA;
const report = {passed: [], cases: {}, modelCalls: 0};
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const checkpoint = path.join(out, 'fault-request.json');
const reached = path.join(out, 'fault-reached.json');
let stage = 'startup', backend, finished = false;
let delayedRead;
const delegationSteps = [];
const delegationCalls = [];
const automaticRoleRoutes = [];
const registerIpc = ipcMain.handle.bind(ipcMain);
ipcMain.handle = (channel, handler) => registerIpc(channel, channel !== 'workbench:request' ? handler :
  async (event, request) => {
    if (/\/(?:resume-roles|delegations)(?:\/|$)/.test(request.path)) automaticRoleRoutes.push(request.path);
    const delay = delayedRead?.route === request.path && request.method === 'GET' ? delayedRead : undefined;
    if (delay) delayedRead = undefined;
    if (delay?.before) {
      delay.reached = true;
      await delay.gate;
    }
    const response = await handler(event, request);
    if (delay) {
      delay.reached = true;
      if (!delay.before) await delay.gate;
      delay.returning = true;
    }
    return response;
  });

function delayRead(route, before = false) {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const delay = {route, gate, before, reached: false, release};
  delayedRead = delay;
  return delay;
}

const originalSpawn = cp.spawn;
cp.spawn = function (command, args, options) {
  const child = originalSpawn.call(this, command, args, options);
  if (args?.some(arg => typeof arg === 'string' && /(?:^|[\\/])owned-process\.py$/.test(arg))) backend = child;
  return child;
};

function finish(error) {
  if (finished) return;
  finished = true;
  if (error) report.error = {stage, message: error.stack || String(error)};
  fs.writeFileSync(path.join(out, 'result.json'), JSON.stringify(report, null, 2));
  process.exitCode = error ? 1 : 0;
  app.quit();
}

const model = http.createServer(async (req, res) => {
  try {
    if (req.method === 'GET' && req.url === '/v1/models') {
      res.writeHead(200, {'Content-Type':'application/json'});
      res.end(JSON.stringify({object:'list', data:[{id:'conversation-record-fixture', object:'model'}]}));
      return;
    }
    let raw = '';
    for await (const chunk of req) raw += chunk;
    assert.equal(req.url, '/v1/chat/completions');
    const body = JSON.parse(raw);
    if (delegationSteps.length) {
      const [role, next] = delegationSteps.shift();
      const system = body.messages[0].content;
      const observed = system.startsWith('你是「规划者」') ? 'planner'
        : system.startsWith('你是「复核者」') ? 'reviewer' : 'executor';
      assert.equal(observed, role);
      delegationCalls.push(role);
      const reply = typeof next === 'function' ? next(body.messages) : next;
      const reason = reply.tool_calls ? 'tool_calls' : 'stop';
      const chunk = {choices:[{index:0, delta:reply, message:reply, finish_reason:reason}]};
      res.writeHead(200, {'Content-Type':body.stream ? 'text/event-stream' : 'application/json'});
      res.end(body.stream ? `data: ${JSON.stringify(chunk)}\n\ndata: [DONE]\n\n` : JSON.stringify(chunk));
      return;
    }
    const lastUser = body.messages.filter(x => x.role === 'user').map(x => JSON.stringify(x.content)).reverse();
    const marker = lastUser.map(text => text.match(/RECORD_(?:A1|A2|B1|B2|OFFLINE|COLLISION|R1|R2)/)?.[0]).find(Boolean);
    if (marker) report.modelCalls++;
    if (marker === 'RECORD_R1' || marker === 'RECORD_R2') {
      const wire = JSON.stringify(body);
      assert.ok(!wire.includes('RETIRED_PRIVATE_CHECKPOINT'));
      const names = (body.tools || []).map(tool => tool.function.name);
      assert.ok(!names.includes('request_role_plan') && !names.includes('publish_review_candidate'));
      if (marker === 'RECORD_R2') {
        assert.ok(wire.includes('用户输入 RECORD_R1'));
        assert.ok(wire.includes('已核对 RECORD_R1'));
      }
    }
    const text = marker ? `已核对 ${marker}。这是公开正文。` : '会话记录验收';
    const chunk = {object:'chat.completion.chunk', choices:[{index:0, delta:{content:text}, finish_reason:'stop'}]};
    res.writeHead(200, {'Content-Type':'text/event-stream'});
    res.end(`data: ${JSON.stringify(chunk)}\n\ndata: [DONE]\n\n`);
  } catch (error) {
    report.modelError = error.message;
    res.writeHead(500);
    res.end();
  }
});

async function exercise(win) {
  assert.equal(win.isVisible(), false);
  report.hidden = true;
  const js = code => win.webContents.executeJavaScript(code);
  const paint = () => js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
  async function snapshot(name) {
    win.webContents.invalidate();
    await paint();
    await win.webContents.capturePage();
    const image = await win.webContents.capturePage();
    assert.ok(!image.isEmpty());
    fs.writeFileSync(path.join(out, name), image.toPNG());
  }
  async function releaseRead(delay) {
    delay.release();
    await wait(() => delay.returning, 10000);
    await paint();
  }
  const request = (route, body) => js(`window.workbench.request(${JSON.stringify(body === undefined
    ? {path:route} : {path:route, method:'POST', body, requestId:randomUUID()})})`);
  async function api(route, body, expected = 200) {
    const result = await request(route, body);
    assert.equal(result.status, expected, `${route}: ${JSON.stringify(result.body).slice(0, 260)}`);
    return result.body;
  }
  async function newChat(title, workFolder = true) {
    const thread = await api('/api/v2/conversations/threads', {title, projectId:null, workFolder});
    const route = `/api/v2/conversations/threads/${thread.id}`;
    const scope = await api(route + '/scope');
    const chat = {title, id:thread.id, route, resource:scope.resources[0],
      eventsFile:path.join(data, 'runs', thread.id, 'events.jsonl')};
    report.cases[title] = {id:thread.id, folder:chat.resource?.path, file:null};
    return chat;
  }
  const view = chat => api(chat.route + '/record');
  async function state(chat, expected) {
    return wait(async () => {
      const snapshot = await view(chat);
      return snapshot.status === expected && snapshot;
    }, 20000);
  }
  async function synchronize(chat) {
    assert.equal((await api(chat.route + '/record/sync', {}, 202)).status, 'pending');
  }
  async function setLimits(chat, maxTurns = 0) {
    const current = (await api(chat.route + '/execution')).next;
    return (await api(chat.route + '/execution', {expectedRevision:current.revision, maxTurns, contextLimit:131072})).next;
  }
  async function saved(chat) {
    const info = await state(chat, 'saved');
    assert.equal(info.resourceId, chat.resource.id);
    assert.equal(info.historyRevision, info.syncedRevision);
    const file = path.join(chat.resource.path, info.relativePath);
    assert.equal(hash(fs.readFileSync(file)), info.syncedRevision);
    const item = report.cases[chat.title];
    Object.assign(item, {file, relativePath:info.relativePath, syncedRevision:info.syncedRevision, sizeBytes:info.sizeBytes});
    return {info, file, text:fs.readFileSync(file, 'utf8')};
  }
  async function send(chat, marker, suffix = '') {
    const text = `用户输入 ${marker}，请回一句中文。${suffix}`;
    await api(chat.route + '/send', {text});
    await wait(async () => {
      const progress = await api(chat.route + '/progress');
      return !progress.runtime.active && progress.runtime.state === 'completed' &&
        (await api(chat.route + '/events?tail=1&limit=80')).events.some(
          e => e.act === 'say' && e.text?.includes(`已核对 ${marker}`));
    }, 30000);
    return text;
  }
  function seed(chat, rows) {
    const old = fs.existsSync(chat.eventsFile) ? fs.readFileSync(chat.eventsFile, 'utf8').trim() : '';
    const seq = old ? JSON.parse(old.split('\n').at(-1)).seq : 0;
    fs.appendFileSync(chat.eventsFile, rows.map((row, i) => JSON.stringify({seq:seq+i+1, t:'09:12:04', ...row})).join('\n') + '\n');
  }
  async function openWorkroom(chat) {
    const context = await api(`/api/v2/workroom?conversationId=${chat.id}`);
    return api('/api/v2/workroom/open', {conversationId:chat.id, resourceId:chat.resource.id,
      scopeRevision:context.scopeRevision});
  }
  async function clickUi(selector) {
    const target = `document.querySelector(${JSON.stringify(selector)})`;
    await wait(() => js(`!!${target}?.getClientRects().length && !${target}.disabled`), 10000);
    await js(`${target}.click()`);
  }
  const dialogue = '[data-surface="agent"]:not([hidden])';
  const workroom = '[data-surface="workbench"]:not([hidden])';
  const recordBody = `${workroom} .workroom-record-body`;
  const status = `${dialogue} [aria-label="会话记录保存状态"]`;
  const recordButton = `${dialogue} .composer-record button`;
  const textAt = selector => js(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? null`);
  async function selectChat(chat) {
    if (!await js(`!!document.querySelector(${JSON.stringify(dialogue)})`))
      await clickUi('.surface-navigation [aria-label="对话"]');
    if (await js("!!document.querySelector('.conversation-sidebar-toggle[aria-expanded=false]')"))
      await clickUi('.conversation-sidebar-toggle');
    const row = `${dialogue} [data-conversation-id="${chat.id}"] > button`;
    const expand = '.sidebar-show-ordinary[aria-expanded="false"]';
    await wait(() => js(`!!document.querySelector(${JSON.stringify(row + ', ' + expand)})`), 10000);
    if (!await js(`!!document.querySelector(${JSON.stringify(row)})`))
      await clickUi(expand);
    await clickUi(row);
    await wait(() => js(`document.querySelector(${JSON.stringify(row)})?.getAttribute('aria-current')==='page'`), 10000);
  }
  async function expectStatus(label) {
    await wait(async () => (await textAt(status))?.includes(label), 10000);
  }
  async function openRecord() {
    await clickUi(recordButton);
    await wait(() => js(`!!document.querySelector(${JSON.stringify(workroom + ' .workroom-record')})`), 10000);
  }
  async function expectRecord(chat, expected, text = expected.text) {
    await wait(async () => (await textAt(recordBody)) === text, 10000);
    assert.equal(await textAt(`${workroom} .project-workroom-path`), chat.resource.path);
    assert.equal(await textAt(`${workroom} .workroom-record-path`), expected.info.relativePath + ' · 只读');
  }
  async function clickRecordAction(label) {
    const target = `Array.from(document.querySelectorAll('.workroom-record button')).find(button=>button.textContent===${JSON.stringify(label)})`;
    await wait(() => js(`!!(${target}) && !(${target}).disabled`), 10000);
    await js(`(${target}).click()`);
  }
  async function crash() {
    const owner = backend;
    assert.ok(owner?.pid && owner.exitCode === null);
    await new Promise((resolve, reject) => {
      owner.once('exit', resolve);
      if (!owner.kill('SIGKILL')) reject(Error('Failed to stop the owned backend'));
    });
    await wait(async () => {
      const result = await js('window.workbench.reconnect()');
      return result.connected && backend?.pid !== owner.pid;
    }, 20000);
    const health = await api('/api/health?full=1');
    assert.equal(path.resolve(health.paths.data), path.resolve(data));
    return {before:owner.pid, after:backend.pid};
  }

  await wait(() => js("!!document.querySelector('#agent-composer')"));
  stage = 'interleaved messages and real workroom read';
  const alpha = await newChat('01 · 普通会话 A');
  const beta = await newChat('02 · 普通会话 B');
  const previousAlpha = await setLimits(alpha, 20);
  const previousBeta = await setLimits(beta, 25);
  assert.notEqual(alpha.resource.path, beta.resource.path);
  assert.equal((await view(alpha)).status, 'empty');
  await send(alpha, 'RECORD_A1');
  await send(beta, 'RECORD_B1');
  await send(alpha, 'RECORD_A2');
  await send(beta, 'RECORD_B2', '\n' + '正文'.repeat(1150) + '输入尾部必须保留');
  for (const [chat, previous] of [[alpha, previousAlpha], [beta, previousBeta]]) {
    const applied = await api(chat.route + '/execution');
    assert.deepEqual(applied.next, previous);
    assert.equal(applied.current.config.crew, 'l0');
    assert.equal(applied.current.config.contextLimit, 131072);
  }
  const a = await saved(alpha), b = await saved(beta);
  for (const [record, here, foreign] of [[a,'A','B'],[b,'B','A']]) {
    for (const n of [1,2]) {
      assert.equal(record.text.split(`用户输入 RECORD_${here}${n}`).length - 1, 1);
      assert.equal(record.text.split(`已核对 RECORD_${here}${n}`).length - 1, 1);
    }
    assert.ok(record.text.indexOf(`RECORD_${here}1`) < record.text.indexOf(`RECORD_${here}2`));
    assert.ok(!record.text.includes(`RECORD_${foreign}`));
  }
  assert.ok(b.text.includes('输入尾部必须保留'));
  assert.equal(b.info.hasHistoricalTruncation, false);
  const visibleB = await api(beta.route + '/events?limit=500');
  assert.ok(visibleB.events.some(row => row.act === 'user' && row.text.includes('RECORD_B2') && row.truncated));
  assert.ok(visibleB.events.every(row => row.recordText === undefined));
  const workspace = await openWorkroom(alpha);
  const small = await api(`/api/v2/workspaces/${workspace.workspaceId}/file?path=${encodeURIComponent(a.info.relativePath)}`);
  assert.equal(small.text, a.text);

  stage = 'frontend isolation with late status and late page';
  const lateStatus = delayRead(alpha.route + '/record');
  await selectChat(alpha);
  await wait(() => lateStatus.reached, 10000);
  await selectChat(beta);
  await expectStatus('会话记录已保存');
  await releaseRead(lateStatus);
  await snapshot('conversation-record-status.png');
  await openRecord();
  await expectRecord(beta, b);
  await snapshot('workroom-record-beta.png');
  await selectChat(alpha);
  await expectStatus('会话记录已保存');
  const latePage = delayRead(`${alpha.route}/record/text?revision=${a.info.syncedRevision}&after=0`);
  await openRecord();
  await wait(() => latePage.reached, 10000);
  await selectChat(beta);
  await expectStatus('会话记录已保存');
  await openRecord();
  await expectRecord(beta, b);
  await releaseRead(latePage);
  await expectRecord(beta, b);
  await selectChat(alpha);
  await expectStatus('会话记录已保存');
  await openRecord();
  await expectRecord(alpha, a);
  await clickRecordAction('返回工作间');
  await wait(() => js("!!document.querySelector('[data-surface=workbench]:not([hidden]) .workbench')"), 10000);
  assert.equal(await textAt(recordBody), null);
  report.frontend = {statusAndRecordIsolation: true, lateStatus: true, latePage: true};
  report.passed.push('Actual L0 sends A1, B1, A2, B2 produce two separate records; the workroom file interface opens the returned path');

  stage = 'record changes before the first page arrives';
  const raced = await newChat('首屏版本交接');
  seed(raced,[{act:'say',text:'初始正文'}]);
  await synchronize(raced);
  const earlier = await saved(raced);
  await selectChat(raced);
  await expectStatus('会话记录已保存');
  const firstPage = delayRead(raced.route + '/record/text?revision=' + earlier.info.syncedRevision + '&after=0',true);
  await openRecord();
  await wait(() => firstPage.reached,10000);
  seed(raced,[{act:'say',text:'首屏最新正文'}]);
  await synchronize(raced);
  const current = await saved(raced);
  assert.notEqual(current.info.syncedRevision,earlier.info.syncedRevision);
  await releaseRead(firstPage);
  await expectRecord(raced,current);
  report.passed.push('An unshown first page recovers from a concurrent save; later pages remain revision-bound');

  stage = 'unavailable folder';
  const held = path.join(path.dirname(alpha.resource.path), 'record-test-offline-' + randomUUID());
  fs.renameSync(alpha.resource.path, held);
  try {
    const unavailable = await state(alpha, 'blocked');
    assert.equal(unavailable.errorCode, 'record_directory_unavailable');
    assert.equal(unavailable.syncedRevision, a.info.syncedRevision);
    assert.equal(unavailable.relativePath, null);
    await selectChat(alpha);
    await expectStatus('会话记录目录暂不可用');
    assert.equal(await textAt(recordButton), null);
    await wait(async () => (await textAt(`${dialogue} #feed`))?.includes('已核对 RECORD_A2'), 10000);
    await send(alpha, 'RECORD_OFFLINE');
    const original = await api(alpha.route + '/events?limit=500');
    assert.ok(original.events.some(row => row.act === 'say' && row.text?.includes('RECORD_OFFLINE')));
    assert.equal(fs.readFileSync(path.join(held, a.info.relativePath), 'utf8'), a.text);
  } finally {
    fs.renameSync(held, alpha.resource.path);
  }
  await synchronize(alpha);
  assert.ok((await saved(alpha)).text.includes('已核对 RECORD_OFFLINE'));
  await expectStatus('会话记录已保存');
  report.frontend.unavailableFolder = true;
  report.passed.push('A moved directory leaves original history and previous bytes readable; restoring it and retrying catches up');

  stage = 'same-name work file and later edit';
  const collision = await newChat('03 · 同名工作文件');
  const existing = path.join(collision.resource.path, '会话记录.md');
  const original = Buffer.from('原有文件\r\nKEEP-USER-WORK', 'utf8');
  fs.writeFileSync(existing, original);
  await send(collision, 'RECORD_COLLISION');
  const shifted = await saved(collision);
  assert.equal(shifted.info.relativePath, '会话记录 (2).md');
  assert.deepEqual(fs.readFileSync(existing), original);
  await selectChat(collision);
  await expectStatus('会话记录已保存');
  await openRecord();
  await expectRecord(collision, shifted);
  await selectChat(collision);
  fs.appendFileSync(shifted.file, '\n用户手工补注');
  const edited = fs.readFileSync(shifted.file);
  await synchronize(collision);
  assert.equal((await state(collision, 'blocked')).errorCode, 'record_conflict');
  assert.deepEqual(fs.readFileSync(shifted.file), edited);
  assert.deepEqual(fs.readFileSync(existing), original);
  await expectStatus('会话记录文件有冲突');
  assert.equal(await textAt(recordButton), null);
  report.frontend.conflictingFile = true;
  report.passed.push('A pre-existing Markdown file remains byte-identical; editing the generated alternative reports a conflict without overwrite');

  stage = 'prepare an old conversation and the force-exit case';
  const old = await newChat('04 · 旧会话自动补齐');
  seed(old, [{act:'user', text:'旧历史用户正文', truncated:true, full_len:4444},
    {act:'say', text:'旧历史公开正文'}, {act:'end', status:'success'}]);
  assert.equal((await view(old)).status,'pending');
  assert.deepEqual(fs.readdirSync(old.resource.path), []);
  const interrupted = await newChat('05 · 强退和版本恢复');
  seed(interrupted, [{act:'user', text:'已保存的起点'}, {act:'say', text:'最初定稿'}, {act:'end', status:'success'}]);
  await synchronize(interrupted);
  let last = await saved(interrupted);
  report.crashes = [];
  for (const phase of ['before_publish', 'after_publish']) {
    stage = `force exit ${phase}`;
    const phrase = `公开定稿 ${phase}`;
    seed(interrupted, [{act:'user', text:'重试中也要保留同一句'},
      {act:'agent_message_chunk', run_id:phase, role:'executor', turn:1, text:'公开'},
      {act:'say', run_id:phase, role:'executor', turn:1, text:phrase}, {act:'end', status:'success'}]);
    fs.writeFileSync(checkpoint, JSON.stringify({phase, session:interrupted.id}));
    await synchronize(interrupted);
    const heldAt = await wait(() => {
      try {
        const result = JSON.parse(fs.readFileSync(reached, 'utf8'));
        return result.phase === phase && result;
      } catch { return null; }
    }, 15000);
    fs.unlinkSync(checkpoint);
    const observed = fs.readFileSync(last.file, 'utf8');
    if (phase === 'before_publish') assert.equal(observed, last.text);
    else assert.ok(observed.includes(phrase));
    const pending = await view(interrupted);
    assert.equal(pending.status, 'pending');
    assert.equal(pending.syncedRevision, last.info.syncedRevision);
    if (phase === 'before_publish') {
      await selectChat(interrupted);
      await expectStatus('正在保存会话记录');
      assert.equal(await textAt(recordButton), '打开上次保存的记录');
    }
    const processes = await crash();
    last = await saved(interrupted);
    assert.equal(last.info.syncedRevision, heldAt.revision);
    assert.equal(last.text.split(phrase).length - 1, 1);
    assert.ok(!fs.readdirSync(interrupted.resource.path).some(name => name.endsWith('.tmp')));
    report.crashes.push({phase, ...processes, publishedRevision:last.info.syncedRevision});
  }
  const ordered = ['最初定稿','公开定稿 before_publish','公开定稿 after_publish'];
  assert.deepEqual(ordered.map(word => last.text.indexOf(word)).slice().sort((x,y)=>x-y),
                   ordered.map(word => last.text.indexOf(word)));
  assert.equal(last.text.split('重试中也要保留同一句').length - 1, 2);
  await synchronize(interrupted);
  assert.equal((await saved(interrupted)).text, last.text);
  await expectStatus('会话记录已保存');
  report.frontend.pendingSave = true;
  report.passed.push('Actual backend SIGKILL before and after file publication resumes into the same full versions; restarts and retries do not duplicate text');

  stage = 'old conversations';
  const oldRecord = await saved(old); // Startup recovery, no call to /record/sync for this chat.
  assert.ok(oldRecord.text.includes('旧历史用户正文') && oldRecord.text.includes('旧历史公开正文'));
  assert.equal(oldRecord.info.hasHistoricalTruncation, true);
  assert.ok(oldRecord.text.includes('原历史中的这条正文已截断'));
  await selectChat(old);
  await expectStatus('部分旧正文有截断');
  const unbound = await newChat('06 · 旧会话后建目录', false);
  seed(unbound, [{act:'user', text:'未分配目录时的历史'}, {act:'say', text:'来源保持在原会话'}]);
  assert.equal((await view(unbound)).status, 'not_applicable');
  unbound.resource = await api('/api/v2/workroom/folders',{conversationId:unbound.id});
  report.cases[unbound.title].folder = unbound.resource.path;
  assert.ok((await saved(unbound)).text.includes('未分配目录时的历史'));
  report.passed.push('Startup backfills an older attached folder; folder creation backfills a previously unbound chat; legacy truncation is explicit');

  stage = 'large record pagination';
  const long = await newChat('07 · 大型 UTF-8 记录');
  seed(long, [{act:'user', text:'大记录首页'}, ...Array.from({length:20}, (_, n) =>
    ({act:'say', text:`第 ${n} 段\n` + '汉字🧪資料'.repeat(15500)})),
    {act:'say', text:'大记录最后一页'}, {act:'end', status:'success'}]);
  await synchronize(long);
  const large = await saved(long);
  assert.ok(large.info.sizeBytes > 4 * 1024 * 1024);
  const target = await openWorkroom(long);
  const fileRoute = `/api/v2/workspaces/${target.workspaceId}/file?path=${encodeURIComponent(large.info.relativePath)}`;
  const limit = await api(fileRoute, undefined, 413);
  assert.equal(limit.code, 'large_file');
  const revision = large.info.syncedRevision;
  const pageRoute = (rev, after) => `${long.route}/record/text?revision=${rev}&after=${after}`;
  const first = await api(pageRoute(revision, 0));
  stage = 'large text from the workroom file tree';
  await selectChat(long);
  await clickUi('.surface-navigation [aria-label="工作间"]');
  await wait(async () => (await textAt(`${workroom} .project-workroom-path`)) === long.resource.path, 10000);
  await wait(async () => (await textAt(`${workroom} .file-row`))?.includes(large.info.relativePath), 10000);
  await clickUi(`${workroom} .file-row`);
  const fileReader = `${workroom} .workroom-file-page`;
  try {
    await wait(async () => (await textAt(`${fileReader} pre`)) === first.text, 5000);
  } catch (error) {
    const editor = await textAt(`${workroom} .editor-toolbar`);
    const rendered = await textAt(`${fileReader} pre`);
    const alert = await textAt(`${workroom} [role="alert"]`);
    throw Error(`File tree did not open the first page (toolbar=${editor}, alert=${alert}, chars=${rendered?.length}/${first.text.length})`, {cause:error});
  }
  assert.ok((await textAt(`${workroom} .editor-toolbar`)).includes('只读'));
  const diskFirst = await api(fileRoute + '&view=page');
  const diskNextRoute = fileRoute + '&view=page&revision=' + diskFirst.revision + '&after=' + diskFirst.nextOffset;
  const diskSecond = await api(diskNextRoute);
  assert.equal((await api(fileRoute + '&view=page&after=1', undefined, 400)).code, 'invalid_cursor');
  assert.equal((await api(fileRoute + '&view=page&revision=' + diskFirst.revision + '&after=3', undefined, 400)).code, 'invalid_cursor');
  await clickUi(`${fileReader} [data-file-next]`);
  await wait(async () => (await textAt(`${fileReader} pre`)) === diskSecond.text, 5000);
  await clickUi(`${fileReader} [data-file-previous]`);
  await wait(async () => (await textAt(`${fileReader} pre`)) === first.text, 5000);
  const filePieces = [diskFirst.text, diskSecond.text];
  let diskCursor = diskSecond;
  while (diskCursor.hasMore) {
    assert.ok(filePieces.length < 100);
    diskCursor = await api(fileRoute + '&view=page&revision=' + diskFirst.revision + '&after=' + diskCursor.nextOffset);
    filePieces.push(diskCursor.text);
  }
  assert.equal(hash(Buffer.from(filePieces.join(''), 'utf8')), revision);
  report.workroomText = {bytes:diskFirst.sizeBytes, pages:filePieces.length};
  report.frontend.largeFileTree = true;

  stage = 'quick open after a file grows';
  const growing = path.join(long.resource.path, 'growth.log');
  async function quickOpenFile(name) {
    await clickUi(`${workroom} [data-workroom-quick-open]`);
    const selector = '[aria-label="快速打开文件"]';
    await wait(() => js(`!!document.querySelector('input' + ${JSON.stringify(selector)})`), 5000);
    await js(`(() => {
      const field = document.querySelector('input' + ${JSON.stringify(selector)});
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(field, ${JSON.stringify(name)});
      field.dispatchEvent(new Event('input', {bubbles:true}));
    })()`);
    const option = '#quick-open-results [role="option"]';
    await wait(async () => (await textAt(option + ' strong')) === name, 5000);
    await clickUi(option);
  }
  fs.writeFileSync(growing, 'Small edit buffer\\n');
  await quickOpenFile('growth.log');
  await wait(async () => (await textAt(`${workroom} .cm-content`))?.includes('Small edit buffer'), 10000);
  const markdownTab = `${workroom} [data-file-select="${target.workspaceId}:${large.info.relativePath}"]`;
  await clickUi(markdownTab);
  fs.writeFileSync(growing, '增长后的正文\\n' + '新日志\\n'.repeat(240000));
  await quickOpenFile('growth.log');
  await wait(async () => (await textAt(`${fileReader} pre`))?.startsWith('增长后的正文'), 10000);
  assert.ok((await textAt(`${workroom} .editor-toolbar`)).includes('只读'));
  report.frontend.largeFileQuickOpen = true;

  stage = 'large record pagination';
  await selectChat(long);
  await expectStatus('会话记录已保存');
  await openRecord();
  await expectRecord(long, large, first.text);
  const second = await api(pageRoute(revision, first.nextOffset));
  await clickRecordAction('读取更多记录');
  await expectRecord(long, large, first.text + second.text);
  assert.equal((await api(pageRoute(revision, 3),undefined,400)).code, 'invalid_cursor');
  const pieces = [first.text];
  let cursor = first;
  while (cursor.hasMore) {
    assert.ok(pieces.length < 100);
    const next = await api(pageRoute(revision, cursor.nextOffset));
    assert.equal(next.revision, revision);
    assert.ok(next.nextOffset > cursor.nextOffset);
    pieces.push(next.text);
    cursor = next;
  }
  assert.equal(hash(Buffer.from(pieces.join(''), 'utf8')), revision);
  assert.ok(pieces.at(-1).includes('大记录最后一页'));
  report.largeRecord = {bytes:large.info.sizeBytes, pages:pieces.length, revision};
  seed(long, [{act:'say', text:'旧分页游标到此失效'}]);
  await synchronize(long);
  const newest = await saved(long);
  assert.notEqual(newest.info.syncedRevision, revision);
  assert.equal((await api(pageRoute(revision, first.nextOffset), undefined, 409)).code, 'record_changed');
  assert.equal((await api(diskNextRoute, undefined, 409)).code, 'revision_conflict');
  await clickRecordAction('读取更多记录');
  await wait(async () => (await textAt(`${workroom} .workroom-record-error [role="alert"]`))?.includes('记录已更新'), 10000);
  await clickRecordAction('重新读取记录');
  const newestFirst = await api(pageRoute(newest.info.syncedRevision, 0));
  await expectRecord(long, newest, newestFirst.text);
  assert.equal(await textAt(`${workroom} .workroom-record-error [role="alert"]`), null);
  report.frontend.longRecordAndRefresh = true;
  report.passed.push('A record above the workroom size limit is read to the last UTF-8 byte; invalid boundaries and stale revisions are rejected');

  stage = 'same size and restored Windows modification time';
  const beforeEdit = await api(fileRoute + '&view=page');
  function rewriteByte(value) {
    cp.execFileSync(process.env.HARNESS_PYTHON, ['-X', 'utf8', '-c', [
      'import os, sys',
      'p = sys.argv[1]',
      'before = os.stat(p)',
      'with open(p, "r+b") as stream:',
      '    stream.write(bytes([int(sys.argv[2])]))',
      'os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))',
      'after = os.stat(p)',
      'assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)',
    ].join('\n'), newest.file, String(value)], {windowsHide:true});
  }
  const originalByte = Buffer.from(newest.text, 'utf8')[0];
  rewriteByte(originalByte === 33 ? 63 : 33);
  try {
    const oldFilePage = `${fileRoute}&view=page&revision=${beforeEdit.revision}&after=${beforeEdit.nextOffset}`;
    assert.equal((await api(oldFilePage, undefined, 409)).code, 'revision_conflict');
    assert.equal((await api(pageRoute(newest.info.syncedRevision, newestFirst.nextOffset), undefined, 409)).code, 'record_changed');
    assert.equal((await view(long)).errorCode, 'record_conflict');
    assert.notEqual((await api(fileRoute + '&view=page')).revision, beforeEdit.revision);
  } finally {
    rewriteByte(originalByte);
  }
  await synchronize(long);
  await saved(long);
  report.frontend.restoredMtimeInvalidatesBothCursors = true;

  stage = 'compact message actions and new conversation';
  await selectChat(alpha);
  const discussion = `${dialogue} .conversation-message-side [aria-label="用这段回复开新会话"]`;
  await wait(() => js(`!!document.querySelector(${JSON.stringify(discussion)})`), 5000);
  for (const width of [1260, 760]) {
    win.setSize(width, 830);
    await wait(() => js(`Math.abs(innerWidth - ${width}) <= 20`), 5000);
    assert.ok(await js(`(() => {
      const button = document.querySelector(${JSON.stringify(discussion)});
      const body = button.closest('article').querySelector('.body').getBoundingClientRect();
      const action = button.getBoundingClientRect();
      return action.left >= body.right && action.right <= innerWidth;
    })()`));
  }
  assert.equal(await js(`!!document.querySelector(${JSON.stringify(dialogue + " :is(.conversation-message-actions, .conversation-message-footer) button")})`), false);
  await clickUi(discussion);
  const draft = 'dialog[open][aria-label="用这段回复开新会话"]';
  await wait(() => js(`!!document.querySelector(${JSON.stringify(draft)})`), 5000);
  assert.equal(await js(`document.querySelector(${JSON.stringify(draft + ' details')})?.open`), false);
  await clickUi(`${draft} .discussion-create`);
  await wait(async () => (await api('/api/v2/conversations/threads')).threads.some(chat =>
    chat.discussionOf?.conversationId === alpha.id), 10000);
  const created = (await api('/api/v2/conversations/threads')).threads.find(chat =>
    chat.discussionOf?.conversationId === alpha.id);
  assert.equal((await api('/api/v2/conversations/threads/' + created.id + '/scope')).resources.length, 0);
  const background = await api('/api/v2/conversations/threads/' + created.id + '/discussions');
  assert.match(background.text, /已核对 RECORD_A\d/);
  report.frontend.compactDiscussion = true;

  stage = 'retired modes remain history while native L0 sends and continues';
  const retired = await newChat('08 · 旧档位历史与 L0 续接');
  const oldRun = randomUUID().replaceAll('-', '');
  const directory = path.dirname(retired.eventsFile);
  const previous = await setLimits(retired);
  const routes = (await api(retired.route + '/execution')).routes;
  assert.deepEqual(routes.map(route => route.id), ['l0']);
  for (const crew of ['l1', 'l2', 'l3', 'l4']) {
    const status = crew === 'l4' ? 409 : 400;
    const code = crew === 'l4' ? 'delegation_required' : 'invalid_execution';
    assert.equal((await api(retired.route + '/execution', {crew, expectedRevision:previous.revision}, status)).code, code);
    assert.equal((await api(retired.route + '/send', {text:'尝试旧档启动', crew}, status)).code, code);
  }
  const oldConfig = {...previous, crew:'l2', parallelRoles:true};
  const oldFiles = {
    'runtime.json':{run_id:oldRun, state:'interrupted'},
    'session.json':{run_id:oldRun, status:'paused', task:'RETIRED_PRIVATE_CHECKPOINT',
      msgs:[{role:'user', content:'RETIRED_PRIVATE_CHECKPOINT'}]},
    [`execution-runs/${oldRun}.json`]:{runId:oldRun, state:'paused', config:oldConfig},
    [`role-runs/${oldRun}.json`]:{runId:oldRun, state:'paused', executorLed:true, backgroundReviewer:true},
  };
  for (const [relative, data] of Object.entries(oldFiles)) {
    const target = path.join(directory, relative);
    fs.mkdirSync(path.dirname(target), {recursive:true});
    fs.writeFileSync(target, JSON.stringify(data));
  }
  seed(retired, [{act:'user', role:'user', run_id:oldRun, text:'旧 L2 的公开对话'},
    {act:'say', role:'executor', run_id:oldRun, text:'旧 L2 的公开答复'}]);
  const oldView = await api(retired.route + '/execution');
  assert.equal(oldView.current.state, 'retired');
  assert.equal(oldView.current.runId, oldRun);
  const seen = automaticRoleRoutes.length;
  const resume = retired.route + '/resume-roles';
  await api(resume, undefined, 404);
  await api(resume, {expectedRunId:oldRun}, 404);
  assert.deepEqual(automaticRoleRoutes.splice(seen), [resume, resume]);
  assert.equal(report.modelCalls, 6);
  await send(retired, 'RECORD_R1');
  const firstRun = (await api(retired.route + '/execution')).current;
  assert.equal(firstRun.config.crew, 'l0');
  assert.equal(firstRun.config.contextLimit, 131072);
  assert.notEqual(firstRun.runId, oldRun);
  await send(retired, 'RECORD_R2');
  const latest = (await api(retired.route + '/execution')).current;
  assert.equal(latest.config.crew, 'l0');
  assert.notEqual(latest.runId, firstRun.runId);
  const events = (await api(retired.route + '/events?limit=500')).events;
  assert.ok(events.some(row => row.run_id === oldRun && row.text === '旧 L2 的公开答复'));
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(directory, `role-runs/${oldRun}.json`), 'utf8')),
    oldFiles[`role-runs/${oldRun}.json`]);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(directory, `execution-runs/${oldRun}.json`), 'utf8')),
    oldFiles[`execution-runs/${oldRun}.json`]);
  assert.equal(report.modelCalls, 8);
  assert.deepEqual(automaticRoleRoutes, []);
  report.frontend.legacySettingsDoNotRouteOrdinaryTurns = true;
  report.passed.push('Retired mode selection, start and recovery are refused; history stays readable and a new L0 turn continues and settles');

  async function verifyLegacyJobsAndDelegation() {
    stage = 'old task history and current delegation ownership';
    const folder = path.join(out, 'old-job-workspace');
    fs.mkdirSync(folder);
    const workspaceJobs = await api('/api/v2/workspaces', {path:folder});
    const jobsRoot = path.join(data, 'runs', 'jobs');
    const legacyId = 'job-retired-l4';
    const archived = path.join(jobsRoot, legacyId);
    fs.mkdirSync(archived, {recursive:true});
    fs.writeFileSync(path.join(archived, 'job.json'), JSON.stringify({crew:'l4', cwd:folder}));
    fs.writeFileSync(path.join(archived, 'task.md'), '只读任务记录\n');
    const legacyJobs = '/api/v2/workspaces/' + workspaceJobs.id + '/jobs';
    assert.equal((await api(legacyJobs)).jobs.find(job => job.id === legacyId)?.task, '只读任务记录');
    assert.equal((await api(legacyJobs, {task:'尝试旧启动'}, 410)).code, 'execution_retired');
    assert.equal((await api('/api/jobs/' + legacyId + '/run', {}, 410)).code, 'execution_retired');
    assert.equal((await api('/api/jobs/' + legacyId)).job.crew, 'l4');
    report.passed.push('Workroom and legacy jobs keep archive reads while old create and start are retired');

    stage = 'lock, pause, and answer the current conversation delegation';
    const delegated = await newChat('09 · 持续委托确认、答复与完成');
    await setLimits(delegated);
    const collection = delegated.route + '/delegations';
    const delegationDraft = await api(collection, {spec:{
      goal:'交付一份检查报告', boundaries:'只保存在应用内', maxRounds:3, modelCalls:24,
      criteria:[{id:'report', kind:'artifact_contains', text:'报告有已确认的标记', contains:'DELEGATION_FIXTURE_PROOF'}],
    }});
    const job = collection + '/' + delegationDraft.id;
    await api(job + '/start', {confirm:true}, 409);
    const locked = await api(job + '/lock', {confirm:true, expectedRevision:delegationDraft.revision,
      version:delegationDraft.pendingVersion, acknowledgeWeakChecks:true});
    assert.equal(locked.activeVersion, delegationDraft.pendingVersion);
    assert.ok(!(await api('/api/jobs')).jobs.some(row => row.id === delegationDraft.id));
    await api('/api/jobs/' + delegationDraft.id, undefined, 404);
    await api('/api/jobs/' + delegationDraft.id + '/run', {}, 410);
    const tool = (name, args) => ({tool_calls:[{index:0, id:name, type:'function',
      function:{name, arguments:JSON.stringify(args)}}]});
    delegationSteps.push(
      ['executor', tool('ask_human', {question:'是否保留原边界？', options:['同意保留原边界','暂时停止']})],
    );
    await api(job + '/start', {confirm:true});
    const paused = await wait(async () => {
      const value = await api(job);
      return value.state !== 'running' && value;
    }, 30000);
    assert.equal(paused.state, 'paused', paused.reason);
    const first = paused.rounds[0];
    assert.equal(first.allocatedCalls, 24);
    assert.equal(first.chargedCalls, 1);
    const run = (await api(delegated.route + '/execution')).current;
    assert.equal(run.config.crew, 'l0');
    assert.equal(run.entry, 'native_l0');
    assert.equal(run.delegationVersion, locked.activeVersion);
    assert.equal((await api(job + '/start', {confirm:true, answer:'过期答复', answerRunId:'old'}, 409)).code, 'stale_answer');
    delegationSteps.push(
      ['executor', msgs => {
        assert.ok(JSON.stringify(msgs).includes('同意保留原边界'));
        return tool('use_tool_group', {group:'artifacts'});
      }],
      ['executor', tool('publish_artifact', {title:'委托验收报告', text:'DELEGATION_FIXTURE_PROOF'})],
      ['executor', msgs => {
        const receipt = JSON.parse(msgs.findLast(msg => msg.role === 'tool').content);
        assert.equal(receipt.ok, true);
        return tool('record_delegation_progress', {job_id:delegationDraft.id, criterion_id:'report',
          disposition:'claimed_done', note:'报告已保存', proof:{artifactId:receipt.id, versionId:receipt.version.id}});
      }],
      ['executor', {content:'已保存委托报告'}],
    );
    await selectChat(delegated);
    await wait(async () => (await textAt('.composer-question'))?.includes('委托需要你答复'), 15000);
    await clickUi('.composer-question-options button:first-child');
    await wait(async () => (await api(job)).state === 'completed', 30000);

    stage = 'reconcile the finished native delegation without running it again';
    const finishedJob = await api(job);
    assert.deepEqual(finishedJob.rounds.map(row => row.chargedCalls), [1, 4]);
    const last = finishedJob.rounds.at(-1);
    const statePath = path.join(jobsRoot, delegationDraft.id, 'delegation.json');
    const stored = JSON.parse(fs.readFileSync(statePath, 'utf8'));
    fs.writeFileSync(statePath, JSON.stringify({...stored, state:'unknown', reconcileRunId:last.runId}));
    const recovered = await api(job + '/reconcile', {runId:last.runId, expectedRevision:stored.revision});
    assert.equal(recovered.state, 'completed');
    assert.deepEqual(recovered.rounds.map(row => row.runId), finishedJob.rounds.map(row => row.runId));
    const evaluated = await api(job);
    assert.equal(evaluated.activeVersion, locked.activeVersion);
    assert.equal(evaluated.evaluation.allChecksMet, true);
    assert.equal(evaluated.decision ?? null, null);
    assert.equal((await api(job + '/decide', {confirm:true, decision:'accept'}, 410)).code, 'decision_retired');
    assert.deepEqual(delegationCalls, Array(5).fill('executor'));
    assert.equal(delegationSteps.length, 0);
    assert.ok(!report.modelError, report.modelError);
    report.delegation = {id:delegationDraft.id, lockedVersion:locked.activeVersion, firstRun:first.runId,
      recoveredRun:last.runId, chargedCalls:evaluated.rounds.map(row => row.chargedCalls), state:evaluated.state};
    report.passed.push('Confirmed L0 delegation pauses for an Electron answer, verifies the artifact, and reconciles the same completed round');
  }
  await verifyLegacyJobsAndDelegation();
}

app.once('before-quit', () => model.close());
const timer = setTimeout(() => finish(Error('Acceptance timed out')), 240000);
timer.unref();
model.listen(0, '127.0.0.1', () => {
  process.env.HARNESS_BASE_URL = `http://127.0.0.1:${model.address().port}/v1`;
  process.env.HARNESS_API_KEY = 'local-conversation-record-test';
  process.env.HARNESS_MODEL = 'conversation-record-fixture';
  for (const role of ['PLAN', 'REVIEW']) {
    process.env[`HARNESS_${role}_BASE_URL`] = process.env.HARNESS_BASE_URL;
    process.env[`HARNESS_${role}_API_KEY`] = process.env.HARNESS_API_KEY;
    process.env[`HARNESS_${role}_MODEL`] = process.env.HARNESS_MODEL;
  }
  app.once('browser-window-created', (_event, win) => {
    win.webContents.once('did-finish-load', () => exercise(win).then(() => finish(), finish));
  });
  require(path.join(process.env.HARNESS_APP, 'desktop', 'main.js'));
});
