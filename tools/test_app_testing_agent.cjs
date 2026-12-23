// Hidden production Electron, real VSIX, application card, L0 run, human grant, and native Testing API.
// Default uses a local deterministic model. --live uses the selected model. --interrupt revokes a running test.
const { app, BrowserWindow } = require('electron');
const fs = require('node:fs'),
  path = require('node:path'),
  os = require('node:os'),
  http = require('node:http');
const { execFileSync } = require('node:child_process');
const { randomUUID, randomInt, createHash } = require('node:crypto');
const assert = require('node:assert/strict');
const archive = path.resolve(process.argv[2]),
  live = process.argv.includes('--live'),
  interrupt = process.argv.includes('--interrupt');
const sampleOption = process.argv.indexOf('--sample');
const sample = sampleOption < 0
  ? path.join(__dirname, 'fixtures/application-testing/jest-runner')
  : path.resolve(process.argv[sampleOption + 1]);
// The sample describes the publisher's project, independently of the application slot being tested.
const recipe = JSON.parse(fs.readFileSync(path.join(sample, 'case.json'), 'utf8'));
const assertionLine = recipe.imports.length + 1;
const expected = randomInt(20, 99),
  actual = 5;
const out = fs.mkdtempSync(path.join(os.tmpdir(), 'modot-agent-app-test-'));
const privateTemp = path.join(out, 'temp');
fs.mkdirSync(privateTemp);
const hostPids = new Set();
function observeHosts() {
  const jobs = fs.readdirSync(privateTemp).filter((n) => n.startsWith('modot-app-test-'));
  for (const dir of jobs) {
    try {
      const r = JSON.parse(fs.readFileSync(path.join(privateTemp, dir, 'request.json'), 'utf8'));
      hostPids.add(r.hostPid);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  return jobs;
}
const root = path.resolve(__dirname, '..'),
  projectDir = path.join(out, 'example');
const relative = 'test/checkout.test.mjs',
  source = path.join(projectDir, relative);
const startedMarker = path.join(path.dirname(source), 'started.marker');
const name = 'keeps the checkout total',
  childId = recipe.extensionId;
const hash = (file) => createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const delay = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (fn, label, ms = 35000) => {
  const end = Date.now() + ms;
  do {
    const value = await fn();
    if (value) return value;
    await delay(100);
  } while (Date.now() < end);
  throw Error('Timed out: ' + label);
};
const localEnv = {
  TMP: privateTemp,
  TEMP: privateTemp,
  TMPDIR: privateTemp,
  HARNESS_DATA: path.join(out, 'data'),
  HARNESS_USER_DATA: path.join(out, 'electron'),
  HARNESS_START_HIDDEN: '1',
  HARNESS_CREDS: path.join(out, 'credentials'),
  HARNESS_HOOKS: path.join(out, 'hooks'),
  HARNESS_SKILLS: path.join(out, 'skills'),
  HARNESS_HABITS: path.join(out, 'habits'),
  HARNESS_HABITS_INDEX: path.join(out, 'habits-index'),
  HARNESS_REASONING: 'none',
  HARNESS_CTX: '131072',
  HARNESS_TIMEOUT: '90',
};
Object.assign(process.env, localEnv);
app.setPath('userData', localEnv.HARNESS_USER_DATA);
let web,
  stage = 0,
  round = 0,
  projectResource,
  installed,
  serverName,
  specs,
  runId,
  disableFromCard,
  interruptedPid;
let fault,
  approvalCount = 0,
  afterDisable = false,
  toolNamesAfterDisable,
  checkedResult,
  modelCalls = 0;
const inbound = (e) => e?.content;
function send(res, chunk, finish) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  res.end(
    'data: ' +
      JSON.stringify({ choices: [{ index: 0, delta: chunk, finish_reason: finish }] }) +
      '\n\ndata: [DONE]\n\n',
  );
}
function makeCall(res, body, name, args) {
  assert.ok(
    body.tools.some((t) => t.function.name === name),
    name + ' missing from L0 tool schema',
  );
  send(
    res,
    {
      tool_calls: [
        {
          index: 0,
          id: 'call_' + randomUUID().replaceAll('-', ''),
          type: 'function',
          function: { name, arguments: JSON.stringify(args) },
        },
      ],
    },
    'tool_calls',
  );
}
function verifyResult(payload) {
  assert.equal(payload.extensionId, childId);
  assert.equal(payload.parentId, 'code-workroom');
  assert.equal(payload.testFile, relative);
  assert.equal(payload.state, 'completed', JSON.stringify(payload));
  assert.equal(payload.sha256, recipe.sha256);
  assert.deepEqual(payload.result.totals, { Failed: 1, Passed: 1 });
  const failure = payload.result.cases.find((c) => c.name === name);
  assert.ok(failure, JSON.stringify(payload.result));
  assert.equal(failure.state, 'Failed');
  const message = failure.messages.find((m) => m.line === assertionLine);
  assert.ok(message, JSON.stringify(failure));
  assert.match(message.uri, /checkout\.test\.mjs$/);
  if (message.expected !== undefined || message.actual !== undefined) {
    assert.equal(message.expected, String(expected));
    assert.equal(message.actual, String(actual));
  } else {
    assert.ok(recipe.textComparison, 'The sample needs an assertion pattern for a text-only failure');
    const pattern = recipe.textComparison.replace('EXPECTED', String(expected)).replace('ACTUAL', String(actual));
    assert.match(message.message, new RegExp(pattern));
  }
  assert.equal(payload.result.cases.find((c) => c.name === 'empty basket stays zero').state, 'Passed');
  checkedResult = payload;
}
async function fixture(body, res) {
  modelCalls++;
  const call = (tool, args) => makeCall(res, body, tool, args);
  const msg = body.messages.filter((m) => m.role === 'tool').at(-1);
  let value;
  try {
    value = JSON.parse(inbound(msg));
  } catch {}
  if (round === 2) {
    if (stage++ === 0) return call('use_tool_group', { group: 'plugins' });
    toolNamesAfterDisable = body.tools.map((t) => t.function.name);
    assert.ok(!toolNamesAfterDisable.includes('call_plugin_tool'));
    return send(res, { content: '当前会话没有可调用的测试插件工具。' }, 'stop');
  }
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
    const plugin = value.plugins.find((p) => p.id === installed.packageId);
    assert.ok(plugin);
    serverName = plugin.servers[0].name;
    return call('inspect_plugin_tools', { plugin_id: plugin.id, server: serverName });
  }
  const use = (tool, arguments_) =>
    call('call_plugin_tool', {
      plugin_id: installed.packageId,
      server: serverName,
      tool,
      schema_hash: specs[tool],
      arguments: arguments_,
    });
  if (stage === 3) {
    stage++;
    specs = Object.fromEntries(value.tools.map((t) => [t.spec.name, t.schema_hash]));
    assert.ok(specs.run_tests && specs.read_test_run);
    return use('run_tests', { resource_id: projectResource.id, test_file: relative });
  }
  if (stage === 4) {
    stage++;
    const receipt = JSON.parse(value.result.content[0].text);
    runId = receipt.runId;
    assert.ok(runId);
    if (interrupt) {
      await until(() => fs.existsSync(startedMarker), 'the original extension started the slow test', 55000);
      interruptedPid = Number(fs.readFileSync(startedMarker, 'utf8'));
      assert.ok(Number.isInteger(interruptedPid) && interruptedPid > 0);
      process.kill(interruptedPid, 0);
      await disableFromCard();
      stage = 6;
    }
    return use('read_test_run', { run_id: runId });
  }
  if (stage === 5) {
    const receipt = JSON.parse(value.result.content[0].text);
    if (receipt.state === 'running') return use('read_test_run', { run_id: runId });
    assert.equal(receipt.runId, runId);
    verifyResult(receipt);
    stage++;
    await disableFromCard();
    return use('run_tests', { resource_id: projectResource.id, test_file: relative });
  }
  if (stage === 6) {
    stage++;
    assert.match(JSON.stringify(value), /plugin_denied|授权已变化|未在本轮启用/);
    afterDisable = true;
  }
  send(
    res,
    {
      content: interrupt
        ? '测试运行期间插件已停用，原来的结果工具已撤下。'
        : `${name} failed at line ${assertionLine}. Expected ${expected}, received ${actual}.`,
    },
    'stop',
  );
}
async function run() {
  assert.ok(!(live && interrupt), 'Run --live and --interrupt separately');
  assert.equal(hash(archive), recipe.sha256);
  const allocate = async (server) => {
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    return server.address().port;
  };
  const portOwner = http.createServer();
  process.env.HARNESS_PORT = String(await allocate(portOwner));
  await new Promise((r) => portOwner.close(r));
  if (!live) {
    web = http.createServer(async (req, res) => {
      try {
        if (req.method === 'GET' && req.url.endsWith('/models')) {
          res.setHeader('Content-Type', 'application/json');
          return res.end(JSON.stringify({ data: [{ id: 'local-tool-fixture' }] }));
        }
        if (req.method !== 'POST' || !req.url.endsWith('/chat/completions')) {
          res.writeHead(404);
          return res.end();
        }
        let text = '';
        for await (const part of req) text += part;
        await fixture(JSON.parse(text), res);
      } catch (error) {
        fault = error;
        send(res, { content: 'fixture stopped' }, 'stop');
      }
    });
    const port = await allocate(web);
    Object.assign(process.env, {
      HARNESS_MODELS: path.join(out, 'models.json'),
      HARNESS_BASE_URL: 'http://127.0.0.1:' + port + '/v1',
      HARNESS_API_KEY: 'local-fixture',
      HARNESS_MODEL: 'local-tool-fixture',
    });
  }
  fs.cpSync(path.join(sample, 'project'), projectDir, { recursive: true, verbatimSymlinks: true });
  fs.mkdirSync(path.dirname(source), { recursive: true });
  const comparison = (input, target) =>
    recipe.comparison.replace('ACTUAL', input).replace('EXPECTED', String(target));
  const assertion = interrupt
    ? `async () => {
  const {writeFileSync} = await import('node:fs');
  writeFileSync(new URL('./started.marker', import.meta.url), String(process.pid));
  await new Promise(resolve => setTimeout(resolve, 45000));
  writeFileSync(new URL('./finished.marker', import.meta.url), 'finished');
}`
    : `() => ${comparison('2 + 3', expected)}`;
  fs.writeFileSync(
    source,
    [
      ...recipe.imports,
      `test('${name}', ${assertion});`,
      `test('empty basket stays zero', () => ${comparison('0', 0)});`,
      '',
    ].join('\n'),
  );
  if (recipe.workspaceSettings) {
    for (const folder of ['.vscode', '.theia']) {
      fs.mkdirSync(path.join(projectDir, folder), { recursive: true });
      fs.writeFileSync(path.join(projectDir, folder, 'settings.json'), JSON.stringify(recipe.workspaceSettings));
    }
  }
  execFileSync(process.env.HARNESS_GIT || 'git', ['init', '-q', projectDir]);
  const initial = hash(source);
  require(path.join(root, 'desktop/main.js'));
  const win = await until(
    () => BrowserWindow.getAllWindows().find((w) => w.webContents.getURL().includes('renderer-v2')),
    'main window',
  );
  const wc = win.webContents,
    js = (source) => wc.executeJavaScript(source, true),
    q = JSON.stringify;
  const request = async (url, body) => {
    const reply = await js(
      'window.workbench.request(' +
        q({ path: url, body, method: body ? 'POST' : 'GET', requestId: body ? randomUUID() : undefined }) +
        ')',
    );
    assert.ok([200, 202].includes(reply.status), url + ' ' + JSON.stringify(reply.body));
    return reply.body;
  };
  const click = async (selector) => {
    await until(() => js('!!document.querySelector(' + q(selector) + ')'), selector);
    await js('document.querySelector(' + q(selector) + ').click()');
  };
  const button = async (label) => {
    const expr =
      'Array.from(document.querySelectorAll("[role=dialog] button")).find(b=>b.textContent.trim()===' +
      q(label) +
      '&&!b.disabled)';
    await until(() => js('!!(' + expr + ')'), label);
    await js('(' + expr + ').click()');
  };
  const card = '[aria-label="代码工作间应用"]',
    child = card + ' [data-child-id="' + childId + '"]';
  const listing = () => request('/api/v2/plugins/applications/code-workroom/children');
  await click('.surface-navigation [aria-label="插件管理"]');
  await click(card + ' [aria-label="添加工作间子插件"]');
  wc.debugger.attach('1.3');
  const { root: doc } = await wc.debugger.sendCommand('DOM.getDocument');
  const { nodeId } = await wc.debugger.sendCommand('DOM.querySelector', {
    nodeId: doc.nodeId,
    selector: 'input[aria-label="选择 VSIX 扩展包"]',
  });
  await wc.debugger.sendCommand('DOM.setFileInputFiles', { nodeId, files: [archive] });
  await button('安装测试子插件');
  installed = await until(async () => (await listing()).children[0], 'installed');
  assert.equal(installed.extensionId, childId);
  assert.equal(installed.enabled, false);
  assert.equal(installed.sha256, hash(archive));
  assert.equal((await listing()).slots['vscode.testing/1'].available, true);
  await button('启用 Agent 测试工具');
  await until(async () => (await listing()).children[0]?.canRun, 'enabled');
  assert.deepEqual(observeHosts(), [], 'installation and enable were metadata-only');
  await click('[aria-label="关闭子插件管理"]');
  disableFromCard = async () => {
    await click(child);
    await button('停用测试工具');
    await until(async () => !(await listing()).children[0]?.enabled, 'withdrawn');
    await click('[aria-label="关闭子插件管理"]');
  };
  const project = await request('/api/v2/projects', { name: 'Checkout test example' });
  projectResource = await request('/api/v2/projects/' + project.id + '/resources', {
    kind: 'code',
    path: projectDir,
  });
  await request('/api/v2/projects/' + project.id + '/resources/' + projectResource.id + '/permission', {
    permission: 'read',
    write: false,
    execute: true,
    confirm: true,
  });
  const perm = await request('/api/v2/permissions');
  await request('/api/v2/permissions', { mode: 'full', expectedRevision: perm.revision, confirm: true });
  const thread = await request('/api/v2/conversations/threads', {
    title: '工作间子插件测试',
    projectId: project.id,
  });
  const route = '/api/v2/conversations/threads/' + thread.id;
  await request(route + '/scope', { projectId: project.id, resourceIds: [projectResource.id] });
  const config = (await request(route + '/execution')).next;
  await request(route + '/execution', {
    expectedRevision: config.revision,
    crew: 'l0',
    charter: 'off',
    maxTurns: 25,
    modelCalls: 25,
    contextLimit: 131072,
  });
  const folder = path.join(out, 'data/runs', thread.id);
  async function turn(prompt) {
    const old = fs.existsSync(path.join(folder, 'session.json'))
      ? JSON.parse(fs.readFileSync(path.join(folder, 'session.json'))).run_id
      : null;
    await request(route + '/send', { text: prompt });
    return until(
      async () => {
        if (fault) throw fault;
        observeHosts();
        const permissions = await request('/api/v2/permissions');
        for (const row of permissions.requests.filter((r) => r.state === 'pending')) {
          const detail = await request('/api/v2/permissions/' + row.id),
            action = detail.action;
          assert.ok(
            action.kind === 'remote-plugin' &&
              action.pluginId === installed.packageId &&
              action.tool === 'run_tests' &&
              action.arguments.resource_id === projectResource.id &&
              action.arguments.test_file === relative &&
              action.destination.includes(projectDir),
            'Unexpected approval',
          );
          assert.deepEqual(observeHosts(), [], 'host started before human approval');
          await request('/api/v2/permissions/' + row.id, {
            decision: 'allow',
            fingerprint: detail.fingerprint,
          });
          approvalCount++;
        }
        const run = (await request(route + '/progress')).runtime || {};
        if (
          !run.active &&
          run.run_id &&
          run.run_id !== old &&
          ['completed', 'failed', 'interrupted'].includes(run.state)
        ) {
          const saved = JSON.parse(fs.readFileSync(path.join(folder, 'session.json'), 'utf8'));
          return saved.run_id === run.run_id ? saved : null;
        }
      },
      'L0 turn',
      live ? 240000 : 85000,
    );
  }
  round = 1;
  const answer = await turn(
    `用工作间的 ${childId} 子插件运行 ${relative}。请只使用该插件的工具，查清失败用例、断言的期望和实际值以及源码行号。请勿读写源码或直接运行命令。`,
  );
  if (live) {
    const facts = answer.msgs
      .filter((m) => m.role === 'tool')
      .flatMap((m) => {
        try {
          const v = JSON.parse(m.content);
          if (v.pluginId !== installed.packageId || v.server !== 'app-tools') return [];
          return (v.result?.content ?? []).map((c) => ({ tool: v.tool, payload: JSON.parse(c.text) }));
        } catch {
          return [];
        }
      });
    const start = facts.find((r) => r.tool === 'run_tests' && r.payload.runId);
    const read = facts.find((r) => r.tool === 'read_test_run' && r.payload.result?.cases);
    assert.ok(start && read, 'missing paired test start/result in model history');
    assert.equal(read.payload.runId, start.payload.runId);
    verifyResult(read.payload);
    const reportedLine = new RegExp(
      `(?:第\\s*\\**${assertionLine}\\**\\s*行|行号.{0,8}${assertionLine}\\b|:${assertionLine}\\b|line\\s*${assertionLine}\\b)`,
      'i',
    );
    assert.ok(
      answer.final.includes(name) &&
        new RegExp('\\b' + expected + '\\b').test(answer.final) &&
        new RegExp('\\b' + actual + '\\b').test(answer.final) &&
        reportedLine.test(answer.final),
      'missing assertion in agent answer',
    );
    await disableFromCard();
  }
  if (interrupt) {
    assert.ok(interruptedPid);
    await until(
      () => {
        try {
          process.kill(interruptedPid, 0);
        } catch (error) {
          if (error.code === 'ESRCH') return true;
          throw error;
        }
        return false;
      },
      'revocation stopped the extension’s test process',
      10000,
    );
    assert.equal(fs.existsSync(path.join(path.dirname(source), 'finished.marker')), false);
  } else {
    assert.ok(checkedResult);
  }
  assert.equal(approvalCount, 1);
  round = 2;
  stage = 0;
  const revoked = await turn(
    '刚刚已经停用该子插件。请核对当前轮实际可用的插件工具，说明该扩展的 run_tests 是否仍可调用。不要重新启用或安装，也不要用其他工具跑测试。',
  );
  if (!live) {
    assert.ok(afterDisable);
    assert.ok(toolNamesAfterDisable && !toolNamesAfterDisable.includes('call_plugin_tool'));
  } else {
    const receipts = revoked.msgs
      .filter((m) => m.role === 'tool')
      .flatMap((m) => {
        try {
          const v = JSON.parse(m.content);
          return v._harnessEvidence?.runId === revoked.run_id ? [v] : [];
        } catch {
          return [];
        }
      });
    const group = receipts.find((r) => r.group === 'plugins'),
      inventory = receipts.find((r) => r.scope === 'current_run_enabled');
    assert.ok(group || inventory, 'model did not check the current turn after disabling');
    if (group) {
      toolNamesAfterDisable = group.tools;
      assert.ok(!group.tools.includes('call_plugin_tool'));
    }
    if (inventory) assert.ok(!inventory.plugins.some((p) => p.id === installed.packageId));
    modelCalls = fs
      .readFileSync(path.join(folder, 'events.jsonl'), 'utf8')
      .trim()
      .split('\n')
      .map((line) => JSON.parse(line))
      .filter((e) => e.act === 'llm').length;
  }
  assert.equal(hostPids.size, 1, 'expected one on-demand host for both Agent turns');
  for (const pid of hostPids)
    assert.throws(
      () => process.kill(pid, 0),
      (e) => e.code === 'ESRCH',
      'host still running',
    );
  assert.equal((await listing()).children[0].canRun, false);
  assert.equal(hash(source), initial);
  assert.equal(win.isVisible(), false);
  fs.writeFileSync(
    path.join(out, 'verification.json'),
    JSON.stringify(
      {
        mode: live ? 'configured-model' : 'deterministic-model',
        extension: { id: childId, version: installed.version, sha256: installed.sha256 },
        model: answer.model,
        threadId: thread.id,
        approvalCount,
        modelCalls,
        staleCallRejected: live ? undefined : afterDisable,
        hostsStarted: hostPids.size,
        hostExited: true,
        toolsAfterDisable: toolNamesAfterDisable,
        assertion: checkedResult,
        revokedWhileExecuting: interrupt || undefined,
        answer: answer.final,
        afterDisable: revoked.final,
      },
      null,
      2,
    ),
  );
  console.log('VERIFIED ' + out);
  wc.debugger.detach();
}
run()
  .catch((error) => {
    console.error(error.stack);
    console.error(out);
    process.exitCode = 1;
  })
  .finally(() => {
    web?.close();
    app.quit();
  });
