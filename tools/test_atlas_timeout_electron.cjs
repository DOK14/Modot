/* Run the real renderer and bridge with isolated, loopback-only transport faults. */
const assert = require("node:assert/strict");
const { once } = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { Driver, wait } = require("./electron_cdp.cjs");

const threads = "/api/v2/conversations/threads";
const title = "Atlas timeout fixture";
const quote = JSON.stringify;

if (process.type === "browser") {
  installFaults();
  require("../desktop/main.js");
} else {
  run().catch(error => { console.error(error.stack); process.exitCode = 1; });
}

function installFaults() {
  const {app, BrowserWindow} = require("electron");
  for (const method of ["show", "showInactive"]) {
    BrowserWindow.prototype[method] = () => { throw Error("The Atlas timeout test must stay hidden"); };
  }
  app.on("browser-window-created", (_, win) => {
    fs.appendFileSync(process.env.ATLAS_FAULT_WINDOWS, JSON.stringify(win.isVisible()) + "\n");
  });
  const request = http.request;
  http.request = function (options, callback) {
    const mode = fs.readFileSync(process.env.ATLAS_FAULT_CONTROL, "utf8");
    const pathname = String(options?.path ?? "").split("?")[0];
    const atlas = options?.method === "GET" && /\/threads\/[^/]+\/atlas-preview$/.test(pathname);
    const send = options?.method === "POST" && /\/threads\/[^/]+\/send$/.test(pathname);
    const health = options?.method === "GET" && options.path === "/api/health?full=1";
    if ((atlas && ["timeout", "retry", "denied", "refused"].includes(mode)) ||
        (send && mode === "write-timeout") || (health && mode === "preflight-timeout")) {
      const timeout = ["timeout", "write-timeout", "preflight-timeout"].includes(mode) ? 125 : 6000;
      if (mode === "refused") fs.appendFileSync(process.env.ATLAS_FAULT_WINDOWS, JSON.stringify("refused") + "\n");
      // Keep the production timeout visible to assertions, while shortening only the test socket deadline.
      options = {
        ...options,
        port: Number(mode === "refused" ? process.env.ATLAS_FAULT_CLOSED_PORT : process.env.ATLAS_FAULT_PORT),
        timeout,
        headers: { ...options.headers, "X-Atlas-Test-Mode": mode, "X-Atlas-Original-Timeout": options.timeout },
      };
    }
    return request.call(this, options, callback);
  };
}

