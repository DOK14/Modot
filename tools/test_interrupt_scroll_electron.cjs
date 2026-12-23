// 保持本地流式请求未结束，从正在阅读的段落和底部分别发送一次真实插话。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const {once} = require("node:events");
const {Driver, wait} = require("./electron_cdp.cjs");

if (process.versions.electron && process.type === "browser") {
  require("./test_project_chat_interactions_electron.cjs");
} else {
  run().catch(error => { console.error(error); process.exitCode = 1; });
}

async function run() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "interrupt-scroll-"));
  const guard = path.join(out, "offscreen.json");
  const paragraphs = Array.from({length:60}, (_, i) => "第 " + (i + 1) + " 段。请检查插话前后此段正文在窗口中的位置。");
  const calls = [];
  const provider = http.createServer(async (req, res) => {
    if (req.method === "GET") return res.end(JSON.stringify({data:[{id:"deepseek-flash"}]}));
    const chunks = [];
    for await (const part of req) chunks.push(part);
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    const interrupted = JSON.stringify(body.messages).includes("先处理插话");
    calls.push(interrupted);
    res.writeHead(200, {"Content-Type":"text/event-stream"});
    const content = interrupted ? "[[task:resume:1]]\n已经收到插话。" : paragraphs.join("\n\n");
    const delta = {index:0, delta:{content}, finish_reason:interrupted ? "stop" : null};
    res.write("data: " + JSON.stringify({id:"scroll", choices:[delta]}) + "\n\n");
    if (interrupted) res.end("data: [DONE]\n\n");
  });
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  const driver = new Driver({
    exe: process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron"),
    out, entry:__filename,
    env: {
      MODOT_GUARD_LOG:guard, MODOT_SCOPE_REPO:path.resolve(__dirname, ".."),
      HARNESS_DATA:path.join(out, "data"), HARNESS_INDEX_DIR:path.join(out, "index"),
      HARNESS_SANDBOX_LIFECYCLE_ROOT:path.join(out, "lifecycle"), MODOT_ATLAS_SHARED_CACHE:path.join(out, "atlas"),
      HARNESS_PYTHON:process.env.HARNESS_PYTHON, HARNESS_GIT:process.env.HARNESS_GIT,
      HARNESS_BASE_URL:"http://127.0.0.1:" + provider.address().port + "/v1",
      HARNESS_MODEL:"deepseek-flash", HARNESS_API_KEY:"local-fixture", PYTHONDONTWRITEBYTECODE:"1",
    },
  });
  const js = expression => driver.evaluate(expression);
  const send = async text => {
    await driver.type(text);
    await wait(() => js("!!document.querySelector('#go:enabled')"), 10000);
    await js("document.querySelector('#go').click()");
  };
  const atBottom = () => js("(()=>{const f=document.querySelector('#feed');return f.scrollHeight-f.clientHeight-f.scrollTop<3})()");
  const offset = () => js("(()=>{const f=document.querySelector('#feed');" +
    "const p=Array.from(f.querySelectorAll('.msg.agent p')).find(p=>p.textContent.startsWith('第 24 段。'));" +
    "return p ? p.getBoundingClientRect().top-f.getBoundingClientRect().top : null})()");
  try {
    await driver.start();
    for (const reading of [true,false]) {
      if (!reading) await js("document.querySelector('#newchat').click()");
      await wait(() => js("!!document.querySelector('.new-conversation-setup')"));
      await send("请逐段说明");
      await wait(() => js("document.querySelector('#feed')?.innerText.includes(" + JSON.stringify(paragraphs.at(-1)) +
        ") && !!document.querySelector('[data-composer-send-mode]')"), 30000);
      await wait(atBottom);
      await js("(()=>{const e=document.querySelector('[data-composer-send-mode]');" +
        "Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'interrupt_now');" +
        "e.dispatchEvent(new Event('change',{bubbles:true}));})()");
      if (reading) {
        const top = await offset();
        assert.ok(top < 0, "目标段应位于当前视口上方");
        await js("document.querySelector('#feed').scrollTop+=" + (top-60));
        await js("new Promise(ok=>requestAnimationFrame(()=>requestAnimationFrame(()=>ok(true))))");
      }
      const original = await offset();
      if (reading) assert.ok(Math.abs(original-60)<2, "插话前确认阅读位置");
      await send("先处理插话");
      if (reading) assert.ok(Math.abs((await offset())-original)<2, "发送时保留原段落位置");
      await wait(() => js("document.querySelector('#feed').innerText.includes('已经收到插话。') && !document.querySelector('#stop')"), 20000);
      if (reading) {
        assert.ok(Math.abs((await offset())-original)<2, "换轮并收完回答后仍停在原段落");
        await js("document.querySelector('.composer-latest').click()");
      }
      await wait(atBottom, 5000);
      const id = await js("document.querySelector('[data-conversation-id]>[aria-current=page]').parentElement.dataset.conversationId");
      // 末段正文可以比 end 事件先显示。等待两轮都真正落盘，再核对次数和顺序。
      const log = path.join(out, "data", "runs", id, "events.jsonl");
      const events = await wait(() => {
        const rows = fs.readFileSync(log, "utf8").split(/\r?\n/).slice(0, -1).map(line => JSON.parse(line));
        return rows.filter(row => row.act === "end").length >= 2 && rows;
      }, 10000);
      assert.deepEqual(events.filter(row => row.act === "user").map(row => row.text), ["请逐段说明","先处理插话"]);
      assert.deepEqual(events.filter(row => row.act === "end").map(row => row.status), ["paused","success"]);
      console.log("PASS", reading ? "插话保留原段落，可手动回到底部" : "插话继续跟随底部");
    }
    assert.deepEqual(calls, [false,true,false,true]);
  } finally {
    await driver.abort();
    provider.closeAllConnections();
    provider.close();
    console.log(out);
  }
  const report = JSON.parse(fs.readFileSync(guard, "utf8"));
  assert.ok(report.windows.length && report.windows.every(w => w.offscreen && !w.visible));
  assert.equal(report.visibleEvents + report.displayAttempts.length + report.dialogs.length, 0);
}
