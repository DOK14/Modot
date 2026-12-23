// Exercise real installed data pages in the existing Electron without showing a window.
const assert = require("node:assert/strict");
const {randomUUID} = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {Driver, wait} = require("./electron_cdp.cjs");

const root = path.resolve(__dirname, "..");
const samples = path.join(root, "examples", "plugin-catalog");
const read = file => JSON.parse(fs.readFileSync(file, "utf8"));
const write = (file, value) => fs.writeFileSync(file, JSON.stringify(value, null, 2));
const literal = JSON.stringify;
const plugin = "/api/v2/plugins";
const threads = "/api/v2/conversations/threads";
const rawDrafts = 'JSON.parse(localStorage.getItem("workbench-v2-conversation-drafts")||"{}")';
const shortcut = id => '.application-navigation button[data-plugin-package="' + id + '"][data-plugin-application="overview"]';
const setting = '[data-plugin-page-setting="overview"] button';
const example = '.plugin-home-prompt-list button';
const heading = '.plugin-home-heading h1';

function pageFixture(out, sample, {title, summary, body, readonly}) {
  const source = path.join(out, sample);
  fs.cpSync(path.join(samples, sample), source, {recursive:true});
  const manifest = read(path.join(source,"plugin.json"));
  const info = manifest.extensions["modot.catalog-preview"];
  const folder = path.join(source,"data-pages");
  fs.mkdirSync(folder,{recursive:true});
  write(path.join(folder,"overview.json"),{
    version:1, packageKey:info.packageKey, pageId:"overview", title,
    description:summary, examples:[{title:"本页示例",text:body}], actions:readonly ? [] : ["append-to-draft"],
  });
  return source;
}

