// 离屏回归。每个入口使用独立会话，交回后读取点击才产生的内容，重开同一 URL 无法通过。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");
const { Driver, connect, wait } = require("./electron_cdp.cjs");

const page = `<!doctype html><meta charset="utf-8"><title>收件箱 A</title>
  <button style="margin:65px 90px;padding:12px" onclick="document.querySelector('p').textContent='MAIL_'+performance.timeOrigin">第二封邮件</button>
  <p>未读</p>`;

async function openManually(driver, route, url) {
  await driver.click("新标签页");
  if (route === "browser") await wait(() => driver.click("浏览器"));
  const scope = route === "browser" ? ".browser-pane" : ".side-start";
  await wait(() => driver.evaluate(`(() => {
    const input = [...document.querySelectorAll('${scope} input[aria-label="网页地址"]')].find(e=>e.checkVisibility());
    if (!input) return false;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,${JSON.stringify(url)});
    input.dispatchEvent(new Event('input',{bubbles:true}));
    input.form.requestSubmit();
    return true;
  })()`));
  await wait(() => driver.evaluate(`[...document.querySelectorAll(".browser-pane h2")].some(e=>e.checkVisibility() && e.textContent==='收件箱 A')`));
}

async function findPage(driver, url) {
  const pages = await fetch(`http://127.0.0.1:${driver.cdpPort}/json/list`).then(r => r.json());
  return pages.find(t => t.url === url);
}

async function readPage(driver, url, expression, userGesture = false) {
  const target = await findPage(driver, url);
  assert.ok(target, `Original page no longer exists: ${url}`);
  const tab = await connect(target.webSocketDebuggerUrl);
  try {
    const {result, exceptionDetails} = await tab.call("Runtime.evaluate", {expression, userGesture, awaitPromise:true, returnByValue:true});
    assert.ok(!exceptionDetails, exceptionDetails?.text);
    return result.value;
  } finally { tab.socket.close(); }
}

// 模型收到动作回执后再采样半秒。只测这次按下的按钮，不能用上次出现过的标记代替。
async function verifyPointer(driver, url, label) {
  const sample = await readPage(driver, url, `(async () => {
    const start = performance.now();
    let samples = 0;
    let point;
    do {
      const host = document.querySelector('#__modot_sim_focus_root');
      const cursor = host?.shadowRoot?.querySelector('.cursor');
      const box = host?.shadowRoot?.querySelector('.box');
      if (host?.dataset.stage !== 'acted' || !cursor?.checkVisibility() || !box?.checkVisibility()
        || !cursor.textContent.includes(${JSON.stringify(label)})) return {missing:true, samples};
      const r = document.querySelector('button').getBoundingClientRect();
      const b = box.getBoundingClientRect();
      const x = parseFloat(cursor.style.left), y = parseFloat(cursor.style.top);
      const center = [r.left + r.width / 2, r.top + r.height / 2];
      point = {x, y, center};
      if (Math.abs(center[0]-x)>1 || Math.abs(center[1]-y)>1 ||
          ['left','top','width','height'].some(k=>Math.abs(b[k]-r[k])>1) ||
          document.elementFromPoint(x,y)?.tagName !== 'BUTTON') return {misaligned:true, point};
      samples++;
      await new Promise(resolve => setTimeout(resolve, 25));
    } while (performance.now()-start < 500);
    return {samples, point, elapsed:performance.now()-start};
  })()`);
  assert.ok(sample?.samples >= 2 && sample.elapsed >= 500, JSON.stringify(sample));
  return sample;
}

