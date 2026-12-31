const assert = require("node:assert/strict");
const EventEmitter = require("node:events");
const fs = require("node:fs");
const { wrap } = require("node:module");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const desktop = path.resolve(__dirname, "../desktop");
const lifecycleFile = path.join(desktop, "lifecycle-v2.cjs");
const mainFile = path.join(desktop, "main.js");

function createLifecycleHarness({ platform = "win32", env = {}, systemLanguages = ["zh-CN"] } = {}) {
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), "modot-lifecycle-test-"));
  const trays = [];
  let quitCalls = 0;

  class FakeTray extends EventEmitter {
    constructor(icon) {
      super();
      this.icon = icon;
      this.toolTip = "";
      this.toolTipHistory = [];
      this.menu = [];
      this.destroyed = false;
      trays.push(this);
    }
    setToolTip(value) {
      this.toolTip = value;
      this.toolTipHistory.push(value);
    }
    setContextMenu(menu) {
      this.menu = menu;
    }
    isDestroyed() {
      return this.destroyed;
    }
    destroy() {
      this.destroyed = true;
    }
  }

  class FakeWindow extends EventEmitter {
    constructor({ offscreen = false } = {}) {
      super();
      this.visible = true;
      this.minimized = false;
      this.focused = false;
      this.destroyed = false;
      this.webContents = { isOffscreen: () => offscreen };
    }
    isDestroyed() { return this.destroyed; }
    isVisible() { return this.visible; }
    isMinimized() { return this.minimized; }
    restore() { this.minimized = false; }
    show() { this.visible = true; this.emit("show"); }
    focus() { this.focused = true; }
    hide() { this.visible = false; this.emit("hide"); }
  }

  const activationPolicies = [];
  let dockShowCalls = 0;
  let dockHideCalls = 0;
  let appFocusCalls = 0;
  const electron = {
    app: {
      getPath: () => userData,
      getPreferredSystemLanguages: () => systemLanguages,
      setActivationPolicy: (policy) => { activationPolicies.push(policy); },
      focus: () => { appFocusCalls++; },
      dock: {
        show: () => { dockShowCalls++; return Promise.resolve(); },
        hide: () => { dockHideCalls++; },
      },
    },
    Tray: FakeTray,
    Menu: { buildFromTemplate: (template) => template },
    nativeImage: {
      createFromPath: (filePath) => ({
        filePath,
        isEmpty: () => !fs.existsSync(filePath),
        resize: (size) => {
          const img = { filePath, resized: size, template: false, isEmpty: () => false };
          img.setTemplateImage = (flag) => { img.template = !!flag; };
          return img;
        },
      }),
      createFromBuffer: (buf) => {
        const img = { buffer: buf, template: false, isEmpty: () => false };
        img.setTemplateImage = (flag) => { img.template = !!flag; };
        return img;
      },
    },
    nativeTheme: { shouldUseDarkColors: false },
  };

  const sandboxProcess = {
    ...process,
    platform,
    env: { ...process.env, HARNESS_TEST_ROOT: "", MODOT_PREVIEW_SMOKE: "", ...env },
  };

  const mod = { exports: {} };
  vm.runInNewContext(
    wrap(fs.readFileSync(lifecycleFile, "utf8")),
    { process: sandboxProcess, Buffer, console },
    { filename: lifecycleFile },
  )(mod.exports, (name) => (name === "electron" ? electron : require(name)), mod, lifecycleFile, desktop);

  let win = null;
  let quitting = false;
  const instance = mod.exports({
    getWindow: () => win,
    isQuitting: () => quitting,
    quit: () => { quitCalls++; quitting = true; },
  });

  return {
    userData,
    trays,
    FakeWindow,
    instance,
    setWindow: (w) => { win = w; },
    getQuitCalls: () => quitCalls,
    getDockStats: () => ({ activationPolicies, dockShowCalls, dockHideCalls, appFocusCalls }),
    cleanup: () => {
      instance.dispose();
      fs.rmSync(userData, { recursive: true, force: true });
    },
  };
}

