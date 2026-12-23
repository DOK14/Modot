const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const query = selector => 'document.querySelector(' + JSON.stringify(selector) + ')';
const draftPreserved = "document.querySelector('#agent-composer')?.value === '保留当前草稿'";

module.exports = async function({win, js, wait, request, passed, out, first, calls}) {
  const count = calls();
  const chat = '[data-surface="agent"]';
  const threadRoute = '/api/v2/conversations/threads/' + encodeURIComponent(first.id);
  const get = route => js('window.workbench.request(' + JSON.stringify({path:route}) + ')');

  async function press(selector) {
    const button = query(selector);
    await wait(button + '?.checkVisibility() && !' + button + '.disabled && !' + button + ".closest('[inert]')");
    await js('(() => { const e = ' + button + '; e.focus(); e.click(); })()');
  }
  async function field(selector, value) {
    await js('(() => { const e = ' + query(selector) + '; const select = e instanceof HTMLSelectElement; ' +
      'const proto = select ? HTMLSelectElement.prototype : HTMLInputElement.prototype; ' +
      'Object.getOwnPropertyDescriptor(proto, "value").set.call(e, ' + JSON.stringify(value) + '); ' +
      'e.dispatchEvent(new Event(select ? "change" : "input", {bubbles:true})); })()');
  }
  async function shot(name) {
    await js('Promise.all(document.getAnimations().filter(a => a.effect.getTiming().iterations !== Infinity).map(a => a.finished.catch(() => {})))');
    win.webContents.invalidate();
    try { await win.webContents.capturePage(); } catch {}
    await js('new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))');
    fs.writeFileSync(path.join(out, name), (await win.webContents.capturePage()).toPNG());
  }
  async function surface(name) {
    await press('.surface-navigation [data-builtin-app="' + name + '"]');
    const panel = query('[data-surface="' + name + '"]');
    await wait(panel + '?.checkVisibility() && !' + panel + '.inert');
  }
  async function settingsTab(id) {
    if (!await js("!!document.querySelector('.settings-dialog')")) await press('.application-settings-trigger');
    await press('#tab-' + id);
    await wait(query('#tab-' + id) + "?.getAttribute('aria-current') === 'page' && " +
      query('#settings-' + id) + '?.checkVisibility()');
  }
  async function closeSettings() {
    await press('.settings-dialog > header button');
    await wait(query(chat) + '?.checkVisibility() && !' + query(chat) + '.inert');
  }

  for (const selector of ['#feed','#feedcap','#splitter','#cresize','#ctxbtn','#go','.history-rail']) {
    await wait(query(chat + ' ' + selector) + '?.checkVisibility()');
  }
  assert.equal(await js("!!document.querySelector('#proj,.legacy-composer #mode,.legacy-composer #inject,#openstate,.sidebar-options')"), false);
  assert.equal(await js("Array.from(document.querySelectorAll('.agent-dialogue :is(.workflow-options,.execution-control,.project-scope,.attachment-pane,.artifact-pane,.integration-pane,.correction-queue)')).filter(e=>e.checkVisibility()).length"), 0);
  assert.equal(await js("document.querySelector('#feed').querySelectorAll('input,select,textarea,fieldset').length"), 0);
  assert.equal(await js("document.querySelectorAll('dialog[open],.code-review-drawer').length"), 0);
  assert.ok(await js("document.querySelector('#ctxbtn').closest('.composer-toolbar') && document.querySelector('#ctxbtn').getBoundingClientRect().top >= document.querySelector('#agent-composer').getBoundingClientRect().bottom - 1"));
  assert.equal(await js("document.querySelector('.panel-switcher').textContent.trim()"), '');
  assert.equal(await js("document.querySelectorAll('.panel-switcher > button[aria-label] svg').length"), 4);
  await shot('simplified-conversation.png');

  await surface('memory');
  await wait("document.querySelector('.memory-tree-page')?.checkVisibility()");
  assert.equal(await js("!!document.querySelector('.memory-original-page,.memory-preferences')"), false);
  await shot('simplified-memory.png');
  await surface('agent');
  await settingsTab('models');
  for (const placeholder of ['API 地址','模型名称']) {
    const advancedField = query('#settings-models input[placeholder="' + placeholder + '"]');
    assert.ok(await js('!!' + advancedField), placeholder + ' remains available in advanced options');
    assert.equal(await js(advancedField + '.checkVisibility()'), false);
  }
  await shot('simplified-model-settings.png');
  await settingsTab('appearance');
  assert.equal(await js("document.querySelector('#settings-appearance input[aria-label=字号]').type"), 'range');
  await shot('simplified-appearance.png');
  await closeSettings();
  assert.equal(calls(), count);
  passed.push('Context stays below the input; panel actions are icon-only; dedicated memory and settings open without a model request, and advanced connection fields are hidden initially.');

  await settingsTab('resources');
  await press('#settings-resources [data-workflow-target="materials"]');
  await wait("document.querySelector('#settings-resources .workflow-options[data-workflow-pane=materials]')?.checkVisibility()");
  await press('#settings-resources [data-workflow-target="task"]');
  await wait("document.querySelector('#settings-resources .workflow-options[data-workflow-pane=task]')?.checkVisibility()");
  assert.equal(await js("!!document.querySelector('.agent-dialogue .workflow-options')"), false);
  await shot('restored-independent-tools.png');
  await closeSettings();
  passed.push('Materials and task forms are reachable in Settings and stay outside the message timeline.');

  const sidebarSize = 'Math.round(' + query('.shell > .agent-sidebar') + '.getBoundingClientRect().width)';
  const composerSize = 'Math.round(' + query('#agent-composer') + '.getBoundingClientRect().height)';
  const original = [await js(sidebarSize), await js(composerSize)];
  assert.ok(original.every(value => value > 0));
  for (const [selector, key] of [['#splitter', 'ArrowRight'], ['#cresize', 'ArrowUp']]) {
    await js(query(selector) + '.dispatchEvent(new KeyboardEvent("keydown",{key:' + JSON.stringify(key) + ',bubbles:true}))');
  }
  await wait(sidebarSize + ' >= ' + (original[0] + 5) + ' && ' + composerSize + ' >= ' + (original[1] + 5));
  const resized = [await js(sidebarSize), await js(composerSize)];
  const ready = new Promise(resolve => win.webContents.once('did-finish-load', resolve));
  win.webContents.reload();
  await ready;
  await wait(draftPreserved);
  await wait(sidebarSize + ' === ' + resized[0] + ' && ' + composerSize + ' === ' + resized[1]);
  for (const selector of ['#splitter', '#cresize']) {
    await js(query(selector) + '.dispatchEvent(new MouseEvent("dblclick",{bubbles:true}))');
  }
  await wait(sidebarSize + ' === ' + original[0] + ' && ' + composerSize + ' === ' + original[1]);
  passed.push('Both layout separators change the real dimensions, preserve them with the draft on reload, and reset on double-click.');

  await settingsTab('conversation');
  const displayOriginal = await js("['#dp-think','#dp-output'].map(selector=>document.querySelector(selector).value)");
  await field('select#dp-think', 'expand');
  await field('select#dp-output', 'block');
  await closeSettings();
  await wait("document.querySelector('.conversation-reading.think-expand.output-block')?.checkVisibility()");
  await settingsTab('conversation');
  await field('select#dp-think', displayOriginal[0]);
  await field('select#dp-output', displayOriginal[1]);
  await closeSettings();
  await wait(query('.conversation-reading.think-' + displayOriginal[0] + '.output-' + displayOriginal[1]) + '?.checkVisibility()');

  const models = '/api/models';
  const startModels = await get(models);
  assert.equal(startModels.status, 200);
  const modelWrite = async body => {
    const current = await get(models);
    assert.equal(current.status, 200);
    const result = await request(models, {...body, expectedRevision:current.body.revision});
    assert.equal(result.status, 200);
    assert.equal(result.body.ok, true);
    return result.body;
  };
  const fixtureModel = {act:'save', base_url:process.env.HARNESS_BASE_URL, model:'fixture', api_key:'local-fixture'};
  const modelA = await modelWrite({...fixtureModel, name:'Restore model A'});
  const modelB = await modelWrite({...fixtureModel, name:'Restore model B'});
  await press('#mset');
  await press('.composer-model-settings');
  await wait("document.querySelector('#settings-models')?.checkVisibility()");
  await closeSettings();
  await press('#mset');
  assert.equal(await js("!!document.querySelector('.composer-model-popover #mreview,.composer-model-popover #mplan,.composer-model-popover #mswap,.composer-model-popover #crewsel')"), false);
  await press('.composer-model-options [data-profile-id="' + modelA.id + '"]');
  await wait("window.workbench.request({path:'/api/models'}).then(r=>r.status===200 && r.body.main===" + JSON.stringify(modelA.id) + ")");
  await wait("!document.querySelector('.composer-model-popover')");
  assert.equal(await js("document.activeElement.id"), 'mset');
  // The older model role API is still available to clients; the composer only selects the main model.
  await modelWrite({act:'select', role:'review', id:modelB.id});
  await modelWrite({act:'swap'});
  const swapped = await get(models);
  assert.equal(swapped.body.main, modelB.id);
  assert.equal(swapped.body.review, modelA.id);
  assert.ok(swapped.body.profiles.every(profile => !('api_key' in profile)));
  for (const role of ['main','review','plan']) await modelWrite({act:'select', role, id:startModels.body[role] || ''});
  await modelWrite({act:'del', id:modelA.id});
  await modelWrite({act:'del', id:modelB.id});
  assert.equal(calls(), count);
  passed.push('The composer selects the default model with the saved revision; the compatible model API retains role swapping and keeps keys out of responses.');

  await press('#ctxbtn');
  await press('.context-details-link');
  const context = 'dialog[open][aria-label="上下文详细记录"]';
  await wait(query(context + ' [aria-label="本轮上下文检查"]') + '?.checkVisibility()');
  assert.equal(await js("!!document.querySelector('#feed [aria-label=\"本轮上下文检查\"]')"), false);
  await press(context + ' > header button');
  await wait('!' + query(context));

  // The former pinned drawer was retired. The history rail opens the live progress dialog.
  const progressButton = '.history-rail button[aria-label="本轮角色进度"]';
  const progressDialog = 'dialog[open][aria-label="本轮角色进度"]';
  await press(progressButton);
  await wait(query(progressDialog + ' .stage-progress .stage-roles [data-role=executor]') + '?.checkVisibility()');
  await press(progressDialog + ' > header button');
  await wait('!' + query(progressDialog) + ' && document.activeElement === ' + query(progressButton));
  await wait(draftPreserved);
  passed.push('Display preferences reach the reading pane; context details and run progress open outside the timeline and return to the draft.');

  // Verify ordinary memory before importing attachments. Memory saved after an attachment still has a separate source-visibility gap.
  await acceptManagementPages({win, js, wait, request, passed, first, calls, field, shot, press, surface});

  const folders = result => result.body.resources.filter(item => item.kind !== 'attachment');
  const scopeBefore = await get(threadRoute + '/scope');
  assert.equal(scopeBefore.status, 200);
  for (const [type, selector] of [['paste','#agent-composer'], ['drop','.cmain']]) {
    const name = 'restored-' + type + '.txt';
    const event = type === 'paste' ? 'ClipboardEvent("paste",{bubbles:true,clipboardData:d})'
      : 'DragEvent("drop",{bubbles:true,dataTransfer:d})';
    await js('(() => { const d = new DataTransfer(); d.items.add(new File(["RESTORED_ATTACHMENT_TEXT"], ' +
      JSON.stringify(name) + ', {type:"text/plain"})); ' + query(selector) + '.dispatchEvent(new ' + event + '); })()');
    await wait('window.workbench.request(' + JSON.stringify({path:threadRoute + '/attachments'}) +
      ').then(r => r.status === 200 && r.body.attachments.some(a => a.name === ' + JSON.stringify(name) + ' && a.permission === "read"))');
    assert.equal(await js("document.querySelectorAll('dialog[open]').length"), 0);
    await wait(draftPreserved);
  }
  const scopeAfter = await get(threadRoute + '/scope');
  assert.equal(scopeAfter.status, 200);
  assert.deepEqual(folders(scopeAfter), folders(scopeBefore));
  assert.equal(calls(), count);
  passed.push('Pasted and dropped files are readable in the selected conversation; its draft, directory grants, and model call count are unchanged.');

  await shot('restored-with-attachments.png');
};

