// Actual packaged backend + renderer; isolated data, local SSE, no desktop input.
const fs = require('node:fs'), path = require('node:path'), http = require('node:http');
const assert = require('node:assert/strict'), crypto = require('node:crypto');
const {pathToFileURL} = require('node:url');
const {Driver, wait} = require('./electron_cdp.cjs');
const exe = process.env.HARNESS_PACKAGED_EXE, root = process.env.HARNESS_TEST_ROOT;
if (!exe || !root) throw Error('Packaged exe and test root required');
const out = path.join(root, 'memory-package-' + Date.now());
const result = {passed: [], realModelCalls: 0, desktopInputUsed: false};
let d, calls = 0, requestSawFact = false;
const fixture = http.createServer((req, res) => {
  let raw = '';
  req.on('data', b => raw += b);
  req.on('end', () => {
    if (req.method !== 'POST' || !req.url.endsWith('/chat/completions')) {
      res.writeHead(404); res.end(); return;
    }
    const body = JSON.parse(raw); calls++;
    requestSawFact ||= body.messages.some(m => m.role === 'system' && m.content.includes('PACKAGE_SHARED_FACT'));
    const seen = body.messages.some(m => m.role === 'tool');
    const delta = seen ? {content: 'PACKAGE_MEMORY_DONE'} : {tool_calls: [{index: 0, id: 'organize-fixture', type: 'function', function: {
      name: 'organize_memory_fact', arguments: JSON.stringify({title: 'Agent整理事实', body: 'PACKAGE_LEARNED_FACT', layer: ['架构', '验证'], key: 'learned'})
    }}]};
    res.writeHead(200, {'Content-Type': 'text/event-stream'});
    res.end('data: ' + JSON.stringify({choices: [{delta, finish_reason: seen ? 'stop' : null}]}) + '\n\ndata: ' + JSON.stringify({choices: [{delta: {}, finish_reason: seen ? 'stop' : 'tool_calls'}]}) + '\n\ndata: [DONE]\n\n');
  });
});
async function checked(route, body) {
  const response = await d.request(route, body);
  assert.equal(response.status, 200, JSON.stringify(response.body));
  return response.body;
}
(async () => {
  try {
    await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
    d = await new Driver({exe, out, env: {
      HARNESS_BASE_URL: 'http://127.0.0.1:' + fixture.address().port + '/v1',
      HARNESS_API_KEY: 'local-fixture', HARNESS_MODEL: 'fixture'
    }}).start();
    const project = await checked('/api/v2/projects', {name: '发行包双树项目'});
    const a = await checked('/api/v2/conversations/threads', {title: '发行记忆A', projectId: project.id});
    const b = await checked('/api/v2/conversations/threads', {title: '发行记忆B', projectId: project.id});
    const route = id => '/api/v2/conversations/threads/' + id + '/memory';
    const fact = await checked(route(a.id), {scope: 'project', expectedRevision: 0, title: '共享事实', body: 'PACKAGE_SHARED_FACT', layer: ['架构', '入口']});
    let view = await checked(route(b.id));
    assert.ok(view.nodes.some(n => n.id === fact.id && n.selected));
    await checked(route(a.id), {operation: 'configure', id: fact.id, expectedRevision: view.revision, on: false, mode: 'full'});
    assert.equal((await checked(route(a.id))).nodes.find(n => n.id === fact.id).selected, false);
    assert.equal((await checked(route(b.id))).nodes.find(n => n.id === fact.id).selected, true);
    result.passed.push('same project shares body but session node exclusions remain independent');
    await checked('/api/v2/conversations/threads/' + b.id + '/send', {text: 'Verify managed memories', crew: 'l0'});
    await wait(async () => (await checked('/api/v2/conversations/threads/' + b.id + '/progress')).runtime.state === 'completed');
    view = await checked(route(b.id));
    assert.ok(requestSawFact);
    assert.equal(calls, 2);
    assert.ok(view.nodes.some(n => n.body === 'PACKAGE_LEARNED_FACT'));
    const snapshot = await checked(route(b.id) + '/snapshot?id=' + view.requests[0].id);
    assert.ok(snapshot.nodes.some(n => n.body === 'PACKAGE_SHARED_FACT'));
    result.passed.push('packaged Python uses real L0 request and permissioned organizer; actual version snapshot retained, exactly two local calls');
    await d.evaluate("document.querySelector('.surface-navigation [aria-label=记忆]').click()");
    await wait(() => d.evaluate("!!document.querySelector('.memory-tree-page')"));
    const choose = async (label, value) => {
      const field = 'document.querySelector(' + JSON.stringify('[aria-label="' + label + '"]') + ')';
      await wait(() => d.evaluate('Array.from(' + field + '?.options ?? []).some(o=>o.value===' + JSON.stringify(value) + ')'));
      await d.evaluate('(()=>{const select=' + field + ';select.value=' + JSON.stringify(value) +
        ';select.dispatchEvent(new Event("change",{bubbles:true}));})()');
    };
    const scope = async id => {
      const tab = 'document.getElementById(' + JSON.stringify('memory-tab-' + id) + ')';
      await wait(() => d.evaluate('!!' + tab));
      await d.evaluate(tab + '.click()');
      await wait(() => d.evaluate(tab + '.getAttribute("aria-selected")==="true"'));
    };
    const contains = title => wait(() => d.evaluate(
      'document.querySelector("#memory-scope-list")?.textContent.includes(' + JSON.stringify(title) + ')',
    ));
    await choose('记忆会话', b.id);
    await scope('session');
    await contains('Agent整理事实');
    await scope('project');
    await contains('共享事实');
    const count = (await checked('/api/v2/conversations/threads')).threads.length, beforeCalls = calls;
    await d.click('新会话预览');
    await choose('记忆项目', project.id);
    await scope('project');
    await contains('共享事实');
    assert.equal((await checked('/api/v2/conversations/threads')).threads.length, count);
    assert.equal(calls, beforeCalls);
    result.passed.push('packaged React memory scopes show session and project facts, and preview is side effect free');
    const asar = await import(pathToFileURL(path.resolve(__dirname, '../desktop/node_modules/@electron/asar/lib/asar.js')).href);
    const archive = path.join(path.dirname(path.resolve(exe)), 'resources/app.asar');
    const manifest = JSON.parse(asar.extractFile(archive, 'release-manifest.json'));
    const matched = {backend: 0, desktop: 0, frontend: 0};
    const desktop = require('../desktop/release-files.json').desktop;
    for (const [file, hash] of Object.entries(manifest.files)) {
      let source, kind;
      if (file.startsWith('backend/')) {source = path.resolve(__dirname, '..', file.slice(8)); kind = 'backend';}
      else if (file.startsWith('renderer-v2/dist/')) {source = path.resolve(__dirname, '../desktop', file); kind = 'frontend';}
      else if (desktop.includes(file)) {source = path.resolve(__dirname, '../desktop', file); kind = 'desktop';}
      else continue;
      assert.equal(crypto.createHash('sha256').update(fs.readFileSync(source)).digest('hex'), hash, source);
      assert.equal(crypto.createHash('sha256').update(asar.extractFile(archive, file.split('/').join(path.sep))).digest('hex'), hash, file);
      matched[kind]++;
    }
    for (const name of ['memory_tree','memory_service','memory_runtime','memory_learning','memory_tools']) assert.ok(manifest.files['backend/loop/' + name + '.py']);
    result.sourceHashes = matched;
    result.passed.push('all backend, desktop and compiled frontend source hashes match actual ASAR and release manifest');
    result.ok = true;
  } catch (e) {result.ok = false; result.error = e.stack; process.exitCode = 1;}
  finally {
    await d?.abort(); fixture.close();
    result.fixtureCalls = calls;
    fs.mkdirSync(out, {recursive: true});
    fs.writeFileSync(path.join(out, 'result.json'), JSON.stringify(result, null, 2));
    console.log(JSON.stringify({out, ...result}));
  }
})();
