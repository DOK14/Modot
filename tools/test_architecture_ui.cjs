const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const fs = require('node:fs');
const { createRequire, wrap } = require('node:module');
const path = require('node:path');
const vm = require('node:vm');

module.exports = async function run(root) {
  const desktop = path.join(root, 'desktop');
  const renderer = path.join(desktop, 'renderer-v2');
  const { buildSync } = createRequire(path.join(renderer, 'package.json'))('esbuild');
  const bundle = buildSync({
    entryPoints: [path.join(renderer, 'src', 'client.ts')],
    bundle: true,
    platform: 'node',
    format: 'cjs',
    write: false,
  });
  const storage = new Map();
  const box = { exports: {} };
  const submitted = [];
  let reply;
  vm.runInNewContext(bundle.outputFiles[0].text, {
    module: box,
    exports: box.exports,
    crypto: webcrypto,
    TextEncoder,
    URLSearchParams,
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
    },
    window: {
      workbench: {
        request: request => {
          submitted.push(request);
          return reply(request);
        },
      },
    },
  }, { filename: 'client.ts' });
  const { api, APIError, reconcileReceipts } = box.exports;
  const send = '/api/v2/conversations/threads/thread-a/send';
  const draft = { text: 'hello', expectedScopeRevision: 'before' };
  const response = { ok: true, runId: 'run-a' };

  const lostReply = async () => { throw Error('response lost'); };
  const unknownRequest = error =>
    error instanceof APIError && error.status === 0 && error.code === 'unknown';

  reply = lostReply;
  await assert.rejects(api(send, draft), unknownRequest);
  assert.equal(submitted[0].path, send);
  assert.equal(submitted[0].method, 'POST');
  assert.match(submitted[0].requestId, /^[a-f0-9-]{36}$/);

  reply = async () => ({ status: 200, body: response });
  assert.equal(await api(send, draft), response);
  assert.equal(submitted.length, 2);
  assert.equal(submitted[1].requestId, submitted[0].requestId);

  reply = lostReply;
  await assert.rejects(api(send, draft), unknownRequest);
  const originalId = submitted[2].requestId;
  assert.notEqual(originalId, submitted[0].requestId);
  reply = async request => {
    if (request.path === '/api/operations/reconcile') {
      return { status: 200, body: { states: { [originalId]: 'completed' } } };
    }
    if (request.path === '/api/operations/' + originalId) {
      return { status: 200, body: { operation: {
        id: originalId, state: 'completed', code: 200, response,
      } } };
    }
    throw Error('retry must read the original receipt');
  };
  assert.equal(await api(send, { ...draft, expectedScopeRevision: 'after' }), response);
  assert.deepEqual(submitted.slice(3).map(request => request.path), [
    '/api/operations/reconcile', '/api/operations/' + originalId,
  ]);
  assert.equal(submitted[3].method, 'POST');
  assert.deepEqual(Array.from(submitted[3].body.ids), [originalId]);
  assert.equal(submitted[3].body.sealMissing, true);

  const storageKey = 'workbench-v2-pending';
  const atlas = '/api/v2/conversations/threads/thread-a/atlas-preview';
  storage.set(storageKey, JSON.stringify({
    completedAtlas: { id: 'atlas-sidecar', state: 'sending', path: atlas + '/sidecar' },
    completedBaseline: { id: 'atlas-baseline', state: 'unknown', path: atlas + '/baseline' },
    confirmedAtlas: { id: 'atlas-publish', state: 'confirmed', path: atlas + '/publish' },
    pendingAtlas: { id: 'atlas-pending', state: 'sending', path: atlas + '/sidecar' },
    chat: { id: 'chat-receipt', state: 'sending', path: send, sendKey: 'same-draft' },
  }));
  reply = async request => {
    assert.equal(request.path, '/api/operations/reconcile');
    assert.deepEqual(Array.from(request.body.ids),
      ['atlas-sidecar', 'atlas-baseline', 'atlas-pending', 'chat-receipt']);
    assert.equal(request.body.sealMissing, false);
    return { status: 200, body: { states: {
      'atlas-sidecar': 'completed', 'atlas-baseline': 'completed',
      'atlas-pending': 'dispatched', 'chat-receipt': 'completed',
    } } };
  };
  assert.deepEqual(Array.from(await reconcileReceipts()), [
    '原请求已确认收讫，请查看对应会话的实际进度：' + send,
  ]);
  assert.deepEqual(JSON.parse(storage.get(storageKey)), {
    pendingAtlas: { id: 'atlas-pending', state: 'sending', path: atlas + '/sidecar' },
    chat: { id: 'chat-receipt', state: 'confirmed', path: send, sendKey: 'same-draft' },
  });

  const events = '/api/v2/conversations/threads/thread-a/events';
  const validEvents = { events: [{ seq: 1, act: 'say' }], total: 1 };
  reply = async () => ({ status: 200, body: validEvents });
  assert.equal(await api(events), validEvents);
  reply = async () => ({ status: 200, body: { events: [{ seq: 'bad', act: 'say' }], total: 1 } });
  await assert.rejects(api(events), error =>
    error instanceof APIError && error.status === 502 && error.code === 'protocol');

  const main = fs.readFileSync(path.join(desktop, 'main.js'), 'utf8');
  new vm.Script(wrap(main), { filename: 'desktop/main.js' });
  assert.match(main, /loadFile\(path\.join\(__dirname,\s*['"]renderer-v2\/dist['"],\s*['"]index\.html['"]/);
  assert.doesNotMatch(main, /['"](?:renderer(?:[\\/][^'"]*)?|legacy-management\.cjs)['"]/);
  const manifest = JSON.parse(fs.readFileSync(path.join(desktop, 'release-files.json'), 'utf8'));
  assert.ok(manifest.desktop.includes('preload-v2.cjs'));
  assert.ok(manifest.desktop.every(file => !/^renderer(?:[\\/]|$)|^legacy-management\.cjs$/.test(file)));

  const checks = [
    'retry after a lost IPC reply reuses the original request ID',
    'retry after a scope change returns the original completed receipt without resending',
    'upgrade clears completed Atlas receipt residue and keeps unresolved Atlas and chat receipts',
    'the React client accepts valid event rows and rejects malformed rows',
    'Electron main parses and the desktop release targets the React renderer',
  ];
  return {
    passed: checks.length,
    checks,
    retired: ['legacy L4 round retry and job-view switch checks'],
    coveredSeparately: [
      'tools/test_conversation_projection.cjs: pending approval across history',
      'tools/test_react_chat_layout_electron.cjs: live conversation switching and draft restoration',
      'tools/test_conversations_electron.cjs: delayed send acknowledgement and draft ownership',
    ],
  };
};

if (require.main === module) module.exports(path.resolve(__dirname, '..')).then(
  result => console.log(JSON.stringify(result, null, 2)),
  error => { console.error(error); process.exitCode = 1; },
);
