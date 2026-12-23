// node tools/test_browser_monitor_electron.cjs。加 --tray 用真实主窗显隐，覆盖隐藏后才打开的网页。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { once } = require("node:events");
const { setTimeout: sleep } = require("node:timers/promises");

if (!process.versions.electron) {
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "modot-browser-monitor-"));
  const env = { ...process.env };
  delete env.HARNESS_START_HIDDEN;
  delete env.ELECTRON_RUN_AS_NODE;
  try {
    const run = spawnSync(exe, ["--user-data-dir=" + profile, __filename, ...process.argv.slice(2)], {
      env, windowsHide: true, stdio: "inherit", timeout: 60000,
    });
    if (run.error) throw run.error;
    process.exitCode = run.status ?? 1;
  } finally {
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5 });
  }
} else {
  const { app, BrowserWindow } = require("electron");
  app.setPath("userData", app.commandLine.getSwitchValue("user-data-dir"));
  app.commandLine.appendSwitch("no-proxy-server");
  app.whenReady().then(() => check(app, BrowserWindow)).then(
    () => app.exit(0),
    error => { console.error(error); app.exit(1); },
  );
}

async function until(test, description) {
  const end = Date.now() + 6000;
  do {
    const value = await test();
    if (value) return value;
    await sleep(40);
  } while (Date.now() < end);
  throw Error("Timed out: " + description);
}