// 同一个链接从浏览器和新标签页地址栏打开时，原页面分别属于浏览器下拉框和独立侧栏页签。
async function verifyPopup(driver, route, origin, openThread) {
  const parent = origin + "/a", child = origin + "/b";
  const browser = route === "popup-browser";
  await openManually(driver, browser ? "browser" : "address", parent);
  const draft = await readPage(driver, parent, "document.querySelector('input').value='草稿-'+performance.timeOrigin");
  const visible = url => driver.evaluate(`[...document.querySelectorAll('.browser-pane')].some(p =>
    p.checkVisibility() && p.querySelector('input').value===${JSON.stringify(url)} && !p.querySelector('[role=alert]'))`);
  // 原网页在后台触发新窗口时，不能借当前会话接收。
  if (!browser) {
    const other = await driver.request("/api/v2/conversations/threads",{title:"另一个会话"});
    assert.equal(other.status,200);
    await wait(()=>driver.click("另一个会话"));
    await wait(async()=>!(await visible(parent)));
  }
  await readPage(driver, parent, "document.querySelector('a').click()", true);
  await wait(()=>readPage(driver,child,"document.title==='状态页 B'"),8000);
  if (!browser) {
    assert.equal(await visible(child),false);
    await openThread();
  }
  await wait(()=>visible(child),8000);
  const select = async index => {
    if (!browser) await driver.click(index ? "浏览器" : new URL(parent).host);
    else await driver.evaluate(`(() => {
      const tabs=document.querySelector('select[aria-label="切换已打开网页"]');
      tabs.selectedIndex=${index};
      tabs.dispatchEvent(new Event("change",{bubbles:true}));
    })()`);
    await wait(()=>visible(index ? child : parent),5000);
  };
  await select(0);
  assert.equal(await readPage(driver,parent,"document.querySelector('input').value"),draft);
  await select(1);
  if (browser) await driver.click("关闭当前网页标签");
  else await readPage(driver,child,"setTimeout(()=>window.close(),0)");
  await wait(async()=>!(await findPage(driver,child)),5000);
  await wait(async()=>!(await visible(child)),5000);
  assert.equal(await driver.evaluate("[...document.querySelectorAll('.browser-pane [role=alert]')].some(e=>e.checkVisibility())"),false);
  if (!browser && !(await visible(parent))) await select(0);
  await wait(()=>visible(parent),5000);
  assert.equal(await readPage(driver,parent,"document.querySelector('input').value"),draft);
}

