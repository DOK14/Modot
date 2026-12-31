// The Electron main process and its backend remain alive in background mode.
// A renderer reload or hidden window never claims to restart a PTY or debugger.
// 主要引用方包括 `main.js`。

const { app, Tray, Menu, nativeImage, nativeTheme } = require("electron");
const fs = require("node:fs");
const path = require("node:path");
const zoomPercentages = [80, 90, 100, 110, 120, 130, 140, 150];
const defaultZoom = 100;
const ICON =
  "iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAYAAADgdz34AAAANklEQVR4nGMwTZ71Hxv+8O0/HONSQ4w6hlELRi0YtYA4C4jFoxbQzoKhn4pGLRi1YNQCyiwAAHsjEt+XuQlzAAAAAElFTkSuQmCC";
// main.js 提供当前窗口和退出状态。这里只管偏好、窗口显隐、托盘和关闭请求，
// 后端任务由 main.js 的 before-quit 收尾。
module.exports = function lifecycle({
  getWindow,
  isQuitting,
  quit,
  onBackgroundChange,
}) {
  const preference = path.join(app.getPath("userData"), "window-close.json");
  const languageFile = path.join(app.getPath("userData"), "display-language.json");
  const zoomFile = path.join(app.getPath("userData"), "interface-zoom.json");
  const chromeThemeFile = path.join(app.getPath("userData"), "chrome-theme.json");
  const languageOptions = ["system", "zh-CN", "en"];
  const chromeThemeOptions = ["light", "dark", "contrast"];
  let savedChromeTheme = null;
  try {
    const saved = JSON.parse(fs.readFileSync(chromeThemeFile, "utf8"));
    if (chromeThemeOptions.includes(saved)) savedChromeTheme = saved;
  } catch (error) {
    if (error.code !== "ENOENT") console.warn("Could not read chrome theme:", error.message);
  }
  let language = "system";
  try {
    const saved = JSON.parse(fs.readFileSync(languageFile, "utf8"));
    if (languageOptions.includes(saved)) language = saved;
  } catch (error) {
    if (error.code !== "ENOENT") console.warn("Could not read display language:", error.message);
  }
  let tray = null;
  let inBackground = false;
  let behavior = "background";
  try {
    if (JSON.parse(fs.readFileSync(preference, "utf8")) === "quit") behavior = "quit";
  } catch {}
  let zoom = defaultZoom;
  try {
    const saved = JSON.parse(fs.readFileSync(zoomFile, "utf8"));
    if (zoomPercentages.includes(saved)) zoom = saved;
  } catch (error) {
    if (error.code !== "ENOENT") console.warn("Could not read interface zoom:", error.message);
  }
  function currentLocale() {
    const supported = app.getPreferredSystemLanguages().find(tag => /^(?:en|zh)(?:-|$)/i.test(tag));
    return language === "system" ? (/^zh/i.test(supported || "") ? "zh-CN" : "en") : language;
  }
  // 未给参数时只读当前设置。变更先安全替换偏好文件，再改变内存行为。
  function closeBehavior(value) {
    if (value === undefined) return behavior;
    if (value !== "background" && value !== "quit") throw Error("无效的窗口关闭方式");
    if (value === behavior) return behavior;
    fs.mkdirSync(path.dirname(preference), { recursive: true });
    const temporary = preference + ".tmp";
    fs.writeFileSync(temporary, JSON.stringify(value));
    fs.renameSync(temporary, preference);
    behavior = value;
    return behavior;
  }
  function displayLanguage(value) {
    if (value !== undefined && !languageOptions.includes(value)) throw Error("Invalid display language");
    if (value !== undefined && value !== language) {
      fs.mkdirSync(path.dirname(languageFile), { recursive: true });
      fs.writeFileSync(languageFile + ".tmp", JSON.stringify(value));
      fs.renameSync(languageFile + ".tmp", languageFile);
      language = value;
    }
    const locale = currentLocale();
    if (tray && !tray.isDestroyed()) syncTray({ locale });
    return { preference: language, locale };
  }
  function interfaceZoom(value) {
    if (value !== undefined && !zoomPercentages.includes(value)) throw Error("Invalid interface zoom");
    if (value !== undefined && value !== zoom) {
      fs.mkdirSync(path.dirname(zoomFile), { recursive: true });
      fs.writeFileSync(zoomFile + ".tmp", JSON.stringify(value));
      fs.renameSync(zoomFile + ".tmp", zoomFile);
      zoom = value;
    }
    return { percent: zoom, percentages: zoomPercentages, defaultPercent: defaultZoom };
  }
  function chromeTheme(value) {
    if (value !== undefined && !chromeThemeOptions.includes(value)) throw Error("Invalid chrome theme");
    if (value !== undefined && value !== savedChromeTheme) {
      fs.mkdirSync(path.dirname(chromeThemeFile), { recursive: true });
      fs.writeFileSync(chromeThemeFile + ".tmp", JSON.stringify(value));
      fs.renameSync(chromeThemeFile + ".tmp", chromeThemeFile);
      savedChromeTheme = value;
    }
    return savedChromeTheme || (nativeTheme.shouldUseDarkColors ? "dark" : "light");
  }
  let trayState = "";
  function createTrayIcon() {
    if (process.platform === "win32") {
      const ico = nativeImage.createFromPath(path.join(__dirname, "icons", "modot.ico"));
      if (!ico.isEmpty()) return ico;
    }
    const png = nativeImage.createFromPath(path.join(__dirname, "icons", "modot.png"));
    if (process.platform === "darwin") {
      const icon = png.isEmpty()
        ? nativeImage.createFromBuffer(Buffer.from(ICON, "base64"))
        : png.resize({ width: 18, height: 18 });
      if (typeof icon.setTemplateImage === "function") icon.setTemplateImage(true);
      return icon;
    }
    return png.isEmpty() ? nativeImage.createFromBuffer(Buffer.from(ICON, "base64")) : png.resize({ width: 24 });
  }
  // 菜单由当前语言和窗口是否在后台决定。新建托盘或即将隐藏时可用 force 立即刷新。
  function syncTray({ locale = currentLocale(), force = false } = {}) {
    if (!tray || tray.isDestroyed()) return;
    const stateKey = `${locale}:${inBackground ? "background" : "foreground"}`;
    if (!force && trayState === stateKey) return;
    const en = locale === "en";
    tray.setToolTip(
      inBackground
        ? (en ? "Modot · Running in the background" : "Modot · 后台运行")
        : (en ? "Modot · Running" : "Modot · 运行中"),
    );
    const template = inBackground
      ? [
          { label: en ? "Open Modot" : "打开 Modot", click: show },
          { type: "separator" },
          { label: en ? "Quit Modot" : "结束并退出", click: quit },
        ]
      : [
          { label: en ? "Show Modot" : "显示主窗口", click: show },
          { label: en ? "Hide to Background" : "隐藏到后台", click: background },
          { type: "separator" },
          { label: en ? "Quit Modot" : "结束并退出", click: quit },
        ];
    tray.setContextMenu(Menu.buildFromTemplate(template));
    trayState = stateKey;
  }
  function ensureTray({ sync = true } = {}) {
    if (!tray || tray.isDestroyed()) {
      tray = new Tray(createTrayIcon());
      // On macOS a Tray with a contextMenu already opens the menu on left-click;
      // binding click/double-click to show() fights the menu-bar dropdown.
      if (process.platform !== "darwin") {
        tray.on("click", show);
        tray.on("double-click", show);
      }
      trayState = "";
    }
    if (sync) syncTray();
    return tray;
  }
  // 无头验收和冒烟启动沿用原生窗口测试入口，但不在系统通知区注册图标。
  function shouldCreateStartupTray(win) {
    if (process.env.HARNESS_TEST_ROOT) return false;
    if (process.env.MODOT_PREVIEW_SMOKE === "1") return false;
    if (win?.webContents?.isOffscreen?.()) return false;
    return true;
  }
  function ensureMacDockVisible() {
    if (process.platform !== "darwin") return;
    if (process.env.HARNESS_START_HIDDEN === "1" || process.env.HARNESS_TEST_ROOT) return;
    try {
      if (typeof app.setActivationPolicy === "function") app.setActivationPolicy("regular");
    } catch {}
    try {
      if (app.dock && typeof app.dock.show === "function") void Promise.resolve(app.dock.show()).catch(() => {});
    } catch {}
  }
  // 托盘点击时恢复原窗口，保留已有的会话与工作间状态。
  function show() {
    inBackground = false;
    onBackgroundChange?.(false);
    ensureMacDockVisible();
    if (process.platform === "darwin" && typeof app.focus === "function" && !process.env.HARNESS_TEST_ROOT) {
      try { app.focus({ steal: true }); } catch {}
    }
    const w = getWindow();
    if (w && !w.isDestroyed()) {
      if (w.isMinimized()) w.restore();
      w.show();
      w.focus();
    }
    syncTray();
  }
  // 隐藏窗口并保持后端与托盘常驻，保留原窗口会话状态。
  function background() {
    inBackground = true;
    ensureTray({ sync: false });
    syncTray({ force: true });
    getWindow()?.hide();
    onBackgroundChange?.(true);
  }
  return {
    displayLanguage,
    interfaceZoom,
    chromeTheme,
    closeBehavior,
    show,
    background,
    hasTray: () => !!(tray && !tray.isDestroyed()),
    // 接管 BrowserWindow 的关闭事件；显式退出已经启动清理流程，允许关闭继续。
    attach(win) {
      win.on("show", () => {
        inBackground = false;
        ensureMacDockVisible();
        syncTray();
      });
      win.on("close", (e) => {
        if (isQuitting() || process.env.HARNESS_TEST_ROOT) return;
        e.preventDefault();
        if (behavior === "background") {
          try { background(); }
          catch (error) { console.error("保留后台窗口失败：", error.message); }
        } else quit();
      });
      if (shouldCreateStartupTray(win)) {
        ensureMacDockVisible();
        try { ensureTray(); }
        catch (error) { console.error("初始化系统托盘失败：", error.message); }
      }
    },
    // 主进程清理时释放原生托盘句柄。
    dispose() {
      tray?.destroy();
      tray = null;
      trayState = "";
    },
  };
};