async function exercise(driver, out, cases) {
  async function api(route, body, status = 200) {
    const reply = await driver.request(route, body);
    assert.equal(reply.status, status, route + " " + JSON.stringify(reply.body).slice(0,500));
    return reply.body;
  }
  const by = selector => "document.querySelector("+literal(selector)+")";
  const seen = selector => "!!"+by(selector)+"?.getClientRects().length";
  const persist = id => driver.evaluate(rawDrafts+"["+literal(id)+"]??''");
  const frame = () => driver.evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))");

  async function check(expr, name, ms=15000) {
    try {
      return await wait(()=>driver.evaluate(expr),ms);
    } catch(error) {
      const screen = await driver.evaluate('document.querySelector(".application-surface:not([hidden])")?.innerText.slice(0,700)').catch(()=>null);
      throw Error(name+" — "+(screen||"No active surface"),{cause:error});
    }
  }
  async function click(selector) {
    await check(seen(selector)+" && !"+by(selector)+".disabled","Button "+selector);
    await driver.evaluate("(()=>{const el="+by(selector)+";el.focus();el.click();return true})()");
  }
  const includes = (selector,text) => by(selector)+"?.textContent.includes("+literal(text)+")";
  async function view(name) {
    await click('.application-navigation button[aria-label="'+name+'"]');
  }
  async function selected(conversation) {
    await view("对话");
    await click('[data-conversation-id="'+conversation.id+'"] > button');
    await check('JSON.parse(localStorage.getItem("workbench-v2-conversation-selected")||"null")==='+literal(conversation.id),
      "Select "+conversation.title);
  }
  async function draft(conversation, text) {
    await selected(conversation);
    await driver.type(text);
    await check(rawDrafts+"["+literal(conversation.id)+"]==="+literal(text),"Save fixture draft");
  }
  async function manage(pkg) {
    await view("插件管理");
    await click('.catalog-shortcuts [data-catalog-key="shortcut-'+pkg.id+'"]');
    const manageTab = 'Array.from(document.querySelectorAll(".catalog-segments button")).find(b=>b.textContent==="管理")';
    await check("!!"+manageTab,"Enter package management");
    await driver.evaluate(manageTab+".click()");
    await check(seen(setting),"Page setting");
  }
  async function setPage(pkg, enabled) {
    await manage(pkg);
    await check(includes(setting,enabled?"启用页面":"停用页面"),"Expected switch state");
    await click(setting);
    await check(includes(setting,enabled?"停用页面":"启用页面"),"Confirmed page switch");
    if (enabled) await check(seen(shortcut(pkg.id)),"Enabled page shortcut");
    else await check("!"+by(shortcut(pkg.id)),"Page shortcut revoked");
  }
  async function open(pkg, title) {
    await click(shortcut(pkg.id)+"[data-available=true]");
    if (title) await check(includes(heading,title),"Page "+title);
  }
  const preview = location => api(plugin+"/preview",{path:location});
  async function install(location) {
    return api(plugin+"/install",{path:location,fingerprint:(await preview(location)).fingerprint});
  }
  async function gate(pkg, method, suffix) {
    const record = {id:randomUUID(), method, route:plugin+"/contributions/"+pkg.id+"/pages/overview"+suffix};
    write(path.join(out,"gate.json"),record);
    return {
      entered:()=>wait(()=>fs.existsSync(path.join(out,record.id+".held")),15000),
      async release() {
        fs.writeFileSync(path.join(out,record.id+".release"),"");
        await wait(()=>fs.existsSync(path.join(out,record.id+".returned")),10000);
        await frame();
      },
    };
  }
  function sent() {
    const requests = path.join(out,"requests.jsonl");
    return fs.existsSync(requests) ? fs.readFileSync(requests,"utf8").trim().split("\n").filter(Boolean).map(JSON.parse) : [];
  }
  const draftRequests = () => sent().filter(r=>r.method==="POST"&&r.route.endsWith("/pages/overview/draft"));
  function checkNoSend() {
    assert.deepEqual(sent().filter(r=>r.method==="POST"&&r.route.endsWith("/send")),[]);
  }

  const studio = await install(path.join(samples,"studio-v1"));
  const namesake = await install(pageFixture(out,"namesake",{
    title:"同名只读展板",summary:"另一位贡献方的同名安装。",body:"只读示例 <img src=x> <script>demo</script>",readonly:true,
  }));
  const upgrade = pageFixture(out,"studio-v2",{
    title:"审阅记录 v2",summary:"重新启用后显示第二版。",body:"SECOND_PAGE_EXAMPLE",
  });
  assert.equal(studio.name,namesake.name);
  assert.equal(studio.version,namesake.version);
  const a = await api(threads,{title:"会话甲"});
  const b = await api(threads,{title:"会话乙"});
  await draft(a,"甲已有草稿");
  await draft(b,"乙已有草稿");
  await selected(a);

  await view("插件管理");
  await check("!"+by(shortcut(studio.id))+" && !"+by(shortcut(namesake.id)),"Installed pages start disabled");
  await setPage(studio,true);
  await setPage(namesake,true);
  await open(namesake,"同名只读展板");
  await check(includes(".plugin-home-example-list","<img src=x>"),"Plain text on mounted read-only page");
  assert.equal(await driver.evaluate('!!document.querySelector(".plugin-home-example-list img,.plugin-home-example-list script,'+example+'")'),false);
  assert.equal(draftRequests().length,0);
  cases.push("Explicit enable mounts same-name installations separately and read-only examples stay plain text");

  await open(studio,"审阅记录");
  await check(includes(".plugin-home-tasks","加入草稿 · 会话甲"),"Show the active draft destination");
  await view("设置");
  await check(seen(".settings-page .tool-title button") + " || " + seen(".tool-title button") + " && !!document.querySelector('[data-settings-open=true]')", "Settings opened");
  await driver.click("返回");
  await check(includes(heading,"审阅记录") + " && !document.querySelector('[data-settings-open=true]')","Return to the same data page");
  cases.push("Returning from settings keeps the mounted page and active conversation");
  assert.equal(await driver.evaluate('!!document.querySelector(".plugin-home-brand svg")&&!document.querySelector(".plugin-home-brand img")'),true);
  assert.equal(await persist(a.id),"甲已有草稿");
  assert.equal(await persist(b.id),"乙已有草稿");
  assert.equal(draftRequests().length,0);
  const screenshot = await driver.page.call("Page.captureScreenshot",{format:"png",captureBeyondViewport:false});
  fs.writeFileSync(path.join(out,"mounted-data-page.png"),Buffer.from(screenshot.data,"base64"));

  const active = await gate(studio,"POST","/draft");
  await click(example);
  await active.entered();
  await check(by(example)+"?.disabled","Pending draft prevents repeat click");
  await driver.evaluate(by(example)+".click()");
  assert.equal(await persist(a.id),"甲已有草稿");
  assert.equal(draftRequests().length,1);
  await active.release();
  const storedA = "甲已有草稿\n\n" + read(path.join(samples,"studio-v1/data-pages/overview.json")).examples[0].text;
  await check('document.querySelector("[data-surface=agent]:not([hidden]) #agent-composer")?.value==='+literal(storedA),
    "One confirmed append preserves the existing draft");
  assert.equal(await persist(b.id),"乙已有草稿");
  assert.equal(draftRequests().length,1);
  checkNoSend();
  cases.push("Explicit click appends once, preserves the draft and leaves the message for the user to send");

  await open(studio,"审阅记录");
  const changedOwner = await gate(studio,"POST","/draft");
  await click(example);
  await changedOwner.entered();
  await selected(b);
  await selected(a);
  await open(studio,"审阅记录");
  await changedOwner.release();
  assert.equal(await persist(a.id),storedA);
  assert.equal(await persist(b.id),"乙已有草稿");
  cases.push("A pending example from an old page instance cannot append after a switch from A to B and back");

  await view("插件管理");
  const oldMount = await gate(studio,"GET","?");
  await open(studio);
  await oldMount.entered();
  await setPage(studio,false);
  await oldMount.release();
  await check("!"+by(shortcut(studio.id))+" && !"+by(heading),"Delayed old page remains closed after disable");
  await setPage(studio,true);
  await open(studio,"审阅记录");
  const disabledDraft = await gate(studio,"POST","/draft");
  await click(example);
  await disabledDraft.entered();
  const snapshot = await api(plugin+"/contributions");
  const mounted = snapshot.plugins.find(p=>p.id===studio.id);
  const page = mounted.contributions.find(row=>row.kind==="page"&&row.localId==="overview");
  await api(plugin+"/contributions/"+studio.id+"/pages/overview",{
    fingerprint:mounted.fingerprint,revision:mounted.revision,pageRevision:page.pageRevision,enabled:false,
  });
  await disabledDraft.release();
  await check("!"+by(shortcut(studio.id))+" && !"+by(heading),"Disable invalidates delayed authorization");
  assert.equal(await persist(a.id),storedA);
  await setPage(studio,true);
  cases.push("Disable discards a delayed page read and a delayed authorization, and re-enable mounts a new instance");

  await open(studio,"审阅记录");
  const oldDraft = await gate(studio,"POST","/draft");
  await click(example);
  await oldDraft.entered();
  const {installed:next} = await api(plugin+"/"+studio.id+"/replace",{
    path:upgrade,fingerprint:(await preview(upgrade)).fingerprint,expectedRevision:studio.revision,requestId:randomUUID(),
  });
  await oldDraft.release();
  await check("!"+by(shortcut(studio.id))+" && !"+by(heading),"Replacement discards active old page");
  assert.equal(await persist(a.id),storedA);
  assert.equal(await persist(b.id),"乙已有草稿");
  assert.equal(await driver.evaluate("!!"+by(shortcut(next.id))),false);
  await setPage(next,true);
  await open(next,"审阅记录 v2");
  await check(includes(".plugin-home-tasks","SECOND_PAGE_EXAMPLE"),"Second version uses its own example");
  cases.push("Replacement rejects delayed authorization and the replacement starts disabled");

  const uninstalled = await gate(next,"POST","/draft");
  await click(example);
  await uninstalled.entered();
  await api(plugin+"/"+next.id,{expectedRevision:next.revision,remove:true});
  await uninstalled.release();
  await check("!"+by(shortcut(next.id))+" && !"+by(heading),"Uninstall invalidates the page");
  assert.equal(await persist(a.id),storedA);
  const reinstall = await install(upgrade);
  assert.equal(reinstall.id,next.id);
  assert.ok(reinstall.revision>next.revision);
  await view("对话");
  await view("插件管理");
  await check(seen(shortcut(namesake.id))+" && !"+by(shortcut(reinstall.id)),"Reinstalled image and page do not borrow prior state");
  assert.equal(await persist(b.id),"乙已有草稿");
  checkNoSend();
  cases.push("Uninstall prevents late append, reinstall starts disabled, and the same-name neighbor stays installed");

  await selected(a);
  await driver.page.call("Page.reload");
  await check(by("#agent-composer")+"?.value==="+literal(storedA),"Draft survives renderer reload");
  assert.equal(await persist(b.id),"乙已有草稿");
  cases.push("Both draft owners survive reload with the expected contents");

  const project = path.join(out, "concurrent-saves");
  fs.mkdirSync(project);
  const {id:workspace} = await api("/api/v2/workspaces", {path:project});
  const files = "/api/v2/workspaces/" + workspace + "/file";
  for (const order of [["page","workroom"], ["workroom","page"]]) {
    const name = order[0] + ".txt";
    await api(files, {path:name, text:"initial", create:true});
    const readVersion = () => api(files + "?path=" + encodeURIComponent(name));
    const snapshots = await Promise.all([readVersion(),readVersion()]);
    assert.equal(snapshots[0].revision, snapshots[1].revision);
    const replies = await Promise.all(order.map((who,index) => driver.request(files, {
      path:name, text:who, expectedRevision:snapshots[index].revision,
    })));
    assert.deepEqual(replies.map(reply=>reply.status).sort(), [200,409]);
    const failed = replies.find(reply=>reply.status===409);
    assert.equal(failed.body.error?.code ?? failed.body.code, "revision_conflict");
    const winner = order[replies.findIndex(reply=>reply.status===200)];
    assert.equal((await readVersion()).text, winner);
    assert.equal(fs.readFileSync(path.join(project,name),"utf8"), winner);
  }
  cases.push("Two simultaneous workroom saves at one revision have exactly one winner; the stale writer receives 409 and disk retains the winner in both submission orders");
}

