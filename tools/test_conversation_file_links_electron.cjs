// One ordinary chat, a loopback model, and a real file written by write_project_file.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const {once} = require("node:events");

if (process.versions.electron && process.type === "browser") {
  // Keep the real bridge, scope checks and file lookup. Replace only the final OS action.
  const {shell} = require("electron");
  shell.showItemInFolder = file => fs.writeFileSync(path.join(process.env.HARNESS_TEST_ROOT, "revealed.json"), JSON.stringify(file));
  require("./test_project_chat_interactions_electron.cjs");
} else {
  run().catch(error => { console.error(error.stack); process.exitCode = 1; });
}

async function run() {
  const {Driver, connect, wait} = require("./electron_cdp.cjs");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "conversation-files-"));
  const guard = path.join(out, "offscreen.json");
  const revealed = path.join(out, "revealed.json");
  const custom = process.env.MODOT_TEST_HTML_FILE;
  const name = custom ? path.basename(custom) : "report.html";
  const html = custom ? fs.readFileSync(custom, "utf8") : [
    "<!doctype html>",
    '<html><head><style>#card {color: rgb(21, 76, 104); padding: 18px}</style></head>',
    '<body><h1 id="card">预览报告</h1>',
    '<script>document.getElementById("card").remove()</script>',
    '</body></html>',
  ].join("\n");
  assert.ok(html.trim(), "Empty HTML fixture");
  const firstLine = html.trimStart().split(/\r?\n/)[0].trim().slice(0, 80);
  const model = "local-html-fixture";
  const reply = "已经生成 \x60" + name + "\x60，打开就能查看。\n\n另见 [说明](guide.md)、\x60example.ts:3\x60、logo.svg 和 cover.png。";
  let resource, problem;
  const calls = [];
  const provider = http.createServer(async (req, res) => {
    try {
      if (req.method === "GET") {
        res.setHeader("Content-Type", "application/json");
        return res.end(JSON.stringify({data: [{id: model, context_window: 131072, max_output_tokens: 8192}]}));
      }
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      const tools = (request.tools || []).map(t => t.function?.name);
      let message = {role: "assistant", content: reply};
      if (tools.length && !calls.includes("write_project_file")) {
        const write = tools.includes("write_project_file");
        const tool = write ? "write_project_file" : "use_tool_group";
        assert.ok(resource && tools.includes(tool) && !calls.includes(tool), "Expected workspace file tools");
        calls.push(tool);
        const args = write ? {resource_id: resource.id, relative_path: name, text: html, create: true} : {group: "workspace"};
        message = {role: "assistant", tool_calls: [{index: 0, id: "call_" + calls.length, type: "function",
          function: {name: tool, arguments: JSON.stringify(args)}}]};
      }
      const choice = {index: 0, [request.stream ? "delta" : "message"]: message,
        finish_reason: message.tool_calls ? "tool_calls" : "stop"};
      const payload = JSON.stringify({id: "fixture", model, choices: [choice]});
      res.setHeader("Content-Type", request.stream ? "text/event-stream" : "application/json");
      res.end(request.stream ? "data: " + payload + "\n\ndata: [DONE]\n\n" : payload);
    } catch (error) {
      problem = error;
      res.writeHead(400);
      res.end();
    }
  });
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  const driver = new Driver({
    exe: process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron"),
    out, entry: __filename,
    env: {
      MODOT_GUARD_LOG: guard, MODOT_SCOPE_REPO: path.resolve(__dirname, ".."), MODOT_TEST_HTML_FILE: "",
      HARNESS_UI: "v2", HARNESS_DATA: path.join(out, "data"), HARNESS_INDEX_DIR: path.join(out, "index"),
      MODOT_ATLAS_SHARED_CACHE: path.join(out, "atlas"), HARNESS_SANDBOX_LIFECYCLE_ROOT: path.join(out, "lifecycle"),
      HARNESS_PYTHON: process.env.HARNESS_PYTHON, HARNESS_GIT: process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      HARNESS_BASE_URL: "http://127.0.0.1:" + provider.address().port + "/v1",
      HARNESS_MODEL: model, HARNESS_API_KEY: "local-fixture", PYTHONUTF8: "1", PYTHONDONTWRITEBYTECODE: "1",
    },
  });
  const js = expression => driver.evaluate(expression);
  const api = async (url, body) => {
    const response = await driver.request(url, body);
    assert.equal(response.status, 200, url);
    return response.body;
  };
  const pane = ".side-tab-body:not([hidden]) .linked-file-review";
  const query = selector => "document.querySelector(" + JSON.stringify(selector) + ")";
  const click = async (selector, text = "") => {
    await wait(() => js("(() => {const el = Array.from(document.querySelectorAll(" + JSON.stringify(selector) +
      ")).find(e => e.getClientRects().length && !e.disabled && e.textContent.includes(" + JSON.stringify(text) +
      ")); if(!el)return false; el.click(); return true})()"), 15000);
  };
  const closeTab = () => click('.conversation-side-tabs nav [data-current="true"] button:last-child');
  async function screenshot(label) {
    await js(`Promise.allSettled(document.getAnimations().filter(a=>a.effect?.getComputedTiming().endTime<Infinity)
      .map(a=>a.finished)).then(()=>new Promise(ok=>requestAnimationFrame(()=>requestAnimationFrame(()=>ok(true)))))`);
    const {data} = await driver.page.call("Page.captureScreenshot", {format: "png", fromSurface: true});
    fs.writeFileSync(path.join(out, label + ".png"), Buffer.from(data, "base64"));
  }
  async function diagnostics() {
    const compact = ({frame, childFrames}) => ({
      id: frame.id, url: frame.url.startsWith("about:") ? frame.url : frame.url.split(":")[0],
      children: childFrames?.map(compact),
    });
    const {frameTree} = await driver.page.call("Page.getFrameTree");
    const {targetInfos} = await driver.browser.call("Target.getTargets");
    const state = await js("(" + function () {
      const visible = selector => Array.from(document.querySelectorAll(selector)).filter(el => el.getClientRects().length);
      return {
        panels: visible(".side-tab-body").map(el => ({
          review: !!el.querySelector(".linked-file-review"), source: !!el.querySelector(".cm-content"),
          drawer: !!el.querySelector(".code-review-drawer"), errors: el.querySelectorAll('[role="alert"]').length,
          frames: [...el.querySelectorAll("iframe")].map(f => ({
            sandbox: f.getAttribute("sandbox"), bytes: f.srcdoc.length, width: f.clientWidth, height: f.clientHeight,
          })),
        })),
        menu: visible(".resource-link-menu, .resource-link-feedback").map(el => el.innerText.replace(/[A-Za-z]:[\\/][^\n]+/g, "[path]").slice(0, 220)),
        projectFiles: visible(".project-work .conversation-file-link").length,
      };
    } + ")()");
    console.error(JSON.stringify({frames: compact(frameTree), targets: targetInfos.map(t => t.type), state}));
  }
  // A sandboxed frame has an opaque origin. Inspect its rendered DOM through CDP, never through host privileges.
  async function rendered() {
    if (!await js(query(pane + " iframe.linked-file-html") + "?.getAttribute('sandbox') === ''")) return false;
    const {targetInfos} = await driver.browser.call("Target.getTargets");
    const frame = targetInfos.find(t => t.type === "iframe" && t.parentId === driver.target.id && t.url === "about:srcdoc");
    if (!frame) return false;
    const preview = await connect("ws://127.0.0.1:" + driver.cdpPort + "/devtools/page/" + frame.targetId);
    try {
      const result = await preview.call("Runtime.evaluate", {
        returnByValue: true, expression: custom
          ? "document.readyState === 'complete' && !!document.body?.children.length && document.body.getBoundingClientRect().width > 0"
          : "(() => { const card = document.querySelector('#card'); return card?.textContent === '预览报告' && card.offsetHeight > 0 && getComputedStyle(card).color === 'rgb(21, 76, 104)' && !document.querySelector('script') })()",
      });
      return result.result.value;
    } finally {
      preview.socket.close();
    }
  }
  async function checkFile(source, selector) {
    await click(selector, source==="diff"?"打开文件":name);
    await wait(rendered, 15000);
    await screenshot("preview-" + source);
    assert.equal(await js(query(pane + " h2") + ".textContent"), name);
    const controls = pane + " .linked-file-header-actions button";
    await click(controls, "查看源码");
    await wait(() => js(query(pane + " .cm-content") + "?.textContent.includes(" + JSON.stringify(firstLine) + ")"), 10000);
    await click(controls, "预览");
    await wait(rendered, 10000);
    if (source === "reply") {
      await click(controls, "定位文件");
      await wait(() => fs.existsSync(revealed), 10000);
      assert.equal(path.normalize(JSON.parse(fs.readFileSync(revealed, "utf8"))), path.join(resource.path, name));
    }
    if (source!=="diff") {
      await click(controls,"查看变更");
      await wait(() => js("!!document.querySelector('.code-review-drawer .source-code-table')"), 10000);
      await click(".code-review-drawer .conversation-file-link", "打开文件");
      await wait(rendered,10000);
      const titles=await js("Array.from(document.querySelectorAll('.conversation-side-tabs nav button[title]'),b=>b.title)");
      assert.equal(titles.filter(title=>title===name).length,1,"Same file opened twice");
    }
    await closeTab();
    await wait(() => js("!" + query(pane)), 8000);
    if(await js("!!document.querySelector('.code-review-drawer')"))await closeTab();
    console.log("PASS " + source + " → rendered page → source → rendered page");
  }
  try {
    console.log("Isolated run:", out);
    await driver.start();
    await js("window.workbench.displayLanguage('zh-CN')");
    const threads = "/api/v2/conversations/threads";
    const thread = await api(threads, {title: "普通会话成品预览", projectId: null, workFolder: true,
      permissionMode: "auto", sandboxDraft: false});
    const scope = await api(threads + "/" + thread.id + "/scope");
    resource = scope.resources.find(item => item.kind === "code");
    assert.ok(resource?.write && path.resolve(resource.path).startsWith(path.resolve(out) + path.sep));
    fs.writeFileSync(path.join(resource.path,"guide.md"),"# 说明页\n\n文本内容");
    fs.writeFileSync(path.join(resource.path,"example.ts"),"// 1\n// 2\nconst thirdLine = 3;\n");
    fs.writeFileSync(path.join(resource.path,"logo.svg"),'<svg xmlns="http://www.w3.org/2000/svg" width="50" height="24"><circle cx="12" cy="12" r="10"/></svg>');
    fs.copyFileSync(path.join(__dirname,"../desktop/icons/modot.png"),path.join(resource.path,"cover.png"));
    await driver.page.call("Page.reload");
    await click('[data-conversation-id="' + thread.id + '"] button', "普通会话成品预览");
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'auto'"), 10000);
    await driver.type("在这个会话目录生成一份 HTML 网页并告诉我文件名。");
    await click("#go");
    await wait(() => js("!!document.querySelector('.run-change-card .run-change-files')"), 45000);
    assert.equal(calls.filter(tool => tool === "write_project_file").length, 1);
    const disk = path.join(resource.path, name);
    const matches = () => fs.readFileSync(disk, "utf8").replace(/\r\n/g, "\n") === html.replace(/\r\n/g, "\n");
    assert.ok(matches(), "File content differs from the submitted HTML");
    await checkFile("reply", ".message-reading .message-resource-link");
    await checkFile("changes", ".run-change-card .run-change-files .conversation-file-link");
    await click(".run-change-card header button", "查看变更");
    await click(".code-review-drawer .review-file", name);
    await wait(() => js("!!document.querySelector('.code-review-drawer .source-code-table')"), 10000);
    await screenshot("change-drawer");
    await checkFile("diff", ".code-review-drawer .conversation-file-link");
    await driver.page.call("Page.reload");
    await click('[data-conversation-id="' + thread.id + '"] button', "普通会话成品预览");
    await click(".project-activity-trigger");
    await wait(() => js("!!document.querySelector('.project-work .conversation-file-link')"), 10000);
    await screenshot("files-drawer");
    await checkFile("files", ".project-work .conversation-file-link");
    for (const [label,renderedCheck] of [
      ["说明", query(pane+" .linked-file-markdown h1")+"?.textContent==='说明页'"],
      ["example.ts:3",query(pane+" header small")+"?.textContent.includes('第 3 行') && "+query(pane+" .cm-content")+"?.textContent.includes('thirdLine')"],
      ["logo.svg",query(pane+" .linked-file-svg img")+"?.naturalWidth===50"],
      ["cover.png",query(pane+" .linked-image-preview img")+"?.naturalWidth>0"],
    ]) {
      await click(".message-reading .message-resource-link",label);
      await wait(()=>js(renderedCheck),10000);
      await closeTab();
      console.log("PASS reopened reply → " + label);
    }
    assert.ok(matches(), "Preview changed the saved file");
    console.log("PASS original file, reveal location and change review");
  } catch (error) {
    if (driver.page) {
      await diagnostics().catch(e => console.error("Panel inspection failed:", e.message));
      await screenshot("failure").catch(e => console.error("Screenshot failed:", e.message));
    }
    throw error;
  } finally {
    try { await driver.close(); } finally {
      provider.closeAllConnections();
      provider.close();
    }
    if (problem) throw problem;
    const log = JSON.parse(fs.readFileSync(guard, "utf8"));
    assert.ok(log.windows.length && log.windows.every(w => w.offscreen && !w.visible));
    assert.equal(log.visibleEvents + log.dialogs.length + log.displayAttempts.length, 0);
  }
}
