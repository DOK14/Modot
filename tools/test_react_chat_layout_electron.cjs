// Compare the conversation layout and its state ownership in the real desktop renderer.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const Module = require("node:module");
const os = require("node:os");
const path = require("node:path");
const {Driver, wait} = require("./electron_cdp.cjs");

const testRoot = path.resolve(__dirname, "..");
const source = path.resolve(process.env.MODOT_CHAT_LAYOUT_SOURCE || testRoot);
const threadsRoute = "/api/v2/conversations/threads";
const selectors = {
  sidebar: "#conversation-sidebar",
  header: ".conversation-header",
  feed: "#feed.agent-messages",
  composer: ".composer.legacy-composer",
  input: "#agent-composer",
  rail: ".dialogue-history-slot",
  drawer: ".conversation-sidebar-drawer",
};
const anchorSelector = "[data-conversation-item-id]";

function mountDesktop() {
  const {app, BrowserWindow, dialog, ipcMain} = require("electron");
  const evidence = {electron:process.versions.electron, windows:[], shown:0, nativeDialogs:0, sends:0, firstOlderRead:{}};
  for (const action of ["show","showInactive"]) {
    BrowserWindow.prototype[action] = () => {evidence.shown++;throw Error("Visible test window blocked");};
  }
  for (const action of ["showOpenDialog","showOpenDialogSync","showSaveDialog","showSaveDialogSync",
                        "showMessageBox","showMessageBoxSync","showErrorBox"]) {
    dialog[action] = () => {evidence.nativeDialogs++;throw Error("Native test dialogue blocked");};
  }
  app.on("browser-window-created", (_,win) => {
    evidence.windows.push({visible:win.isVisible(),offscreen:win.webContents.isOffscreen()});
  });
  app.on("will-quit", () => {
    fs.writeFileSync(path.join(process.env.MODOT_CHAT_LAYOUT_OUTPUT, "offscreen.json"), JSON.stringify(evidence, null, 2));
  });

  const main = path.join(source, "desktop", "main.js");
  const compile = Module.prototype._compile;
  Module.prototype._compile = function(code, filename) {
    if (filename === main) {
      const marker = "webPreferences: {";
      assert.ok(code.includes(marker));
      code = code.replace(marker, marker + "\n      offscreen: true,");
    }
    return compile.call(this, code, filename);
  };
  const handle = ipcMain.handle.bind(ipcMain);
  ipcMain.handle = (name, callback) => handle(name, name === "workbench:request" ? (event, args) => {
    if (args?.path?.includes("/events?")) {
      const url = new URL(args.path, "http://localhost");
      const before = url.searchParams.get("before_offset");
      if (before !== null) evidence.firstOlderRead[url.pathname] ??= Number(before);
    }
    if (args?.method === "POST" && args.path?.endsWith("/send")) {
      evidence.sends++;
      throw Error("Sending messages is forbidden in this layout test");
    }
    return callback(event, args);
  } : callback);
  require(main);
}

function seedHistory(directory, conversation, letter) {
  assert.match(conversation.id, /^[a-zA-Z0-9._-]+$/);
  const session = path.join(directory, "runs", conversation.id);
  fs.mkdirSync(session, {recursive:true});
  const rows = [];
  for (let i = 1; i <= 18; i++) {
    const common = {run_id:"layout-" + letter + "-" + i,turn:1,
      ts:new Date(Date.UTC(2026,11,1,8,0,i)).toISOString()};
    rows.push({...common,seq:2*i-1,act:"user",role:"user",text:"会话 " + letter + " 的问题 " + i});
    rows.push({...common,seq:2*i,act:"say",role:"executor",
      text:["LAYOUT_" + letter + "_ANSWER_" + String(i).padStart(2,"0"),
        "这是一段本地保存的回复，用于确认聊天布局和阅读位置。",
        "A second paragraph gives each retained message predictable wrapped text.",
        "继续阅读时，已写的草稿和当前阅读位置都属于原来的会话。"].join("\n\n")});
  }
  fs.appendFileSync(path.join(session, "events.jsonl"), rows.map(JSON.stringify).join("\n") + "\n");
}