function startElectron() {
  const {app, BrowserWindow, dialog, ipcMain} = require("electron");
  const Module = require("node:module");
  const out = process.env.MODOT_DATA_PAGE_TEST;
  const main = path.join(root,"desktop","main.js");
  const report = {electron:process.versions.electron,windows:[],shows:0,dialogs:0};
  for (const method of ["show","showInactive"]) {
    BrowserWindow.prototype[method] = () => {report.shows++; throw Error("Visible test window blocked");};
  }
  for (const method of ["showOpenDialog","showOpenDialogSync","showSaveDialog","showSaveDialogSync","showMessageBox","showMessageBoxSync","showErrorBox"]) {
    dialog[method] = () => {report.dialogs++; throw Error("Native dialog blocked");};
  }
  app.on("browser-window-created",(_,win)=>{
    report.windows.push({visible:win.isVisible(),offscreen:win.webContents.isOffscreen()});
    win.on("show",()=>{report.shows++;win.hide();});
  });
  app.on("will-quit", () => write(path.join(out,"offscreen.json"),report));
  const compile = Module.prototype._compile;
  Module.prototype._compile = function(source,filename) {
    if (filename === main) {
      const marker = "webPreferences: {";
      assert.ok(source.includes(marker),"Expected Electron window configuration");
      source = source.replace(marker,marker+"\n      offscreen:true,");
    }
    return compile.call(this,source,filename);
  };

  const handle = ipcMain.handle.bind(ipcMain);
  ipcMain.handle = (channel, handler) => handle(channel, channel === "workbench:request" ? async (event, request) => {
    const route = request?.path || "";
    const method = request?.method || "GET";
    const response = await handler(event, request);
    if (route.startsWith(plugin) || route.endsWith("/send")) {
      fs.appendFileSync(path.join(out,"requests.jsonl"),JSON.stringify({method,route,status:response.status})+"\n");
    }
    const gateFile = path.join(out,"gate.json");
    if (response.status === 200 && fs.existsSync(gateFile)) {
      const gate = read(gateFile);
      const prefix = path.join(out,gate.id);
      if (method === gate.method && (route===gate.route || gate.route.endsWith("?")&&route.startsWith(gate.route))
          && !fs.existsSync(prefix+".held")) {
        fs.writeFileSync(prefix+".held","");
        await wait(()=>fs.existsSync(prefix+".release"),30000);
        fs.writeFileSync(prefix+".returned","");
      }
    }
    return response;
  } : handler);
  require(main);
}