async function run() {
  const python = process.env.HARNESS_PYTHON;
  const git = process.env.HARNESS_GIT;
  assert.ok(python && git, "Set HARNESS_PYTHON and HARNESS_GIT to the bundled executables");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_ATLAS_TEST_OUTPUT || os.tmpdir(), "atlas-timeout-"));
  const control = path.join(out, "mode.txt");
  const windows = path.join(out, "windows.jsonl");
  const setMode = value => fs.writeFileSync(control, value);
  setMode("real");
  const projectRoot = path.join(out, "checkout");
  fs.mkdirSync(projectRoot);
  fs.writeFileSync(path.join(projectRoot, "sample.py"), "def atlas_timeout_fixture():\n    return 42\n");
  const report = { passed: false, cases: [], arrivals: [] };
  const held = [];
  let fixtureView;
  const json = (response, body, status = 200) => {
    if (!response.destroyed) {
      response.writeHead(status, { "Content-Type": "application/json" });
      response.end(JSON.stringify(body));
    }
  };
  const makePage = version => ({
    offset: 0, nextOffset: null, pageRevision: version.repeat(64),
    chunk: JSON.stringify(fixtureView),
  });
  const server = http.createServer((request, response) => {
    const mode = request.headers["x-atlas-test-mode"];
    report.arrivals.push({mode, method:request.method, timeout:Number(request.headers["x-atlas-original-timeout"])});
    request.resume();
    if (mode === "retry") return json(response, makePage("b"));
    if (mode === "denied") return json(response, {ok:false,code:"resource_denied",error:"已撤销图谱读取授权"}, 403);
    held.push({mode, response, release:() => json(response, {ok:true})});
  });
  const closed = http.createServer();
  closed.listen(0, "127.0.0.1");
  await once(closed, "listening");
  const closedPort = closed.address().port;
  await new Promise(resolve => closed.close(resolve));
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const driver = new Driver({
    exe: process.env.MODOT_ATLAS_ELECTRON || require(path.resolve(__dirname, "../desktop/node_modules/electron")),
    out, entry: __filename,
    env: {
      ATLAS_FAULT_CONTROL: control, ATLAS_FAULT_WINDOWS: windows, ATLAS_FAULT_PORT: String(server.address().port),
      ATLAS_FAULT_CLOSED_PORT: String(closedPort), HARNESS_DATA: path.join(out, "data"),
      HARNESS_INDEX_DIR: path.join(out, "index"), MODOT_ATLAS_SHARED_CACHE: path.join(out, "shared-cache"), HARNESS_PYTHON: python, HARNESS_GIT: git,
      HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT || path.dirname(python),
      HARNESS_BASE_URL: "http://127.0.0.1:" + server.address().port + "/v1",
      HARNESS_MODEL: "fixture", HARNESS_API_KEY: "fixture",
      PYTHONUTF8: "1", PYTHONDONTWRITEBYTECODE: "1",
    },
  });
  const js = expression => driver.evaluate(expression);
  const node = selector => "document.querySelector(" + quote(selector) + ")";
  const viewer = node("[data-modot-atlas-preview]");
  const atlas = selector => viewer + "?.shadowRoot?.querySelector(" + quote(selector) + ")";
  const alert = atlas(".av-status-msg.is-error");
  const graphNode = atlas("[data-atlas-module],[data-atlas-file]");
  const expect = expression => wait(() => js(expression), 15000);
  async function click(selector) {
    const element = node(selector);
    await clickElement(element);
  }
  async function clickElement(element) {
    await expect(element + "?.checkVisibility() && !" + element + ".disabled");
    await js(element + ".click()");
  }
  async function api(route, body) {
    const response = await driver.request(route, body);
    assert.equal(response.status, 200, route + " " + JSON.stringify(response.body).slice(0, 500));
    return response.body;
  }
  async function check(name, operation) {
    try { await operation(); report.cases.push({name, passed:true}); }
    catch (error) { report.cases.push({name, passed:false, error:error.message}); throw error; }
  }
  try {
    await driver.start();
    await js("window.workbench.displayLanguage('zh-CN')");
    const project = await api("/api/v2/projects", {name:title});
    const endpoint = "/api/v2/projects/" + project.id + "/resources";
    const resource = await api(endpoint, {kind:"code", path:projectRoot});
    await api(endpoint + "/" + resource.id + "/permission", {permission:"read",confirm:true});
    const thread = await api(threads, {title, projectId:project.id, permissionMode:"ask"});
    const base = threads + "/" + thread.id;
    await api(base + "/scope", {projectId:project.id,resourceIds:[resource.id]});
    const workroom = await api("/api/v2/workroom?conversationId=" + thread.id);
    const overview = base + "/atlas-preview?" + new URLSearchParams({
      resourceId:resource.id, scopeRevision:workroom.scopeRevision, section:"overview",
    });
    const page = await api(overview);
    assert.equal(page.nextOffset, null);
    fixtureView = JSON.parse(page.chunk);
    await driver.page.call("Page.reload");
    await expect("!!document.querySelector('#agent-composer')");

    await check("Timeout retry can recover while the old backend task is still pending", async () => {
      const row = "[data-conversation-id=" + quote(thread.id) + "] > button";
      const toggle = ".sidebar-project-toggle[aria-label=" + quote(title) + "][aria-expanded=false]";
      if (await js("!" + node(row) + "?.checkVisibility()") && await js("!!" + node(toggle)))
        await click(toggle);
      await click(row);
      await expect(node(".conversation-header") + "?.textContent.includes(" + quote(title) + ")");
      setMode("timeout");
      await click('.surface-navigation [aria-label="工作间"]');
      await click("[data-workroom-atlas-open]");
      await click("[data-atlas-entry-confirm]");
      await expect(alert + "?.textContent.includes('图谱读取超时')");
      assert.equal(await js("!!" + graphNode), false);
      assert.ok(held.some(job => job.mode === "timeout"));
      assert.equal(report.arrivals.find(item => item.mode === "timeout").timeout, 60000);
      const timedOut = await driver.request(overview);
      assert.equal(timedOut.status, 504);
      assert.equal(timedOut.body.code, "request_timeout");
      const pending = held.filter(job => job.mode === "timeout");
      setMode("retry");
      await clickElement(atlas("[data-atlas-refresh]"));
      await expect("!!" + graphNode);
      await expect("!" + alert);
      assert.ok(pending.some(job => !job.response.writableFinished));
    });

    await check("Access denial clears the rendered graph and refresh can recover", async () => {
      setMode("denied");
      await clickElement(atlas("[data-atlas-refresh]"));
      await expect(alert + "?.textContent.includes('已撤销图谱读取授权')");
      assert.equal(await js("!!" + graphNode), false);
      setMode("retry");
      await clickElement(atlas("[data-atlas-refresh]"));
      await expect("!!" + graphNode);
    });

    await check("Real loopback refusal still shows the disconnected error", async () => {
      setMode("refused");
      await clickElement(atlas("[data-atlas-refresh]"));
      await expect(alert + "?.textContent.includes('本地服务连接中断')");
      assert.equal(await js("!!" + graphNode), false);
    });

    await check("POST health timeout still rejects before the write is dispatched", async () => {
      setMode("preflight-timeout");
      await assert.rejects(driver.request(base + "/send", {text:"never dispatched"}), /Backend timed out/);
      const preflight = report.arrivals.filter(item => item.mode === "preflight-timeout");
      assert.equal(preflight.length, 1);
      assert.equal(preflight[0].method, "GET");
      assert.equal(preflight[0].timeout, 20000);
    });

    await check("Renderer preserves an unknown receipt for a timed-out POST", async () => {
      setMode("write-timeout");
      await click('.surface-navigation [aria-label="对话"]');
      await driver.type("Atlas write timeout receipt fixture");
      await click("#go");
      const pending = await expect("Object.values(JSON.parse(localStorage.getItem('workbench-v2-pending')||'{}')).find(row=>row.state==='unknown' && row.path===" +
        quote(base + "/send") + ")");
      assert.ok(pending.id);
      assert.equal(report.arrivals.filter(item => item.mode === "write-timeout").length, 1);
      assert.equal(report.arrivals.find(item => item.mode === "write-timeout").timeout, 20000);
    });

    assert.deepEqual(fs.readFileSync(windows,"utf8").trim().split("\n").map(JSON.parse), [false,"refused"]);
    report.passed = true;
  } catch (error) {
    report.error = error.stack;
    report.diagnostic = await js("document.body.innerText.slice(-1300) + ' ' + (" +
      viewer + "?.shadowRoot?.textContent ?? '').slice(-1000)").catch(() => "");
    throw error;
  } finally {
    await driver.abort();
    for (const job of held) job.release();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    fs.writeFileSync(path.join(out, "result.json"), JSON.stringify(report, null, 2));
    console.log(path.join(out, "result.json"));
  }
}
