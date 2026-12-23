// node tools/test_browser_loading_observe_electron.cjs
// 真正换页后，按钮已经可用，图片请求仍挂起。观察和点击不能等待整页 load。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { once } = require("node:events");

if (!process.versions.electron) {
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "modot-observe-loading-"));
  const env = { ...process.env, HARNESS_START_HIDDEN: "1" };
  delete env.ELECTRON_RUN_AS_NODE;
  try {
    const run = spawnSync(exe, ["--user-data-dir=" + profile, __filename], {
      env, windowsHide: true, stdio: "inherit", timeout: 30000,
    });
    if (run.error) throw run.error;
    process.exitCode = run.status ?? 1;
  } finally {
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5 });
  }
} else {
  const { app, BrowserWindow } = require("electron");
  process.on("uncaughtException", error => { console.error(error.stack); app.exit(1); });
  app.setPath("userData", app.commandLine.getSwitchValue("user-data-dir"));
  app.commandLine.appendSwitch("no-proxy-server");
  app.whenReady().then(() => check(BrowserWindow)).then(
    () => app.exit(0),
    error => { console.error(error); app.exit(1); },
  );
}

async function timed(label, work) {
  const start = performance.now();
  let timer;
  try {
    return await Promise.race([
      work,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(Error(label + " did not finish within 4s")), 4000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
    console.log(label, Math.round(performance.now() - start), "ms");
  }
}

async function check(BrowserWindow) {
  let image;
  const hits = [], records = [];
  const server = http.createServer((req, res) => {
    if (req.url === "/slow.png") {
      image = res;
      server.emit("image-request");
      return; // 只在断言全部结束后释放，不能靠图片下载碰巧结束让测试通过。
    }
    if (req.url === "/switch") {
      server.emit("switch-request", res);
      return;
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    if (req.url === "/tickets") return res.end(`<!doctype html><title>Tickets</title>
      <a id="anchor" href="/target" target="_blank">Link</a>
      <button id="script" onclick="window.open('/js')">Script</button>
      <form method="post" action="/order" target="_blank"><input name="qty" value="7"><button id="submit">Order</button></form>`);
    if (["/target","/js","/order"].includes(req.url)) {
      hits.push(req.method + " " + req.url);
      let body = "";
      req.on("data",chunk=>body+=chunk);
      req.on("end",()=>res.end("<title>Child</title>Received " + req.url + " " + body));
      return;
    }
    res.end(req.url === "/new"
      ? `<!doctype html><title>New</title><body style="background:lime">
         <button id="go" onclick="this.textContent='Clicks '+(++count)">New action</button>
         <script>let count = 0</script><img src="/slow.png">`
      : `<!doctype html><title>Old</title><body style="background:red"><a href="/new">Old action</a>`);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const origin = "http://127.0.0.1:" + server.address().port;
  const host = new BrowserWindow({ show: false, width: 960, height: 740 });
  const browser = require("../desktop/browser-view.cjs")({
    getWindow: () => host, record: row => records.push(row),
    onAgentTabOpened(info) {
      if (info.updateOnly) server.emit("child-ready", info);
      if (info.closed) server.emit("child-closed", info);
    },
  });
  try {
    await host.loadURL("about:blank");
    const source = await browser.cdpOpen({ url: origin + "/tickets", conversationId:"tickets" });
    await browser.command({operation:"bounds",id:source.tabId,x:0,y:0,width:800,height:600,visible:true,active:true});
    const parent = await browser.cdpObserve(source.tabId);
    // 先截图会触发隐藏页绘制，掩盖首次按坐标点击只收到移动事件的问题。
    assert.equal(parent.image, undefined);
    for (const [aid, route] of [["anchor","/target"],["script","/js"],["submit","/order"],["coordinate","/target"]]) {
      const loaded = once(server, "child-ready");
      const control = parent.controls.find(c=>c.aid===(aid==="coordinate"?"anchor":aid));
      const [x,y,w,h] = control.bounds;
      const result = await browser.cdpAct(source.tabId, aid==="coordinate"
        ? {input_steps:[{action:"click_at",x:x+w/2,y:y+h/2}]}
        : { action:"invoke", element_id:control.elementId });
      assert.ok(result.openedTab, "No popup after " + aid + ": " + JSON.stringify(result));
      const [child] = await timed("popup " + aid, loaded);
      assert.equal(result.openedTab?.targetId, "tab:" + child.tabId, JSON.stringify(result));
      assert.equal(child.conversationId, "tickets");
      assert.equal(child.url, origin + route);
      const page = await browser.cdpObserve(child.tabId);
      assert.equal(page.pageText, "Received " + route + (aid==="submit" ? " qty=7" : ""));
      assert.ok(records.some(r=>r.operation==="open" && r.id===child.tabId && r.actor==="agent" && r.openerId===source.tabId));
      assert.equal(BrowserWindow.getAllWindows().length,1);
      if (aid==="script") {
        const closed = once(server,"child-closed");
        const wc = host.contentView.children.find(v=>v.webContents?.getURL()===child.url).webContents;
        await wc.mainFrame.executeJavaScript("setTimeout(()=>window.close(),0);true");
        const [gone] = await timed("script close",closed);
        assert.equal(gone.tabId,child.tabId);
        const lateLayout = await browser.command({operation:"bounds",id:child.tabId,visible:true});
        assert.equal(lateLayout.open,false);
        await assert.rejects(browser.command({operation:"quote",id:child.tabId}),/浏览器实例已变化/);
      } else browser.close(child.tabId);
    }
    assert.deepEqual(hits,["GET /target","GET /js","POST /order","GET /target"]);
    assert.equal((await browser.cdpObserve(source.tabId)).title,"Tickets");
    assert.equal(browser.cdpList().tabs.length,1);
    browser.close(source.tabId);
    const { tabId } = await browser.cdpOpen({ url: origin + "/old" });
    const wc = host.contentView.children.find(v => v.webContents?.getURL() === origin + "/old").webContents;
    assert.match((await browser.cdpObserve(tabId)).pageText, /Old action/);
    const ready = Promise.all([once(wc, "dom-ready"), once(server, "image-request")]);
    await wc.executeJavaScript("document.querySelector('a').click()");
    await timed("new DOM and pending image", ready);
    assert.equal(wc.getURL(), origin + "/new");
    assert.ok(wc.isLoading());

    const results = await Promise.allSettled(["none", "window"].map(async capture => {
      const page = await timed("observe " + capture, browser.cdpObserve(tabId, { capture }));
      assert.ok(page.ok, page.error);
      assert.equal(page.url, origin + "/new");
      assert.match(page.pageText, /New action/);
      assert.doesNotMatch(page.pageText, /Old action/);
      if (capture === "window") {
        assert.ok(page.image?.bytes > 0, page.captureError);
        const shot = require("electron").nativeImage.createFromDataURL(page.image.data_url);
        const { width, height } = shot.getSize();
        const pixel = shot.crop({ x: width >> 1, y: height >> 1, width: 1, height: 1 }).toBitmap();
        assert.ok(pixel[1] > 180 && pixel[2] < 60, "Expected the new green page, not a blank or stale frame");
      } else assert.equal(page.image, undefined);
      const button = page.controls.find(c => c.aid === "go");
      assert.equal(button?.name, "New action");
      return button.elementId;
    }));
    for (const result of results) if (result.status === "rejected") throw result.reason;
    const action = await timed("invoke", browser.cdpAct(tabId, { action: "invoke", element_id: results[0].value }));
    assert.ok(action.ok, action.error);
    const after = await timed("verify", browser.cdpObserve(tabId));
    assert.equal(after.controls.find(c => c.aid === "go")?.name, "Clicks 1");
    assert.ok(wc.isLoading() && !image.destroyed && !image.writableEnded);
    // 在站点返回下一页之前就开始观测。不能把上个页面的按钮当成新页返回。
    const requested = once(server, "switch-request");
    await wc.mainFrame.executeJavaScript("location.assign('/switch')");
    const [next] = await requested;
    const reading = browser.cdpObserve(tabId);
    await wc.mainFrame.executeJavaScript("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(document.title))))");
    next.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    next.end("<title>Switched</title><button>Third</button>");
    const switched = await timed("observe during navigation", reading);
    assert.equal(switched.pageText,"Third");
    const nav = await timed("agent navigate",browser.cdpAct(tabId,{action:"navigate",value:origin+"/new"}));
    assert.ok(nav.ok && nav.loading, JSON.stringify(nav));
    assert.match((await browser.cdpObserve(tabId)).pageText,/New action/);
    browser.close(tabId);
    const direct = await timed("agent open",browser.cdpOpen({url:origin+"/new"}));
    assert.ok(direct.ok && direct.loading, JSON.stringify(direct));
    const first = await timed("observe first frame",browser.cdpObserve(direct.tabId));
    assert.ok(first.loading && first.controls.some(c=>c.aid==="go"));
    // 这个标签从未展示，图片仍在下载。每次按坐标点击只能让网页计数增加一次。
    assert.equal(first.image, undefined);
    const [x, y, w, h] = first.controls.find(c => c.aid === "go").bounds;
    for (const count of [1, 2]) {
      const click = await timed("hidden click " + count, browser.cdpAct(direct.tabId, {
        input_steps: [{ action:"click_at", x:x+w/2, y:y+h/2 }],
      }));
      assert.ok(click.ok, click.error);
      assert.equal(click.completedStepIndex, 1);
      assert.equal(click.image, undefined);
      const check = await browser.cdpObserve(direct.tabId);
      assert.equal(check.image, undefined);
      assert.equal(check.controls.find(c => c.aid === "go")?.name, "Clicks " + count);
      assert.ok(check.loading);
    }
    browser.close(direct.tabId);
    console.log("BROWSER_LOADING_OBSERVE_PASS", process.versions.electron);
  } finally {
    image?.end();
    host.destroy();
    server.close();
    server.closeAllConnections();
  }
}
