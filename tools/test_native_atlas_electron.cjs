/* Exercise the native Workroom Atlas through the hidden source desktop and a
 * real local backend. The loopback Provider supplies deterministic tool calls. */
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { Driver, wait, sleep } = require("./electron_cdp.cjs");

const source = path.resolve(__dirname, "..");
const threads = "/api/v2/conversations/threads";
const names = { a: "Atlas 甲 · 实测", b: "Atlas 乙 · 无 Git", c: "Atlas 丙 · 纯 Rust" };
const selector = "test_atlas_math.AtlasTests.test_add";
const draftMount = process.argv.includes("--draft") && process.platform !== "win32";
const marker = "ATLAS_NATIVE_CHECK_COMPLETE";
const stepTitle = "核对加法实际通过";
const original = "# Atlas source fixture\n\ndef atlas_add_alpha(a, b):\n    return a - b\n";
// 已有测试调用的改动函数和新增且没有调用方的函数，分别验证改动与孤立筛选。
const corrected = original.replace("a - b", "a + b") + "\ndef atlas_unused_alpha():\n    return 0\n";
const q = JSON.stringify;

if (process.type === "browser") {
  installGuard(process.env.MODOT_ATLAS_GUARD);
  require("../desktop/main.js");
} else if (require.main === module) {
  run().catch(error => { console.error(error.stack); process.exitCode = 1; });
}

// The sidecar suite uses the same hidden desktop, navigation and isolation
// as the full workroom test, without having to start a main chat turn.
module.exports = { run };

function installGuard(file) {
  const Module = require("node:module");
  const {app, BrowserWindow, dialog, ipcMain} = require("electron");
  const report = { electron: process.versions.electron, windows: [], shown: [], dialogs: [], atlasRequests: [], evidenceRequests: [] };
  const save = () => fs.writeFileSync(file, JSON.stringify(report, null, 2));
  for (const method of ["show", "showInactive"]) {
    BrowserWindow.prototype[method] = function () {
      report.shown.push(method);
      throw Error("Offscreen test attempted to show a window");
    };
  }
  for (const method of ["showOpenDialog", "showOpenDialogSync", "showSaveDialog", "showSaveDialogSync",
                        "showMessageBox", "showMessageBoxSync", "showErrorBox"]) {
    dialog[method] = function () {
      report.dialogs.push(method);
      throw Error("Offscreen test attempted to open a native dialog");
    };
  }
  app.on("browser-window-created", (_, win) => {
    report.windows.push({visible: win.isVisible(), offscreen: win.webContents.isOffscreen()});
    win.on("show", () => { report.shown.push("show event"); win.hide(); });
    save();
  });
  const main = path.join(source, "desktop", "main.js");
  const compile = Module.prototype._compile;
  Module.prototype._compile = function (code, filename) {
    if (filename === main) {
      const marker = "webPreferences: {";
      assert.ok(code.includes(marker));
      code = code.replace(marker, marker + "\n      offscreen: true,");
    }
    return compile.call(this, code, filename);
  };
  const handle = ipcMain.handle.bind(ipcMain);
  ipcMain.handle = (method, callback) => handle(method, method !== "workbench:request" ? callback : async (event, args) => {
    const route = String(args?.path ?? "");
    if (/\/(?:atlas-preview|atlas\/shared-projects)(?:[?\/]|$)/.test(route)) {
      (report.atlasStarts ??= []).push(route);
      save();
    }
    // Pause only a selected overview before dispatch, while a newer graph is published.
    if (route.startsWith("/api/v2/atlas/shared-projects/")) {
      const query = new URL(route, "http://localhost").searchParams;
      if (query.get("section") === "overview") {
        const gate = file + ".hold-" + query.get("revision");
        await wait(() => !fs.existsSync(gate), 15000);
      }
    }
    const result = await callback(event, args);
    const item = { path: route, status: result?.status };
    if (/\/atlas\/shared-projects\//.test(route)) (report.sharedRequests ??= []).push(item);
    if (/\/atlas-preview(?:\?|$)/.test(route)) report.atlasRequests.push(item);
    if (/\/evidence\//.test(route)) report.evidenceRequests.push(item);
    if (report.atlasRequests.length || report.evidenceRequests.length) save();
    return result;
  });
  app.on("will-quit", save);
  process.on("exit", save);
}

function localProvider(python) {
  const model = "atlas-local-fixture";
  const received = [];
  const problems = [];
  let resource;
  function choice(res, delta, finish) {
    res.writeHead(200, {"Content-Type":"text/event-stream"});
    res.end("data: " + JSON.stringify({
      id: "atlas-fixture-" + received.length, model,
      choices: [{index: 0, delta, finish_reason: finish}],
    }) + "\n\ndata: [DONE]\n\n");
  }
  const server = http.createServer(async (req, res) => {
    try {
      if (req.method === "GET") {
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ data: [{ id: model, context_window: 262144, max_output_tokens: 1024 }] }));
        return;
      }
      const buffers = [];
      for await (const chunk of req) buffers.push(chunk);
      const request = JSON.parse(Buffer.concat(buffers).toString("utf8"));
      if (!request.stream) {
        received.push("writeback-summary");
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({id:"atlas-writeback",model,
          choices:[{index:0,message:{role:"assistant",
            content:"项目改动已写回，指定的 unittest 已通过。\n\n" + marker},finish_reason:"stop"}]}));
        return;
      }
      const tools = (request.tools || []).map(tool => tool.function?.name);
      const receipts = (request.messages || []).filter(message => message.role === "tool")
        .map(message => {
          try { return JSON.parse(message.content); } catch { return {}; }
        });
      const last = receipts.at(-1);
      const tool = (name, args) => {
        assert.ok(tools.includes(name), "Model packet did not publish " + name);
        received.push(name);
        choice(res, {tool_calls: [{index:0, id:"atlas-fixture-" + received.length, type:"function",
                                  function:{name, arguments:JSON.stringify(args)}}]}, "tool_calls");
      };
      assert.ok(resource, "No fixture conversation owns the Provider call");
      if (received.length === 0 && !tools.includes("atlas_annotation_plan"))
        return tool("use_tool_group", {group:"workspace"});
      assert.ok(!tools.includes("record_atlas_observation"), "The retired Atlas writer must not be in the model packet");
      if (!received.includes("inspect_code"))
        return tool("inspect_code", {resource_id:resource, relative_path:"calc.py"});
      if (!received.includes("write_project_file")) {
        assert.ok(last?.ok && last?.revision, "Inspect must return its exact file revision");
        return tool("write_project_file", {resource_id:resource, relative_path:"calc.py",
                                         text:corrected, expected_revision:last.revision});
      }
      if (!received.includes("run_project_check")) {
        assert.notEqual(last?.ok, false, "The code write must succeed: " + JSON.stringify(last));
        return tool("run_project_check", {resource_id:resource, purpose:"acceptance", await_result:true,
                                         scope_reason:stepTitle,
                                         argv:[draftMount ? "python" : python, "-B", "-m", "unittest", "-v", selector]});
      }
      assert.ok(received.length < 20, "Fixture received unexpected repeated final-answer requests");
      received.push("reply");
      choice(res, {content: marker}, "stop");
    } catch (error) {
      problems.push(error.message);
      if (!res.headersSent) res.writeHead(400, {"Content-Type":"application/json"});
      res.end(JSON.stringify({error: {message: error.message}}));
    }
  });
  return {server, model, received, problems, setResource: id => { resource = id; }};
}

