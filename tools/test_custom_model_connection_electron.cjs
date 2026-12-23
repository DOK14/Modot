// Exercise the real settings, model API and new-chat composer with two local routes.
const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");

if (process.versions.electron && process.type === "browser") {
  // This entry installs the offscreen window guard before loading desktop/main.js.
  require("./test_project_chat_interactions_electron.cjs");
} else {
  run().catch(error => { console.error(error.stack); process.exitCode = 1; });
}

async function run() {
  const { Driver, wait } = require("./electron_cdp.cjs");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "custom-model-"));
  const guard = path.join(out, "offscreen.json");
  const token = randomUUID();
  const first = "listed-model", second = "manual-model";
  const oldPrompt = "HISTORY_" + randomUUID(), newPrompt = "NEW_CHAT_" + randomUUID();
  const requests = [];
  const provider = http.createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : {};
    const route = req.method + " " + req.url;
    const authorized = req.headers.authorization === "Bearer " + token;
    requests.push({route, body, authorized});
    function json(code, data) {
      res.writeHead(code, {"Content-Type":"application/json"});
      res.end(JSON.stringify(data));
    }
    if (!authorized) return json(401, {error:{message:"Missing key"}});
    if (route === "GET /listed/v1/models") return json(200, {data:[{id:"another-model"}, {id:first}]});
    if (route === "GET /v1/models") return json(404, {error:{message:"No catalogue"}});
    if (route !== "POST /v1/chat/completions" && route !== "POST /listed/v1/chat/completions")
      return json(404, {error:{message:"Unexpected route"}});
    if (body.model === "bad-account") return json(401, {error:{message:"Unauthorized"}});
    if (body.model === "busy") return json(429, {error:{message:"Rate limit"}});
    if (body.model === "missing") return json(404, {error:{message:"Unknown model"}});
    if (body.model === "offline") return res.destroy();
    const content = raw.includes(oldPrompt) ? "First chat ready" : raw.includes(newPrompt) ? "Second chat ready" : "OK";
    const choice = {index:0, [body.stream ? "delta" : "message"]:{role:"assistant", content}, finish_reason:"stop"};
    const reply = {id:"local-model-test", choices:body.model === "empty" ? [] : [choice]};
    if (!body.stream) return json(200, reply);
    res.writeHead(200, {"Content-Type":"text/event-stream"});
    res.end("data: " + JSON.stringify(reply) + "\n\ndata: [DONE]\n\n");
  });
  await new Promise(resolve => provider.listen(0, "127.0.0.1", resolve));
  const origin = "http://127.0.0.1:" + provider.address().port;
  const driver = new Driver({
    exe:process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron"), out, entry:__filename,
    env:{
      MODOT_SCOPE_REPO:path.resolve(__dirname, ".."), MODOT_GUARD_LOG:guard,
      HARNESS_DATA:path.join(out,"data"), HARNESS_INDEX_DIR:path.join(out,"index"),
      MODOT_ATLAS_SHARED_CACHE:path.join(out,"atlas"), HARNESS_SANDBOX_LIFECYCLE_ROOT:path.join(out,"lifecycle"),
      HARNESS_PYTHON:process.env.HARNESS_PYTHON, HARNESS_GIT:process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT:process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      PYTHONUTF8:"1", PYTHONDONTWRITEBYTECODE:"1",
    },
  });
  const js = expr => driver.evaluate(expr);
  const dom = (fn, ...args) => js(`(${fn})(...${JSON.stringify(args)})`);
  const form = ".settings-model-form ";
  const model = form + 'input[placeholder="模型名称"][list=settings-model-list]';
  const endpoint = form + 'input[placeholder="API 地址"]';
  const click = (selector, text) => wait(() => dom((selector, text) => {
    const button = [...document.querySelectorAll(selector)].find(e =>
      e.getClientRects().length && !e.matches(":disabled") && (!text || e.innerText.trim() === text));
    if (!button) return false;
    button.click();
    return true;
  }, selector, text), 10000);
  const action = label => click(form + "button", label);
  const input = (selector, value) => wait(() => dom((selector, value) => {
    const field = document.querySelector(selector);
    if (!field?.getClientRects().length || field.matches(":disabled")) return false;
    const select = field.tagName === "SELECT";
    if (select && ![...field.options].some(option => option.value === value)) return false;
    Object.getOwnPropertyDescriptor(field.constructor.prototype, "value").set.call(field, value);
    field.dispatchEvent(new Event(select ? "change" : "input", {bubbles:true}));
    return field.value === value;
  }, selector, value), 10000);
  async function config() {
    const result = await driver.request("/api/models");
    assert.equal(result.status, 200);
    assert.ok(!JSON.stringify(result.body).includes(token));
    return result.body;
  }
  async function custom(address) {
    await input('select[aria-label="模型供应商"]', "custom");
    await input(endpoint, address);
    await input(form + "input[type=password]", token);
    for (const field of [endpoint, model]) {
      assert.ok(await dom(sel => document.querySelector(sel)?.getClientRects().length, field));
      assert.equal(await dom(sel => !!document.querySelector(sel)?.closest("details"), field), false);
    }
  }
  async function diagnostic(name, status) {
    const before = requests.length;
    await input(model, name);
    assert.equal(requests.length, before, "Editing the form must not send a chat request");
    await action("测试对话");
    await wait(() => js("!!document.querySelector('.model-chat-status[data-status=" + status + "]')"), 10000);
    assert.equal(requests.length, before + 1, "One explicit diagnostic must issue just one request");
    const {route, body, authorized} = requests.at(-1);
    assert.equal(route, "POST /v1/chat/completions");
    assert.ok(authorized);
    assert.equal(body.model, name);
    assert.equal(body.messages.length, 1);
    assert.equal(body.messages[0].role, "user");
    assert.ok(!body.tools?.length && !JSON.stringify(body).includes(oldPrompt));
    assert.ok(!body.messages[0].content.includes(out) && body.messages[0].content.length < 128);
    assert.ok(body.max_tokens > 0 && body.max_tokens <= 128);
  }
  async function send(prompt, answer, expectedRoute, expectedModel) {
    const before = requests.length;
    await driver.type(prompt);
    await click("#go");
    await wait(() => dom(text => document.querySelector("#feed")?.innerText.includes(text), answer), 20000);
    const chat = requests.slice(before).find(item => JSON.stringify(item.body.messages || []).includes(prompt));
    assert.equal(chat?.route, expectedRoute);
    assert.equal(chat.body.model, expectedModel);
    assert.ok(chat.authorized);
  }

  try {
    await driver.start();
    assert.equal((await config()).profiles.length, 0);
    await js("window.workbench.displayLanguage('zh-CN')");
    await click("#mset");
    await click(".composer-model-settings");
    await custom(origin + "/listed/v1");
    await action("连接并获取模型");
    await input("#settings-model-select", first);
    assert.deepEqual(requests.map(r => r.route), ["GET /listed/v1/models"]);
    await action("保存模型");
    const saved = await wait(async () => (await config()).profiles.find(p => p.model === first), 10000);
    await input('select[aria-label="图谱副核心模型"]', saved.id);
    await wait(async () => (await config()).atlas === saved.id, 10000);
    await click(".settings-back-btn");
    assert.ok(!requests.some(r => r.route.startsWith("POST")), "Saving must not run a chat test");
    await send(oldPrompt, "First chat ready", "POST /listed/v1/chat/completions", first);
    console.log("PASS optional catalogue, save without diagnostic, real first conversation");

    await click(".application-settings-trigger");
    await click("#tab-models");
    const previous = await config();
    await custom(origin + "/v1/chat/completions");
    await diagnostic(second, "ok");
    await action("连接并获取模型");
    await wait(() => js("document.querySelector('.settings-note')?.innerText.includes('目录')"), 10000);
    assert.equal(requests.at(-1).route, "GET /v1/models");
    assert.equal(await dom(sel => document.querySelector(sel).value, model), second);
    for (const [name, status] of [["bad-account","auth"], ["busy","limit"], ["missing","rejected"],
      ["empty","invalid"], ["offline","network"], [second,"ok"]]) await diagnostic(name, status);
    assert.equal((await config()).revision, previous.revision);
    console.log("PASS manual chat without catalogue, 404 catalogue, isolated diagnostics and recovery");

    await action("保存并设为默认");
    const settings = await wait(async () => {
      const state = await config();
      return state.effective.main.model === second && state;
    }, 10000);
    assert.equal(settings.profiles.length, 2);
    assert.equal(settings.atlas, saved.id);
    assert.deepEqual(settings.profiles.find(p => p.id === saved.id), saved);
    assert.equal(settings.main, settings.profiles.find(p => p.model === second).id);
    await click(".settings-back-btn");
    await click("#newchat");
    await wait(() => js("!!document.querySelector('.new-conversation-setup')"), 10000);
    await send(newPrompt, "Second chat ready", "POST /v1/chat/completions", second);
    console.log("PASS save and use as default keeps the original Atlas selection and routes a new chat");
  } finally {
    await driver.close().catch(() => driver.abort());
    provider.closeAllConnections();
    provider.close();
    console.log(out);
  }
  const observed = JSON.parse(fs.readFileSync(guard, "utf8"));
  assert.ok(observed.windows.length && observed.windows.every(w => w.offscreen && !w.visible));
  assert.equal(observed.visibleEvents + observed.dialogs.length + observed.displayAttempts.length, 0);
}