test("startup attaches persistent tray immediately, updates on hide/show, and cleans up on dispose", () => {
  const h = createLifecycleHarness({ platform: "win32" });
  try {
    const win = new h.FakeWindow();
    h.setWindow(win);
    h.instance.attach(win);

    assert.equal(h.trays.length, 1);
    const tray = h.trays[0];
    assert.equal(h.instance.hasTray(), true);
    assert.ok(tray.icon.filePath.endsWith(path.join("icons", "modot.ico")));
    assert.equal(tray.toolTip, "Modot · 运行中");
    assert.deepEqual(
      Array.from(tray.menu, (item) => item.label).filter(Boolean),
      ["显示主窗口", "隐藏到后台", "结束并退出"],
    );

    // Clicking Close in background mode hides window and updates tooltip to exact background label.
    let prevented = false;
    win.emit("close", { preventDefault: () => { prevented = true; } });
    assert.equal(prevented, true);
    assert.equal(win.isVisible(), false);
    assert.equal(tray.toolTip, "Modot · 后台运行");
    assert.deepEqual(
      Array.from(tray.menu, (item) => item.label).filter(Boolean),
      ["打开 Modot", "结束并退出"],
    );

    // Single-clicking the tray restores and focuses the window, updating tooltip back.
    win.minimized = true;
    tray.emit("click");
    assert.equal(win.isVisible(), true);
    assert.equal(win.isMinimized(), false);
    assert.equal(win.focused, true);
    assert.equal(tray.toolTip, "Modot · 运行中");

    // Switching language updates tray immediately.
    h.instance.displayLanguage("en");
    assert.equal(tray.toolTip, "Modot · Running");
    assert.deepEqual(
      Array.from(tray.menu, (item) => item.label).filter(Boolean),
      ["Show Modot", "Hide to Background", "Quit Modot"],
    );

    // Quit mode exits cleanly and dispose destroys tray.
    h.instance.closeBehavior("quit");
    win.emit("close", { preventDefault: () => {} });
    assert.equal(h.getQuitCalls(), 1);
    h.instance.dispose();
    assert.equal(tray.isDestroyed(), true);
    assert.equal(h.instance.hasTray(), false);
  } finally {
    h.cleanup();
  }
});

test("isolated test root and offscreen windows skip startup tray creation", () => {
  const hTestRoot = createLifecycleHarness({ env: { HARNESS_TEST_ROOT: "C:\\temp\\test" } });
  const hOffscreen = createLifecycleHarness();
  try {
    const w1 = new hTestRoot.FakeWindow();
    hTestRoot.setWindow(w1);
    hTestRoot.instance.attach(w1);
    assert.equal(hTestRoot.trays.length, 0);

    const w2 = new hOffscreen.FakeWindow({ offscreen: true });
    hOffscreen.setWindow(w2);
    hOffscreen.instance.attach(w2);
    assert.equal(hOffscreen.trays.length, 0);
  } finally {
    hTestRoot.cleanup();
    hOffscreen.cleanup();
  }
});