async function acceptManagementPages({win, js, wait, request, passed, first, calls, field, shot, press, surface}) {
  const count = calls();
  const mainURL = win.webContents.getURL();

  const skillSearch = 'input[aria-label="搜索技能"]';
  const search = 'RESTORED_SKILL_SEARCH';
  await surface('extensions');
  await press('[data-catalog-key="nav-skills"]');
  await wait(query(skillSearch) + '?.checkVisibility()');
  const skills = await js("window.workbench.request({path:'/api/v2/skills'})");
  assert.equal(skills.status, 200);
  assert.ok(Array.isArray(skills.body.skills));
  await field(skillSearch, search);
  await wait(query(skillSearch) + '?.value === ' + JSON.stringify(search));
  await shot('restored-react-skills.png');

  await surface('agent');
  await wait("document.querySelector('#agent-composer')?.value === '保留当前草稿'");
  await surface('extensions');
  await wait(query('[data-catalog-key="nav-skills"]') + "?.getAttribute('aria-current') === 'page' && " +
    query(skillSearch) + '?.value === ' + JSON.stringify(search));

  const memory = '/api/v2/conversations/threads/' + encodeURIComponent(first.id) + '/memory';
  const current = await js('window.workbench.request(' + JSON.stringify({path:memory}) + ')');
  assert.equal(current.status, 200);
  const memoryTitle = '恢复验收会话记忆';
  const memoryBody = 'RESTORED_MEMORY_BODY';
  const record = await request(memory, {scope:'session', expectedRevision:current.body.scopeRevisions.session,
    title:memoryTitle, body:memoryBody});
  assert.equal(record.status, 200);
  assert.ok(record.body.id);

  await surface('memory');
  const memorySession = 'select[aria-label="记忆会话"]';
  await wait(query(memorySession) + '?.checkVisibility() && Array.from(' + query(memorySession) +
    '.options).some(option => option.value === ' + JSON.stringify(first.id) + ')');
  await field(memorySession, first.id);
  await press('#memory-tab-session');
  const memoryNode = query('[data-memory-id="' + record.body.id + '"]');
  await wait(memoryNode + '?.checkVisibility() && ' + memoryNode + '.textContent.includes(' + JSON.stringify(memoryTitle) + ')');
  const stored = await js('window.workbench.request(' + JSON.stringify({path:memory}) + ')');
  assert.equal(stored.status, 200);
  assert.equal(stored.body.nodes.find(node => node.id === record.body.id)?.body, memoryBody);
  await shot('memory-content-ready.png');

  await surface('agent');
  await wait("document.querySelector('#agent-composer')?.value === '保留当前草稿'");
  assert.equal(await js('typeof require'), 'undefined');
  assert.equal(await js('typeof window.workbench?.request'), 'function');
  assert.equal(new URL(mainURL).searchParams.has('token'), false);
  assert.equal(win.webContents.getURL(), mainURL);
  assert.equal(calls(), count);
  passed.push('React Skills and Memory open in the same restricted renderer; Skills retains its search, the saved memory is rendered, and returning to chat preserves its draft without a model call.');
}
