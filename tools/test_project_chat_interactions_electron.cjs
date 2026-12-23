// Offscreen acceptance for the real sidebar and new-chat home. Uses a fresh local profile.
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const http = require("node:http");
const assert = require("node:assert/strict");
const root = process.env.MODOT_SCOPE_REPO || path.resolve(__dirname, "..");

if (process.versions.electron && process.type === "browser") {
  guardWindow(root, process.env.MODOT_GUARD_LOG);
  require(path.join(root, "desktop/main.js"));
} else {
  run().catch(error => { console.error(error.stack); process.exitCode = 1; });
}

async function run() {
  const { Driver, wait } = require(path.join(root, "tools/electron_cdp.cjs"));
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "project-chat-"));
  const report = {passed: false, observations: [], case: process.env.MODOT_PROJECT_STAGE || "check"};
  const guardPath = path.join(out, "offscreen.json");
  const sendFixture = (res, body) => {
    const content = "Original project history retained.";
    if (!body.stream) {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({id: "project-fixture", model: "project-fixture",
        choices: [{index: 0, message: {role: "assistant", content}, finish_reason: "stop"}]}));
      return;
    }
    res.writeHead(200, {"Content-Type": "text/event-stream"});
    res.end("data: " + JSON.stringify({id: "project-fixture", choices: [
      {index: 0, delta: {content}, finish_reason: "stop"}
    ]}) + "\n\ndata: [DONE]\n\n");
  };
  let activeResponse;
  let providerError;
  const provider = http.createServer(async (req, res) => {
    try {
      if (req.method === "GET") {
        res.end(JSON.stringify({data: [{id: "project-fixture"}]}));
        return;
      }
      let payload = "";
      for await (const chunk of req) payload += chunk;
      const body = JSON.parse(payload);
      if (body.messages.some(msg => String(msg.content).includes("HOLD_PROJECT_TEST"))) {
        activeResponse = () => sendFixture(res, body);
      } else {
        sendFixture(res, body);
      }
    } catch (error) {
      providerError = error;
      res.end();
    }
  });
  await new Promise(resolve => provider.listen(0, "127.0.0.1", resolve));
  const exe = process.env.HARNESS_ELECTRON || require(path.join(root, "desktop/node_modules/electron"));
  const driver = new Driver({exe, out, entry: __filename, env: {
    HARNESS_BASE_URL: "http://127.0.0.1:" + provider.address().port + "/v1",
    HARNESS_API_KEY: "local-fixture", HARNESS_MODEL: "project-fixture",
    HARNESS_DATA: path.join(out, "data"), HARNESS_UI: "v2",
    HARNESS_PYTHON: process.env.HARNESS_PYTHON, HARNESS_GIT: process.env.HARNESS_GIT,
    PYTHONPATH: process.env.PYTHONPATH, HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT,
    HARNESS_WORKBENCH_DEPENDENCIES: process.env.HARNESS_WORKBENCH_DEPENDENCIES,
    PYTHONUTF8: "1", PYTHONDONTWRITEBYTECODE: "1", MODOT_GUARD_LOG: guardPath,
  }});
  const q = JSON.stringify;
  const by = selector => "document.querySelector(" + q(selector) + ")";
  async function api(route, body, expected = 200) {
    const result = await driver.request(route, body);
    assert.equal(result.status, expected, route + ": " + q(result.body).slice(0, 400));
    return result.body;
  }
  const js = expression => driver.evaluate(expression);
  async function click(selector) {
    await wait(() => js("(()=>{const e=" + by(selector) +
      ";if(!e?.getClientRects().length||e.disabled)return false;e.focus();e.click();return true})()"), 10000);
  }
  async function setInput(selector, value) {
    await js("(()=>{const e=" + by(selector) +
      ";Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value').set.call(e," + q(value) +
      ");e.dispatchEvent(new Event(e.tagName==='SELECT'?'change':'input',{bubbles:true}));})()");
  }
  async function lang(value) {
    await click(".application-settings-trigger");
    await click("#tab-general");
    await setInput("#display-language", value);
    await wait(() => js("window.workbench.displayLanguage().then(s=>s.preference===" + q(value) +
      " && s.locale===document.documentElement.lang && !document.querySelector('#display-language').disabled)"), 10000);
    await click(".settings-dialog header button");
    await wait(() => js("!document.querySelector('.settings-dialog')"), 10000);
  }
  async function pressEscape() {
    for (const type of ["keyDown", "keyUp"]) {
      await driver.page.call("Input.dispatchKeyEvent", {type, key: "Escape", code: "Escape",
        windowsVirtualKeyCode: 27, nativeVirtualKeyCode: 27});
    }
  }
  async function clickBlank() {
    const pos = await js("(()=>{const rect=document.querySelector('.new-conversation-welcome').getBoundingClientRect();" +
      "return {x:Math.round(rect.right-18),y:Math.round(rect.top+20)};})()");
    const surface = await js("document.elementFromPoint(" + pos.x + "," + pos.y +
      ")?.closest('.new-conversation-welcome')?.className");
    assert.equal(surface, "new-conversation-welcome", "Test pointer must land in the welcome area");
    for (const type of ["mousePressed", "mouseReleased"]) {
      await driver.page.call("Input.dispatchMouseEvent", {type, ...pos, button: "left", clickCount: 1});
    }
  }
  async function chooseButton(region, label) {
    await wait(() => js("(()=>{const host=" + by(region) + ";const b=Array.from(host?.querySelectorAll('button')??[])" +
      ".find(el=>el.textContent.trim()===" + q(label) + ");if(!b||b.disabled||!b.getClientRects().length)return false;" +
      "b.focus();b.click();return true})()"), 10000);
  }
  async function pointer(selector) {
    const pos = await js("(()=>{const el=" + by(selector) + ";el.scrollIntoView({block:'nearest'});" +
      "const r=el.getBoundingClientRect();return {x:Math.round(r.left+r.width/2),y:Math.round(r.top+r.height/2)};})()");
    assert.ok(await js(by(selector) + ".contains(document.elementFromPoint(" + pos.x + "," + pos.y + "))"),
      "Pointer must hit " + selector);
    for (const type of ["mousePressed", "mouseReleased"])
      await driver.page.call("Input.dispatchMouseEvent", {type, ...pos, button: "left", clickCount: 1});
  }
  async function key(name, code, number) {
    for (const type of ["keyDown", "keyUp"])
      await driver.page.call("Input.dispatchKeyEvent", {type, key:name, code,
        windowsVirtualKeyCode:number, nativeVirtualKeyCode:number});
  }
  const open = selector => js(by(selector) + "?.open");
  const has = selector => js("!!" + by(selector));
  async function record(name, passed, detail = {}) {
    report.observations.push({name, passed, ...detail});
    console.log(passed ? "PASS" : "REPRO", name, JSON.stringify(detail));
  }

  try {
    await driver.start();
    await lang("zh-CN");
    const folder = path.join(out, "existing-project");
    fs.mkdirSync(folder);
    fs.writeFileSync(path.join(folder, "keep.txt"), "Original project text.\n", "utf8");
    const project = await api("/api/v2/projects", {path:folder, confirm:true});
    const thread = await api("/api/v2/conversations/threads", {projectId:project.id, title:"Original project chat"});
    await js("location.reload()");
    await wait(() => has("[data-project-group]"), 10000);
    await click("#newchat");
    await wait(() => js("document.activeElement?.id==='new-conversation-title'"), 10000);
    const section = '[data-project-group="' + project.id + '"]';
    const menu = section + " .sidebar-project-menu";
    const child = '[data-conversation-id="' + thread.id + '"] .conversation-menu';
    await click(menu + " summary");
    assert.equal(await open(menu), true);
    const rows = await js("Array.from(" + by(menu) + ".querySelectorAll('button'), b=>b.textContent.trim())");
    await record("Project menu exposes Remove from Modot", rows.includes("从 Modot 移除项目"), {rows});
    await clickBlank();
    await record("Project menu closes on an outside pointer", !await open(menu));
    if (await open(menu)) await click(menu + " summary");
    await click(menu + " summary");
    await pressEscape();
    await record("Escape closes the project menu and leaves focus on the trigger",
      !await open(menu) && await js("document.activeElement===" + by(menu + " summary")));
    if (!await has(child)) await click(section + " .sidebar-project-toggle");
    await click(child + " summary");
    assert.equal(await open(child), true);
    await clickBlank();
    await record("Conversation row menu closes on an outside pointer", !await open(child));
    if (await open(child)) await click(child + " summary");
    await click(".sidebar-list-menu summary");
    assert.equal(await open(".sidebar-list-menu"), true);
    await clickBlank();
    await record("Sidebar list menu closes on an outside pointer", !await open(".sidebar-list-menu"));
    if (await open(".sidebar-list-menu")) await click(".sidebar-list-menu summary");
    // The radio group keeps its native arrow-key behavior. A confirmed choice closes the popover.
    await click(".sidebar-list-menu summary");
    await pointer('.sidebar-list-menu input[value="project"]');
    await record("Pointer selection closes the sidebar scope menu", !await open(".sidebar-list-menu"));
    if (await open(".sidebar-list-menu")) await click(".sidebar-list-menu summary");
    await click("#mset");
    const activeModel = '.composer-model-options button[aria-pressed="true"]:not(:disabled)';
    await wait(() => has(activeModel), 10000);
    const closedOnClick = await js("(async()=>{const button=" + by(activeModel) +
      ";button.focus();button.click();await Promise.resolve();" +
      "return !document.querySelector('.composer-model-popover') && document.activeElement?.id==='mset';})()");
    await record("Selecting the current model closes its menu in the click event and restores focus", closedOnClick);
    if (await has(".composer-model-popover")) await click("#mset");
    const scope = ".new-conversation-destination select";
    const actions = await js("Array.from(" + by(".new-conversation-destination") +
      ".querySelectorAll('option,button'), el => el.textContent.trim())");
    await record("New-chat location provides project creation", actions.some(label => /新建项目/.test(label)), {
      actions, selected:await js(by(scope) + ".value"),
    });

    if (report.case !== "before") {
      const sidebarFilters = ".sidebar-list-menu";
      await click(sidebarFilters + " summary");
      await js(by(sidebarFilters + ' input[value="project"]') + ".focus()");
      await key("ArrowDown", "ArrowDown", 40);
      assert.equal(await open(sidebarFilters), true);
      assert.equal(await js("document.activeElement.value"), "ordinary");
      await key("Enter", "Enter", 13);
      assert.equal(await open(sidebarFilters), false);
      assert.ok(await js("document.activeElement===" + by(sidebarFilters + " summary")));
      await click(sidebarFilters + " summary");
      await pointer(sidebarFilters + ' input[value="all"]');
      await record("Sidebar radio navigation waits for keyboard confirmation",
        !await open(sidebarFilters) && await has(section));

      await click(menu + " summary");
      await chooseButton(menu, "搜索会话");
      await wait(() => js("document.activeElement?.id==='sessq'"), 10000);
      assert.equal(await open(menu), false);
      await setInput("#sessq", "Original project chat");
      await pressEscape();
      await wait(() => js("!document.querySelector('#sessq')&&document.activeElement===" + by(menu + " summary")), 10000);
      await record("Project search works inside the menu and returns focus to its opener", true);

      if (!await has(child)) await click(section + " .sidebar-project-toggle");
      await click(child + " summary");
      await chooseButton(child, "重命名");
      await wait(() => js("document.activeElement?.matches('.conversation-rename input')"), 10000);
      assert.equal(await open(child), false);
      await pressEscape();
      await wait(() => js("!document.querySelector('.conversation-rename')&&document.activeElement===" + by(child + " summary")), 10000);
      await record("Choosing Rename opens the editor and Escape returns to the row menu", true);

      const newProjectButton = ".new-conversation-project";
      const draftText = "KEEP_THIS_NEW_CHAT_DRAFT_WITH_中文";
      const olderDraft = "PRESERVE_PREVIOUS_CHAT_DRAFT";
      const originalRow = '[data-conversation-id="' + thread.id + '"] > button';
      const selectedChat = () => js("JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'))");
      const locationSelect = ".new-conversation-destination select:first-of-type";
      const worktreeSelect = '.new-conversation-destination select[aria-label="工作位置"]';
      const projectDialog = ".new-project-dialog:not(.remove-project-dialog)";
      const removeDialog = ".remove-project-dialog";
      const projectList = "/api/v2/projects";
      const workRoot = path.join(out, "owned-work-folders");
      fs.mkdirSync(workRoot);
      await api("/api/v2/workroom/folders", {path:workRoot});
      await click(originalRow);
      await wait(() => js("document.querySelector('.conversation-header h1')?.textContent==='Original project chat'"), 10000);
      await setInput("#agent-composer", olderDraft);
      await click("#newchat");
      await setInput("#agent-composer", draftText);
      await setInput(locationSelect, project.id);
      await wait(() => has(worktreeSelect), 10000);
      await setInput(worktreeSelect, project.folderResourceId);
      await click(newProjectButton);
      await wait(() => has(projectDialog), 10000);
      await pressEscape();
      await wait(() => js("!document.querySelector(" + q(projectDialog) +
        ")&&document.activeElement===" + by(newProjectButton)), 10000);
      assert.equal(await js(by("#agent-composer") + ".value"), draftText);
      assert.equal(await js(by(locationSelect) + ".value"), project.id);
      assert.equal(await js(by(worktreeSelect) + ".value"), project.folderResourceId);

      const beforeThreads = (await api("/api/v2/conversations/threads")).threads.length;
      await click(newProjectButton);
      await setInput(projectDialog + ' input[aria-label="项目名称"]', "in-place-project");
      await chooseButton(projectDialog, "创建项目");
      await wait(() => js("!document.querySelector(" + q(projectDialog) + ")"), 15000);
      const created = (await api(projectList)).projects.find(item => item.name === "in-place-project");
      assert.ok(created?.folderResourceId);
      assert.ok(fs.statSync(created.resources[created.folderResourceId].path).isDirectory());
      assert.equal(await js(by(locationSelect) + ".value"), created.id);
      assert.equal(await js(by(worktreeSelect) + ".value"), "");
      assert.equal(await js(by("#agent-composer") + ".value"), draftText);
      assert.equal((await api("/api/v2/conversations/threads")).threads.length, beforeThreads);
      await click(".new-conversation-return");
      await wait(async () => await selectedChat() === thread.id, 10000);
      assert.equal(await js(by("#agent-composer") + ".value"), olderDraft);
      await click("#newchat");
      assert.equal(await js(by("#agent-composer") + ".value"), draftText);
      assert.equal(await js(by(locationSelect) + ".value"), created.id);
      await click(".new-conversation-confirm");
      await wait(() => js("document.querySelector('.conversation-project-label')?.textContent==='in-place-project'"), 15000);
      assert.equal(await js(by("#agent-composer") + ".value"), draftText);
      const newThreadId = await selectedChat();
      assert.notEqual(newThreadId, thread.id);
      assert.equal((await api("/api/v2/conversations/threads")).threads.find(row => row.id === newThreadId).projectId, created.id);
      assert.equal(await js("JSON.parse(localStorage.getItem('workbench-v2-conversation-drafts'))[" + q(thread.id) + "]"), olderDraft);
      await record("In-place project creation preserves the draft, clears the previous worktree, and defers chat creation", true);

      const activePath = "/api/v2/conversations/threads/" + thread.id;
      const execution = await api(activePath + "/execution");
      await api(activePath + "/execution", {expectedRevision:execution.next.revision, crew:"l0", charter:"off",
        maxTurns:0, modelCalls:0, contextLimit:131072});
      await api(activePath + "/send", {text:"HOLD_PROJECT_TEST"});
      await wait(() => {
        if (providerError) throw providerError;
        return activeResponse;
      }, 30000);
      assert.equal((await api(activePath + "/progress")).runtime.active, true);
      await click(menu + " summary");
      await chooseButton(menu, "从 Modot 移除项目");
      await chooseButton(removeDialog, "移除项目");
      await wait(() => js(by(removeDialog + " [role=alert]") + "?.textContent.includes('活动会话')"), 10000);
      assert.ok((await api(projectList)).projects.some(p => p.id === project.id));
      activeResponse();
      await wait(async () => {
        const runtime = (await api(activePath + "/progress")).runtime;
        return !runtime.active && runtime.state === "completed";
      }, 40000);
      await pressEscape();
      await wait(() => js("!document.querySelector(" + q(removeDialog) +
        ")&&document.activeElement===" + by(menu + " summary")), 10000);
      await record("Removal is blocked during a real in-flight chat and can be canceled with focus restored", true);

      const history = path.join(out, "data/runs", thread.id, "events.jsonl");
      const originalHistory = fs.readFileSync(history);
      assert.match(originalHistory.toString("utf8"), /Original project history retained/);
      await click(menu + " summary");
      await chooseButton(menu, "从 Modot 移除项目");
      await chooseButton(removeDialog, "移除项目");
      await wait(async () => !await has(removeDialog) && !await has(section), 10000);
      assert.ok(!await has(".sidebar-removed-projects"));
      const removed = await api(projectList);
      assert.ok(!removed.projects.some(p => p.id === project.id));
      assert.equal(removed.removedProjects[0].id, project.id);
      assert.equal((await api("/api/v2/conversations/threads")).threads.find(row => row.id === thread.id).projectId, project.id);
      assert.deepEqual(fs.readFileSync(history), originalHistory);
      assert.equal(fs.readFileSync(path.join(folder, "keep.txt"), "utf8"), "Original project text.\n");
      assert.equal((await api("/api/v2/conversations/threads", {title:"Rejected stale choice", projectId:project.id}, 409)).code, "project_removed");
      await chooseButton(".sidebar-filter-strip", "进行中");
      assert.ok(!await has(section) && !await has(".sidebar-removed-projects"));
      await chooseButton(".sidebar-filter-strip", "已归档");
      await wait(() => has(".sidebar-removed-projects " + section), 10000);
      await chooseButton(".sidebar-filter-strip", "全部");
      assert.ok(!await has(section) && !await has(".sidebar-removed-projects"));
      await click('.sidebar-controls button[aria-label="搜索会话"]');
      await setInput("#sessq", "Original project chat");
      await wait(() => has(".sidebar-removed-projects " + section), 10000);
      if (!await has(originalRow)) await click(section + " .sidebar-project-toggle");
      await click(originalRow);
      await wait(() => js("document.querySelector('.conversation-timeline')?.innerText.includes('Original project history retained.')"), 12000);
      await click(menu + " summary");
      await chooseButton(menu, "恢复项目");
      await wait(() => js("!document.querySelector('.sidebar-removed-projects')&&!!" + by(section)), 10000);
      await click('button[aria-label="关闭搜索"]');
      assert.ok((await api(projectList)).projects.some(p => p.id === project.id));
      assert.deepEqual(fs.readFileSync(history), originalHistory);
      await record("Removed projects are hidden from active filters, remain findable in Archive or search, and restore without losing readable history", true);

      await lang("en");
      await click("#newchat");
      assert.equal(await js(by(newProjectButton) + ".textContent.trim()"), "New project");
      await click(newProjectButton);
      assert.equal(await js(by(projectDialog) + ".getAttribute('aria-label')"), "New project");
      assert.ok(await has(projectDialog + ' input[aria-label="Project name"]'));
      assert.match(await js(by(projectDialog) + ".textContent"), /Open existing folder/);
      if (await has(projectDialog)) await pressEscape();
      await wait(() => js("!document.querySelector(" + q(projectDialog) + ")&&document.activeElement===" +
        by(newProjectButton)), 10000);
      await click(menu + " summary");
      assert.equal(await js(by(menu + " summary") + ".getAttribute('aria-label')"), "Project actions for existing-project");
      await chooseButton(menu, "Remove project from Modot");
      assert.match(await js(by(removeDialog) + ".textContent"), /folder and existing chats stay intact/);
      await chooseButton(removeDialog, "Cancel");
      await record("English labels cover the project action and the new-chat creation and removal dialogs", true);

      const modelAPI = "/api/models";
      const config = await api(modelAPI);
      await api(modelAPI, {act:"save", expectedRevision:config.revision, name:"Alternate local fixture",
        base_url:"http://127.0.0.1:" + provider.address().port + "/v1",
        api_key:"local-alternate-fixture", model:"project-alternate"});
      const modelConfig = await api(modelAPI);
      const alternate = modelConfig.profiles.find(item => item.name === "Alternate local fixture");
      assert.ok(alternate);
      if (modelConfig.main === alternate.id) await api(modelAPI, {
        act:"select", role:"main", id:"", expectedRevision:modelConfig.revision,
      });
      await js("location.reload()");
      await wait(() => has(".new-conversation-welcome"), 10000);
      await click("#mset");
      await click('.composer-model-options [data-profile-id="' + alternate.id + '"]');
      await wait(() => js("!document.querySelector('.composer-model-popover')&&document.activeElement?.id==='mset'"), 10000);
      assert.equal((await api(modelAPI)).main, alternate.id);
      await record("An actual model change saves the selection and restores focus to the model trigger", true);
      const savedConfig = await api(modelAPI);
      await click("#mset");
      await wait(() => has(activeModel), 10000);
      assert.equal(await js(by(activeModel) + ".dataset.profileId"), alternate.id);
      await pointer(activeModel);
      assert.ok(!await has(".composer-model-popover") && await js("document.activeElement?.id==='mset'"));
      assert.equal((await api(modelAPI)).revision, savedConfig.revision);
      await record("Clicking the selected saved profile closes the menu without changing the configuration", true);

      await driver.page.call("Emulation.setDeviceMetricsOverride",
        {width:720, height:780, deviceScaleFactor:1, mobile:false});
      await wait(() => js("matchMedia('(max-width: 780px)').matches"), 10000);
      await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
      const drawer = "dialog.conversation-sidebar-drawer[open]";
      if (await js(by(".conversation-sidebar-toggle") + ".getAttribute('aria-expanded')") === "false")
        await click(".conversation-sidebar-toggle");
      await wait(() => has(drawer + " " + menu), 10000);
      await click(menu + " summary");
      await pressEscape();
      assert.ok(!await open(menu) && await has(drawer));
      await click(menu + " summary");
      await chooseButton(menu, "Remove project from Modot");
      await wait(() => js("!" + by(drawer) + "&&!!" + by(removeDialog)), 10000);
      await pressEscape();
      await wait(() => js("!" + by(removeDialog) +
        "&&document.activeElement?.classList.contains('conversation-sidebar-toggle')"), 10000);
      assert.ok((await api(projectList)).projects.some(item => item.id === project.id));
      assert.ok(await js("document.documentElement.scrollWidth<=innerWidth"));
      await record("Narrow sidebar keeps Escape local and hands focus back after the confirmation closes", true);
      await driver.page.call("Emulation.clearDeviceMetricsOverride");
      await lang("system");
      const resolved = await js("window.workbench.displayLanguage()");
      assert.equal(resolved.preference, "system");
      assert.equal(await js(by(newProjectButton) + ".textContent.trim()"),
        resolved.locale === "en" ? "New project" : "新建项目");
      await record("The new-chat project action follows the resolved system locale", true, {locale:resolved.locale});
    }

    report.passed = report.observations.every(row => row.passed);
    if (!report.passed) process.exitCode = 2;
  } catch (error) {
    report.error = error.stack;
    console.error(report.error);
    process.exitCode = 1;
  } finally {
    try { await driver.close(); } catch (error) {
      report.cleanupError = error.stack;
      report.passed = false;
      process.exitCode = 1;
      await driver.abort();
    }
    provider.closeAllConnections();
    await new Promise(resolve => provider.close(resolve));
    report.offscreen = fs.existsSync(guardPath) ? JSON.parse(fs.readFileSync(guardPath, "utf8")) : null;
    if (!report.offscreen?.windows?.length || report.offscreen.windows.some(w => w.visible || !w.offscreen) ||
        report.offscreen.visibleEvents || report.offscreen.dialogs.length || report.offscreen.displayAttempts.length) {
      report.passed = false;
      report.guardError = "A hidden offscreen test window is required";
      process.exitCode = 1;
    }
    const result = path.join(out, "result.json");
    fs.writeFileSync(result, JSON.stringify(report, null, 2));
    console.log(result);
  }
}