async function exercise(driver, data, report) {
  const q = JSON.stringify;
  const node = selector => "document.querySelector(" + q(selector) + ")";
  const text = (selector, value) => node(selector) + "?.innerText.includes(" + q(value) + ")";
  const input = node(selectors.input);
  const feed = node(selectors.feed);
  const nativeToggle = ".conversation-sidebar-toggle";
  const view = (space) => '[data-surface="' + space + '"]:not([hidden])';
  async function check(expression, label, timeout = 10000) {
    try {
      return await wait(() => driver.evaluate(expression), timeout);
    } catch (error) {
      const active = await driver.evaluate(
        'document.querySelector(".application-surface:not([hidden])")?.innerText.slice(0,1200)',
      ).catch(() => null);
      throw Error(label + (active ? "\n" + active : ""), {cause:error});
    }
  }
  async function click(selector) {
    await check(node(selector) + "?.checkVisibility() && !" + node(selector) + ".disabled", selector);
    await driver.evaluate(node(selector) + ".click()");
  }
  async function viewport(width, height = 900) {
    await driver.page.call("Emulation.setDeviceMetricsOverride", {width,height,deviceScaleFactor:1,mobile:false});
    await check("innerWidth===" + width + " && innerHeight===" + height, "Stable test viewport");
  }
  async function select(row, letter) {
    const button = '[data-conversation-id="' + row.id + '"] > button';
    await click(button);
    await check(text(selectors.header, row.title) + " && " + text(selectors.feed, "LAYOUT_" + letter + "_ANSWER_18")
      + " && " + node(button) + "?.getAttribute('aria-current')==='page'", "Open the selected conversation with its own history");
    for (const foreign of ["A","B","C"].filter(owner => owner !== letter)) {
      assert.equal(await driver.evaluate(text(selectors.feed, "LAYOUT_" + foreign + "_ANSWER_18")), false);
    }
  }
  async function draft(value) {
    await check(input + "?.checkVisibility()", "Visible draft control");
    await driver.type(value);
    await check(input + "?.value===" + q(value), "Record the unsent draft exactly");
  }
  async function verifyDraft(value) {
    await check(input + "?.value===" + q(value), "Restore the draft for this conversation");
  }
  async function markPosition(fraction) {
    const target = await driver.evaluate("(()=>{const e=" + feed + ";const max=e.scrollHeight-e.clientHeight;"
      + "if(max<450)throw Error('fixture does not have sufficient real overflow: '+max);"
      + "const top=Math.round(max*" + fraction + ");"
      + "e.dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:-120}));"
      + "e.scrollTo({top,behavior:'instant'});e.dispatchEvent(new Event('scroll'));return top;})()");
    await check("Math.abs(" + feed + ".scrollTop-" + target + ")<2", "Scroll stays at the intended historical location");
    return driver.evaluate("(()=>{const e=" + feed + ";const top=e.getBoundingClientRect().top;"
      + "const item=Array.from(e.querySelectorAll(" + q(anchorSelector) + ")).find(n=>n.getBoundingClientRect().bottom>top+8);"
      + "return {top:e.scrollTop,anchor:item?.dataset.conversationItemId,offset:item?.getBoundingClientRect().top-top};})()");
  }
  async function verifyPosition(position) {
    assert.ok(position.anchor, "the scroll measurement must refer to a retained event");
    await check("Math.abs(" + feed + ".scrollTop-" + position.top + ")<3", "Restore the prior reading offset");
    const restored = await driver.evaluate("(()=>{const e=" + feed + ";const top=e.getBoundingClientRect().top;"
      + "const item=Array.from(e.querySelectorAll(" + q(anchorSelector) + ")).find(n=>n.getBoundingClientRect().bottom>top+8);"
      + "return {id:item?.dataset.conversationItemId,offset:item?.getBoundingClientRect().top-top};})()");
    assert.equal(restored.id, position.anchor);
    assert.ok(Math.abs(restored.offset - position.offset) <= 3, "the original event remains at the same viewport offset");
  }
  async function geometry(name) {
    await driver.evaluate("document.fonts.ready.then(()=>true)");
    report.geometry[name] = await driver.evaluate("(()=>{const selectors=" + q(selectors) + ";"
      + "return Object.fromEntries(Object.entries(selectors).map(([key,selector])=>{const n=document.querySelector(selector);"
      + "if(!n)throw Error('missing layout node '+key);"
      + "const r=n.getBoundingClientRect(),s=getComputedStyle(n);"
      + "return [key,{x:r.x,y:r.y,width:r.width,height:r.height,display:s.display,overflowY:s.overflowY,"
      + "fontSize:s.fontSize,color:s.color,visible:n.checkVisibility()}];}));})()");
    const image = await driver.page.call("Page.captureScreenshot", {format:"png",captureBeyondViewport:false});
    fs.writeFileSync(path.join(report.out, name + ".png"), Buffer.from(image.data, "base64"));
  }
  async function dimensionKey(selector, key, windowsVirtualKeyCode) {
    await check(node(selector) + "?.checkVisibility()", "Visible resize separator");
    await driver.evaluate(node(selector) + ".focus()");
    for (const type of ["keyDown","keyUp"]) await driver.page.call("Input.dispatchKeyEvent", {
      type,key,code:key,windowsVirtualKeyCode,
    });
  }

  await viewport(1360);
  if (await driver.evaluate("document.documentElement.lang") !== "zh-CN") {
    await driver.evaluate("window.workbench.displayLanguage('zh-CN')");
  }
  const mode = process.env.MODOT_CHAT_LAYOUT_MODE || "normal";
  if (mode === "minimal") {
    await click(".application-settings-trigger");
    await click("#tab-appearance");
    const picker=node('[data-setting-item="interface-mode"] select');
    await check(picker+"?.checkVisibility()", "Interface mode is available");
    await driver.evaluate(picker+".value='minimal';"+picker+".dispatchEvent(new Event('change',{bubbles:true}))");
    await check("document.documentElement.dataset.interfaceMode==='minimal'", "Apply minimal mode");
    await click(".settings-dialog header button");
  }
  const a = await driver.request(threadsRoute,{title:"布局迁移验收甲"});
  const b = await driver.request(threadsRoute,{title:"布局迁移验收乙"});
  assert.equal(a.status,200);
  assert.equal(b.status,200);
  seedHistory(data,a.body,"A");
  seedHistory(data,b.body,"B");
  await driver.page.call("Page.reload");
  await check("document.documentElement.lang==='zh-CN'", "Chinese test interface");
  await select(a.body,"A");
  await check(input + "?.value===''", "Fresh session starts with an empty draft");
  await check(feed + ".scrollHeight-" + feed + ".scrollTop-" + feed + ".clientHeight<32", "Initial conversation follows the latest entry");
  await geometry("wide");
  const wide = report.geometry.wide;
  assert.ok(wide.sidebar.visible && wide.sidebar.width >= 175);
  assert.ok(wide.feed.visible && wide.feed.height >= 250 && wide.feed.overflowY === "auto");
  assert.ok(wide.composer.visible && wide.input.visible);
  assert.ok(wide.header.y < wide.feed.y && wide.feed.y + wide.feed.height <= wide.composer.y + 2);
  for (const key of [selectors.sidebar,selectors.feed,selectors.input]) {
    assert.equal(await driver.evaluate("document.querySelectorAll(" + q(key) + ").length"), 1, "single layout owner: " + key);
  }
  report.cases.push("The wide chat keeps one sidebar, history region and composer in their expected order");

  await dimensionKey("#splitter","ArrowRight",39);
  await check(node(selectors.sidebar) + ".getBoundingClientRect().width>" + (wide.sidebar.width + 5),
    "The sidebar separator grows the same layout column");
  await dimensionKey("#cresize","ArrowUp",38);
  await check(input + ".getBoundingClientRect().height>" + (wide.input.height + 5),
    "The composer separator grows the actual input");
  await geometry("resized");
  report.cases.push("Keyboard resizing adjusts the real sidebar and composer geometry");

  const rightHandle = "#right-splitter";
  const rightPreference = 'JSON.parse(localStorage.getItem("workbench-v2-legacy-right-width-v1"))';
  const rightGeometry = `(() => {
    const chat = document.querySelector(".agent-dialogue").getBoundingClientRect();
    const right = document.querySelector(".conversation-side-tabs").getBoundingClientRect();
    const shell = document.querySelector(".shell.has-code-review").getBoundingClientRect();
    return {viewport:innerWidth, chat:chat.width, right:right.width, overflow:right.right-shell.right};
  })()`;
  await viewport(1500);
  await click('button[aria-label="新标签页"]');
  await check(node(rightHandle) + "?.checkVisibility()", "The right separator appears with an open tab");
  const drag = await driver.evaluate(`(() => {
    const bounds = document.querySelector("${rightHandle}").getBoundingClientRect();
    return {x:bounds.left+bounds.width/2, y:bounds.top+bounds.height/2};
  })()`);
  const pointer = (type, x, buttons) => driver.page.call("Input.dispatchMouseEvent", {
    type, x, y:drag.y, button:"left", buttons, clickCount:type === "mouseMoved" ? 0 : 1,
  });
  await pointer("mousePressed", drag.x, 1);
  await pointer("mouseMoved", drag.x-400, 1);
  await pointer("mouseReleased", drag.x-400, 0);
  await check(rightPreference + "===960", "Dragging to the maximum saves the wide panel");
  const wideRight = await driver.evaluate(rightGeometry);
  assert.equal(wideRight.right,960);

  await viewport(900);
  const narrowRight = await driver.evaluate(rightGeometry);
  assert.ok(narrowRight.chat >= 220 && narrowRight.right <= 648 && narrowRight.overflow <= 1,
    "With the left sidebar visible, narrowing the window keeps the chat and right tab on screen");
  await click(nativeToggle);
  const sidebarHidden = node(".restored-legacy") + "?.dataset.sidebarHidden";
  await check(sidebarHidden + "==='true'", "Hide the left sidebar without closing the right tab");
  const hiddenLeft = await driver.evaluate(rightGeometry);
  assert.ok(hiddenLeft.chat >= 220 && hiddenLeft.right <= 648 && hiddenLeft.overflow <= 1,
    "The chat also retains space when the left sidebar is hidden");
  await click(nativeToggle);
  await check(sidebarHidden + "==='false'", "Restore the left sidebar");
  await driver.page.call("Page.reload");
  await check(node(rightHandle) + "?.checkVisibility() && " + rightPreference + "===960",
    "Reload at the smaller size preserves the wide preference");
  const reloaded = await driver.evaluate(rightGeometry);
  assert.ok(reloaded.chat >= 220 && reloaded.right <= 648 && reloaded.overflow <= 1);

  await viewport(1500);
  const expandedRight = await driver.evaluate(rightGeometry);
  assert.equal(expandedRight.right,960,"Widening restores the preferred width");
  await dimensionKey(rightHandle,"Home",36);
  await check(rightPreference + "===null", "Home restores the default width preference");
  assert.ok((await driver.evaluate(rightGeometry)).right < 960);
  await click(".side-toggle");
  await viewport(1360);
  report.rightSidebar = {wide:wideRight,narrow:narrowRight,hiddenLeft,reloaded,expanded:expandedRight};
  report.cases.push("A wide right tab preserves room for chat through window resize and reload, then restores its saved width");

  const textA = "甲的草稿第一行\nsecond line – unsent";
  const textB = "乙的独立草稿\n第二行";
  const positionA = await markPosition(0.43);
  await draft(textA);
  await select(b.body,"B");
  assert.equal(await driver.evaluate(input + ".value"), "");
  const positionB = await markPosition(0.67);
  await draft(textB);
  await select(a.body,"A");
  await verifyDraft(textA);
  await verifyPosition(positionA);
  await select(b.body,"B");
  await verifyDraft(textB);
  await verifyPosition(positionB);
  assert.ok(Math.abs(positionA.top - positionB.top) > 60);
  report.positions = {A:positionA,B:positionB};
  report.cases.push("Each chat independently restores its unsent draft and original history anchor across A–B–A–B");

  await click('.application-settings-trigger');
  await check('document.querySelector(".application-shell")?.dataset.settingsOpen==="true"', "Open settings over the active chat");
  await click(".settings-dialog header button");
  await check(node(view("agent")) + "?.checkVisibility()", "Return to the active chat");
  await verifyDraft(textB);
  await verifyPosition(positionB);
  report.cases.push("Returning from settings preserves the reading anchor and draft");

  await driver.page.call("Page.reload");
  await check(text(selectors.header,b.body.title), "Keep the selected chat after reload");
  await verifyDraft(textB);
  await select(a.body,"A");
  await verifyDraft(textA);
  await check(node(selectors.sidebar) + ".getBoundingClientRect().width>" + (wide.sidebar.width + 5)
    + " && " + input + ".getBoundingClientRect().height>" + (wide.input.height + 5),
    "Reload keeps the sidebar and composer dimensions");
  report.cases.push("Both drafts, the selected chat and resized controls survive a full renderer reload");

  await viewport(720, 900);
  // Wait for matchMedia and React to finish transferring the sidebar at the breakpoint.
  await driver.evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))");
  const expanded = node(nativeToggle) + "?.getAttribute('aria-expanded')";
  if (await driver.evaluate(expanded + "==='true'")) {
    await click(nativeToggle);
    await check(expanded + "==='false' && !" + node(selectors.drawer) + "?.open", "Close the automatically opened narrow drawer");
  }
  await click(nativeToggle);
  await check(node(selectors.drawer) + "?.open && " + node(selectors.sidebar) + "?.closest('dialog')?.open",
    "Narrow sidebar opens as the real keyboard-aware drawer");
  await geometry("drawer");
  await select(b.body,"B");
  await check("!" + node(selectors.drawer) + "?.open", "Picking a chat closes its narrow drawer");
  await verifyDraft(textB);
  await geometry("narrow");
  report.cases.push("Narrow drawer opens, switches to the right chat, closes, and restores its draft");

  await viewport(1360);
  const folder = path.join(report.out,"project");
  fs.mkdirSync(folder);
  fs.writeFileSync(path.join(folder,"README.md"),"# Owned layout fixture\n");
  const project = await driver.request("/api/v2/projects",{path:folder,confirm:true});
  assert.equal(project.status,200);
  const projectId = project.body.id;
  const c = await driver.request(threadsRoute,{title:"布局迁移工作间会话",projectId});
  assert.equal(c.status,200);
  const scope = await driver.request(threadsRoute + "/" + c.body.id + "/scope",
    {projectId,resourceIds:[project.body.folderResourceId]});
  assert.equal(scope.status,200);
  seedHistory(data,c.body,"C");
  await driver.page.call("Page.reload");
  await check(input + "?.checkVisibility()", "Conversation renderer restored before workroom fixture");
  if (!await driver.evaluate(node(selectors.sidebar) + "?.checkVisibility()")) await click(nativeToggle);
  const group = '[data-project-group="' + projectId + '"]';
  await check(node(group) + "?.checkVisibility()", "The fixture project appears in the conversation sidebar");
  const toggle = group + " .sidebar-project-toggle";
  if (await driver.evaluate(node(toggle) + "?.getAttribute('aria-expanded')==='false'")) await click(toggle);
  await select(c.body,"C");
  const workroomDraft = "工作间原草稿";
  await draft(workroomDraft);
  const beforeDock = await markPosition(0.51);
  await driver.evaluate("void (window.__chatDockNodes={feed:" + feed + ",input:" + input + ",composer:" + node(selectors.composer) + "})");
  const sameNodes = "window.__chatDockNodes.feed===" + feed + " && window.__chatDockNodes.input===" + input
    + " && window.__chatDockNodes.composer===" + node(selectors.composer);

  await click('.surface-navigation [aria-label="工作间"]');
  const dockSelector = view("workbench") + " .workroom-chat-drawer";
  await check(node(dockSelector) + "!==null", "The project workroom supplies a conversation dock");
  if (!await driver.evaluate(node(dockSelector) + "?.checkVisibility()")) await click(".workroom-chat-toggle");
  await check(node(dockSelector + " .workroom-conversation-feed " + selectors.feed) + "?.checkVisibility()"
    + " && " + node(dockSelector + " .workroom-input-host " + selectors.input) + "?.checkVisibility()",
    "The live history and composer move into the actual workroom drawer");
  assert.equal(await driver.evaluate(sameNodes),true,"moving into the workroom must preserve each DOM node");
  await verifyDraft(workroomDraft);
  const dockDraft = workroomDraft + "\n在工作间续写";
  await draft(dockDraft);
  await click('.surface-navigation [aria-label="对话"]');
  await check(node(view("agent") + " " + selectors.feed) + "?.checkVisibility()"
    + " && " + node(view("agent") + " " + selectors.input) + "?.checkVisibility()",
    "The conversation drawer gives both controls back to chat");
  assert.equal(await driver.evaluate(sameNodes),true,"returning from the workroom must reuse each original DOM node");
  await verifyDraft(dockDraft);
  await verifyPosition(beforeDock);
  report.cases.push("The same feed and composer move into the project workroom and back, retaining its draft and reading anchor");

  const history = await driver.request(threadsRoute,{title:"长历史阅读"});
  assert.equal(history.status,200);
  const directory = path.join(data,"runs",history.body.id);
  fs.mkdirSync(directory,{recursive:true});
  const records = [];
  for (let i=1;i<=220;i++) {
    const add = (act,role,text,extra={}) => records.push({
      act,role,text,...extra,seq:records.length+1,run_id:"reading-"+i,turn:1,
      ts:new Date(Date.UTC(2026,11,1,8,0,i)).toISOString(),
    });
    add("user","user","第 "+i+" 轮问题");
    add("agent_thought_chunk","executor",("思考 "+i+" **保留格式**\n\n").repeat(12),
      {sessionUpdate:"agent_thought_chunk",kind:"think"});
    const long = i===101 || i===102;
    add("say","executor","ANSWER_"+i+"\n\n"+(long ? "长回复的下一行\n".repeat(380) : "正文 **内容**\n\n".repeat(4)));
  }
  fs.appendFileSync(path.join(directory,"events.jsonl"),records.map(JSON.stringify).join("\n")+"\n");
  // The initial 500-event response already contains the first several pages.
  report.tailBoundary = {
    path: threadsRoute+"/"+history.body.id+"/events",
    offset: Buffer.byteLength(records.slice(0,-500).map(JSON.stringify).join("\n")+"\n"),
  };
  await driver.evaluate("localStorage.setItem('workbench-v2-legacy-display',JSON.stringify({output:'type',think:'expand'}))");
  await driver.page.call("Page.reload");
  await check(input+"?.checkVisibility()","Reload with completed thoughts");
  if (!await driver.evaluate(node(selectors.sidebar)+"?.checkVisibility()")) await click(nativeToggle);
  await click('[data-conversation-id="'+history.body.id+'"] > button');
  await check(text(selectors.feed,"ANSWER_220"),"Open the latest answer");
  const box = "window.__thought";
  await driver.evaluate(`(()=>{
    const t=${box}=[...document.querySelectorAll('#feed .thought-block')].at(-1);
    t.scrollIntoView({block:'center'}); t.scrollTop=t.scrollHeight;
  })()`);
  await check(box+".scrollTop>0","A completed thought can scroll");
  const wheel = async () => {
    const point = await driver.evaluate(`(()=>{const t=${box},r=t.getBoundingClientRect();
      const x=Math.round(r.left+r.width/2),y=Math.round(r.top+r.height/2);
      return {x,y,inside:t.contains(document.elementFromPoint(x,y))};})()`);
    assert.ok(point.inside);
    await driver.page.call("Input.dispatchMouseEvent",{type:"mouseWheel",x:point.x,y:point.y,deltaX:0,deltaY:-48});
  };
  const before = await driver.evaluate("["+feed+".scrollTop,"+box+".scrollTop]");
  await wheel();
  await check(box+".scrollTop<"+before[1],"Wheel scrolls the thought first");
  assert.equal(await driver.evaluate(feed+".scrollTop"),before[0]);
  await driver.evaluate(box+".scrollTop=0");
  await draft("保持原文和阅读位置");
  await check(box+".isConnected && "+box+".scrollTop===0 && "+feed+".scrollTop==="+before[0],"Typing retains thought and feed");
  await wheel();
  await check(feed+".scrollTop<"+before[0],"Wheel at the thought boundary reaches the conversation");
  report.cases.push("Completed thoughts scroll independently, keep their position on input and hand off the wheel at the edge");

  // Walk both ways. Every previous page must meet the next one without a missing or repeated turn.
  const ids = `[...${feed}.querySelectorAll('article[data-role=user]')].map(n=>Number(n.dataset.historyRun.split('-').at(-1)))`;
  for (const older of [true,false]) {
    const seen = new Set(), answers = new Set();
    for (;;) {
      const runs = await driver.evaluate(ids);
      assert.ok(runs.length);
      assert.ok(runs.every((n,i)=>n===runs[0]+i));
      if (seen.size) assert.ok(runs.some(n=>seen.has(n)),"Adjacent pages share a reading anchor");
      runs.forEach(n=>seen.add(n));
      const bodies = await driver.evaluate(`[...${feed}.querySelectorAll('.msg.agent .body')].map(n=>n.textContent.match(/ANSWER_(\\d+)/)?.[1]).filter(Boolean)`);
      bodies.forEach(n=>answers.add(n));
      const end = older ? runs[0] : runs.at(-1);
      if (end===(older?1:220)) break;
      await driver.evaluate(`(()=>{const f=${feed};f.scrollTop=${older?"0":"f.scrollHeight"};
        f.dispatchEvent(new WheelEvent("wheel",{deltaY:${older?-10:10},bubbles:true}));})()`);
      await check(ids+".at("+(older?0:-1)+")"+(older?"<":">")+end,"Advance through long history");
    }
    assert.equal(seen.size,220);
    assert.equal(answers.size,220);
  }
  await verifyDraft("保持原文和阅读位置");
  report.cases.push("All 220 turns remain reachable in both directions after paging long thoughts and answers");
  await click(".history-rail-control[aria-label='本轮角色进度']");
  const progress = 'dialog[open][aria-label="本轮角色进度"]';
  await check(node(progress+" .turn-progress-step")+"?.checkVisibility()", "Open progress after paging");
  await click(progress+" .tool-title-close");
  await check("!"+node(progress),"Return from progress to the conversation");
  await verifyDraft("保持原文和阅读位置");
  report.cases.push("Opening progress for the first time after paging shows the current steps and retains the draft");

  // The reader is in the first answer while a new reply pushes it past the line budget.
  const reading = await driver.request(threadsRoute,{title:"阅读时收到新答复"});
  assert.equal(reading.status,200);
  const file = path.join(data,"runs",reading.body.id,"events.jsonl");
  fs.mkdirSync(path.dirname(file),{recursive:true});
  let seq = 0;
  const answer = i => "REPLY_"+i+"\n\n"+"正文 **内容**\n\n".repeat(5)+"END_"+i;
  function append(i, thoughts = 1, paragraphs = 12) {
    const rows = [];
    const add = (act,role,text) => rows.push({act,role,text,seq:++seq,turn:1,run_id:"reading-tail-"+i,at:Date.now()/1000});
    add("user","user","阅读测试第 "+i+" 问");
    for (let j=0;j<thoughts;j++) add("agent_thought_chunk","executor",thoughts>1?"思考中。":"思考段落\n\n".repeat(paragraphs));
    add("say","executor",answer(i));
    fs.appendFileSync(file,rows.map(JSON.stringify).join("\n")+"\n");
  }
  for (let i=1;i<=10;i++) append(i);
  await driver.evaluate("localStorage.setItem('workbench-v2-legacy-display',JSON.stringify({output:'type',think:'collapse'}))");
  await driver.page.call("Page.reload");
  await check(input+"?.checkVisibility()","Reload for folded thoughts");
  await click('[data-conversation-id="'+reading.body.id+'"] > button');
  await check(text(selectors.feed,"END_10"),"The initial answers loaded");
  const first = "window.__readingAnswer";
  await driver.evaluate("(()=>{const b="+first+"="+feed+".querySelector('.msg.agent .body');"+
    "b.scrollIntoView({block:'center'});getSelection().selectAllChildren(b.querySelector('p'))})()");
  await check("getSelection().toString()==='REPLY_1'","Select text inside the first reply");
  const position = await driver.evaluate(feed+".scrollTop");
  append(11);
  await check(node(".composer-latest")+"?.checkVisibility()","Notify about the new answer without replacing the selection");
  assert.equal(await driver.evaluate("getSelection().toString()"),"REPLY_1");
  assert.equal(await driver.evaluate(feed+".scrollTop"),position);
  // Capture the Markdown at the clipboard boundary without touching the user's clipboard.
  await driver.evaluate("(()=>{Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async s=>window.__copy=s}});"+
    first+".closest('article').querySelector('[aria-label=\"复制 Markdown 原文\"]').click();delete navigator.clipboard})()");
  assert.equal(await driver.evaluate("window.__copy"),answer(1));
  await click(".composer-latest");
  const atBottom = feed+".scrollHeight-"+feed+".scrollTop-"+feed+".clientHeight < 2";
  await check(text(selectors.feed,"END_11")+" && "+atBottom,"Return to the actual latest reply");
  append(12,510);
  await check(text(selectors.feed,"END_12")+" && "+atBottom,"Keep following while a long thought arrives in two pages");
  report.cases.push("An incoming reply preserves selected text and Markdown copy, returning to the bottom resumes following");

  const jump = async i => {
    await click('.history-rail-mark[aria-label*="阅读测试第 '+i+' 问"]');
    await check(text(selectors.feed,"END_"+i),"A jump to the question includes its answer without a manual scroll");
    await check("(()=>{const f="+feed+",r=f.getBoundingClientRect();return [...f.querySelectorAll('.msg.agent .body')].some(n=>"+
      "n.innerText.includes('END_"+i+"')&&n.getBoundingClientRect().top<r.bottom&&n.getBoundingClientRect().bottom>r.top)})()",
      "The requested reply is in view");
  };
  await jump(5);
  await click('.history-rail-control[aria-label="回到最新轮次"]');
  await check(text(selectors.feed,"END_12")+" && "+atBottom,"Return from the older question");
  for (let i=13;i<=22;i++) append(i);
  append(23,1,180);
  await check(text(selectors.feed,"END_23")+" && "+atBottom,"Receive the next replies");
  await driver.page.call("Page.reload");
  await check(text(selectors.feed,"END_23"),"Reload with only the last 500 events cached");
  assert.equal(await driver.evaluate(text(selectors.feed,"END_12")),false);
  await jump(12);
  report.cases.push("History navigation lands on the requested reply even when more than 500 thought events precede it");
  await jump(20);
  await driver.evaluate(feed+".dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:120}))");
  await check(text(selectors.feed,"END_21")+" && "+text(selectors.feed,"END_20"),"Keep the overlap at a narrow tail");
  await driver.evaluate(feed+".scrollTop="+feed+".scrollHeight;"+feed+".dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:120}))");
  await check(text(selectors.feed,"END_23")+" && "+atBottom+" && !"+node(".composer-latest"),"Follow after reading the intervening replies");
  report.cases.push("A long final thought does not skip intervening replies on the first wheel after a jump");

  // One folded execution can span several API pages. It must not displace
  // the only answer while the user scrolls towards the preceding question.
  append(24,4050);
  await driver.page.call("Page.reload");
  await check(text(selectors.feed,"END_24"),"Open the answer after a long folded execution",20000);
  const earlier=text(selectors.feed,"END_23");
  const later=text(selectors.feed,"END_24");
  await driver.evaluate("window.__blank=false; window.__watch=new MutationObserver(()=>{if(!("+earlier+"||"+later+"))window.__blank=true});"+
    "window.__watch.observe("+feed+",{childList:true,subtree:true});"+
    feed+".scrollTop=0;"+feed+".dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:-100}))");
  await check(earlier,"A single scroll crosses the folded activity and reaches the preceding answer");
  assert.equal(await driver.evaluate("window.__watch.disconnect();window.__blank"),false,"A folded process must not displace all answers");
  assert.ok(await driver.evaluate(later),"Keep the answer on the far side of the fold");
  await click(".history-rail-control[aria-label='回到最新轮次']");
  await check(later+" && "+atBottom,"Return to the latest answer");
  assert.equal(await driver.evaluate("document.documentElement.dataset.interfaceMode || 'normal'"),mode);
  report.cases.push("Scrolling over 4050 folded thought chunks keeps the answer visible and reaches the preceding turn");
}