async function main() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_DATA_PAGE_OUTPUT || os.tmpdir(),"modot-data-pages-"));
  const result = {out, cases:[], passed:false};
  const driver = new Driver({
    exe:process.env.MODOT_DATA_PAGE_ELECTRON || path.join(root,"desktop/node_modules/electron/dist/electron.exe"),
    out, entry:__filename,
    env:{
      HARNESS_DATA:path.join(out,"data"),HARNESS_UI:"v2",HARNESS_START_HIDDEN:"1",
      HARNESS_PYTHON:process.env.HARNESS_PYTHON,HARNESS_GIT:process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT:process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      PYTHONPATH:process.env.PYTHONPATH,PYTHONDONTWRITEBYTECODE:"1",PYTHONUTF8:"1",
      MODOT_DATA_PAGE_TEST:out,
    },
  });
  try {
    await driver.start();
    await exercise(driver,out,result.cases);
    await driver.close();
    result.offscreen = read(path.join(out,"offscreen.json"));
    assert.ok(result.offscreen.windows.length);
    assert.ok(result.offscreen.windows.every(w=>w.offscreen&&!w.visible));
    assert.equal(result.offscreen.dialogs,0);
    assert.equal(result.offscreen.shows,0);
    result.passed = true;
  } catch(error) {
    result.error = error.stack;
    console.error(error);
    process.exitCode = 1;
  } finally {
    await driver.abort();
    const evidence = path.join(out,"result.json");
    write(evidence,result);
    for (const name of result.cases) console.log("PASS " + name);
    console.log(evidence);
  }
}

if (process.versions.electron && process.type === "browser") startElectron();
else main().catch(error=>{console.error(error);process.exitCode=1;});