test("main.js sets AppUserModelID, passes owner-pid without duplicate -I, and forwards attachOwnedChild", () => {
  let appUserModelId = null;
  let spawnCall = null;
  let bridgeOpts = null;
  const stdinWrites = [];
  const events = { on() {} };
  const app = {
    isPackaged: true,
    getName: () => "Modot Preview",
    setAppUserModelId: (id) => { appUserModelId = id; },
    getPath: () => path.join(desktop, "fixture-profile"),
    requestSingleInstanceLock: () => true,
    on() {},
    commandLine: { appendSwitch() {} },
    whenReady: () => new Promise(() => {}),
  };
  const modules = {
    electron: { app },
    child_process: {
      spawn(command, args, options) {
        spawnCall = { command, args, options };
        return {
          ...events,
          stdout: events,
          stderr: events,
          stdin: {
            destroyed: false,
            writable: true,
            write: (chunk) => stdinWrites.push(chunk),
          },
        };
      },
    },
    "./stdio-guard.cjs": () => {},
    "./lifecycle-v2.cjs": () => ({}),
    "./app-updater.cjs": { createUpdater: () => ({ scheduleStartupCheck() {}, handleCommand() {}, dispose() {} }) },
    "./bridge-v2.cjs": (opts) => { bridgeOpts = opts; return {}; },
    [path.join(desktop, "find-python.cjs")]: {},
  };

  vm.runInNewContext(
    wrap(
      fs.readFileSync(mainFile, "utf8") +
      "\npyInfo = { cmd: 'bundled-python.exe', args: ['-I'] }; startPython();",
    ),
    {
      process: {
        platform: "win32",
        pid: 42424,
        env: { HARNESS_PORT: "18911" },
        execPath: path.join(desktop, "Modot Preview.exe"),
        resourcesPath: path.join(desktop, "fixtures"),
      },
    },
    { filename: mainFile },
  )({}, (name) => (Object.hasOwn(modules, name) ? modules[name] : require(name)), {}, mainFile, desktop);

  assert.equal(appUserModelId, "org.modot.preview.desktop");
  assert.ok(spawnCall);
  assert.equal(spawnCall.args.filter((arg) => arg === "-I").length, 1);
  assert.equal(spawnCall.args.filter((arg) => arg === "-B").length, 1);
  const ownerIdx = spawnCall.args.indexOf("--owner-pid");
  assert.ok(ownerIdx > 0);
  assert.equal(spawnCall.args[ownerIdx + 1], "42424");

  assert.equal(typeof bridgeOpts.attachOwnedChild, "function");
  assert.equal(bridgeOpts.attachOwnedChild(98765), true);
  assert.equal(bridgeOpts.attachOwnedChild(-1), false);
  assert.deepEqual(stdinWrites, ["attach 98765\n"]);
});

test("Mac source desktop keeps credentials, API token and chats under one profile", () => {
  const user = "/Users/Test/Library/Application Support/Modot";
  const checkout = "/Users/Test/Modot 开发/desktop";
  const app = {
    isPackaged: false, getPath: () => user, on() {},
    commandLine: { appendSwitch() {} }, whenReady: () => new Promise(() => {}),
  };
  const modules = {
    electron: {app},
    path: path.posix,
    "./stdio-guard.cjs": () => {},
    "./lifecycle-v2.cjs": () => ({show() {}}),
    "./app-updater.cjs": { createUpdater: () => ({ scheduleStartupCheck() {}, handleCommand() {}, dispose() {} }) },
    "./bridge-v2.cjs": () => ({}),
    [checkout + "/find-python.cjs"]: {},
  };
  for (const explicit of [undefined, "/tmp/Modot Test"]) {
    const profile = explicit || user + "/data";
    const env = explicit ? {HARNESS_DATA: explicit} : {};
    const mod = {};
    vm.runInNewContext(
      wrap(fs.readFileSync(mainFile, "utf8") +
        "\nmodule.result = {env: childEnv(), token: tokenFile(), same: sameLocalPath('/Users/A', '/Users/a')};"),
      {process: {platform: "darwin", env, execPath: "/Applications/Electron.app/Contents/MacOS/Electron"}},
    )({}, name => Object.hasOwn(modules, name) ? modules[name] : require(name), mod, checkout + "/main.js", checkout);
    const result = mod.result;
    assert.equal(result.env.HARNESS_APP, "/Users/Test/Modot 开发");
    assert.equal(result.env.HARNESS_DATA, profile);
    assert.equal(result.env.HARNESS_CREDS, profile + "/credentials.env");
    assert.equal(result.env.HARNESS_MODELS, profile + "/models.json");
    assert.equal(result.token, profile + "/api-token");
    assert.equal(result.same, false);
  }
});