function setupFiles(out, git) {
  const roots = Object.fromEntries(["a", "b", "c"].map(key => [key, path.join(out, "checkout-" + key)]));
  for (const root of Object.values(roots)) fs.mkdirSync(root);
  const target = path.join(roots.a, "calc.py");
  fs.writeFileSync(target, original);
  fs.writeFileSync(path.join(roots.a, "test_atlas_math.py"), [
    "import unittest", "from calc import atlas_add_alpha", "",
    "class AtlasTests(unittest.TestCase):",
    "    def test_add(self):",
    "        self.assertEqual(atlas_add_alpha(1, 2), 3)", "",
  ].join("\n"));
  const runGit = (...args) => execFileSync(git, ["-C", roots.a, ...args], {
    windowsHide:true, encoding:"utf8",
    env:Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith("GIT_CONFIG_"))),
  });
  runGit("init", "-b", "master");
  runGit("-c", "user.name=Atlas Fixture", "-c", "user.email=atlas@fixture.invalid", "add", ".");
  runGit("-c", "user.name=Atlas Fixture", "-c", "user.email=atlas@fixture.invalid", "commit", "-m", "baseline");
  fs.writeFileSync(path.join(roots.b, "other.py"), "def atlas_beta_only():\n    return 2\n");
  fs.writeFileSync(path.join(roots.c, "main.rs"), "fn main() { println!(\"Only Rust here\"); }\n");
  return {roots, target};
}

