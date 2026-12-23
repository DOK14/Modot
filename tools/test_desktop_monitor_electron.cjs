// 验证外部桌面窗口独立悬浮监看小窗（desktop-monitor.cjs）：
// 1. 不抢焦点（仅 showInactive，绝不调用 show）
// 2. 后台/遮挡态自动浮出并采样 /api/v2/desktop/monitor-frame 绘制画面与模拟焦点框/指针
// 3. 用户一键 toggle 显隐与 run 结束自动销毁
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { setTimeout: sleep } = require("node:timers/promises");

if (!process.versions.electron) {
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "modot-desktop-monitor-"));
  const env = { ...process.env };
  delete env.HARNESS_START_HIDDEN;
  delete env.ELECTRON_RUN_AS_NODE;
  try {
    const run = spawnSync(exe, ["--user-data-dir=" + profile, __filename], {
      env, windowsHide: true, stdio: "inherit", timeout: 45000,
    });
    if (run.error) throw run.error;
    process.exitCode = run.status ?? 1;
  } finally {
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5 });
  }
} else {
  const { app, BrowserWindow } = require("electron");
  app.setPath("userData", app.commandLine.getSwitchValue("user-data-dir"));
  app.whenReady().then(() => verify(app, BrowserWindow)).then(
    () => app.exit(0),
    err => { console.error(err); app.exit(1); },
  );
}

async function until(fn, label) {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    const v = await fn();
    if (v) return v;
    await sleep(30);
  }
  throw Error("Timed out: " + label);
}