test("desktop sends ordered visibility without acting on a stale idle response", () => {
  const source = fs.readFileSync(mainFile, "utf8");
  const start = source.indexOf("let efficiencyRevision");
  const finish = source.indexOf("const lifecycle = require", start);
  assert.ok(start >= 0 && finish > start);
  const messages = [];
  const throttle = [];
  const timers = new Map();
  let id = 0;
  let hidden = true;
  const context = {
    process: { platform: "win32", env: {} },
    PORT: 18791,
    Buffer,
    quitting: false,
    readToken: () => "fixture",
    pyProc: {},
    pyExit: null,
    win: {
      isDestroyed: () => false,
      isVisible: () => !hidden,
      isMinimized: () => hidden,
      webContents: { isOffscreen: () => false, setBackgroundThrottling: value => throttle.push(value) },
    },
    setTimeout(callback) { timers.set(++id, callback); return id; },
    clearTimeout(timer) { timers.delete(timer); },
    http: {
      request(options) {
        assert.equal(options.path, "/api/v2/desktop/efficiency");
        assert.equal(options.method, "POST");
        const request = new EventEmitter();
        request.end = data => messages.push(JSON.parse(data));
        return request;
      },
    },
  };
  vm.runInNewContext(source.slice(start, finish), context);
  const enter = () => {
    context.scheduleBackgroundEfficiency();
    const [timer, callback] = timers.entries().next().value;
    timers.delete(timer);
    callback();
  };

  enter();
  hidden = false;
  context.wakeFromEfficiency();
  hidden = true;
  context.scheduleBackgroundEfficiency();
  hidden = false;
  context.wakeFromEfficiency();
  assert.equal(timers.size, 0);
  assert.deepEqual(throttle, [true, false, false]);
  assert.deepEqual(messages, [
    { background: true, revision: 1 },
    { background: false, revision: 2 },
    { background: false, revision: 3 },
  ]);
});

test("macOS tray uses 18x18 template image and does not bind click handler over context menu", () => {
  const h = createLifecycleHarness({ platform: "darwin" });
  try {
    const win = new h.FakeWindow();
    h.setWindow(win);
    h.instance.attach(win);

    assert.equal(h.trays.length, 1);
    const tray = h.trays[0];
    assert.equal(tray.icon.resized.width, 18);
    assert.equal(tray.icon.resized.height, 18);
    assert.equal(tray.icon.template, true);
    assert.equal(tray.listenerCount("click"), 0);
    assert.equal(tray.listenerCount("double-click"), 0);
    assert.deepEqual(
      Array.from(tray.menu, (item) => item.label).filter(Boolean),
      ["显示主窗口", "隐藏到后台", "结束并退出"],
    );
    const dock = h.getDockStats();
    assert.ok(dock.activationPolicies.includes("regular"));
    assert.ok(dock.dockShowCalls >= 1);
    assert.equal(dock.dockHideCalls, 0);

    // Hiding to background must NOT hide the Dock icon; showing restores Dock + foreground focus.
    h.instance.background();
    assert.equal(h.getDockStats().dockHideCalls, 0);
    h.instance.show();
    assert.ok(h.getDockStats().appFocusCalls >= 1);
    assert.ok(h.getDockStats().dockShowCalls >= 2);
  } finally {
    h.cleanup();
  }
});

test("macOS main.js, updater, and build script preserve regular Dock activation and LaunchServices relaunch", () => {
  const mainSrc = fs.readFileSync(mainFile, "utf8");
  assert.match(mainSrc, /setActivationPolicy\(['"]regular['"]\)/);
  assert.match(mainSrc, /app\.dock\.show/);
  const updater = require(path.join(desktop, "mac-updater.cjs"));
  assert.match(updater.buildUpdateHelperScript(), /\/usr\/bin\/open -a "\$TARGET_APP"/);
  const buildSrc = fs.readFileSync(path.join(desktop, "scripts", "build-macos.cjs"), "utf8");
  assert.match(buildSrc, /run\("\/usr\/bin\/open",\s*\["-a",\s*product\](?:,\s*[^)]+)?\)/);

  // Hidden/test runs must NOT force Dock activation.
  const hHidden = createLifecycleHarness({ platform: "darwin", env: { HARNESS_START_HIDDEN: "1" } });
  try {
    const win = new hHidden.FakeWindow();
    hHidden.setWindow(win);
    hHidden.instance.attach(win);
    assert.deepEqual(hHidden.getDockStats().activationPolicies, []);
    assert.equal(hHidden.getDockStats().dockShowCalls, 0);
  } finally {
    hHidden.cleanup();
  }
});