function compareGeometry(actual, expected) {
  const changes = [];
  for (const [name, shapes] of Object.entries(expected)) {
    for (const [target, values] of Object.entries(shapes)) {
      assert.ok(actual[name]?.[target], "Snapshot from earlier layout is missing: " + name + "/" + target);
      for (const [key, before] of Object.entries(values)) {
        const after = actual[name][target][key];
        if (typeof before === "number" ? Math.abs(before - after) > 3 : before !== after) {
          changes.push({name,target,key,before,after});
        }
      }
    }
  }
  return changes;
}

async function run() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_CHAT_LAYOUT_RUNS || os.tmpdir(),"modot-chat-layout-"));
  const report = {out, source, geometry:{}, cases:[], passed:false};
  const data = path.join(out,"data");
  const {findPython} = require(path.join(source,"desktop","find-python.cjs"));
  const python = findPython()?.exe;
  assert.ok(python, "Set HARNESS_PYTHON to the real bundled or development Python");
  const driver = new Driver({
    exe:process.env.HARNESS_ELECTRON || path.join(source,"desktop/node_modules/electron/dist/electron.exe"),
    out, entry:__filename,
    env:{
      HARNESS_DATA:data, HARNESS_UI:"v2", HARNESS_PYTHON:python,
      HARNESS_SANDBOX_LIFECYCLE_ROOT:path.join(out,"lifecycle"),
      HARNESS_GIT:process.env.HARNESS_GIT, HARNESS_BASE_URL:"http://127.0.0.1:9/v1",
      HARNESS_MODEL:"not-configured", HARNESS_API_KEY:"",
      PYTHONUTF8:"1", PYTHONDONTWRITEBYTECODE:"1",
      MODOT_CHAT_LAYOUT_SOURCE:source, MODOT_CHAT_LAYOUT_OUTPUT:out,
    },
  });
  try {
    await driver.start();
    await exercise(driver,data,report);
    await driver.close();
    report.offscreen = JSON.parse(fs.readFileSync(path.join(out,"offscreen.json"),"utf8"));
    const firstRead = report.offscreen.firstOlderRead[report.tailBoundary.path];
    assert.equal(firstRead,report.tailBoundary.offset,"Read earlier records from the cached boundary without re-fetching visible history");
    report.cases.push("Opening older pages consumes cached events before requesting the adjacent history");
    assert.ok(report.offscreen.windows.length);
    assert.ok(report.offscreen.windows.every(window => window.offscreen && !window.visible));
    assert.equal(report.offscreen.shown+report.offscreen.nativeDialogs+report.offscreen.sends,0);
    report.cases.push("The real Electron fixture sends no messages and shows no window or native dialogue");
    if (process.env.MODOT_CHAT_LAYOUT_BASELINE) {
      const baseline = JSON.parse(fs.readFileSync(process.env.MODOT_CHAT_LAYOUT_BASELINE,"utf8"));
      assert.ok(baseline.passed, "layout comparison requires a passing baseline run");
      report.layoutChanges = compareGeometry(report.geometry,baseline.geometry);
      assert.deepEqual(report.layoutChanges, [], "A measured conversation layout or style differs from the baseline");
      report.cases.push("Wide, resized and narrow geometries and key styles match the baseline");
    }
    report.passed = true;
  } catch (error) {
    report.error = error.stack;
    console.error(error);
    process.exitCode = 1;
  } finally {
    await driver.abort();
    const destination = path.join(out,"result.json");
    fs.writeFileSync(destination, JSON.stringify(report,null,2));
    for (const item of report.cases) console.log("PASS " + item);
    console.log(destination);
  }
}

if (process.versions.electron && process.type === "browser") mountDesktop();
else run().catch(error => {console.error(error);process.exitCode=1;});
