// Run with desktop/node_modules/electron/dist/electron.exe tools/test_preview_activation.cjs.
// The first real renderer is deliberately created after a second real instance requests it.
const { app, BrowserWindow } = require("electron");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const secondary = Boolean(process.env.MODOT_ACTIVATION_FIXTURE);
const home = process.env.MODOT_ACTIVATION_FIXTURE ||
  fs.mkdtempSync(path.join(os.tmpdir(), "modot-preview-activation-"));
process.env.MODOT_ACTIVATION_FIXTURE = home;
process.env.MODOT_PREVIEW_HOME = home;
process.env.HARNESS_USER_DATA = path.join(home, "profile");
process.env.HARNESS_DATA = path.join(home, "data");
delete process.env.MODOT_PREVIEW_SMOKE;
fs.mkdirSync(process.env.HARNESS_USER_DATA, { recursive: true });
// Exercise the actual preview singleton while controlling when backend boot creates its window.
const main = require.resolve("../desktop/main.js");
require.cache[main] = { id: main, filename: main, loaded: true, exports: {} };
require("../desktop/preview-app.cjs");

if (!secondary) {
  const requestOpen = () => new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(Error("second launch never reached the first instance")), 10000);
    app.once("second-instance", () => {
      clearTimeout(timer);
      setImmediate(resolve);
    });
    spawn(process.execPath, [__filename], { stdio: "ignore", windowsHide: true })
      .once("error", reject);
  });
  app.whenReady().then(async () => {
    await requestOpen();
    const win = new BrowserWindow({ show: false, skipTaskbar: true, width: 220, height: 120,
      x: -10000, y: -10000, focusable: false });
    const painted = new Promise(resolve => win.once("ready-to-show", resolve));
    await win.loadURL("data:text/html,<title>Modot launch check</title>ready");
    await painted;
    if (!win.isVisible()) throw Error("open request before the first window was lost");
    win.hide();
    await requestOpen();
    if (!win.isVisible()) throw Error("the hidden preview was not restored");
    if (BrowserWindow.getAllWindows().length !== 1) throw Error("another preview window was created");
    console.log("PASS early open, hidden window reopen, single window");
    app.exit(0);
  }).catch(error => {
    console.error(error.message);
    app.exit(1);
  });
}
