// Existing hidden Electron, a disposable profile, and a deterministic SSE reply.
const assert = require("node:assert/strict");
const { once } = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { Driver, wait } = require("./electron_cdp.cjs");

const [source, out] = process.argv.slice(2).map(value => path.resolve(value));
const repo = path.resolve(__dirname, "..");
const dependencies = path.join(repo, "out/multi-session-pilot-20261118/inputs");
const runtime = path.join(dependencies, "cpython-3.13.17/tools");
const fixtureAnswer = ".conversation-item[data-role=executor] .message-reading";
const wideText = "字".repeat(160);
const first = "CACHE_FIRST [流式参考][ref] **重点**\n\n" + wideText + "\n\n可变尾部已开始。\n";
// Feed a full event batch at each gate, including while the provider is idle.
const table = "\n| 名称 | 值 |\n| --- | --- |\n| 已有行 | " + "值".repeat(160) + " |\n| 下一行 |";
const firstCodeLine = "# 代码起始 " + "started ".repeat(18).trim();
const lastCodeLine = "# " + "appended ".repeat(18).trim();
const openFence = " 2 |\n\n1. 第一步\n\n2. 第二步\n\n`inline`\n\n```python\n" + firstCodeLine + "\n";
const codeFragment = "print('中文 🚀')\n" + lastCodeLine + "\n";
const final = "```\n\n[ref]: https://example.test/stream-proof\n\nCACHE_FINAL";
let stream;
let posts = 0;
const server = http.createServer(async (req, res) => {
  if (req.method === "GET") {
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ data: [{ id: "reading-fixture" }] }));
    return;
  }
  for await (const _ of req) {}
  posts++;
  res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
  res.flushHeaders();
  stream = res;
});