function guardWindow(repo, resultPath) {
  const Module = require("node:module");
  const { app, BrowserWindow, dialog } = require("electron");
  const childProcesses = require("node:child_process");
  const report = {electron:process.versions.electron, windows:[], visibleEvents:0, displayAttempts:[], dialogs:[]};
  for (const method of ["show", "showInactive"]) {
    BrowserWindow.prototype[method] = function () {
      report.displayAttempts.push(method);
      throw Error("A test window tried to become visible");
    };
  }
  for (const method of ["showOpenDialog", "showOpenDialogSync", "showSaveDialog", "showSaveDialogSync",
    "showMessageBox", "showMessageBoxSync", "showErrorBox"]) {
    dialog[method] = function () {
      report.dialogs.push(method);
      throw Error("A test tried to open a native dialog");
    };
  }
  const exec = childProcesses.execFileSync;
  childProcesses.execFileSync = (file, args, options) => Array.isArray(args)
    ? exec(file, args, {...options, windowsHide:true})
    : exec(file, {...args, windowsHide:true});
  app.on("browser-window-created", (_event, win) => {
    report.windows.push({visible:win.isVisible(), offscreen:win.webContents.isOffscreen()});
    win.on("show", () => {
      report.visibleEvents++;
      win.hide();
    });
  });
  const main = path.join(repo, "desktop/main.js");
  const compile = Module.prototype._compile;
  Module.prototype._compile = function (source, filename) {
    if (filename === main) {
      const marker = "webPreferences: {";
      if (!source.includes(marker)) throw Error("Could not require offscreen rendering");
      source = source.replace(marker, marker + "\n      offscreen: true,");
    }
    return compile.call(this, source, filename);
  };
  const save = () => fs.writeFileSync(resultPath, JSON.stringify(report, null, 2));
  app.on("will-quit", save);
  process.on("exit", save);
}