async function run(route) {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "modot-handoff-" + route + "-"));
  let pending = "start", tabA, button, marker, failure;
  const facts = {route};
  const popup = route.startsWith("popup-");
  const restart = route === "restart" || route === "restartAside";
  const question = "请核对第二封邮件，交给我操作后回读。";
  const closedAnswer = "原页面已关闭，需要我重新打开吗？";
  let returned = false, operationId, pageLoads = 0, childLoads = 0;
  const interruption = {
    aside: ["你还在线吗？", "aside"],
    restartAside: ["你还在线吗？", "aside"],
    switch: ["先替我想一句咖啡店开场白。", "new"],
    related: ["刚才为什么点那里？只解释，我还在操作。", "resume:1"],
    during: ["你等我时可以先告诉我是否在线吗？", "aside"],
    second: ["再开一个状态页，也交给我核对。", "new"],
  }[route];
  let answerAside, tabB, secondId;
  const hasFocus = "!!document.querySelector('#__modot_sim_focus_root')";
  const server = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      if (req.url === "/a") pageLoads++;
      if (req.url === "/b") childLoads++;
      if (req.url.startsWith("/v1/")) return res.end(JSON.stringify({data:[{id:"fixture"}]}));
      res.setHeader("Content-Type","text/html; charset=utf-8");
      return res.end(req.url === "/b" ? "<title>状态页 B</title>状态页"
        : popup ? '<title>收件箱 A</title><input><a target="_blank" href="/b">状态页</a>' : page);
    }
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const {messages} = JSON.parse(raw);
    const reply = (delta, finish_reason) => {
      const packet = {id:"handoff-"+pending, choices:[{index:0,delta:{role:"assistant",...delta},finish_reason}]};
      res.writeHead(200, {"Content-Type":"text/event-stream"});
      res.end("data: "+JSON.stringify(packet)+"\n\ndata: [DONE]\n\n");
    };
    const call = (id, name, args) => {
      pending = id;
      reply({tool_calls:[{id,index:0,type:"function",function:{name,arguments:JSON.stringify(args)}}]}, "tool_calls");
    };
    const say = content => reply({content}, "stop");
    const clickMail = () => call("click","desktop_act",{
      target_id:tabA,action:"invoke",element_id:button,highlight_label:"点开第二封",
    });
    try {
      const last = messages.findLast(m=>m.role==="tool");
      const result = last && JSON.parse(last.content);
      if (last?.tool_call_id === "handoff") {
        if (operationId) assert.equal(result.operationId, operationId);
        else operationId = result.operationId;
      }
      if (pending === "handoff" && interruption && !returned &&
          messages.some(m => m.role === "user" && m.content.includes(interruption[0]))) {
        facts.interruption = interruption[1];
        if (route === "second") return call("loadOther","use_tool_group",{group:"desktop", _modot_task:"new"});
        if (route === "during") await new Promise(resolve => { answerAside = resolve; });
        return say("[[task:" + interruption[1] + "]]\n插话已收到");
      }
      switch (pending) {
        case "loadOther": return call("openOther","desktop_open_page",{url:origin+"/b"});
        case "openOther":
          tabB = result.targetId;
          assert.ok(tabB && tabB !== tabA);
          return call("waitOther","desktop_request_input",{target_id:tabB,mode:"human_step",reason:"请核对状态页"});
        case "waitOther": {
          assert.ok(secondId && facts.originalPage);
          const update = messages.findLast(m => typeof m.content === "string" &&
            m.content.startsWith("[context-update:awaited-project-results:"));
          const results = JSON.parse(update.content.split("\n").at(-1)).values.results;
          assert.equal(results[secondId]?.targetId,tabB);
          assert.equal(results[operationId],undefined);
          return call("checkOther","desktop_observe",{target_id:tabB});
        }
        case "checkOther":
          assert.ok(result.pageText.includes("状态页"));
          facts.otherPage = true;
          return say("状态页已核对");
        case "start": return call("load","use_tool_group",{group:"desktop"});
        case "load": return route === "model" ? call("open","desktop_open_page",{url}) : call("list","desktop_list_targets",{});
        case "open":
        case "list":
          tabA = route === "model" ? result.targetId : result.targets.find(t=>t.url===url)?.targetId;
          assert.match(tabA, /^tab:/);
          return call("inspect","desktop_observe",{target_id:tabA});
        case "inspect":
          button = result.controls.find(c=>c.name==="第二封邮件")?.elementId;
          assert.ok(button);
          if (route === "model") return call("openB","desktop_open_page",{url:origin+"/b"});
          return clickMail();
        case "openB":
          await wait(()=>driver.evaluate(`document.querySelector('.browser-pane input')?.value===${JSON.stringify(origin+"/b")}`));
          await driver.evaluate(`(() => {
            const tabs = document.querySelector('select[aria-label="切换已打开网页"]');
            tabs.value=${JSON.stringify(tabA.slice(4))};
            tabs.dispatchEvent(new Event("change",{bubbles:true}));
          })()`);
          await wait(visibleA);
          // 保持模型上一次目标为 B，直接用已有的 A 按钮编号点击，先观察 A 会掩盖清理顺序错误。
          return clickMail();
        case "click":
          assert.equal(result.ok,true);
          facts.pointer = await verifyPointer(driver,url,"点开第二封");
          if (route === "model") {
            assert.equal(await readPage(driver, origin+"/b", hasFocus),false);
            facts.oldFocusCleared = true;
          }
          return call("read","desktop_observe",{target_id:tabA});
        case "read":
          marker = result.pageText.match(/MAIL_[0-9.]+/)[0];
          return call("handoff","desktop_request_input",{target_id:tabA,mode:"human_step",reason:"请核对原页"});
        case "handoff":
          assert.ok(returned, "交还前主循环不应继续询问模型");
          assert.ok(operationId);
          const update = messages.findLast(m => typeof m.content === "string" &&
            m.content.startsWith("[context-update:awaited-project-results:"));
          const receipt = update && JSON.parse(update.content.split("\n").at(-1)).values.results[operationId];
          assert.equal(receipt?.observedFacts?.resumedBy, "user_button", "交还后首次请求缺少本次接手结果");
          assert.equal(receipt.targetId, tabA);
          assert.equal(facts.resumed, undefined, "交还只应触发一次续跑");
          if (interruption) {
            assert.ok(messages.some(m=>m.role === "tool" && m.tool_call_id === "handoff"), "应恢复原任务的工具历史");
            assert.ok(!messages.some(m=>m.content?.includes("插话已收到")), "不要带入插话的答复");
          }
          facts.resumed = true;
          if (restart) {
            assert.ok(messages.some(m=>m.role === "user" && m.content.includes(question)), "恢复时缺少原问题");
            assert.ok(messages.some(m=>m.role === "tool" && m.content.includes(marker)), "恢复时缺少原页的实际内容");
            assert.equal(receipt.ok, false);
            assert.equal(receipt.errorCode, "window_closed");
            assert.equal(receipt.observedFacts.windowClosed, true);
            facts.closed = receipt.errorCode;
            return say(closedAnswer);
          }
          assert.equal(receipt.ok, true);
          return call("readAgain","desktop_observe",{target_id:tabA});
        case "readAgain":
          assert.equal(result.ok,true,result.errorCode);
          assert.ok(result.pageText.includes(marker));
          facts.originalPage = true;
          return say("读回成功 " + marker);
      }
    } catch (err) { failure = err; say("HANDOFF_FAILED"); }
  });
  server.listen(0,"127.0.0.1");
  await once(server, "listening");
  const origin = "http://127.0.0.1:" + server.address().port, url = origin + "/a";
  const models = path.join(out,"models.json");
  fs.writeFileSync(models,JSON.stringify({version:1,main:"test",profiles:[
    {id:"test",name:"fixture",base_url:origin+"/v1",api_key:"fixture-only",model:"fixture"}
  ]}));
  const newDriver = () => new Driver({
    exe:process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron"),out,
    entry:require.resolve("./test_builtin_browser_zero_start_electron.cjs"),
    env:{HARNESS_MODELS:models,HARNESS_DATA:path.join(out,"data"),HARNESS_PYTHON:process.env.HARNESS_PYTHON,HARNESS_GIT:process.env.HARNESS_GIT},
  });
  let driver = newDriver();
  const visibleA = () => driver.evaluate(`[...document.querySelectorAll('.browser-pane')].some(p=>
    p.checkVisibility() && p.querySelector('.browser-content')?.checkVisibility() &&
    p.querySelector('input')?.value===${JSON.stringify(url)} && !p.querySelector('[role=alert]'))`);
  try {
    await driver.start();
    const title = "接手回归 " + route;
    const thread = await driver.request("/api/v2/conversations/threads",{title,permissionMode:"auto",sandboxDraft:false});
    assert.equal(thread.status,200);
    const openThread = () => wait(()=>driver.evaluate(`(() => {
      const btn = [...document.querySelectorAll('button')].find(b=>b.textContent.includes(${JSON.stringify(title)}));
      if (!btn) return false;
      btn.click();return true;
    })()`));
    await openThread();
    if (popup) {
      await verifyPopup(driver,route,origin,openThread);
      assert.equal(pageLoads,1);
      assert.equal(childLoads,1);
      const history = fs.readFileSync(path.join(out,"data","browser-history.jsonl"),"utf8").trim().split("\n").map(JSON.parse);
      const opened = history.filter(e=>e.operation==="open");
      assert.deepEqual(opened.map(e=>e.url),[url,origin+"/b"]);
      assert.equal(opened[1].openerId,opened[0].id);
      assert.ok(history.every(e=>e.actor==="human"));
      console.log("POPUP_HANDOFF_PASS",JSON.stringify({route,pageLoads,childLoads}));
      return;
    }
    if (route !== "model") await openManually(driver, interruption || restart ? "browser" : route, url);
    await driver.type(question);
    await wait(()=>driver.evaluate("(()=>{const b=document.querySelector('#go');if(!b||b.disabled)return false;b.click();return true})()"));
    await wait(()=>failure || driver.evaluate("document.querySelector('.bg-tasks-dock')?.textContent.includes('我操作完了，继续')"),40000);
    if (failure) throw failure;
    await wait(visibleA,5000);
    const state = await driver.evaluate(`window.workbench.browser({operation:"state",id:${JSON.stringify(tabA.slice(4))}})`);
    assert.equal(state.open,true);
    assert.equal(state.url,url);
    assert.equal(await readPage(driver, url, hasFocus),false);
    facts.clearedAtHandoff = true;
    const dir = path.join(out,"data","runs",thread.body.id);
    const checkpoint = () => JSON.parse(fs.readFileSync(path.join(dir,"session.json"),"utf8"));
    const waitId = async () => (await driver.request("/api/v2/desktop/waits?conversationId="+thread.body.id))
      .body.waits.find(w => w.state === "running" && w.until === "user_resumed")?.id;
    operationId = await wait(waitId);
    await wait(()=>checkpoint().taskInput?.suspendedOperation === operationId);
    if (interruption) {
      await driver.type(interruption[0]);
      await wait(()=>driver.evaluate("(()=>{const b=document.querySelector('#go');if(!b||b.disabled)return false;b.click();return true})()"));
      if (route === "second") {
        await wait(()=>failure || driver.evaluate("document.querySelectorAll('.desktop-receipt-notice button:enabled').length===2"),20000);
        secondId = await waitId();
        assert.notEqual(secondId,operationId);
        pending = "handoff";
      } else if (route === "during") await wait(()=>failure || answerAside,18000);
      else await wait(()=>failure || driver.evaluate("document.body.innerText.includes('插话已收到') && !document.querySelector('#stop')"),18000);
      if (failure) throw failure;
      assert.equal(facts.interruption, interruption[1]);
      if (!secondId) assert.equal(await waitId(), operationId, "插话不能代替用户交还");
    }
    if (restart) {
      // 只中断这次启动的测试进程树，保留它的临时数据根，确保没有正常关机保存的机会。
      const child = driver.child;
      assert.ok(child.pid && child.exitCode === null && child.signalCode === null);
      const killed = require("node:child_process").spawnSync("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], {windowsHide:true});
      assert.equal(killed.status, 0, killed.stderr?.toString());
      await wait(()=>child.exitCode !== null || child.signalCode !== null);
      await driver.abort();
      driver = newDriver();
      await driver.start();
      await openThread();
      await wait(()=>driver.evaluate("document.querySelector('.bg-tasks-dock')?.textContent.includes('我操作完了，继续')"));
      assert.equal(await waitId(), operationId);
    }
    returned = true;
    if (secondId) {
      await driver.evaluate("Array.from(document.querySelectorAll('.desktop-receipt-notice')).find(el=>el.textContent.includes('请核对原页')).querySelector('button').click()");
      await wait(()=>failure || driver.evaluate("document.body.textContent.includes('读回成功') && !document.querySelector('#stop')"),18000);
      if (failure) throw failure;
      assert.ok(facts.originalPage);
      assert.equal(await driver.evaluate("document.querySelectorAll('.desktop-receipt-notice button:enabled').length"),1);
      pending = "waitOther";
    }
    await driver.click("我操作完了，继续");
    answerAside?.();
    if (interruption) await wait(()=>failure || facts.resumed,20000);
    const expected = restart ? closedAnswer : "读回成功 "+marker;
    await wait(()=>failure || driver.evaluate(`document.body.textContent.includes(${JSON.stringify(expected)}) && !document.body.textContent.includes("等待你操作") && !document.body.textContent.includes("当前正在等待你接手")`),40000);
    if (failure) throw failure;
    if (restart) {
      assert.equal(facts.closed, "window_closed");
      assert.equal(pageLoads, 1, "模型没有要求重开，宿主不应自动加载旧网址");
      const pages = await fetch("http://127.0.0.1:"+driver.cdpPort+"/json/list").then(r=>r.json());
      assert.ok(!pages.some(t=>t.url===url), "宿主不能代替模型重开网页");
      assert.equal(await driver.evaluate("document.body.textContent.includes('用户已完成交接并继续执行')"), false);
    } else assert.ok(facts.originalPage);
    const session = checkpoint();
    assert.equal(session.taskInput.suspendedOperation, undefined);
    assert.equal(session.dialogueTasks?.handoffs?.[operationId], undefined);
    if (interruption || restart) {
      if (secondId) assert.ok(facts.otherPage);
      else if (interruption) assert.ok(await driver.evaluate("document.body.textContent.includes('插话已收到')"));
      const waitRow = JSON.parse(fs.readFileSync(path.join(dir,"desktop-waits",(secondId||operationId)+".json"),"utf8"));
      assert.equal(session.taskInput.id,waitRow.taskId);
      assert.equal(session.taskInput.revision,1);
      assert.equal(waitRow.reconciledEvent,true);
      const events = fs.readFileSync(path.join(dir,"events.jsonl"),"utf8").trim().split("\n").map(JSON.parse);
      if (restart) assert.equal(events.filter(e=>e.act==="tool" && e.tool==="desktop_act").length, 1, "不能自动重放旧操作");
      assert.equal(events.filter(e => e.act === "user").length, interruption ? 2 : 1, "交还不能凭空增加一条用户消息");
      for (const id of [operationId, secondId].filter(Boolean)) {
        const actions = events.filter(e=>e.act==="action" && e.operationId===id);
        assert.equal(actions.filter(e=>e.state==="completed").length, restart ? 0 : 1);
        if (restart) {
          assert.equal(actions.filter(e=>e.state==="failed").length, 1);
          assert.equal(actions.at(-1).desktopMeta.observedFacts.windowClosed, true);
          assert.equal(waitRow.result.errorCode, "window_closed");
        }
        assert.equal(actions.at(-1).run_id, actions[0].run_id);
      }
      if (route === "switch") assert.ok(Object.values(session.dialogueTasks.tasks).some(r=>r.title.includes("咖啡店")));
    }
    console.log("HANDOFF_PASS", JSON.stringify(facts));
  } finally {
    await driver.abort();
    server.close();
  }
}

(async () => {
  if (!process.argv.includes("--popup")) {
    for (const route of ["second","related","aside","switch","during","browser","address","model","restart","restartAside"]) await run(route);
  }
  for (const route of ["popup-browser","popup-address"]) await run(route);
})().catch(e=>{console.error(e);process.exitCode=1;});