function send(delta, reason = null) {
  stream.write("data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason: reason }] }) + "\n\n");
}

async function main() {
  assert.ok(source && out);
  if (fs.existsSync(out)) throw Error("Use a fresh acceptance directory.");
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const app = new Driver({
    exe: path.join(repo, "desktop/node_modules/electron/dist/electron.exe"),
    entry: path.join(source, "desktop"),
    out,
    env: {
      HARNESS_DATA: path.join(out, "data"),
      HARNESS_PYTHON: path.join(runtime, "python.exe"),
      HARNESS_SANDBOX_PYTHON_ROOT: runtime,
      HARNESS_GIT: path.join(dependencies, "mingit-2.56.1/cmd/git.exe"),
      PYTHONPATH: path.join(dependencies, "pydeps313"),
      PYTHONDONTWRITEBYTECODE: "1",
      PYTHONUTF8: "1",
      HARNESS_BASE_URL: "http://127.0.0.1:" + server.address().port + "/v1",
      HARNESS_API_KEY: "local-fixture",
      HARNESS_MODEL: "reading-fixture",
    },
  });
  const base = "/api/v2/conversations/threads";
  const bodyExpression = "document.querySelector(" + JSON.stringify(fixtureAnswer) + ")";
  const has = text => app.evaluate(bodyExpression + "?.textContent.includes(" + JSON.stringify(text) + ")");
  async function checkProsePaint() {
    const paint = await app.evaluate(`(() => {
      const message = ${bodyExpression};
      const plain = getComputedStyle(message.querySelector("p"));
      const emphasis = getComputedStyle(message.querySelector("strong"));
      return { stroke: plain.webkitTextStrokeWidth, weight: Number(plain.fontWeight),
        emphasisWeight: Number(emphasis.fontWeight) };
    })()`);
    assert.equal(paint.stroke, "0px", "Ordinary reply text must use the native glyph without an added outline");
    assert.ok(paint.emphasisWeight > paint.weight, "Markdown emphasis must retain its heavier face");
  }
  const metrics = async width => {
    await app.page.call("Emulation.setDeviceMetricsOverride", { width, height: 900, deviceScaleFactor: 1, mobile: false });
    await wait(() => app.evaluate("innerWidth===" + width));
    return app.evaluate(`(() => {
      const message = ${bodyExpression};
      const paragraphs = [...message.children].filter(node => node.tagName === "P");
      const [first, long] = paragraphs;
      const range = document.createRange();
      const text = long.firstChild;
      const rows = new Map();
      for (let i = 0; i < text.length; i++) {
        range.setStart(text,i);
        range.setEnd(text,i+1);
        const y = range.getBoundingClientRect().top;
        rows.set(y, (rows.get(y) ?? 0) + 1);
      }
      const style = getComputedStyle(long);
      const feed = document.querySelector("#feed");
      return { viewport:innerWidth, readingWidth:Math.round(long.getBoundingClientRect().width),
        fontSize:parseFloat(style.fontSize), lineHeight:parseFloat(style.lineHeight),
        firstLineChars:rows.values().next().value, totalChars:text.length,
        paragraphGap:Math.round(long.getBoundingClientRect().top - first.getBoundingClientRect().bottom),
        feedOverflowsHorizontally:feed.scrollWidth > feed.clientWidth + 1 };
    })()`);
  };
  const finalAnswer = () => app.evaluate(`(() => {
    const message = ${bodyExpression};
    if (!message) return null;
    return { reference: message.querySelector('a[href="https://example.test/stream-proof"]')?.textContent,
      lists: message.querySelectorAll("ol").length, steps: message.querySelectorAll("ol > li").length,
      tableRows: message.querySelectorAll("tbody tr").length,
      code: message.querySelector(".message-code-scroll code")?.textContent,
      final: message.textContent.includes("CACHE_FINAL") };
  })()`);
  try {
    await app.start();
    const create = await app.request(base, { title: "流式正文与排版验收" });
    assert.equal(create.status, 200);
    const id = create.body.id;
    const selector = JSON.stringify('[data-conversation-id="' + id + '"] > button');
    await wait(() => app.evaluate("!!document.querySelector(" + selector + ")"));
    await app.evaluate("document.querySelector(" + selector + ").click()");
    await wait(() => app.evaluate("document.querySelector(" + selector + ")?.getAttribute('aria-current')==='page'"));
    assert.equal((await app.request(base + "/" + id + "/send", { text: "请输出 Markdown 验收内容。" })).status, 200);
    await wait(() => stream);

    send({ role: "assistant", content: first });
    await wait(() => has("可变尾部已开始。"));
    await checkProsePaint();
    assert.equal(await app.evaluate("!!" + bodyExpression + ".closest('[aria-label=正在生成]')"), true);
    await app.evaluate("(()=>{window.readingFixtureHead=" + bodyExpression + ".firstElementChild;return true})()");

    send({ content: table });
    await wait(() => has("已有行"));
    assert.equal(await has("下一行"), false);
    assert.equal(await app.evaluate("window.readingFixtureHead===" + bodyExpression + ".firstElementChild"), true);
    send({ content: openFence });
    await wait(() => has("# 代码起始"));
    send({ content: codeFragment });
    await wait(() => has("print('中文 🚀')"));
    send({ content: final });
    send({}, "stop");
    stream.end("data: [DONE]\n\n");
    await wait(() => has("CACHE_FINAL"));
    await wait(async () => !(await app.request(base + "/" + id + "/progress")).body.runtime.active);
    await wait(async () => (await finalAnswer())?.reference === "流式参考");
    await checkProsePaint();
    const answer = await finalAnswer();
    assert.deepEqual(answer,{ reference:"流式参考", lists:1, steps:2, tableRows:2,
      code:[firstCodeLine,"print('中文 🚀')",lastCodeLine].join("\n"), final:true });

    const wide = await metrics(1440);
    const capture = await app.page.call("Page.captureScreenshot", { format: "png" });
    fs.writeFileSync(path.join(out,"reading-wide.png"),Buffer.from(capture.data,"base64"));
    const narrow = await metrics(780);
    assert.equal(wide.readingWidth,768);
    assert.ok(wide.firstLineChars >= 53 && wide.firstLineChars <= 55);
    assert.ok(narrow.readingWidth < wide.readingWidth && narrow.firstLineChars < wide.firstLineChars);
    for (const view of [wide,narrow]) {
      assert.equal(view.fontSize,14);
      assert.equal(view.lineHeight,24);
      assert.equal(view.paragraphGap,16);
      assert.equal(view.totalChars,wideText.length);
      assert.equal(view.feedOverflowsHorizontally,false);
    }

    await app.page.call("Page.reload");
    await wait(async () => (await finalAnswer())?.final);
    await checkProsePaint();
    assert.deepEqual(await finalAnswer(),answer);
    assert.equal(posts,1);
    const result = { previewsBeforeFinish:true, stableParagraphKept:true, partialTableRowHeld:true, codeVisibleWhileOpen:true,
      finalAnswer:answer, afterReloadMatches:true, wide, narrow, modelRequests:posts };
    fs.writeFileSync(path.join(out,"result.json"),JSON.stringify(result,null,2)+"\n");
    console.log(JSON.stringify(result));
  } finally {
    await app.abort();
  }
}

main().catch(error => { console.error(error); process.exitCode=1; })
  .finally(() => { server.closeAllConnections(); server.close(); });
