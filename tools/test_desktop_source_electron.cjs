// Relaunch the source desktop with an isolated profile and a loopback model.
// The model is deterministic. Renderer, IPC, server and per-turn workers are real.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");
const { Driver, wait } = require("./electron_cdp.cjs");

async function test() {
  const out = fs.mkdtempSync(path.join(os.tmpdir(), "Modot 本机 M0-"));
  const packaged = process.argv[2];
  const data = packaged ? path.join(out, "profile", "data") : path.join(out, "data");
  const owners = path.join(data, "runs", "desktop-owners");
  const threads = "/api/v2/conversations/threads";
  const desktop = path.resolve(__dirname, "../desktop");
  const exe = packaged || process.env.HARNESS_ELECTRON || require(require.resolve("electron", {paths: [desktop]}));
  const requests = [];
  const first = "M0 首问 67";
  const second = "M0 续问 89";
  const answers = ["ORCHID_146", "FOREST_318", "", "RECOVERED_509"];
  const provider = http.createServer(async (req, res) => {
    res.setHeader("Content-Type", "application/json");
    if (req.method === "GET") return res.end(JSON.stringify({data: [{id: "local-m0"}]}));
    let body = "";
    req.setEncoding("utf8");
    for await (const part of req) body += part;
    const request = JSON.parse(body);
    requests.push(request.messages);
    // The POSIX crash test deliberately keeps the third worker in flight.
    if (requests.length === 3 && process.platform !== "win32") return;
    const content = answers[requests.length - 1] || "unexpected repetition";
    const choice = {index: 0, finish_reason: "stop"};
    if (request.stream) {
      res.setHeader("Content-Type", "text/event-stream");
      choice.delta = {content};
      return res.end("data: " + JSON.stringify({choices: [choice]}) + "\n\ndata: [DONE]\n\n");
    }
    choice.message = {role: "assistant", content};
    res.end(JSON.stringify({choices: [choice]}));
  });
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  const baseURL = "http://127.0.0.1:" + provider.address().port + "/v1";
  if (packaged) {
    // Installed builds ignore ambient keys. Seed only the disposable profile.
    fs.mkdirSync(data, {recursive: true});
    fs.writeFileSync(path.join(data, "models.json"), JSON.stringify({
      version: 1, main: "offline", profiles: [{id: "offline", name: "Local test",
        model: "local-m0", api_key: "loopback-only", base_url: baseURL}],
    }));
  }
  console.log(out);
  const seen = new Set();
  let thread;
  let lastRun;
  try {
    const rounds = process.platform === "win32" ? 2 : 4;
    for (let round = 0; round < rounds; round++) {
      const driver = new Driver({exe, entry: packaged ? undefined : desktop, out, env: {
        HARNESS_DATA: data,
        HARNESS_BASE_URL: packaged ? "http://127.0.0.1:1/v1" : baseURL,
        HARNESS_MODEL: "local-m0",
        HARNESS_API_KEY: "loopback-only",
        HARNESS_PYTHON: process.env.HARNESS_PYTHON || "python3",
        HARNESS_GIT: process.env.HARNESS_GIT || "git",
      }});
      const js = expr => driver.evaluate(expr);
      const visible = text => js("document.body.innerText.includes(" + JSON.stringify(text) + ")");
      const list = async () => (await driver.request(threads)).body.threads;
      try {
        await driver.start();
        if (packaged) {
          const health = await driver.request("/api/health?full=1");
          assert.equal(health.status, 200);
          assert.equal(fs.realpathSync(health.body.paths.data), fs.realpathSync(data));
          assert.match(health.body.paths.app, /app\.asar\.unpacked[\\/]backend$/);
        }
        const ids = fs.readdirSync(owners).filter(id => !seen.has(id));
        assert.equal(ids.length, 1);
        const dir = path.join(owners, ids[0]);
        seen.add(ids[0]);
        const read = name => JSON.parse(fs.readFileSync(path.join(dir, name + ".json"), "utf8"));
        const owner = read("ownership");
        assert.equal(read("config").ownerPid, driver.child.pid);
        assert.equal(owner.family, process.platform === "win32" ? "windows_job" : "posix_session");
        for (const id of [owner.memberIdentity, owner.controllerIdentity]) assert.ok(id && id !== "unknown");
        console.log("PASS desktop IPC and service ownership", round + 1);
        if (round) {
          assert.equal((await list()).filter(row => row.id === thread.id).length, 1);
          const selector = JSON.stringify('[data-conversation-id="' + thread.id + '"] > button');
          await wait(() => js("!!document.querySelector(" + selector + ")"));
          await js("document.querySelector(" + selector + ").click()");
          await wait(() => visible(answers[Math.min(round, 2) - 1]));
          if (round < 3) assert.equal(requests.length, round);
        } else {
          await wait(() => js("!!document.querySelector('.new-conversation-setup')"));
        }
        if (round === 3) {
          // v1.1.4 conversation_recovery resumes the abruptly interrupted turn once without replaying finished turns.
          await wait(() => visible("RECOVERED_509"), 30000);
          await wait(async () => {
            const p = await driver.request(threads + "/" + thread.id + "/progress");
            return p.status === 200 && p.body.runtime.active === false;
          }, 15000);
          assert.equal(requests.length, 4);
          await driver.close();
          assert.equal((await wait(() => read("exit"))).familyTerminationConfirmed, true);
          console.log("PASS crash recovery, old answers visible, interrupted turn recovered once");
          continue;
        }
        await driver.type([first, second, "M0 中途退出"][round]);
        await wait(() => js("!!document.querySelector('#go:not(:disabled)')"));
        await js("document.querySelector('#go').click()");
        if (round === 2) {
          await wait(() => requests.length === 3);
          const running = JSON.parse(fs.readFileSync(path.join(data, "runs", thread.id, "runtime.json"), "utf8"));
          assert.equal(running.state, "running");
          assert.notEqual(running.run_id, lastRun);
          assert.ok(running.identity && running.identity !== "unknown");
          assert.ok(driver.child.kill("SIGKILL"));
          const exit = await wait(() => read("exit"), 12000);
          assert.equal(exit.nonce, owner.nonce);
          assert.equal(exit.familyTerminationConfirmed, true);
          for (const pid of [owner.memberPid, running.pid]) {
            assert.throws(() => process.kill(pid, 0), {code: "ESRCH"});
          }
          console.log("PASS abrupt Electron exit reaps server and in-flight worker");
          continue;
        }
        await wait(() => visible(answers[round]), 30000);
        if (!round) thread = await wait(async () => (await list()).find(t => t.title === first));
        const run = await wait(() => {
          const file = path.join(data, "runs", thread.id, "runtime.json");
          const r = JSON.parse(fs.readFileSync(file, "utf8"));
          return r.run_id !== lastRun && r.phase === "finished" && r;
        }, 10000);
        assert.equal(run.state, "completed");
        assert.equal(run.outcome, "success");
        assert.ok(run.identity && run.identity !== "unknown");
        lastRun = run.run_id;
        const wire = JSON.stringify(requests[round]);
        for (const msg of round ? [first, answers[0], second] : [first]) assert.ok(wire.includes(msg), msg);
        assert.equal(requests.length, round + 1);
        console.log("PASS", round ? "reopen, retained history, follow-up" : "send and display first answer");
        await driver.close();
        const exit = await wait(() => read("exit"), 10000);
        assert.equal(exit.nonce, owner.nonce);
        assert.equal(exit.familyTerminationConfirmed, true);
        if (process.platform !== "win32") assert.equal(exit.exitCode, 0);
        console.log("PASS verified termination", round + 1);
      } catch (error) {
        if (driver.page?.socket.readyState === WebSocket.OPEN)
          console.error(await js("document.body.innerText.slice(-480)").catch(() => ""));
        throw error;
      } finally {
        if (driver.child?.signalCode) {
          driver.page?.socket.close();
          driver.browser?.socket.close();
        } else {
          await driver.abort();
        }
      }
    }
  } finally {
    provider.close();
  }
}

test().catch(error => { console.error(error); process.exitCode = 1; });