async function verify(app, BrowserWindow) {
  const host = new BrowserWindow({ show: false, width: 900, height: 680 });
  host.isFocused = () => true;
  host.isMinimized = () => false;
  await host.loadURL("about:blank");

  let panel = null;
  let shown = false;
  let showCalls = 0;
  app.on("browser-window-created", (_e, win) => {
    panel = win;
    win.showInactive = () => { shown = true; showCalls++; };
    win.hide = () => { shown = false; };
    win.isVisible = () => shown;
    win.show = () => assert.fail("Desktop monitor must never call show() or steal focus");
    win.on("show", () => assert.fail("Unexpected native visible monitor window during test"));
  });

  // 1x1 valid PNG data URL
  const pngUrl = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN/8AAAAASUVORK5CYII=";
  let frameRequests = 0;
  const focus = {
    active: true,
    targetId: "win:12ab",
    title: "微信",
    stage: "acted",
    label: "点击 兴师启动(20)",
    overlayVisibility: "occluded",
    targetBounds: { x: 100, y: 100, w: 800, h: 600 },
    elementBounds: [140, 220, 160, 30],
    pointerXY: [220, 235],
    hasPreview: true,
  };
  const monitor = require("../desktop/desktop-monitor.cjs")({
    getWindow: () => host,
    displayLanguage: () => ({ locale: "zh-CN" }),
    request: async ({ path: reqPath }) => {
      assert.match(reqPath, /\/api\/v2\/desktop\/monitor-frame\?conversationId=conv1&live=1/);
      frameRequests++;
      return {
        status: 200,
        body: {
          ok: true,
          live: true,
          mime: "image/png",
          dataUrl: pngUrl,
          windowBounds: focus.targetBounds,
          focus,
        },
      };
    },
  });

  // 0. 点击前的短暂 preparing / notice 瞬态绝不闪弹新小窗
  monitor.command({ operation: "sync", conversationId: "conv1", runId: "r1", focus: { ...focus, stage: "preparing" }, active: true });
  await sleep(120);
  assert.equal(shown, false, "preparing transient must not flash-open monitor");
  monitor.command({ operation: "sync", conversationId: "conv1", runId: "r1", focus: { ...focus, stage: "notice" }, active: true });
  await sleep(120);
  assert.equal(shown, false, "notice transient must not flash-open monitor");

  // 1. 后台遮挡态 sync 自动浮出且采样并绘制模拟焦点框/点
  monitor.command({ operation: "sync", conversationId: "conv1", runId: "r1", focus, active: true });
  await until(() => shown && panel && !panel.isDestroyed(), "desktop monitor shown");
  assert.equal(showCalls, 1);

  const dom = await until(async () => {
    const info = await panel.webContents.executeJavaScript(`({
      title: document.title,
      caption: document.getElementById('caption')?.textContent,
      site: document.getElementById('site')?.textContent,
      activity: document.getElementById('activity')?.textContent,
      hasSrc: !!document.getElementById('picture')?.getAttribute('src'),
      boxDisplay: document.getElementById('focus-box')?.style.display,
      dotDisplay: document.getElementById('focus-dot')?.style.display,
    })`);
    return info.hasSrc && info.boxDisplay === "block" && info.dotDisplay === "block" ? info : null;
  }, "frame & focus overlay rendered");

  assert.equal(dom.title, "Modot · 桌面监看");
  assert.equal(dom.caption, "桌面实时画面");
  assert.equal(dom.site, "微信");
  assert.equal(dom.activity, "点击 兴师启动(20)");
  assert.ok(frameRequests >= 1);

  // 1b. 正在使用键鼠 / 已还给你 / 已归还状态同步不清空已渲染画面，并清晰展示键鼠归属
  monitor.command({
    operation: "sync",
    conversationId: "conv1",
    runId: "r1",
    focus: { ...focus, stage: "borrowing", label: "Modot 正在使用键鼠 · 操作「微信」 · 动鼠或按 Esc 立即收回" },
    active: true,
  });
  const borrowDom = await until(async () => {
    const info = await panel.webContents.executeJavaScript(`({
      caption: document.getElementById('caption')?.textContent,
      activity: document.getElementById('activity')?.textContent,
      hasSrc: !!document.getElementById('picture')?.getAttribute('src'),
    })`);
    return info.caption === "Modot 正在用键鼠" ? info : null;
  }, "borrowing ownership shown without clearing frame");
  assert.equal(borrowDom.hasSrc, true);
  assert.match(borrowDom.activity, /正在使用键鼠/);

  monitor.command({
    operation: "sync",
    conversationId: "conv1",
    runId: "r1",
    focus: { ...focus, stage: "released", label: "Modot 已用完并归还键鼠" },
    active: true,
  });
  const releasedDom = await until(async () => {
    const info = await panel.webContents.executeJavaScript(`({
      caption: document.getElementById('caption')?.textContent,
      activity: document.getElementById('activity')?.textContent,
      hasSrc: !!document.getElementById('picture')?.getAttribute('src'),
    })`);
    return info.caption === "已归还键鼠" ? info : null;
  }, "released ownership shown");
  assert.equal(releasedDom.hasSrc, true);
  assert.match(releasedDom.activity, /归还键鼠/);

  // 1c. 若目标点击点正好落进监看小窗当前所在区域，sync 自动避让到不遮挡目标点的角落
  const curBounds = panel.getBounds();
  const hitX = Math.round(curBounds.x + curBounds.width / 2);
  const hitY = Math.round(curBounds.y + curBounds.height / 2);
  monitor.command({
    operation: "sync",
    conversationId: "conv1",
    runId: "r1",
    focus: { ...focus, stage: "acted", pointerXY: [hitX, hitY] },
    active: true,
  });
  const dodgedBounds = panel.getBounds();
  const stillCovers =
    hitX >= dodgedBounds.x &&
    hitX <= dodgedBounds.x + dodgedBounds.width &&
    hitY >= dodgedBounds.y &&
    hitY <= dodgedBounds.y + dodgedBounds.height;
  assert.equal(stillCovers, false, "desktop monitor must dodge away when covering target pointerXY");

  // 2. 用户 toggle 隐藏，再 toggle 重新弹出（即使目标可见也保持钉住）
  const afterHide = monitor.command({ operation: "toggle", conversationId: "conv1", runId: "r1", focus, active: true });
  assert.equal(afterHide.visible, false);
  assert.equal(shown, false);

  const visibleFocus = { ...focus, overlayVisibility: "visible" };
  const afterPin = monitor.command({ operation: "toggle", conversationId: "conv1", runId: "r1", focus: visibleFocus, active: true });
  assert.equal(afterPin.visible, true);
  assert.equal(afterPin.pinned, true);
  assert.equal(shown, true);

  // 3. 任务结束自动关闭并销毁小窗
  const afterStop = monitor.command({ operation: "sync", conversationId: "conv1", runId: "r1", focus: null, active: false });
  assert.equal(afterStop.visible, false);
  assert.ok(!panel || panel.isDestroyed());

  monitor.close();
  host.destroy();
  console.log("PASS desktop-monitor.cjs live external window PiP, overlay, toggle, and teardown");
}
