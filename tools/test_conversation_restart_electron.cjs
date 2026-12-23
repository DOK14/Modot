// Close Electron while a real L0 request is streaming. The model endpoint is
// local so the exact bytes delivered on either side of the restart are known.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const os = require("node:os");
const { once } = require("node:events");
const { Driver, wait } = require("./electron_cdp.cjs");

async function test() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "restart-l0-"));
  const profile = path.join(out, "profile"), data = path.join(profile, "data");
  const models = path.join(data, "models.json");
  fs.mkdirSync(data, { recursive: true });
  const requests = [];
  const question = "列出测试项目的两个阶段";
  const prefix = "第一阶段：梧桐 A714。\n沿着小路";
  // 定稿事件超过两万字时仅含前缀，需同时还原重开前后的流式记录。
  const suffix = "沿着小路" + "草叶挂着露水。".repeat(3000) + "走到秋水 B358。";
  const ending = "走到秋水 B358。";
  const followup = "另起任务，在会话中生成 cedar.txt";
  const thread = () => Object.values(JSON.parse(fs.readFileSync(
    path.join(data, "runs/workbench/registry.json"), "utf8")).threads)[0];
  const file = () => path.join(thread().workResource.path, "cedar.txt");
  const server = http.createServer(async (req, res) => {
    if (req.method === "GET") return res.end(JSON.stringify({ data: [{ id: "deepseek-flash" }] }));
    let raw = "";
    req.setEncoding("utf8");
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    requests.push(body.messages);
    assert.ok(body.stream);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    const send = (delta, finish_reason = null) =>
      res.write("data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + "\n\n");
    if (requests.length === 1) return send({ content: prefix });
    if (requests.length === 3 || requests.length === 5) return; // before selection / after write
    if (requests.length === 4) {
      const args = {resource_id: thread().workResource.id, relative_path:"cedar.txt", create:true, text:"CEDAR-215"};
      send({content:"[[task:new]]\n", tool_calls:[{index:0, id:"cedar-call", type:"function",
        function:{name:"write_project_file", arguments:JSON.stringify(args)}}]});
      send({}, "tool_calls");
      return res.end("data: [DONE]\n\n");
    }
    send({ content: requests.length === 2 ? suffix : "已写入松木编号 CEDAR-215。" });
    send({}, "stop");
    res.end("data: [DONE]\n\n");
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  fs.writeFileSync(models, JSON.stringify({ version: 1, main: "local", profiles: [{
    id: "local", name: "Local test", base_url: "http://127.0.0.1:" + server.address().port + "/v1",
    api_key: require("node:crypto").randomUUID(), model: "deepseek-flash",
  }] }));
  let driver;
  const boot = async () => {
    driver = new Driver({
      exe: process.env.HARNESS_ELECTRON, entry: path.resolve(__dirname, "../desktop/main.js"), out, profile,
      env: { HARNESS_PYTHON: process.env.HARNESS_PYTHON, HARNESS_GIT: process.env.HARNESS_GIT,
        HARNESS_DATA: data, HARNESS_MODELS: models, HARNESS_UI: "v2",
        HARNESS_SANDBOX_LIFECYCLE_ROOT: path.join(out, "lifecycle"),
        MODOT_ATLAS_SHARED_CACHE: path.join(out, "atlas"), HARNESS_INDEX_DIR: path.join(out, "index") },
    });
    await driver.start();
    assert.equal(path.relative(data, (await driver.request("/api/health?full=1")).body.paths.data), "");
  };
  const feed = () => driver.evaluate("document.querySelector('#feed')?.innerText || ''");
  const showsEnding = () => driver.evaluate("document.querySelector('#feed')?.innerText.includes(" +
    JSON.stringify(ending) + ")");
  try {
    await boot();
    await driver.type(question);
    await wait(() => driver.evaluate("!!document.querySelector('#go:enabled')"));
    await driver.evaluate("document.querySelector('#go').click()");
    await wait(async () => (await feed()).includes("沿着小路"), 18000);
    await driver.close();
    await boot();
    await wait(() => requests.length >= 2, 12000);
    const resumed = requests[1].map(m => m.content).join("\n");
    assert.ok(resumed.includes(question));
    assert.ok(resumed.includes(prefix), "the partial answer reaches the model");
    // Let normal mode finish revealing the whole 21k-character burst.
    await wait(showsEnding);
    const directory = path.join(data, "runs", thread().id);
    const checkpoint = () => JSON.parse(fs.readFileSync(path.join(directory, "session.json"), "utf8"));
    await wait(() => checkpoint().status === "success");
    assert.equal(checkpoint().final, prefix.split("\n")[0] + "\n" + suffix);
    const route = "/api/v2/conversations/threads/" + thread().id + "/permissions";
    const current = (await driver.request(route + "?view=profile")).body;
    assert.equal((await driver.request(route, {mode:"full", sandboxDraft:false, confirm:true,
      expectedRevision:current.revision})).status, 200);
    await driver.close();
    await boot();
    await wait(showsEnding);
    const text = await feed();
    for (const part of [question, prefix.split("\n")[0], "沿着小路", ending]) assert.equal(text.split(part).length, 2, part);
    const record = fs.readFileSync(path.join(thread().workResource.path, "会话记录.md"), "utf8");
    assert.ok(record.replaceAll("\r\n","\n").includes(checkpoint().final));
    assert.equal(await driver.evaluate("document.querySelectorAll('#feed article[data-role=user]').length"), 1);
    assert.equal(requests.length, 2, "a completed task is never woken again");
    console.log("PASS Restart resumes an active conversation once with its original prompt and streamed prefix");

    await driver.type(followup);
    await wait(() => driver.evaluate("!!document.querySelector('#go:enabled')"), 10000);
    await driver.evaluate("document.querySelector('#go').click()");
    await wait(() => requests.length === 3, 15000);
    assert.equal(checkpoint().taskInput.selection, "pending");
    await driver.close();
    await boot();
    await wait(() => requests.length === 5, 20000);
    assert.ok(JSON.stringify(requests[3]).includes(followup));
    assert.ok(JSON.stringify(requests[3]).includes("[[task:new]]"));
    assert.equal(checkpoint().taskInput.selection, "new");
    const selected = checkpoint().taskInput.id;
    assert.equal(fs.readFileSync(file(), "utf8"), "CEDAR-215");
    const writtenAt = fs.statSync(file()).mtimeMs;
    await driver.close();
    await boot();
    await wait(() => checkpoint().status === "success", 25000);
    assert.ok(requests[5].some(m => m.role === "tool" && m.tool_call_id === "cedar-call"));
    assert.equal(checkpoint().taskInput.id, selected);
    assert.equal(fs.statSync(file()).mtimeMs, writtenAt);
    const rows = fs.readFileSync(path.join(directory, "events.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
    assert.equal(rows.filter(e => e.act === "user").length, 2);
    assert.equal(rows.filter(e => e.act === "tool" && e.tool === "write_project_file" && e.ok).length, 1);
    console.log("PASS Pending follow-up survives restart, the next restart reuses the original write receipt");
  } finally {
    await driver?.abort();
    server.close();
    server.closeAllConnections();
    console.log(out);
  }
}
test().catch(error => { console.error(error); process.exitCode = 1; });
