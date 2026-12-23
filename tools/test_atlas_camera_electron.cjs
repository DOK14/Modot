// Run with node tools/test_atlas_camera_electron.cjs and MODOT_ATLAS_ELECTRON.
// A hidden Chromium window renders the unbundled shared viewer, with no Modot data.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const { pathToFileURL } = require("node:url");

if (!process.versions.electron) {
  const executable = process.env.MODOT_ATLAS_ELECTRON || process.env.HARNESS_ELECTRON ||
    require("../desktop/node_modules/electron");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-camera-"));
  try {
    const child = require("node:child_process").spawnSync(executable, [__filename, dir], {
      stdio: "inherit", windowsHide: true,
    });
    if (child.error) throw child.error;
    assert.equal(child.status, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true, maxRetries: 4 });
  }
} else {
  const { app, BrowserWindow } = require("electron");
  const dir = process.argv[2];
  app.setPath("userData", dir);
  app.whenReady().then(async () => {
    const window = new BrowserWindow({
      show: false, width: 1250, height: 800,
      webPreferences: { offscreen: true, backgroundThrottling: false },
    });
    const page = path.join(dir, "canvas.html");
    fs.writeFileSync(page, '<!doctype html><style>body{height:100vh;margin:0}</style>');
    await window.loadFile(page);
    const viewer = path.resolve(__dirname, "../atlas-ui");
    const args = [pathToFileURL(path.join(viewer, "viewer.js")).href, fs.readFileSync(path.join(viewer, "viewer.css"), "utf8")];
    const wc = window.webContents;
    const result = await wc.executeJavaScript("(" + exercise + ")(..." + JSON.stringify(args) + ")");
    const { x, y } = result.drawerCenter;
    wc.sendInputEvent({ type: "mouseMove", x, y });
    wc.sendInputEvent({ type: "mouseWheel", x, y, deltaX: 0, deltaY: -120, canScroll: true });
    const scroll = await wc.executeJavaScript("(" + observeScroll + ")()");
    console.log({ ...result, scroll });
    assert.notEqual(result.panned, result.initial);
    assert.equal(result.refreshed, result.panned, "new revision, same board");
    assert.equal(result.back, result.panned, "back to original board");
    assert.equal(result.back3d, result.moduleView, "back to 3D module");
    assert.equal(result.back2d, result.files, "back to 2D file group");
    assert.equal(result.filesReloaded, result.files, "2D file count crossed collapse threshold");
    assert.equal(result.fileReloaded, result.file, "1D symbol count changed");
    assert.equal(result.switched, result.initial, "same session, different checkout");
    assert.equal(result.newScope, result.initial, "same checkout, different scope");
    assert.equal(result.newSession, result.initial, "same checkout, different session");
    assert.ok(scroll.offset > 0, "wheel over test drawer scrolls the list");
    assert.equal(scroll.camera, result.newSession, "wheel over list never zooms the canvas");
    assert.equal(window.isVisible(), false);
    window.destroy();
    app.exit(0);
  }).catch(error => { console.error(error); app.exit(1); });
}

async function exercise(url, css) {
  const { mountAtlasViewer } = await import(url);
  const root = document.body.attachShadow({ mode: "open" });
  const viewer = mountAtlasViewer({ root, css });
  const find = selector => root.querySelector(selector);
  const settled = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const cam = () => find(".av-board-world").style.transform;
  const wheel = target => target.dispatchEvent(new WheelEvent("wheel", {
    deltaY: 120, clientX: 150, clientY: 100, bubbles: true, cancelable: true,
  }));
  const path = "lib/add.py";
  const fileEntry = path => ({ path, moduleId: "lib", submoduleId: "math", change: "unchanged" });
  const mod = (id, layerId) => ({ id, name: id, layerId, change: "unchanged", paths: [path], fileCount: 1 });
  const symbol = id => ({ id, name: id, path, kind: "function", startLine: 1, endLine: 2, change: "unchanged" });
  const payload = {
    runId: "a", revision: "one", activeScope: "working", scope: { projectRoot: "/tree-a" },
    overview: {
      mode: "4d", layers: [{ id: "main", rank: 0 }, { id: "tests", emphasis: "peripheral", rank: 1 }],
      modules: [mod("lib", "main"), ...Array.from({ length: 20 }, (_, i) => mod("test" + i, "tests"))],
      files: [fileEntry(path), ...Array.from({ length: 15 }, (_, i) => fileEntry("lib/op" + i + ".py"))],
      relations: [], submodules: [{ id: "math", name: "math", moduleId: "lib", change: "unchanged" }],
    },
    symbols: { nodes: [symbol("add")], internalEdges: [], externalEdges: [] },
  };
  async function show(changes) {
    Object.assign(payload, changes);
    viewer.setGraph(structuredClone(payload));
    await settled();
    return cam();
  }
  const initial = await show({});
  const board = find(".av-board-viewport");
  wheel(board);
  board.dispatchEvent(new MouseEvent("mousedown", { button: 0, clientX: 100, clientY: 100 }));
  window.dispatchEvent(new MouseEvent("mousemove", { clientX: 150, clientY: 145 }));
  window.dispatchEvent(new MouseEvent("mouseup"));
  const panned = cam();
  payload.overview.modules[0].summary = "Updated annotation";
  const refreshed = await show({ revision: "two" });
  find("[data-atlas-drill-mod=lib]").click();
  await settled();
  wheel(find(".av-board-viewport"));
  const moduleView = cam();
  find("[data-atlas-drill-sub=math]").click();
  await settled();
  wheel(find(".av-board-viewport"));
  const files = cam();
  payload.overview.files.push(fileEntry("lib/more.py"));
  const filesReloaded = await show({ revision: "more-files" });
  viewer.focusFile(path);
  await settled();
  find(".av-sym-name").click();
  await settled();
  wheel(find(".av-board-viewport"));
  const file = cam();
  payload.symbols.nodes.push(symbol("subtract"));
  const fileReloaded = await show({ revision: "three" });
  async function previous() {
    find(".av-nav-btn").click();
    await settled();
    return cam();
  }
  const back2d = await previous();
  const back3d = await previous();
  const back = await previous();
  const switched = await show({ scope: { projectRoot: "/tree-b" } });
  wheel(find(".av-board-viewport"));
  const newScope = await show({ activeScope: "master" });
  wheel(find(".av-board-viewport"));
  const newSession = await show({ runId: "b" });
  find(".av-dock-pill").click();
  await settled();
  const drawer = find(".av-dock-drawer").getBoundingClientRect();
  const drawerCenter = { x: Math.round(drawer.left + drawer.width / 2), y: Math.round(drawer.top + drawer.height / 2) };
  return { initial, panned, refreshed, moduleView, files, filesReloaded, file, fileReloaded,
    back2d, back3d, back, switched, newScope, newSession, drawerCenter };
}

async function observeScroll() {
  const root = document.body.shadowRoot;
  const drawer = root.querySelector(".av-dock-drawer");
  const camera = () => root.querySelector(".av-board-world").style.transform;
  const deadline = performance.now() + 3000;
  while (!drawer.scrollTop && performance.now() < deadline) await new Promise(requestAnimationFrame);
  return { offset: drawer.scrollTop, camera: camera() };
}
