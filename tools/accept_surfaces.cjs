const assert = require("node:assert/strict");
const cp = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({win, js, wait, click, request, passed, out, first, calls}) => {
  const before = calls();
  const query = selector => "document.querySelector(" + JSON.stringify(selector) + ")";
  const select = name => press('[data-builtin-app="' + name + '"]');
  const surface = name => query('[data-surface="' + name + '"]');
  const permissions = "/api/v2/conversations/threads/" + encodeURIComponent(first.id) + "/permissions";
  const get = route => js("window.workbench.request(" + JSON.stringify({path:route}) + ")");
  async function post(route, body) {
    const reply = await request(route, body);
    assert.equal(reply.status, 200, route + " " + JSON.stringify(reply.body));
    return reply.body;
  }
  async function press(selector) {
    const button = query(selector);
    await wait(button + "?.checkVisibility() && !" + button + ".disabled && !" + button + ".closest('[inert]')");
    await js(button + ".click()");
  }
  const waitSurface = name => wait(surface(name) + "?.checkVisibility() && !" + surface(name) + ".inert");
  async function fill(selector, type, text) {
    const target = query(selector);
    await wait(target + "?.checkVisibility() && !" + target + ".disabled");
    await js("(() => { const field = " + target + "; Object.getOwnPropertyDescriptor(" + type +
      ".prototype, 'value').set.call(field, " + JSON.stringify(text) +
      "); field.dispatchEvent(new Event('input', {bubbles:true})); })()");
  }
  async function shot(name) {
    const contents = win.webContents;
    let error;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        contents.invalidate();
        try { await contents.capturePage(); } catch {}
        await js("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))");
        fs.writeFileSync(path.join(out, name), (await contents.capturePage()).toPNG());
        return;
      } catch (failure) {
        error = failure;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
    }
    throw error;
  }
  async function settings(id) {
    await press(".application-settings-trigger");
    await press("#tab-" + id);
    await wait(query("#tab-" + id) + "?.getAttribute('aria-current') === 'page'");
  }
  const closeSettings = () => press(".focused-settings > header button");

  assert.deepEqual(await js("Array.from(document.querySelectorAll('.surface-navigation [data-builtin-app]'), b => b.dataset.builtinApp)"),
    ["agent", "workbench", "atlas", "schedules", "memory", "extensions"]);
  assert.equal(await js("Array.from(document.querySelectorAll('.application-titlebar button')).some(b => b.textContent === '权限')"), false);
  assert.equal(await js("document.querySelectorAll('.composer-toolbar button#cgatesel').length"), 1);
  assert.equal(await js("!!document.querySelector('select#cgatesel')"), false);
  assert.ok(await js("document.querySelector('#cgatesel').getBoundingClientRect().top >= document.querySelector('#agent-composer').getBoundingClientRect().bottom - 1"));
  await click("权限");
  await wait("document.querySelector('.composer-permissions-menu')?.checkVisibility()");
  assert.deepEqual(await js("Array.from(document.querySelectorAll('.composer-permissions-menu [data-mode]'), b => b.dataset.mode)"), ["ask", "auto", "full"]);
  await js("document.querySelector('.composer-permissions-menu').dispatchEvent(new KeyboardEvent('keydown', {key:'Escape',bubbles:true}))");
  await wait("!document.querySelector('.composer-permissions-menu') && document.activeElement.id === 'cgatesel'");
  const initialDefault = (await get("/api/v2/permissions")).body.mode;
  for (const mode of ["auto", "ask"]) {
    await click("权限");
    await press('.composer-permissions-menu [data-mode="' + mode + '"]');
    await wait("window.workbench.request({path:" + JSON.stringify(permissions) + "}).then(r => r.status === 200 && r.body.mode === " + JSON.stringify(mode) + ")");
  }
  assert.equal((await get("/api/v2/permissions")).body.mode, initialDefault);
  await wait("document.querySelector('#cgatesel').dataset.policy === 'ask' && !document.querySelector('#cgatesel').disabled && !document.querySelector('.composer-permissions-menu')");
  const geometry = await js("(() => { const title = document.querySelector('.application-titlebar').getBoundingClientRect(), surface = document.querySelector('[data-surface=agent]').getBoundingClientRect(), review = document.querySelector('.panel-switcher').getBoundingClientRect(), native = navigator.windowControlsOverlay?.getTitlebarAreaRect(); return {title:title.toJSON(), surface:surface.toJSON(), review:review.toJSON(), native:native?.toJSON()}; })()");
  assert.equal(geometry.title.y, 0);
  assert.ok(geometry.title.height >= 34);
  assert.ok(geometry.surface.y >= geometry.title.bottom - 1);
  assert.ok(geometry.review.y >= geometry.title.bottom - 1);
  assert.ok(geometry.native?.height > 0);
  fs.writeFileSync(path.join(out, "outer-frame-geometry.json"), JSON.stringify(geometry, null, 2));
  await shot("outer-frame-conversation.png");
  for (const id of ["models", "conversation", "appearance", "permissions"]) {
    await settings(id);
    await closeSettings();
  }
  assert.equal(await js("window.workbench.chromeTheme('invalid').then(() => false, () => true)"), true);
  passed.push("Five built-in surfaces and native caption; three permission choices and Escape focus return; ask/auto save to the current conversation without changing the application default.");

  const fixture = [
    "import json",
    "from loop import permissions as P",
    "from loop.tools import set_call,reset_call",
    "token=set_call(dict(runId='f'*32,sessionId=" + JSON.stringify(first.id) + ",actionId='e'*32,tool='owned-ui-fixture'))",
    "request_id=P.authorize(dict(kind='owned-ui-approval',arguments=dict(fixture='EXACT_OWNED_ACTION')))",
    "reset_call(token)",
    "print(json.dumps(dict(id=request_id, consumed=P.approved_by_user(request_id))),flush=True)",
  ].join("\n");
  const approval = cp.spawn(process.env.HARNESS_PYTHON, ["-c", fixture], {
    cwd:path.resolve(__dirname, ".."), env:{...process.env,PYTHONUTF8:"1"}, windowsHide:true,
    stdio:["ignore","pipe","pipe"],
  });
  let approvalText = "", approvalError = "", approvalCode;
  approval.stdout.on("data", data => { approvalText += data; });
  approval.stderr.on("data", data => { approvalError += data; });
  approval.on("exit", code => { approvalCode = code; });
  try {
    await wait("document.querySelector('#cgatesel [aria-label=\"1项待批准\"]')?.checkVisibility()");
    assert.equal(approvalCode, undefined, approvalError);
    const pending = (await get(permissions)).body.requests.find(row => row.state === "pending");
    assert.equal(pending.sessionId, first.id);
    await click("权限");
    await press('.composer-permissions-menu [role="menuitem"]');
    await wait("document.querySelector('#tab-permissions')?.getAttribute('aria-current') === 'page'");
    await wait("document.querySelector('#settings-permissions .permission-review pre')?.textContent.includes('EXACT_OWNED_ACTION')");
    const allow = "#settings-permissions .permission-review .composer-approval-actions button:first-child";
    assert.equal(await js(query(allow) + "?.textContent"), "批准这一次");
    await press(allow);
    await wait("document.querySelector('.permission-review').textContent.includes('已批准并使用')");
    assert.equal(await new Promise(resolve => approvalCode === undefined ? approval.once("exit", resolve) : resolve(approvalCode)), 0, approvalError);
    assert.deepEqual(JSON.parse(approvalText), {id:pending.id, consumed:true});
    assert.equal((await get(permissions)).body.requests.find(row => row.id === pending.id)?.state, "consumed");
    await shot("permission-exact-approval.png");
    await closeSettings();

    await js("window.__savedConfirm = window.confirm; window.__surfaceConfirmCalls = 0; window.confirm = () => { window.__surfaceConfirmCalls++; return false; }; void 0");
    try {
      await click("权限");
      await press('.composer-permissions-menu [data-mode="full"]');
      assert.equal(await js("window.__surfaceConfirmCalls"), 1);
      assert.equal((await get(permissions)).body.mode, "ask");
    } finally {
      await js("window.confirm = window.__savedConfirm; delete window.__savedConfirm; delete window.__surfaceConfirmCalls");
    }
    passed.push("A real pending action shows its exact arguments and waits for a human decision; its matching receipt confirms one-time consumption, and cancelling Full Access keeps Ask.");
  } finally {
    if (approvalCode === undefined) approval.kill();
  }

  const memory = "/api/v2/conversations/threads/" + encodeURIComponent(first.id) + "/memory";
  const memoryState = await get(memory);
  assert.equal(memoryState.status, 200);
  const savedBody = "CURRENT_SAVED_MEMORY_PAGE_CONTENT";
  const draftBody = "UNSAVED_MEMORY_PAGE_DRAFT";
  const fact = await post(memory, {scope:"session", expectedRevision:memoryState.body.scopeRevisions.session,
    title:"验收会话记忆", body:savedBody});
  assert.ok(fact.id);

  const pluginPath = path.join(out, "surface-skill-fixture");
  const skillId = "owned-surface-skill";
  fs.mkdirSync(path.join(pluginPath, ".codex-plugin"), {recursive:true});
  fs.mkdirSync(path.join(pluginPath, "skills", skillId), {recursive:true});
  fs.writeFileSync(path.join(pluginPath, ".codex-plugin", "plugin.json"),
    JSON.stringify({name:"surface-fixture", version:"1.0.0"}));
  fs.writeFileSync(path.join(pluginPath, "skills", skillId, "SKILL.md"),
    "---\nname: " + skillId + "\ndescription: A local surface acceptance fixture.\n---\nOwned Skill content.\n");
  const preview = await post("/api/v2/plugins/preview", {path:pluginPath});
  assert.equal(preview.skills.length, 1);
  const plugin = await post("/api/v2/plugins/install", {path:pluginPath, fingerprint:preview.fingerprint});
  await post("/api/v2/plugins/" + plugin.id, {expectedRevision:plugin.revision, skillsEnabled:true, confirm:true});

  await select("memory");
  await waitSurface("memory");
  const memoryNode = '[data-memory-id="' + fact.id + '"]';
  await press("#memory-tab-session");
  await wait(query(memoryNode) + "?.textContent.includes(" + JSON.stringify(savedBody) + ")");
  assert.equal(await js("document.querySelectorAll('dialog[open], [aria-modal=true]').length"), 0);
  assert.ok(await js("document.querySelector('.memory-tree-page').getBoundingClientRect().height > 350"));
  await press(memoryNode);
  const maintenance = ".memory-node-detail .memory-detail-sections > details:nth-of-type(4) > summary";
  const editor = '.memory-node-detail textarea[aria-label="记忆正文"]';
  await press(maintenance);
  await fill(editor, "HTMLTextAreaElement", draftBody);
  await shot("dedicated-memory-page.png");

  const skillNav = '[data-catalog-key="nav-skills"]';
  const skillSearch = 'input[aria-label="搜索技能"]';
  const skillRow = "Array.from(document.querySelectorAll('.catalog-row')).find(row => row.querySelector('strong')?.textContent === " + JSON.stringify(skillId) + ")";
  await select("extensions");
  await waitSurface("extensions");
  await press(skillNav);
  await wait(skillRow + "?.checkVisibility()");
  await fill(skillSearch, "HTMLInputElement", skillId);
  assert.equal(await js(surface("memory") + ".checkVisibility()"), false);
  await shot("dedicated-skills-page.png");
  await select("agent");
  await waitSurface("agent");
  await wait("document.querySelector('#agent-composer')?.value === '保留当前草稿'");
  await select("memory");
  await waitSurface("memory");
  await wait(query(editor) + "?.checkVisibility() && " + query(editor) + ".value === " + JSON.stringify(draftBody));
  await settings("models");
  assert.equal(await js(surface("memory") + ".inert"), true);
  await closeSettings();
  await waitSurface("memory");
  await wait(query(editor) + "?.checkVisibility() && " + query(editor) + ".value === " + JSON.stringify(draftBody));
  const stored = await get(memory);
  assert.equal(stored.body.nodes.find(node => node.id === fact.id)?.body, savedBody);
  passed.push("React Memory and Skills open in their own surfaces; the selected memory node and its unsaved body survive navigation and Settings without saving over the stored version or losing the conversation draft.");

  const size = win.getSize();
  try {
    for (const zoom of [1.25, 1]) {
      win.webContents.setZoomFactor(zoom);
      win.setSize(1100, 760);
      await wait("(() => { const page = document.querySelector('.memory-tree-page').getBoundingClientRect(), frame = document.querySelector('[data-surface=memory]').getBoundingClientRect(), title = document.querySelector('.application-titlebar').getBoundingClientRect(); return page.height > 350 && page.width > 0 && page.left >= frame.left - 1 && page.right <= frame.right + 1 && page.top >= title.bottom - 1 && page.bottom <= frame.bottom + 1; })()");
    }
  } finally {
    win.webContents.setZoomFactor(1);
    win.setSize(...size);
  }
  await select("extensions");
  await waitSurface("extensions");
  await wait(query(skillNav) + "?.getAttribute('aria-current') === 'page' && " + query(skillSearch) + "?.value === " + JSON.stringify(skillId));
  await wait(skillRow + "?.checkVisibility()");
  await press('[data-catalog-key="nav-packages"]');
  await wait(query('[data-catalog-key="nav-packages"]') + "?.getAttribute('aria-current') === 'page'");
  await shot("dedicated-plugins-page.png");
  assert.equal(require("electron").webContents.getAllWebContents().some(contents =>
    !contents.isDestroyed() && new URLSearchParams(contents.getURL().split("?")[1]).get("management") === "1"), false);
  await select("agent");
  await waitSurface("agent");
  await wait("document.querySelector('#agent-composer')?.value === '保留当前草稿'");
  assert.equal(calls(), before);
  assert.equal(win.isVisible(), false);
  passed.push("The React memory page remains within the resized window at 100 and 125 percent zoom; Skills retains its search, Plugins is reachable, and no legacy management view, model call, or visible window was used.");
};