async function run({ makeProvider = localProvider, exercise } = {}) {
  const python = process.env.HARNESS_PYTHON;
  const git = process.env.HARNESS_GIT;
  assert.ok(python && git, "Set HARNESS_PYTHON and HARNESS_GIT to the existing bundled runtimes");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_ATLAS_TEST_OUTPUT || os.tmpdir(), "native-atlas-ui-"));
  const guard = path.join(out, "offscreen.json");
  const output = path.join(out, "result.json");
  const report = {passed:false, cases:[], fixtureProvider:null};
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), "modot-atlas-projects-"));
  report.fixture = fixture;
  const {roots, target} = setupFiles(fixture, git);
  const provider = makeProvider(python);
  await new Promise(resolve => provider.server.listen(0, "127.0.0.1", resolve));
  const driver = new Driver({
    exe: process.env.MODOT_ATLAS_ELECTRON || require(path.join(source, "desktop", "node_modules", "electron")),
    out, entry:__filename,
    env:{
      MODOT_ATLAS_GUARD:guard,
      HARNESS_DATA:path.join(out, "data"),
      HARNESS_INDEX_DIR:path.join(out, "index"),
      MODOT_ATLAS_SHARED_CACHE:path.join(out, "shared-cache"),
      HARNESS_TEST_ROOT:out,
      HARNESS_PYTHON:python,
      HARNESS_GIT:git,
      HARNESS_SANDBOX_PYTHON_ROOT:process.env.HARNESS_SANDBOX_PYTHON_ROOT || path.dirname(python),
      HARNESS_BASE_URL:"http://127.0.0.1:" + provider.server.address().port + "/v1",
      HARNESS_MODEL:provider.model, HARNESS_API_KEY:"fixture", HARNESS_MAXTOK:"1024",
      ...(provider.atlasModel && {
        HARNESS_ATLAS_BASE_URL:"http://127.0.0.1:" + provider.server.address().port + "/v1",
        HARNESS_ATLAS_MODEL:provider.atlasModel, HARNESS_ATLAS_API_KEY:"fixture",
      }),
      PYTHONUTF8:"1", PYTHONDONTWRITEBYTECODE:"1",
    },
  });
  const js = expression => driver.evaluate(expression);
  const node = selector => "document.querySelector(" + q(selector) + ")";
  const host = node("[data-workroom-atlas]");
  const viewer = node("[data-modot-atlas-preview]");
  const atlas = selector => viewer + "?.shadowRoot?.querySelector(" + q(selector) + ")";
  const button = "[data-workroom-atlas-open]";
  const input = node("#agent-composer");
  const cm = node(".workroom-text-editor .cm-content") + "?.cmTile?.root?.view";
  const visible = expression => "(" + expression + ")?.checkVisibility()";
  async function expect(expression, message, timeout = 15000) {
    try {
      return await wait(() => js(expression), timeout);
    } catch (error) {
      const diagnostic = await js("(()=>{const root=" + host + ";return {title:document.title," +
        "workroom:document.querySelector('.project-workroom')?.innerText.slice(0,1000)," +
        "atlas:(" + viewer + ")?.shadowRoot?.textContent.slice(-1300) ?? root?.textContent.slice(0,1300)}})()").catch(() => ({}));
      throw Error(message + "\n" + JSON.stringify(diagnostic), {cause:error});
    }
  }
  async function click(expression, message = "Click control") {
    await expect(visible(expression) + " && !(" + expression + ")?.disabled", message);
    await js("(()=>{const element=" + expression + ";if(typeof element.click==='function')element.click();" +
      "else element.dispatchEvent(new MouseEvent('click',{bubbles:true,composed:true}));})()");
  }
  async function api(route, body) {
    const response = await driver.request(route, body);
    assert.equal(response.status, 200, route + " " + JSON.stringify(response.body).slice(0, 1000));
    return response.body;
  }
  async function check(name, operation) {
    try { report.cases.push({name, passed:true, detail:await operation()}); }
    catch (error) { report.cases.push({name, passed:false, error:error.message}); throw error; }
  }
  async function capture(name) {
    const image = await driver.page.call("Page.captureScreenshot", {format:"png",captureBeyondViewport:false});
    fs.writeFileSync(path.join(out, name + ".png"), Buffer.from(image.data, "base64"));
  }
  async function seed(key) {
    const title = names[key];
    const project = await api("/api/v2/projects", {name:title});
    const endpoint = "/api/v2/projects/" + project.id + "/resources";
    const resource = await api(endpoint, {kind:"code", path:roots[key]});
    await api(endpoint + "/" + resource.id + "/permission", {permission:"read",write:key === "a",execute:key === "a",confirm:true});
    const thread = await api(threads, {title, projectId:project.id, permissionMode:"auto",
      ...(draftMount && key === "a" && {sandboxDraft:true})});
    await api(threads + "/" + thread.id + "/scope", {projectId:project.id, resourceIds:[resource.id]});
    return {thread, resource, endpoint:threads + "/" + thread.id};
  }
  let expectedProject;
  async function showChat(item) {
    if (await js("!document.querySelector('[data-surface=\"agent\"]:not([hidden])')"))
      await click(node('.surface-navigation [aria-label="对话"]'), "Return to the real conversation surface");
    const row = node("[data-conversation-id=" + q(item.thread.id) + "] > button");
    if (!(await js(visible(row)))) {
      await click(node(".sidebar-project-toggle[aria-label=" + q(item.thread.title) + "][aria-expanded=false]"),
                  "Expand the project containing " + item.thread.title);
    }
    await click(row, "Select " + item.thread.title);
    await expect(node(".conversation-header") + "?.textContent.includes(" + q(item.thread.title) + ")", "Open correct conversation");
    expectedProject = item.thread.title;
  }
  async function showAtlas() {
    if (!(await js(visible(node('[data-surface="workbench"]')))))
      await click(node('.surface-navigation [aria-label="工作间"]'), "Open the real workroom surface");
    const toggle = node(button);
    const bound = node(".workroom-project-picker summary strong");
    await expect(visible(toggle) + " && " + bound + "?.textContent===" + q(expectedProject),
                 "Wait for the native workroom control in " + expectedProject);
    // 图谱只在本窗口首次打开时确认，后续从工作间返回会复用原画布。
    assert.equal(await js("!!document.querySelector('[data-workroom-atlas-nav]')"), false,
      "Workroom must no longer embed a duplicate Atlas sidebar tab");
    const firstVisit = await js("!document.querySelector('[data-surface=atlas]')");
    await click(toggle, "Jump from Workroom to dedicated Atlas page");
    if (firstVisit) await click(node("[data-atlas-entry-confirm]"), "Confirm the first Atlas load");
    await expect(visible(node('[data-surface="atlas"]')) + " && " + visible(host),
                 "Wait for the dedicated Atlas surface to mount");
  }
  async function graphOverview(item) {
    const scope = await api("/api/v2/workroom?conversationId=" + item.thread.id);
    const query = new URLSearchParams({resourceId:item.resource.id,scopeRevision:scope.scopeRevision,section:"overview"});
    const page = await api(item.endpoint + "/atlas-preview?" + query);
    assert.equal(page.nextOffset, null, "Small fixture must fit one page");
    return JSON.parse(page.chunk);
  }

  const searchRow = (root, name) => "Array.from((" + root + ")?.querySelectorAll('[data-atlas-search-result]') ?? [])" +
    ".find(element=>element.querySelector('.av-search-name')?.textContent===" + q(name) + ")";

  async function searchSymbol(name) {
    const search = atlas("[data-atlas-search]");
    await expect(visible(search), "Show graph search");
    await js("(()=>{const input=" + search + ";input.blur();input.focus();input.value=" + q(name) +
      ";input.dispatchEvent(new Event('input',{bubbles:true}));})()");
    const row = searchRow(viewer + "?.shadowRoot", name);
    await expect(visible(row), "Find symbol " + name);
    return row;
  }

  async function checkEmptyFilters(root) {
    const row = name => searchRow(root, name);
    const chip = label => "Array.from((" + root + ").querySelectorAll('.av-search-chips button'))" +
      ".find(button=>button.textContent===" + q(label) + ")";
    const search = root + ".querySelector('[data-atlas-search]')";
    await js("(()=>{const input=" + search + ";input.focus();input.value='';" +
      "input.dispatchEvent(new Event('input',{bubbles:true}));})()");
    await expect(visible(row("test_atlas_math.py")), "All results include the unchanged test file");
    await click(chip("仅改动"), "Filter changed items with an empty query");
    await expect(visible(row("atlas_add_alpha")) + " && " + visible(row("atlas_unused_alpha")) +
      " && !(" + row("test_atlas_math.py") + ")", "Only changed functions, without the unchanged test file");
    assert.match(await js("(" + row("atlas_add_alpha") + ").textContent"), /calc\.py:3/);
    await click(chip("孤立符号"), "Filter orphan symbols with an empty query");
    await expect(visible(row("atlas_unused_alpha")) + " && !(" + row("atlas_add_alpha") + ")",
      "Orphan results exclude the function called by the test");
    assert.deepEqual(await js("Array.from((" + root + ").querySelectorAll('[data-atlas-search-result] .av-search-name')," +
      "el=>el.textContent)"), ["atlas_unused_alpha"]);
    assert.match(await js("(" + row("atlas_unused_alpha") + ").textContent"), /calc\.py:6/);
    assert.equal(await js(search + ".value"), "");
    await click(chip("全部"), "Reset the search filter");
    await expect(visible(row("test_atlas_math.py")), "Restore the unchanged test file");
  }

  try {
    await driver.start();
    await driver.page.call("Emulation.setFocusEmulationEnabled", {enabled:true});
    await driver.page.call("Emulation.setDeviceMetricsOverride", {width:1440,height:950,deviceScaleFactor:1,mobile:false});
    await js("window.workbench.displayLanguage('zh-CN')");
    if (exercise) {
      await exercise({driver, api, js, node, click, check, capture, expect, visible, seed, showChat,
        showAtlas, searchSymbol, graphOverview, provider, fixture, roots, git, out});
      assert.deepEqual(provider.problems, []);
      report.passed = true;
      return;
    }
    const [a, b, c] = await Promise.all(["a", "b", "c"].map(seed));
    provider.setResource(a.resource.id);
    await driver.page.call("Page.reload");
    await showChat(a);
    await check("Actual L0 repairs fixture and runs one named acceptance check", async () => {
      await api(a.endpoint + "/send", {text:"修正 calc.py 的加法，并用指定的 unittest 单项验证。"});
      await expect("(" + node("#feed") + "?.textContent.includes(" + q(marker) + ") || " +
        node("#feed") + "?.textContent.includes('1 处改动已写回项目'))", "Wait for the local fixture turn", 75000);
      await wait(async () => !(await api(threads)).threads.find(item => item.id === a.thread.id)?.runtime?.active, 90000);
      assert.deepEqual(provider.problems, []);
      assert.equal(fs.readFileSync(target, "utf8"), corrected);
      assert.ok(provider.received.includes("run_project_check"));
      if (process.platform !== "win32") {
        const dir = path.join(out, "data/runs/workbench/processes");
        const receipts = fs.readdirSync(dir).filter(name => /^[a-f0-9]{32}\.json$/.test(name))
          .map(name => JSON.parse(fs.readFileSync(path.join(dir, name), "utf8")));
        const check = receipts.find(row => row.kind === "check" && row.argv.includes(selector));
        const backend = process.platform === "darwin" ? "seatbelt" : "bubblewrap";
        assert.equal(check?.isolation, backend + (draftMount ? "-project-overlay" : "-task-copy"));
        assert.equal(check.executionEnvironment.sourceMode, draftMount ? "readonly_overlay" : "readonly");
        assert.equal(check.exitCode, 0);
      }
      return {sourceWritten:true, providerCheckCalled:true};
    });

    const draftA = "甲会话未发送草稿";
    const draftB = "乙会话独立草稿";
    await driver.type(draftA);
    await expect(input + "?.value===" + q(draftA), "Save unsent chat draft A");
    await check("A → B → A opens each worktree symbol and keeps both drafts", async () => {
      await showAtlas();
      const alpha = await searchSymbol("atlas_add_alpha");
      assert.match(await js("(" + alpha + ").textContent"), /calc\.py:3/);
      await checkEmptyFilters(viewer + "?.shadowRoot");
      await showChat(b);
      await expect(input + "?.value===''", "New conversation starts with no inherited draft");
      await driver.type(draftB);
      await showAtlas();
      const beta = await searchSymbol("atlas_beta_only");
      assert.match(await js("(" + beta + ").textContent"), /other\.py:1/);
      await showChat(a);
      await expect(input + "?.value===" + q(draftA), "Restore draft A");
      await showAtlas();
      await searchSymbol("atlas_add_alpha");
      await showChat(b);
      await expect(input + "?.value===" + q(draftB), "Restore draft B");
      await showChat(a);
      return [a.thread.id,b.thread.id,a.thread.id];
    });

    await check("An actual graph symbol opens the exact file and line", async () => {
      await showAtlas();
      await click(await searchSymbol("atlas_add_alpha"), "Open the measured symbol");
      await click(atlas('[data-atlas-code-tab="source"]'), "Show the measured symbol's source");
      await click(atlas("[data-atlas-preview-open-source]"), "Open the symbol in the workroom");
      await expect("(" + cm + ")?.state.doc.toString().includes('def atlas_add_alpha') && (" + cm +
        ")?.state.doc.lineAt((" + cm + ").state.selection.main.head).number===3", "Open calc.py and jump to line 3");
      await capture("atlas-workroom-source");
      return {file:"calc.py", line:3};
    });

    await check("The new graph directly opens the check evidence preserved for this run", async () => {
      await showAtlas();
      await click(node("[data-atlas-preview-checks]"), "List check receipts in the canvas");
      const run = node("[data-atlas-preview-check-run]");
      await expect(visible(run), "The completed task is present");
      const evidenceButton = node("[data-atlas-preview-check-receipt]");
      await click(evidenceButton, "Open the original check receipt");
      const evidence = node(".evidence-inspector");
      await expect(visible(evidence) + " && " + evidence + "?.textContent.includes(" +
        q("test_add (" + selector + ") ... ok") + ") && " + evidence +
        "?.textContent.includes('Ran 1 test')", "Read the actual unittest receipt");
      await capture("atlas-check-receipt");
      return {check:selector, runId:await js(run + "?.getAttribute('data-atlas-preview-check-run')")};
    });

    await check("The canvas fits its host, supports both themes and opens the actual master diff", async () => {
      await showChat(a);
      await showAtlas();
      const shell = atlas(".av-shell");
      await expect(visible(shell) + " && Math.abs(" + shell + ".getBoundingClientRect().height - " +
        viewer + ".getBoundingClientRect().height) < 2", "Keep the canvas inside its host");
      const initialTheme = await js(shell + "?.dataset.theme");
      assert.ok(["light", "dark"].includes(initialTheme));
      const alternateTheme = initialTheme === "dark" ? "light" : "dark";
      await driver.page.call("Emulation.setEmulatedMedia", {features:[{name:"prefers-color-scheme",value:alternateTheme}]});
      await expect("document.documentElement.dataset.theme===" + q(alternateTheme) +
        " && " + shell + "?.dataset.theme===" + q(alternateTheme), "Follow the alternate application theme");
      await click(atlas("[data-atlas-theme-toggle]"), "Pin the Atlas theme");
      await expect("document.documentElement.dataset.theme===" + q(alternateTheme) +
        " && " + shell + "?.dataset.theme===" + q(initialTheme), "Keep the manually chosen theme inside Atlas");
      await driver.page.call("Emulation.setEmulatedMedia", {features:[{name:"prefers-color-scheme",value:initialTheme}]});
      await expect("document.documentElement.dataset.theme===" + q(initialTheme), "Apply the first theme to Modot");
      await driver.page.call("Emulation.setEmulatedMedia", {features:[{name:"prefers-color-scheme",value:alternateTheme}]});
      await expect("document.documentElement.dataset.theme===" + q(alternateTheme) +
        " && " + shell + "?.dataset.theme===" + q(initialTheme), "Keep the pin when the host theme changes");
      await driver.page.call("Emulation.setEmulatedMedia", {features:[]});

      await js("window.workbench.displayLanguage('en').then(() => window.dispatchEvent(new Event('languagechange')))");
      await expect("document.documentElement.lang==='en' && " + shell + "?.dataset.locale==='en'",
        "Follow the application language without remounting");
      await click(atlas("[data-atlas-locale-toggle]"), "Pin Chinese inside Atlas");
      await expect("document.documentElement.lang==='en' && " + shell + "?.dataset.locale==='zh'",
        "Keep the canvas language separate from the application");
      await js("window.workbench.displayLanguage('zh-CN').then(() => window.dispatchEvent(new Event('languagechange')))");
      await expect("document.documentElement.lang==='zh-CN'", "Restore the desktop language");

      await click(atlas("[data-atlas-scope-btn]"), "Open the Atlas scope menu");
      await click(atlas('[data-atlas-scope-option="master"]'), "Compare the actual checkout against master");
      await expect(atlas(".av-scope-label") + "?.textContent.toLowerCase().includes('master')", "Load the master view");
      await click(await searchSymbol("atlas_add_alpha"), "Inspect the changed function");
      await click(atlas('[data-atlas-code-tab="symbolDiff"]'), "Show its versioned diff");
      await expect(atlas(".av-inspector") + "?.textContent.includes('return a + b') && " +
        atlas(".av-inspector") + "?.textContent.includes('return a - b')", "Show both sides of the recorded change");
      await click(atlas("[data-atlas-scope-btn]"), "Return to the scope menu");
      await click(atlas('[data-atlas-scope-option="working"]'), "Return to the working tree");
      await expect(atlas(".av-scope-label") + "?.textContent.includes('工作区')", "Restore the working view");

      // 验证悬浮工具坞、隐藏重复品牌头，以及窄窗下详情栏自动切到底部抽屉并支持手动切换停靠模式。
      await expect(visible(node("[data-atlas-floating-dock]")), "Show floating canvas dock");
      assert.equal(await js(atlas(".av-shell") + "?.dataset.hideBrand"), "1");
      await capture("atlas-full-1440");

      await driver.page.call("Emulation.setDeviceMetricsOverride", {width:700,height:620,deviceScaleFactor:1,mobile:false});
      await click(await searchSymbol("atlas_add_alpha"), "Open inspector in 700x620 narrow window");
      await expect(atlas(".av-body") + "?.dataset.inspectorDock==='bottom'", "Auto-dock inspector to bottom on 700x620 window");
      await capture("atlas-narrow-700-bottom");
      await click(atlas('[data-atlas-inspector-dock="float"]'), "Switch inspector to float overlay at 700x620");
      await expect(atlas(".av-body") + "?.dataset.inspectorDock==='float'", "Apply float inspector dock");
      // A6 回归：700×620 窄窗下浮层详情面板绝不可与底部悬浮工具坞（含「编辑白话」按钮）重叠。
      const overlap = await js(`(()=>{
        const ins = (${atlas(".av-inspector")})?.getBoundingClientRect();
        const dock = (${node("[data-atlas-floating-dock]")})?.getBoundingClientRect();
        if (!ins || !dock) return { ok: false, reason: "missing" };
        const ox = Math.max(0, Math.min(ins.right, dock.right) - Math.max(ins.left, dock.left));
        const oy = Math.max(0, Math.min(ins.bottom, dock.bottom) - Math.max(ins.top, dock.top));
        return { ok: ox * oy === 0, ox: Math.round(ox), oy: Math.round(oy), insBottom: Math.round(ins.bottom), dockTop: Math.round(dock.top) };
      })()`);
      assert.equal(overlap.ok, true, "Float inspector overlapped floating dock at 700x620: " + JSON.stringify(overlap));
      await capture("atlas-narrow-700-float");
      await click(atlas('[data-atlas-inspector-dock="right"]'), "Switch inspector back to right");
      await expect(atlas(".av-body") + "?.dataset.inspectorDock==='right'", "Restore right inspector dock");
      // 乙在后台重发布后，旧列表切到乙应自动重读新图，同时清空甲画布。
      await driver.page.call("Emulation.setDeviceMetricsOverride", {width:1440,height:950,deviceScaleFactor:1,mobile:false});
      await click(node("[data-atlas-shared-projects]"), "Open shared projects library");
      await expect(visible(node("[data-atlas-shared-project]")), "Show shared projects selector");
      const sharedList = await api("/api/v2/atlas/shared-projects");
      const sharedA = sharedList.projects.find(p => p.path.toLowerCase() === roots.a.toLowerCase());
      const sharedB = sharedList.projects.find(p => p.path.toLowerCase() === roots.b.toLowerCase());
      assert.ok(sharedA && sharedB, "Both A and B must be present in shared library");
      await click(node(`[data-atlas-shared-project="${sharedA.id}"]`), "Preview shared project A");
      await expect(visible(node("[data-atlas-shared-preview]")) + " && " + visible(node("[data-atlas-shared-path]")), "Load shared project A preview");
      const sharedRoot = node("[data-atlas-shared-preview]") + "?.shadowRoot";
      const sharedInput = sharedRoot + "?.querySelector('[data-atlas-search]')";
      const sharedReads = (project, section) => JSON.parse(fs.readFileSync(guard, "utf8")).sharedRequests.filter(row =>
        row.path.includes("/" + project.id + "?") && row.path.includes("section=" + section));
      const searches = project => sharedReads(project, "search").map(row => {
        const params = new URL(row.path, "http://localhost").searchParams;
        return [params.get("query"), params.get("filter") || "all", row.status];
      });
      async function showSharedFiles(project, filename, symbol) {
        // 小图空搜索应补出首图没有的函数，不能为此读全仓的符号分页。
        await expect(sharedRoot + "?.textContent.includes('核心代码')", "Wait for the shared overview");
        await js("(()=>{const input=" + sharedInput + ";input.blur();input.focus()})()");
        await expect(sharedRoot + "?.textContent.includes(" + q(filename) + ")", "Show " + filename + " from the shared overview");
        const suggested = searchRow(sharedRoot, symbol);
        await expect(visible(suggested), "Suggest " + symbol + " without typing");
        assert.equal(await js(sharedInput + ".value"), "");
        assert.ok((await js("(" + suggested + ").textContent")).includes(filename + ":"));
        assert.deepEqual(searches(project), [["", "all", 200]]);
        assert.equal(sharedReads(project, "symbols").length, 0);
      }
      await showSharedFiles(sharedA, "calc.py", "atlas_add_alpha");
      await capture("atlas-shared-1440");
      await checkEmptyFilters(sharedRoot);
      assert.deepEqual(searches(sharedA), [["", "all", 200], ["", "changed", 200], ["", "orphan", 200]]);
      assert.equal(sharedReads(sharedA, "symbols").length, 0);
      // 在共享列表已加载后，给乙新增函数并同步重发布乙，使前端列表里乙的 revision 过期（触发 409 版本冲突）。
      fs.writeFileSync(path.join(roots.b, "other.py"), "def atlas_beta_only():\n    return 1\n\ndef atlas_beta_v2():\n    return 2026\n", "utf8");
      await graphOverview(b);
      const updatedSharedB = (await api("/api/v2/atlas/shared-projects")).projects.find(p => p.id === sharedB.id);
      assert.notEqual(updatedSharedB?.revision, sharedB.revision, "Shared B revision must advance before clicking stale list entry");
      // 切换项目时，顶栏、搜索和画布必须属于同一检出目录。
      await js(`(()=>{const d = document.querySelector(".atlas-shared-picker"); if (d) { d.open = true; d.dispatchEvent(new Event("toggle")); }})()`);
      await click(node(`[data-atlas-shared-project="${sharedB.id}"]`), "Switch to stale-revision shared project B");
      await expect(`(${node("[data-atlas-shared-path]")})?.textContent?.toLowerCase() === ${q(roots.b.toLowerCase())}`, "Header switches to B path");
      await showSharedFiles(sharedB, "other.py", "atlas_beta_v2");
      assert.deepEqual(sharedReads(sharedB, "overview").map(row => row.status), [409, 200]);
      const staleLeak = await js(`(()=>{
        const txt = (${node("[data-atlas-shared-preview]")})?.shadowRoot?.textContent || "";
        return txt.includes("atlas_add_alpha") || txt.includes("calc.py");
      })()`);
      assert.equal(staleLeak, false, "Stale project A nodes/files leaked after switching to conflicting shared project B");
      await js(sharedInput + ".focus()");
      await expect(visible(sharedRoot + "?.querySelector('[data-atlas-search-result]')"), "Show local matches on focus");
      assert.deepEqual(searches(sharedB), [["", "all", 200]]);
      fs.appendFileSync(path.join(roots.b, "other.py"), "\ndef atlas_beta_v3():\n    return 3\n", "utf8");
      await graphOverview(b);
      await driver.page.call("Input.insertText", {text:"atlas_beta_v3"});
      const match = searchRow(sharedRoot, "atlas_beta_v3");
      await expect(visible(match), "Find the new symbol itself, not just its filename or summary");
      assert.equal(await js(sharedInput + ".value"), "atlas_beta_v3");
      assert.deepEqual(searches(sharedB), [
        ["", "all", 200], ["atlas_beta_v3", "all", 409], ["atlas_beta_v3", "all", 200],
      ]);
      await click(match, "Open one file from the refreshed symbol search");
      await expect(visible(sharedRoot + "?.querySelector('.av-sym-node')"), "Read the selected file's symbols");
      assert.deepEqual(sharedReads(sharedB, "fileSymbols").map(row => row.status), [200]);
      assert.equal(sharedReads(sharedB, "symbols").length, 0);

      // 同一项目的总览和自动刷新都赶上下一次发布，旧版函数不能挂在新版项目下。
      const refresh = sharedRoot + "?.querySelector('[data-atlas-refresh]')";
      async function publishBeta(version) {
        fs.appendFileSync(path.join(roots.b, "other.py"), "\ndef atlas_beta_v" + version + "():\n    return " + version + "\n", "utf8");
        await graphOverview(b);
        const list = await api("/api/v2/atlas/shared-projects");
        return list.projects.find(p => p.id === sharedB.id).revision;
      }
      const pending = new Set();
      const hold = revision => {
        pending.add(revision);
        fs.writeFileSync(guard + ".hold-" + revision, "");
      };
      const release = revision => {
        fs.unlinkSync(guard + ".hold-" + revision);
        pending.delete(revision);
      };
      const waitForOverview = revision => wait(() =>
        JSON.parse(fs.readFileSync(guard, "utf8")).atlasStarts.some(route =>
          route.includes("/" + sharedB.id + "?") && route.includes("section=overview") && route.includes(revision)), 10000);
      try {
        const v4 = await publishBeta(4);
        hold(v4);
        await click(refresh, "Refresh the shared project with a function selected");
        await waitForOverview(v4);
        const v5 = await publishBeta(5);
        hold(v5);
        release(v4);
        await waitForOverview(v5);
        assert.equal(await js(sharedInput + ".value"), "atlas_beta_v3", "Keep the query during automatic recovery");
        await publishBeta(6);
        release(v5);
        await expect(sharedRoot + "?.textContent.includes('共享图谱已更新') && !" + refresh + "?.disabled",
                     "Leave the conflict visible and allow manual refresh");
        assert.deepEqual(sharedReads(sharedB, "overview").slice(-2).map(row => row.status), [409, 409]);
        assert.equal(await js("!!" + sharedRoot + "?.querySelector('.av-sym-node,.av-inspector.is-open')"), false,
                     "Do not show old symbols or details after conflicting revisions");
      } finally {
        for (const revision of pending) release(revision);
      }
      await click(refresh, "Refresh after both conflicts");
      await expect(sharedRoot + "?.textContent.includes('核心代码')", "Recover the current shared graph");
      await js("(()=>{const input=" + sharedInput + ";input.blur();input.focus();input.value='atlas_beta_v6';" +
        "input.dispatchEvent(new Event('input',{bubbles:true}));})()");
      await click(searchRow(sharedRoot, "atlas_beta_v6"), "Find the latest shared function after retry");
      await expect(visible(sharedRoot + "?.querySelector('.av-sym-node')") +
        " && " + sharedRoot + "?.textContent.includes('atlas_beta_v6')", "Read the latest file and symbol");
      assert.deepEqual(sharedReads(sharedB, "fileSymbols").map(row => row.status), [200, 200]);
      assert.equal(sharedReads(sharedB, "symbols").length, 0);
      await click(node("[data-atlas-shared-projects]"), "Return from shared projects to live Atlas");
      await expect(visible(node("[data-modot-atlas-preview]")) + " && " + visible(node("[data-atlas-edit-summary]")),
                   "Return to live Atlas canvas and finish loading");

      // A4 回归：保留甲会话与甲图谱，在工作间把项目切到乙（已有会话）以及丁（无活跃会话），点「图谱」必须分别带到乙图谱和丁专属引导。
      const rootD = path.join(out, "project-d-no-session");
      fs.mkdirSync(rootD, { recursive: true });
      fs.writeFileSync(path.join(rootD, "solo.py"), "def atlas_delta_solo():\n    return 4\n", "utf8");
      const projD = await api("/api/v2/projects", { name: "Atlas 丁 · 无会话" });
      const resD = await api("/api/v2/projects/" + projD.id + "/resources", { kind: "code", path: rootD });
      await api("/api/v2/projects/" + projD.id + "/resources/" + resD.id + "/permission", { permission: "read", write: false, execute: false, confirm: true });

      const bProjectId = (await api("/api/v2/workroom?conversationId=" + b.thread.id)).project.id;
      const rootB2 = path.join(fixture, "checkout-b-second");
      fs.mkdirSync(rootB2);
      fs.writeFileSync(path.join(rootB2, "second.py"), "# Second B root\n\ndef atlas_beta_second():\n    return 42\n");
      const resourcesB = "/api/v2/projects/" + bProjectId + "/resources";
      const b2 = await api(resourcesB, {kind:"code", path:rootB2});
      await api(resourcesB + "/" + b2.id + "/permission", {permission:"read", write:false, execute:false, confirm:true});
      await api(b.endpoint + "/scope", {projectId:bProjectId, resourceIds:[b.resource.id, b2.id]});
      await click(node('.surface-navigation [aria-label="工作间"]'), "Switch to Workroom while Chat A stays active");
      await expect(visible(node('[data-surface="workbench"]')), "Show Workroom surface");
      // 1) 工作间切换到乙项目（与甲会话解耦）
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = ${q(bProjectId)}; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`document.querySelector('[data-surface="workbench"] .workroom-project-picker summary strong')?.textContent === ${q(names.b)}`, "Workroom switches to project B");
      await click(node(button), "Click Workroom Atlas button on project B");
      await expect(visible(node('[data-surface="atlas"]')) + " && " + visible(host), "Open Atlas page for project B");
      await searchSymbol("atlas_beta_only");

      // 主聊天保留在甲。图谱里仅切换乙的代码根，检查每次读取和实际打开的源码。
      const picker = node('[data-surface="atlas"] .workroom-project-picker');
      const readOverviews = () => JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests
        .filter(r => new URL(r.path, "http://localhost").searchParams.get("section") === "overview");
      const startB2 = readOverviews().length;
      await click(picker + ".querySelector('summary')", "Open project B picker in Atlas");
      const selectRoot = picker + ".querySelector('select[aria-label=项目代码目录]')";
      await expect(visible(selectRoot) + " && " + selectRoot + ".value===" + q(b.resource.id), "B starts on its first root");
      await js(`(()=>{const field=${selectRoot};field.value=${q(b2.id)};field.dispatchEvent(new Event("change",{bubbles:true}));})()`);
      await wait(() => readOverviews().length > startB2, 15000);
      const requestedB2 = () => readOverviews().slice(startB2).every(request => {
        const url = new URL(request.path, "http://localhost");
        return request.status === 200 && url.pathname === b.endpoint + "/atlas-preview"
          && url.searchParams.get("resourceId") === b2.id;
      });
      assert.ok(requestedB2(), "Selecting B2 must stay in B: " + JSON.stringify(readOverviews().slice(startB2)));
      await expect(picker + ".querySelector('summary').title===" + q(rootB2), "Show the selected B2 checkout");
      await click(await searchSymbol("atlas_beta_second"), "Locate B2's unique symbol");
      await click(atlas('[data-atlas-code-tab="source"]'), "Show the B2 source");
      await click(atlas("[data-atlas-preview-open-source]"), "Open second.py from Atlas");
      await expect("(" + cm + ")?.state.doc.toString().includes('def atlas_beta_second') && (" + cm +
        ")?.state.doc.lineAt((" + cm + ").state.selection.main.head).number===3", "Open second.py at line 3");
      assert.ok(requestedB2(), "The Atlas owner must remain on B while opening the source");
      await click(node('.surface-navigation [aria-label="对话"]'), "Check the active chat after opening B2");
      await expect(node(".conversation-header") + "?.textContent.includes(" + q(names.a) + ")", "Keep the main chat on A");

      // 2) 工作间切换到无活跃会话的丁项目，点「图谱」必须展示丁专属绑定引导，而不是回到甲图谱！
      await click(node('.surface-navigation [aria-label="工作间"]'), "Return to Workroom to select sessionless project D");
      await expect(visible(node('[data-surface="workbench"]')), "Show Workroom surface for D");
      await expect("Array.from(document.querySelectorAll('.workroom-project-picker option')).some(e=>e.value===" +
        q(projD.id) + ")", "Wait for project D in the refreshed list");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = ${q(projD.id)}; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`document.querySelector('[data-surface="workbench"] .workroom-project-picker summary strong')?.textContent === "Atlas 丁 · 无会话"`, "Workroom switches to sessionless project D");
      await click(node(button), "Click Workroom Atlas button on sessionless project D");
      await expect(visible(node('[data-surface="atlas"] [data-atlas-empty-guide]')) + ` && (document.querySelector('[data-surface="atlas"] [data-atlas-empty-guide]')?.textContent || "").includes("Atlas 丁 · 无会话")`, "Show project D's own binding guide instead of project A");

      // 3) A4 二次复核回归：同项目存在「较早原目录会话」与「较新独立工作树会话」（两棵检出各放独有符号），主聊天保持甲。
      //    分别从原目录与独立工作树点顶部「图谱」并点「源码」，以及验证无匹配原目录会话时绝不误用独立工作树会话。
      const rootMulti = path.join(out, "project-multi-checkout");
      fs.mkdirSync(rootMulti, { recursive: true });
      fs.writeFileSync(path.join(rootMulti, "orig_only.py"), "def atlas_multi_orig_only():\n    return 101\n", "utf8");
      const gitMulti = (...args) => execFileSync(git, ["-C", rootMulti, "-c", "user.name=Atlas Fixture", "-c", "user.email=atlas@fixture.invalid", "-c", "commit.gpgsign=false", ...args], { windowsHide: true, encoding: "utf8" });
      gitMulti("init", "-b", "master");
      gitMulti("add", ".");
      gitMulti("commit", "-m", "original checkout");
      const projMulti = await api("/api/v2/projects", { name: "Atlas 戊 · 多检出" });
      const resMulti = await api("/api/v2/projects/" + projMulti.id + "/resources", { kind: "code", path: rootMulti });
      await api("/api/v2/projects/" + projMulti.id + "/resources/" + resMulti.id + "/permission", { permission: "read", write: true, execute: false, confirm: true });
      const olderThread = await api(threads, { title: "戊 · 原目录早会话", projectId: projMulti.id, permissionMode: "auto" });
      await api(threads + "/" + olderThread.id + "/scope", { projectId: projMulti.id, resourceIds: [resMulti.id] });
      await sleep(1100);
      const newerThread = await api(threads, { title: "戊 · 独立工作树新会话", projectId: projMulti.id, permissionMode: "auto" });
      const newerEp = threads + "/" + newerThread.id;
      await api(newerEp + "/scope", { projectId: projMulti.id, resourceIds: [resMulti.id] });
      const wtPlan = await api(newerEp + "/worktree-session?resource=" + resMulti.id);
      assert.deepEqual(wtPlan.blocked, []);
      const wtSwitched = await api(newerEp + "/worktree-session", { resourceId: resMulti.id, token: wtPlan.token, confirm: true });
      assert.equal(wtSwitched.state, "switched");
      assert.notEqual(wtSwitched.path.toLowerCase(), rootMulti.toLowerCase());
      fs.writeFileSync(path.join(wtSwitched.path, "wt_only.py"), "def atlas_multi_wt_only():\n    return 202\n", "utf8");
      const wtCtx = await api("/api/v2/workroom?conversationId=" + newerThread.id);
      const wtRoot = wtCtx.roots.find(r => r.path.toLowerCase() === wtSwitched.path.toLowerCase());
      assert.ok(wtRoot, "Independent worktree root must exist");

      // 3a) 正向：主聊天保持甲，工作间选戊（原目录），点「图谱」必须命中较早原目录会话的 atlas_multi_orig_only，且点源码打开 orig_only.py。
      const reqBeforeOrig = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.length;
      await click(node('.surface-navigation [aria-label="工作间"]'), "Switch to Workroom for multi-checkout original dir");
      await expect(visible(node('[data-surface="workbench"]')), "Show Workroom surface for multi-checkout");
      await expect(`Array.from(document.querySelectorAll('[data-surface="workbench"] .workroom-project-picker select[aria-label="工作间项目"] option')).some(o=>o.value===${q(projMulti.id)})`, "Wait for multi-checkout project option");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = ${q(projMulti.id)}; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`document.querySelector('[data-surface="workbench"] .workroom-project-picker summary strong')?.textContent === "Atlas 戊 · 多检出"`, "Workroom selects multi-checkout original dir");
      await click(node(button), "Jump to Atlas from original checkout of multi-checkout project");
      await expect(visible(node('[data-surface="atlas"]')) + " && " + visible(host), "Mount Atlas for original checkout");
      await click(await searchSymbol("atlas_multi_orig_only"), "Find and open original checkout unique symbol");
      const reqAfterOrig = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.slice(reqBeforeOrig);
      assert.ok(reqAfterOrig.some(r => r.path.includes(olderThread.id) && r.path.includes("section=overview") && r.status === 200),
        "Original checkout jump must hit older original-dir thread with 200: " + JSON.stringify(reqAfterOrig));
      assert.equal(reqAfterOrig.some(r => r.path.includes(newerThread.id)), false,
        "Original checkout jump must never send Atlas request to newer worktree thread: " + JSON.stringify(reqAfterOrig));
      await click(atlas('[data-atlas-code-tab="source"]'), "Show original checkout symbol source");
      await click(atlas("[data-atlas-preview-open-source]"), "Open orig_only.py from Atlas");
      await expect("(" + cm + ")?.state.doc.toString().includes('def atlas_multi_orig_only')", "Open orig_only.py in Workroom");

      // 3b) 反向对照：先从独立工作树会话的工作间点「图谱」并点「源码」，验证命中 atlas_multi_wt_only；
      //     再把主聊天切回甲，给戊增加第二个同仓 worktree 检出目录（由新会话授权），在主聊天始终留在甲的前提下于工作间切到该独立工作树点「图谱」，验证命中其独有符号且主聊天仍在甲。
      const reqBeforeWt = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.length;
      await click(node('.surface-navigation [aria-label="对话"]'), "Switch to chat to open independent worktree thread");
      const wtRow = node("[data-conversation-id=" + q(newerThread.id) + "] > button");
      if (!(await js(visible(wtRow)))) {
        await click(node('.sidebar-project-toggle[aria-label="Atlas 戊 · 多检出"][aria-expanded=false]'), "Expand project multi-checkout");
      }
      await click(wtRow, "Select newer independent worktree thread");
      await expect(node(".conversation-header") + "?.textContent.includes('独立工作树新会话')", "Open worktree thread");
      await click(node('.surface-navigation [aria-label="工作间"]'), "Open Workroom on independent worktree");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = "follow"; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(visible(node('[data-surface="workbench"]')) + ` && document.querySelector('[data-surface="workbench"] .project-workroom')?.innerText.includes("wt_only.py")`, "Workroom shows wt_only.py");
      await click(node(button), "Jump to Atlas from independent worktree");
      await expect(visible(node('[data-surface="atlas"]')) + " && " + visible(host), "Mount Atlas for independent worktree");
      await click(await searchSymbol("atlas_multi_wt_only"), "Find and open independent worktree unique symbol");
      const reqAfterWt = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.slice(reqBeforeWt);
      assert.ok(reqAfterWt.some(r => r.path.includes(newerThread.id) && r.path.includes(wtRoot.resourceId) && r.path.includes("section=overview") && r.status === 200),
        "Worktree jump must hit newer worktree thread with 200: " + JSON.stringify(reqAfterWt));
      await click(atlas('[data-atlas-code-tab="source"]'), "Show worktree symbol source");
      await click(atlas("[data-atlas-preview-open-source]"), "Open wt_only.py from Atlas");
      await expect("(" + cm + ")?.state.doc.toString().includes('def atlas_multi_wt_only')", "Open wt_only.py in Workroom");

      // 3b-2) 主聊天切回甲且绝不离开甲，工作间选戊的第二个同仓 Git worktree 根目录，点「图谱」必须精准命中该 worktree 的会话与独有符号且主聊天仍在甲。
      const wt2Dir = path.join(out, "project-multi-wt2");
      gitMulti("worktree", "add", "--detach", wt2Dir, "HEAD");
      fs.writeFileSync(path.join(wt2Dir, "wt2_only.py"), "def atlas_multi_wt2_only():\n    return 303\n", "utf8");
      const resWt2 = await api("/api/v2/projects/" + projMulti.id + "/resources", { kind: "code", path: wt2Dir });
      await api("/api/v2/projects/" + projMulti.id + "/resources/" + resWt2.id + "/permission", { permission: "read", write: false, execute: false, confirm: true });
      const wt2Thread = await api(threads, { title: "戊 · 第二工作树会话", projectId: projMulti.id, permissionMode: "auto" });
      await api(threads + "/" + wt2Thread.id + "/scope", { projectId: projMulti.id, resourceIds: [resWt2.id] });
      await showChat(a);
      const reqBeforeWt2 = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.length;
      await click(node('.surface-navigation [aria-label="工作间"]'), "Open Workroom while main chat stays on A");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = ${q(projMulti.id)}; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`Array.from(document.querySelectorAll('[data-surface="workbench"] .workroom-project-picker select[aria-label="项目代码目录"] option')).some(o=>o.value===${q(resWt2.id)})`, "Wait for wt2 root option");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const rootSel = picker?.querySelector('select[aria-label="项目代码目录"]');
        if (rootSel) { rootSel.value = ${q(resWt2.id)}; rootSel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`document.querySelector('[data-surface="workbench"] .project-workroom')?.innerText.includes("wt2_only.py")`, "Workroom switches to wt2 directory");
      await click(node(button), "Jump to Atlas from wt2 directory while main chat stays on A");
      await expect(visible(node('[data-surface="atlas"]')) + " && " + visible(host), "Mount Atlas for wt2 directory");
      await click(await searchSymbol("atlas_multi_wt2_only"), "Find and open wt2 unique symbol");
      const reqAfterWt2 = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.slice(reqBeforeWt2);
      assert.ok(reqAfterWt2.some(r => r.path.includes(wt2Thread.id) && r.path.includes(resWt2.id) && r.path.includes("section=overview") && r.status === 200),
        "wt2 jump must hit wt2Thread with 200: " + JSON.stringify(reqAfterWt2));
      await click(atlas('[data-atlas-code-tab="source"]'), "Show wt2 symbol source");
      await click(atlas("[data-atlas-preview-open-source]"), "Open wt2_only.py from Atlas");
      await expect("(" + cm + ")?.state.doc.toString().includes('def atlas_multi_wt2_only')", "Open wt2_only.py in Workroom");
      // 切回对话页确认主聊天全程仍在甲。
      await click(node('.surface-navigation [aria-label="对话"]'), "Verify main chat stayed on A");
      await expect(node(".conversation-header") + "?.textContent.includes(" + q(names.a) + ")", "Main chat remained on A");

      // 3c) 无匹配原目录会话（仅存在独立工作树会话）时，从原目录点图谱绝不能误选独立工作树会话，必须展示绑定引导。
      await api(threads + "/" + olderThread.id + "/archive", { archived: true });
      const reqBeforeMissing = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.length;
      await click(node('.surface-navigation [aria-label="工作间"]'), "Return to Workroom after archiving original-dir thread");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = ${q(projMulti.id)}; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`Array.from(document.querySelectorAll('[data-surface="workbench"] .workroom-project-picker select[aria-label="项目代码目录"] option')).some(o=>o.value===${q(resMulti.id)})`, "Wait for original dir root option");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const rootSel = picker?.querySelector('select[aria-label="项目代码目录"]');
        if (rootSel) { rootSel.value = ${q(resMulti.id)}; rootSel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      await expect(`document.querySelector('[data-surface="workbench"] .project-workroom')?.innerText.includes("orig_only.py")`, "Workroom selects original dir with no active original session");
      await click(node(button), "Click Workroom Atlas when only worktree sessions exist");
      await expect(visible(node('[data-surface="atlas"] [data-atlas-empty-guide]')) + ` && (document.querySelector('[data-surface="atlas"] [data-atlas-empty-guide]')?.textContent || "").includes("Atlas 戊 · 多检出")`, "Show binding guide instead of hijacking independent worktree session");
      const reqAfterMissing = JSON.parse(fs.readFileSync(guard, "utf8")).atlasRequests.slice(reqBeforeMissing);
      assert.equal(reqAfterMissing.some(r => r.path.includes(newerThread.id) || r.path.includes(wt2Thread.id)), false,
        "Missing original-dir session must never substitute worktree threads: " + JSON.stringify(reqAfterMissing));

      // 还原工作间跟随当前会话，不影响后续用例。
      await click(node('.surface-navigation [aria-label="工作间"]'), "Return to Workroom to restore follow mode");
      await js(`(()=>{
        const picker = document.querySelector('[data-surface="workbench"] .workroom-project-picker');
        if (picker) picker.open = true;
        const sel = picker?.querySelector('select[aria-label="工作间项目"]');
        if (sel) { sel.value = "follow"; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      })()`);
      return {
        themes: ["light", "dark"],
        locales: ["zh", "en"],
        compared: "master",
        docks: ["bottom", "float", "right"],
        floatOverlap: overlap,
        sharedConflictCleared: true,
        workroomAtlasTarget: true,
        secondRoot: { conversation: b.thread.id, resource: b2.id, file: "second.py", line: 3 },
        multiCheckoutOriginalThread: olderThread.id,
        multiCheckoutWorktreeThread: newerThread.id,
        multiCheckoutNoSubstitute: true,
      };
    });

    await check("Folders without Git and folders without supported sources return the right overview", async () => {
      await showChat(b);
      const bGraph = await graphOverview(b);
      assert.equal(bGraph.hasGit, false);
      assert.deepEqual(bGraph.overview.files.map(file => file.path), ["other.py"]);
      await showChat(c);
      const cGraph = await graphOverview(c);
      assert.deepEqual(cGraph.overview.files, []);
      return {noGit:true, unsupported:true};
    });

    await check("Inactive Atlas stays quiet and does not take the draft input", async () => {
      await showChat(a);
      await expect(input + "?.value===" + q(draftA), "Draft A still preserved after code and graph interactions");
      const reads = JSON.parse(fs.readFileSync(guard,"utf8")).atlasRequests.length;
      await sleep(2200);
      assert.equal(JSON.parse(fs.readFileSync(guard,"utf8")).atlasRequests.length, reads);
      return {observedMs:2200, atlasQueries:0};
    });

    report.passed = true;
  } catch (error) {
    report.error = error.stack;
    await capture("failure").catch(() => {});
  } finally {
    await driver.abort();
    provider.server.closeAllConnections();
    await new Promise(resolve => provider.server.close(resolve));
    report.fixtureProvider = {mode:"deterministic loopback", replies:provider.received, errors:provider.problems};
    report.offscreen = fs.existsSync(guard) ? JSON.parse(fs.readFileSync(guard,"utf8")) : null;
    report.passed &&= !!report.offscreen?.windows.length && report.offscreen.windows.every(win => !win.visible && win.offscreen)
      && !report.offscreen.shown.length && !report.offscreen.dialogs.length;
    fs.writeFileSync(output, JSON.stringify(report,null,2));
    console.log(output);
    if (!report.passed) process.exitCode = 1;
  }
}