async function check(app, BrowserWindow) {
  const server = http.createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(`<!doctype html><title>Test page</title>
      <body style="background:${req.url === "/a" ? "red" : "blue"}">
        <button id="flip" onclick="this.textContent='Clicked';document.body.style.background='lime'">Change</button>
        <input id="draft">
      </body>`);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const origin = "http://127.0.0.1:" + server.address().port;
  const tray = process.argv.includes("--tray");
  const host = new BrowserWindow({ show: false, width: 960, height: 740,
    ...(tray ? { opacity: 0, focusable: false, skipTaskbar: true } : {}) });
  await host.loadURL("about:blank");
  let focused = true;
  if (!tray) {
    host.isFocused = () => focused;
    host.isVisible = () => true;
  }
  function foreground(value) {
    focused = value;
    host.emit(value ? "focus" : "blur");
  }

  let panel, shows = 0;
  app.on("browser-window-created", (_event, win) => {
    panel = win;
    if (process.argv.includes("--native")) {
      // 让 Windows 实际处理显隐和置顶，验收窗全透明，不遮挡用户正在看的应用。
      win.setOpacity(0);
      win.on("focus", () => assert.fail("Monitor stole focus"));
      win.on("show", () => { shows++; });
      return;
    }
    let shown = false;
    win.showInactive = () => { shown = true; shows++; };
    win.hide = () => { shown = false; };
    win.isVisible = () => shown;
    win.show = () => assert.fail("Monitor must not activate a foreground window");
    win.on("show", () => assert.fail("Unexpected native window on the real desktop"));
  });
  const showing = () => panel && !panel.isDestroyed() && panel.isVisible();
  const hidden = () => until(() => !showing(), "monitor hidden");
  const browser = require("../desktop/browser-view.cjs")({ getWindow: () => host, record() {} });
  const open = async name => {
    const url = origin + "/" + name;
    const result = await browser.cdpOpen({ url, conversationId: "test-conversation" });
    assert.ok(result.ok, result.error);
    const view = host.contentView.children.find(v => v.webContents?.getURL() === url);
    assert.ok(view);
    return { id: result.tabId, view };
  };
  const bounds = (tab, visible) => browser.command({
    operation: "bounds", id: tab.id, x: 0, y: 0, width: visible ? 800 : 0,
    height: visible ? 600 : 0, visible, active: visible,
  });
  const follow = async (tab, monitorRun) => {
    const result = await browser.cdpFocus(tab.id, { stage: "observing", label: "Inspect", monitorRun });
    assert.ok(result.ok, result.error);
  };
  const endRun = monitorRun => browser.cdpFocus("", { clear: true, monitorRun });
  const press = id => panel.webContents.executeJavaScript(
    `document.getElementById(${JSON.stringify(id)}).click()`,
  );
  // 取浮窗 img 实际解码后的中央像素，不能用网页标题或“已发送”代替画面断言。
  async function frame(color) {
    const channel = { red: 0, green: 1, blue: 2 }[color];
    await until(async () => {
      if (!showing() || !panel.webContents.getURL().endsWith("browser-monitor.html")) return false;
      const rgb = await panel.webContents.executeJavaScript(`(() => {
        const img = document.querySelector("#picture");
        if (!img?.complete || !img.naturalWidth || !document.querySelector("#activity")?.textContent.trim()) return null;
        const ctx = document.createElement("canvas").getContext("2d");
        ctx.drawImage(img, img.naturalWidth >> 1, img.naturalHeight >> 1, 1, 1, 0, 0, 1, 1);
        return Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3);
      })()`);
      return rgb?.every((v, i) => i === channel ? v > 175 : v < 80);
    }, color + " monitor frame");
  }

  try {
    if (tray) {
      const { BaseWindow } = require("electron");
      const initialWindows = new Set(BaseWindow.getAllWindows());
      // 从未显示过的窗口和显示后隐藏的窗口在 Windows 上取帧行为不同。
      host.setIgnoreMouseEvents(true);
      host.showInactive();
      await until(() => host.isVisible(), "main window visible");
      host.hide();
      assert.ok(!host.isVisible() && !host.isMinimized());
      const a = await open("a");
      const wc = a.view.webContents;
      // 主窗还没传来布局时，先用网页默认视口开始监看。
      await follow(a, "tray");
      await frame("red");
      const flip = async () => {
        const button = (await browser.cdpObserve(a.id)).controls.find(c => c.aid === "flip");
        const result = await browser.cdpAct(a.id, {
          action: "invoke", element_id: button.elementId, monitorRun: "tray",
        });
        assert.ok(result.ok, result.error);
        await frame("green");
      };
      await flip();
      await bounds(a, true);
      const loaded = once(wc, "dom-ready");
      await browser.command({ operation: "refresh", id: a.id });
      await loaded;
      await frame("red");
      await flip();
      const state = () => wc.mainFrame.executeJavaScript(
        "[performance.timeOrigin, document.querySelector('#draft').value, document.querySelector('#flip').textContent]",
      );
      await wc.mainFrame.executeJavaScript("document.querySelector('#draft').value='未提交的内容'");
      const before = await state();
      assert.deepEqual(before.slice(1), ["未提交的内容", "Clicked"]);
      await bounds(a, false);
      const b = await open("b");
      await bounds(b, true);
      await follow(b, "tray");
      await frame("blue");
      await bounds(b, false);
      await bounds(a, true);
      await follow(a, "tray");
      await frame("green");
      assert.equal(host.isVisible(), false);
      host.showInactive();
      await until(() => host.contentView.children.includes(a.view), "original view restored");
      assert.ok(a.view.getVisible() && !b.view.getVisible());
      assert.deepEqual(await state(), before);
      await endRun("tray");
      await hidden();
      assert.deepEqual(new Set(BaseWindow.getAllWindows()), initialWindows);

      // 新弹窗有自己的后台限速设置。主窗隐藏时结束监看，也应原样交还该页。
      host.hide();
      await wc.mainFrame.executeJavaScript('window.open("/popup", "_blank");true', true);
      const child = await until(() => browser.cdpList().tabs.find(t => t.url === origin + "/popup" && !t.loading), "popup");
      const view = host.contentView.children.find(v => v.webContents?.getURL() === child.url);
      const throttled = view.webContents.getBackgroundThrottling();
      await follow(child, "popup");
      await frame("blue");
      await endRun("popup");
      await hidden();
      assert.ok(host.contentView.children.includes(view) && !view.getVisible());
      assert.equal(view.webContents.getBackgroundThrottling(), throttled);
      assert.deepEqual(new Set(BaseWindow.getAllWindows()), initialWindows);
      browser.close(child.id);
      browser.close(b.id);
      browser.close(a.id);
      console.log("BROWSER_TRAY_PASS new page, live changes, refresh, tab switch, restore, popup, cleanup");
      return;
    }
    const a = await open("a");
    await bounds(a, true);
    await follow(a, "A");
    assert.equal(shows, 0);
    foreground(false);
    await frame("red");
    assert.ok(panel.isAlwaysOnTop());
    assert.equal(panel.isFocusable(), false);
    const button = (await browser.cdpObserve(a.id)).controls.find(item => item.aid === "flip");
    const result = await browser.cdpAct(a.id, {
      action: "invoke", element_id: button.elementId, highlight_label: "Change color", monitorRun: "A",
    });
    assert.ok(result.ok, result.error);
    await frame("green");
    assert.match(await panel.webContents.executeJavaScript("document.querySelector('#activity').textContent"), /Change color/);
    foreground(true);
    await hidden();

    const size = a.view.getBounds();
    await bounds(a, false);
    assert.ok(size.width > 0 && size.height > 0);
    assert.deepEqual(a.view.getBounds(), size);
    const b = await open("b");
    await bounds(b, true);
    await frame("green");
    foreground(false);
    await follow(b, "A");
    await frame("blue");
    const height = panel.getBounds().height;
    await press("fold");
    await until(() => panel.getBounds().height < height, "fold");
    await press("fold");
    await until(() => panel.getBounds().height === height, "expand");
    await frame("blue");

    const previous = panel;
    await press("close");
    await until(() => previous.isDestroyed(), "close monitor");
    const count = shows;
    await follow(a, "A");
    foreground(true);
    foreground(false);
    await follow(b, "A");
    assert.equal(shows, count);
    assert.equal(panel, previous, "Closing the monitor must suppress it for the rest of this run");
    assert.equal(browser.cdpList().tabs.length, 2);
    await endRun("A");
    await follow(a, "B");
    await frame("green");
    await browser.cdpFocus(a.id, { clear: true, reveal: true, monitorRun: "B" });
    await hidden();
    await follow(b, "C");
    await frame("blue");
    await endRun("C");
    await hidden();
    await follow(a, "D");
    await frame("green");
    browser.close(a.id);
    await hidden();
    assert.deepEqual(browser.cdpList().tabs.map(tab => tab.id), [b.id]);
    console.log("BROWSER_MONITOR_PASS foreground, background, live frames, tab switch, fold, close, handoff, end, tab close");
  } finally {
    host.destroy();
    server.close();
  }
}
