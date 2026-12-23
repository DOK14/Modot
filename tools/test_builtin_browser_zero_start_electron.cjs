// 内置浏览器「从 0 标签起步 + 多页保留与交回原页 + 语义/填值/拖拽模拟焦点采样 + 历史归属」全链路离屏 Electron E2E：
// 1. 0 标签起步 desktop_open_page 开原页 A（收件箱），逐封点开两封假邮件读取独有核对码（最终回复由工具实读结果动态生成，不写死）；
// 2. 页面内每 25ms + MutationObserver 采样 #__modot_sim_focus_root，实测：
//    - 语义按钮点击 invoke 真实渲染 .box + .cursor 且阶段跃迁 preparing -> acted；
//    - 语义填值 set_value 真实渲染 .box + .cursor 且阶段到 verified；
//    - 坐标拖拽 drag 真实渲染 .cursor 且坐标变化；
//    - 截屏不带焦点层、交接与结束彻底清除；
// 3. A1 密码框无可读名称绝不泄露明文；
// 4. 在 A 保持打开的情况下：
//    - 新开第二页 B（/status）成功 -> 确认 A、B 双页同时存活；
//    - 再开第三页 C（不可达端口）失败 -> 诚实返回 ok=false/loadFailed=true，且 A 依然完好；
//    - 对原页 A 发起 human_step 交接 -> 核对右侧 BrowserPane 自动切回显示 A 的地址，交回后再次 desktop_observe(A) 返回 ok=true 且正文核对码仍在（绝不 window_closed）；
// 5. 核对 browser-history.jsonl 中代理开页/导航全部归属 actor="agent"。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");

if (process.versions.electron && process.type === "browser") {
  const { app } = require("electron");
  app.on("browser-window-created", (_event, win) => {
    win.on("show", () => {
      win.hide();
      process.exitCode = 1;
      console.error("The isolated test window became visible");
    });
  });
  require("../desktop/main.js");
} else {
  run().catch(error => {
    console.error(error);
    process.exitCode = 1;
  });
}

const CODE_1 = "MODOT_MAIL_ALPHA_2026_901";
const CODE_2 = "MODOT_MAIL_BETA_2026_774";
const STATUS_MARKER = "STATUS_PAGE_MARKER_5531";
const SECRET_PW = "TopSecretPass!9981";

const INBOX_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>Modot Builtin Mail Inbox</title>
<style>
  body { font-family: "Segoe UI", sans-serif; margin: 16px; background: #18181b; color: #f4f4f5; }
  button { padding: 8px 14px; margin: 6px 0; display: block; }
  input { padding: 6px 8px; margin: 6px 0; display: block; }
  #body { margin-top: 12px; padding: 10px; border: 1px solid #52525b; }
  #pad { margin-top: 10px; border: 1px solid #52525b; display: block; }
</style>
</head>
<body>
  <h1>收件箱（2 封邮件）</h1>
  <button id="m1" type="button" onclick="openMail(1)">季度研发周报 #1</button>
  <button id="m2" type="button" onclick="openMail(2)">客户验收反馈 #2</button>
  <input id="note-input" type="text" placeholder="验收备注" value="" />
  <!-- 故意不给 aria-label/name/placeholder，检验 A1 密码脱敏 -->
  <input id="unnamed-pw" type="password" value="${SECRET_PW}" />
  <article id="body">
    <p id="mail-text">点击上方邮件标题以读取详细正文。</p>
  </article>
  <canvas id="pad" width="260" height="80"></canvas>
  <pre id="focus-probe-out" style="display:none"></pre>
  <script>
    const BODIES = {
      1: "邮件 1 详情正文：已完成 0 标签内置浏览器开页与正文读取，核对码 ${CODE_1}。",
      2: "邮件 2 详情正文：已完成多页保留与语义控件模拟焦点联调，核对码 ${CODE_2}。"
    };
    const focusLog = [];
    const seenKeys = new Set();
    function sampleFocus() {
      const root = document.getElementById("__modot_sim_focus_root");
      if (!root) {
        const key = "NONE";
        if (!focusLog.length || focusLog[focusLog.length - 1].key !== key) {
          focusLog.push({ key, hasHost: false, stage: "cleared", hasFrame: false, hasBox: false, hasCursor: false });
        }
        return;
      }
      const sr = root.shadowRoot;
      const stage = root.dataset.stage || "";
      const hasFrame = !!(sr && sr.querySelector(".frame"));
      const box = sr ? sr.querySelector(".box") : null;
      const cur = sr ? sr.querySelector(".cursor") : null;
      const hasBox = !!box;
      const hasCursor = !!cur;
      const cursorPos = cur ? (cur.style.left + "," + cur.style.top) : "";
      const key = [stage, hasFrame, hasBox, hasCursor, cursorPos].join("|");
      if (!seenKeys.has(key) || (focusLog.length && focusLog[focusLog.length - 1].key !== key)) {
        seenKeys.add(key);
        focusLog.push({ key, hasHost: true, stage, hasFrame, hasBox, hasCursor, cursorPos });
      }
    }
    setInterval(sampleFocus, 25);
    new MutationObserver(sampleFocus).observe(document.documentElement, { childList: true });
    function openMail(n) {
      sampleFocus();
      document.getElementById("mail-text").textContent = BODIES[n];
      document.title = "Modot Builtin Mail - #" + n;
      setTimeout(sampleFocus, 15);
    }
    const pad = document.getElementById("pad");
    const ctx = pad.getContext("2d");
    let dragStart = null;
    pad.addEventListener("mousedown", e => { dragStart = [e.offsetX, e.offsetY]; });
    pad.addEventListener("mouseup", e => {
      if (dragStart) {
        ctx.strokeStyle = "#FF7A1A";
        ctx.beginPath(); ctx.moveTo(dragStart[0], dragStart[1]); ctx.lineTo(e.offsetX, e.offsetY); ctx.stroke();
        document.getElementById("mail-text").textContent += " [DRAG_OK]";
      }
    });
    window.__readFocusLog = () => { sampleFocus(); return focusLog; };
  </script>
</body>
</html>`;

const STATUS_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>Modot Status Verified Page</title>
</head>
<body>
  <h1>系统状态页 B</h1>
  <p>第二标签页导航核对标记：${STATUS_MARKER}</p>
</body>
</html>`;

function sendToolCallSse(res, id, calls) {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  calls.forEach((call, idx) => {
    res.write(
      "data: " +
        JSON.stringify({
          id,
          choices: [
            {
              index: 0,
              delta: {
                role: idx === 0 ? "assistant" : undefined,
                tool_calls: [
                  {
                    index: idx,
                    id: call.id,
                    type: "function",
                    function: {
                      name: call.name,
                      arguments: JSON.stringify(call.args),
                    },
                  },
                ],
              },
              finish_reason: null,
            },
          ],
        }) +
        "\n\n",
    );
  });
  res.write(
    "data: " +
      JSON.stringify({
        id,
        choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
      }) +
      "\n\n",
  );
  res.end("data: [DONE]\n\n");
}

function sendTextSse(res, id, content) {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  res.write(
    "data: " +
      JSON.stringify({
        id,
        choices: [{ index: 0, delta: { role: "assistant", content }, finish_reason: null }],
      }) +
      "\n\n",
  );
  res.write(
    "data: " +
      JSON.stringify({
        id,
        choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
      }) +
      "\n\n",
  );
  res.end("data: [DONE]\n\n");
}

async function allocateClosedPortUrl() {
  const tmpSrv = http.createServer((_req, res) => res.end("ok"));
  tmpSrv.listen(0, "127.0.0.1");
  await once(tmpSrv, "listening");
  const port = tmpSrv.address().port;
  await new Promise(resolve => tmpSrv.close(resolve));
  return `http://127.0.0.1:${port}/unreachable`;
}

async function run() {
  const { Driver, wait } = require("./electron_cdp.cjs");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "modot-builtin-zero-"));
  const screenshotsDir = process.env.MODOT_CU_SCREENSHOTS || path.join(out, "screenshots");
  fs.mkdirSync(screenshotsDir, { recursive: true });
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const pythonExe = process.env.HARNESS_PYTHON;
  assert.ok(pythonExe && fs.existsSync(pythonExe), "HARNESS_PYTHON must point to python.exe");

  const site = http.createServer((req, res) => {
    if (req.url && req.url.startsWith("/status")) {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(STATUS_HTML);
      return;
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(INBOX_HTML);
  });
  site.listen(0, "127.0.0.1");
  await once(site, "listening");
  const sitePort = site.address().port;
  const inboxUrl = `http://127.0.0.1:${sitePort}/inbox`;
  const statusUrl = `http://127.0.0.1:${sitePort}/status`;
  const deadUrl = await allocateClosedPortUrl();

  const facts = {
    turns: 0,
    initialBuiltinStatus: "",
    initialTabCount: -1,
    canOpenBuiltinPage: false,
    tabAId: "",
    tabBId: "",
    initialHadCodes: true,
    passwordLeaked: true,
    extractedCode1: "",
    extractedCode2: "",
    extractedStatusMarker: "",
    mail1WindowShotOk: false,
    setValueVerified: false,
    dragCompleted: false,
    oldPageTextPruned: false,
    twoTabsAliveTogether: false,
    deadOpenOk: true,
    deadOpenLoadFailed: false,
    deadNavOk: true,
    deadNavLoadFailed: false,
    handoffTurn: 0,
    resumedByUserButton: false,
    tabAAliveAfterResume: false,
    tabACode2StillPresentAfterResume: false,
    focusMarkersObserved: {
      hadObservingFrame: false,
      hadControlBoxAndCursorOnInvoke: false,
      hadVerifiedBoxAndCursorOnSetValue: false,
      hadCursorMovementOnDrag: false,
      hadClearedEvent: false,
    },
  };

  let tabA = "";
  let tabB = "";
  let mail1Id = "";
  let mail2Id = "";
  let noteId = "";
  let padBounds = null;

  const provider = http.createServer(async (req, res) => {
    try {
      if (req.method === "GET") {
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ data: [{ id: "gemini-cu-zero-fixture" }] }));
        return;
      }
      let payload = "";
      for await (const chunk of req) payload += chunk;
      const body = JSON.parse(payload);
      facts.turns += 1;
      const messages = body.messages || [];
      const lastToolMsg = [...messages].reverse().find(m => m.role === "tool");
      const lastTool = lastToolMsg ? JSON.parse(lastToolMsg.content) : null;

      if (facts.turns === 1) {
        sendToolCallSse(res, "zb-1", [{ id: "c1", name: "use_tool_group", args: { group: "desktop" } }]);
        return;
      }
      if (facts.turns === 2) {
        sendToolCallSse(res, "zb-2", [{ id: "c2", name: "desktop_list_targets", args: {} }]);
        return;
      }
      if (facts.turns === 3) {
        facts.initialBuiltinStatus = lastTool.builtinBrowserStatus || "";
        facts.canOpenBuiltinPage = !!lastTool.canOpenBuiltinPage;
        facts.initialTabCount = (lastTool.targets || []).filter(t => String(t.targetId || "").startsWith("tab:")).length;
        sendToolCallSse(res, "zb-3", [
          { id: "c3", name: "desktop_open_page", args: { url: inboxUrl, highlight_label: "打开收件箱原页 A" } },
        ]);
        return;
      }
      if (facts.turns === 4) {
        tabA = lastTool.targetId || "";
        facts.tabAId = tabA;
        sendToolCallSse(res, "zb-4", [
          { id: "c4", name: "desktop_observe", args: { target_id: tabA, capture: "none" } },
        ]);
        return;
      }
      if (facts.turns === 5) {
        const rawStr = JSON.stringify(lastTool);
        if (!lastTool?.ok || !(lastTool?.controls || []).length) {
          console.error("[TURN5_DEBUG]", rawStr.slice(0, 800));
        }
        facts.initialHadCodes = rawStr.includes(CODE_1) || rawStr.includes(CODE_2);
        facts.passwordLeaked = rawStr.includes(SECRET_PW);
        const controls = lastTool.controls || [];
        mail1Id = (controls.find(c => String(c.name || "").includes("季度研发周报 #1")) || {}).elementId || "";
        mail2Id = (controls.find(c => String(c.name || "").includes("客户验收反馈 #2")) || {}).elementId || "";
        noteId = (controls.find(c => c.aid === "note-input") || {}).elementId || "";
        const pad = controls.find(c => c.role === "Canvas");
        padBounds = pad ? pad.bounds : [20, 260, 260, 80];
        assert.ok(mail1Id && mail2Id && noteId, "Expected email buttons and note input");
        // 语义点击邮件 1（Spec 3：必须画出 .box + .cursor！）
        sendToolCallSse(res, "zb-5", [
          { id: "c5", name: "desktop_act", args: { target_id: tabA, action: "invoke", element_id: mail1Id, highlight_label: "点击邮件 1" } },
        ]);
        return;
      }
      if (facts.turns === 6) {
        assert.equal(lastTool.ok, true);
        assert.equal(lastTool.focusVisual?.stage, "acted");
        // 留短暂窗口给 25ms 采样器捕获 acted 焦点，然后抓单窗图 + 读正文
        await new Promise(r => setTimeout(r, 80));
        sendToolCallSse(res, "zb-6", [
          { id: "c6", name: "desktop_observe", args: { target_id: tabA, capture: "window" } },
        ]);
        return;
      }
      if (facts.turns === 7) {
        const m1 = String(lastTool.pageText || "").match(/MODOT_MAIL_ALPHA_[0-9_]+/);
        facts.extractedCode1 = m1 ? m1[0] : "";
        facts.mail1WindowShotOk = messages.some(m => Array.isArray(m.content) && m.content.some(p => p.type === "image_url"));
        const controls = lastTool.controls || [];
        mail2Id = (controls.find(c => String(c.name || "").includes("客户验收反馈 #2")) || {}).elementId || mail2Id;
        noteId = (controls.find(c => c.aid === "note-input") || {}).elementId || noteId;
        // 语义填值 set_value（Spec 3：必须画出 .box + .cursor 且阶段 verified！）
        sendToolCallSse(res, "zb-7", [
          { id: "c7", name: "desktop_act", args: { target_id: tabA, action: "set_value", element_id: noteId, value: "核对通过", highlight_label: "填写验收备注" } },
        ]);
        return;
      }
      if (facts.turns === 8) {
        facts.setValueVerified = lastTool.ok === true && lastTool.valueMatched === true && lastTool.focusVisual?.stage === "verified";
        await new Promise(r => setTimeout(r, 80));
        // 语义点击邮件 2
        sendToolCallSse(res, "zb-8", [
          { id: "c8", name: "desktop_act", args: { target_id: tabA, action: "invoke", element_id: mail2Id, highlight_label: "点击邮件 2" } },
        ]);
        return;
      }
      if (facts.turns === 9) {
        assert.equal(lastTool.ok, true);
        await new Promise(r => setTimeout(r, 80));
        // 坐标拖拽画布（Spec 3：必须渲染拖拽中的 .cursor 轨迹！）
        const sx = Math.round((padBounds[0] || 20) + 20);
        const sy = Math.round((padBounds[1] || 260) + 20);
        sendToolCallSse(res, "zb-9", [
          { id: "c9", name: "desktop_act", args: { target_id: tabA, action: "drag", from_xy: [sx, sy], to_xy: [sx + 120, sy + 24], highlight_label: "画布拖拽测试" } },
        ]);
        return;
      }
      if (facts.turns === 10) {
        facts.dragCompleted = lastTool.ok === true && lastTool.inputOccupied === false;
        await new Promise(r => setTimeout(r, 80));
        sendToolCallSse(res, "zb-10", [
          { id: "c10", name: "desktop_observe", args: { target_id: tabA, capture: "none" } },
        ]);
        return;
      }
      if (facts.turns === 11) {
        const m2 = String(lastTool.pageText || "").match(/MODOT_MAIL_BETA_[0-9_]+/);
        facts.extractedCode2 = m2 ? m2[0] : "";
        const toolMsgs = messages.filter(m => m.role === "tool");
        facts.oldPageTextPruned = toolMsgs.slice(0, -1).some(m => String(m.content || "").includes("pageTextPruned"));
        // Spec 1 对照 1：在原页 A 保持打开时，再新开第二页 B（成功！）
        sendToolCallSse(res, "zb-11", [
          { id: "c11", name: "desktop_open_page", args: { url: statusUrl, highlight_label: "新开第二页 B（状态页）" } },
        ]);
        return;
      }
      if (facts.turns === 12) {
        tabB = lastTool.targetId || "";
        facts.tabBId = tabB;
        assert.ok(tabB && tabB !== tabA, "Second tab B must be distinct from tab A");
        sendToolCallSse(res, "zb-12", [
          { id: "c12", name: "desktop_observe", args: { target_id: tabB, capture: "none" } },
        ]);
        return;
      }
      if (facts.turns === 13) {
        const ms = String(lastTool.pageText || "").match(/STATUS_PAGE_MARKER_[0-9]+/);
        facts.extractedStatusMarker = ms ? ms[0] : "";
        // Spec 1 对照 2：再新开第三页 C（不可达地址，加载失败！）-> 绝不能销毁原页 A 或 B！
        sendToolCallSse(res, "zb-13", [
          { id: "c13", name: "desktop_open_page", args: { url: deadUrl, highlight_label: "尝试打开不可达新页 C" } },
        ]);
        return;
      }
      if (facts.turns === 14) {
        facts.deadOpenOk = !!lastTool.ok;
        facts.deadOpenLoadFailed = !!lastTool.loadFailed;
        // 同步在 B 上测试不可达地址 navigate -> 同样必须返回 ok=false/loadFailed=true
        sendToolCallSse(res, "zb-14", [
          { id: "c14", name: "desktop_act", args: { target_id: tabB, action: "navigate", value: deadUrl, highlight_label: "在 B 导航不可达地址" } },
        ]);
        return;
      }
      if (facts.turns === 15) {
        facts.deadNavOk = !!lastTool.ok;
        facts.deadNavLoadFailed = !!lastTool.loadFailed;
        sendToolCallSse(res, "zb-15", [{ id: "c15", name: "desktop_list_targets", args: {} }]);
        return;
      }
      if (facts.turns === 16) {
        const tabIds = (lastTool.targets || []).map(t => t.targetId);
        facts.twoTabsAliveTogether = tabIds.includes(tabA) && tabIds.includes(tabB);
        // Spec 1 对照 3：请用户回到**原页 A**接手操作！
        facts.handoffTurn = facts.turns;
        sendToolCallSse(res, "zb-16", [
          {
            id: "c16",
            name: "desktop_request_input",
            args: {
              target_id: tabA,
              mode: "human_step",
              reason: "请回到收件箱原页 A 完成账号核对",
              resume_hint: "核对完成后点击「我操作完了，继续」",
            },
          },
        ]);
        return;
      }
      if (facts.turns === facts.handoffTurn + 1) {
        // 接手后的第一包必须已经带回本次操作的交回回执。
        assert.equal(lastToolMsg.tool_call_id, "c16");
        const { operationId } = lastTool;
        const update = messages.findLast(m => typeof m.content === "string" && m.content.startsWith("[context-update:awaited-project-results:"));
        const result = update && JSON.parse(update.content.split("\n").at(-1)).values.results[operationId];
        facts.resumedByUserButton = !!operationId && result?.operationId === operationId && result.observedFacts?.resumedBy === "user_button";
        // Spec 1 核心验收：用户点击继续单次唤醒后，立刻真实调用 desktop_observe(tabA) 读回原页 A 与原文！
        sendToolCallSse(res, "zb-17", [
          { id: "c17", name: "desktop_observe", args: { target_id: tabA, capture: "none" } },
        ]);
        return;
      }
      // 核对交回后读回的原页 A 状态，并从真实工具回执动态拼装最终回复。
      facts.tabAAliveAfterResume = lastTool.ok === true && lastTool.errorCode !== "window_closed";
      const resumedText = String(lastTool.pageText || "");
      facts.tabACode2StillPresentAfterResume = resumedText.includes(facts.extractedCode2) && !!facts.extractedCode2;
      sendTextSse(
        res,
        "zb-18",
        `已从 0 标签在内置浏览器完成全部核对：第一封实读核对码 ${facts.extractedCode1}，第二封实读核对码 ${facts.extractedCode2}，第二页状态标记 ${facts.extractedStatusMarker}，交回原页 A 后回读依然正常（alive=${facts.tabAAliveAfterResume}）。`,
      );
    } catch (err) {
      console.error("[ZERO_START_PROVIDER_ERR]", err);
      res.writeHead(500, { "Content-Type": "text/plain" });
      res.end(String(err));
    }
  });

  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  const baseUrl = "http://127.0.0.1:" + provider.address().port + "/v1";
  const modelsPath = path.join(out, "models.json");
  fs.writeFileSync(
    modelsPath,
    JSON.stringify(
      {
        version: 1,
        profiles: [
          {
            id: "p-cu-zero",
            name: "gemini-cu-zero-fixture",
            base_url: baseUrl,
            api_key: "local-fixture",
            model: "gemini-cu-zero-fixture",
            at: "2026-12-12 19:30",
          },
        ],
        main: "p-cu-zero",
        review: "",
        plan: "",
        vision: "",
        atlas: "",
      },
      null,
      2,
    ),
  );

  const driver = new Driver({
    exe,
    out,
    entry: __filename,
    env: {
      HARNESS_DATA: path.join(out, "data"),
      HARNESS_MODELS: modelsPath,
      HARNESS_PYTHON: pythonExe,
      HARNESS_GIT: process.env.HARNESS_GIT,
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });

  const js = expression => driver.evaluate(expression);
  async function snap(name) {
    const { data } = await driver.page.call("Page.captureScreenshot", { format: "png" });
    const filePath = path.join(screenshotsDir, name + ".png");
    fs.writeFileSync(filePath, Buffer.from(data, "base64"));
    return filePath;
  }

  const report = { urls: { inboxUrl, statusUrl, deadUrl }, screenshots: {}, checks: {} };

  try {
    await driver.start();
    await wait(() => js("!!document.querySelector('.new-conversation-setup')"), 20000);

    const created = await driver.request("/api/v2/conversations/threads", {
      title: "内置浏览器 0 标签与多页实测",
      permissionMode: "auto",
      sandboxDraft: false,
    });
    assert.equal(created.status, 200);
    const cid = created.body.id;

    await js(`window.location.hash = ""`);
    await wait(
      () =>
        js(`(() => {
          const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('内置浏览器 0 标签与多页实测'));
          if (!btn) return false;
          btn.click();
          return true;
        })()`),
      15000,
    );
    await wait(() => js("!!document.querySelector('#agent-composer')"), 10000);

    const curPerm = await driver.request(`/api/v2/conversations/threads/${encodeURIComponent(cid)}/permissions`);
    if (curPerm.body.mode !== "auto") {
      await driver.request(`/api/v2/conversations/threads/${encodeURIComponent(cid)}/permissions`, {
        mode: "auto",
        sandboxDraft: false,
        expectedRevision: curPerm.body.revision,
      });
    }

    await driver.type(`帮我打开 ${inboxUrl} 读取两封邮件、新开第二页、测试不可达地址，并切回原页让我核对`);
    await wait(
      () =>
        js(`(() => {
          const b = document.querySelector('#go');
          if (!b || b.disabled) return false;
          b.click();
          return true;
        })()`),
      10000,
    );

    // 1. 等右侧 BrowserPane 自动挂载并真正加载目标地址
    const paneMounted = await wait(
      () =>
        js(`(() => {
          const pane = document.querySelector('.browser-pane');
          if (!pane) return null;
          const input = pane.querySelector('input[aria-label="网页地址"], input');
          const urlVal = input ? String(input.value || '') : '';
          if (!urlVal.includes('127.0.0.1')) return null;
          return { paneVisible: true, urlLoaded: true, urlVal };
        })()`),
      30000,
    );
    report.checks.browserPaneAutoMounted = paneMounted;

    // 2. 等到对原页 A 发起 human_step 交接：
    //    - 核对悬浮卡与时间线在 <=1500ms 内同步呈现；
    //    - 核对右侧 BrowserPane 已经切回显示原页 A（/inbox），且多标签切换器可见！
    let dockFirstSeenAt = 0;
    const handoffSync = await wait(
      async () => {
        const res = await js(`(() => {
          const dock = document.querySelector('.bg-tasks-dock');
          if (!dock) return null;
          const dockText = dock.textContent || '';
          const resumeBtn = Array.from(dock.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('我操作完了，继续'));
          if (!resumeBtn || resumeBtn.disabled) return null;
          const allText = document.body.textContent || '';
          const pane = document.querySelector('.browser-pane');
          const addr = pane ? String((pane.querySelector('input[aria-label="网页地址"]') || {}).value || '') : '';
          const tabSelect = pane ? pane.querySelector('select[aria-label="切换已打开网页"]') : null;
          return {
            dockShowsWaiting: dockText.includes('等待你操作'),
            timelineHasHandoffBanner: allText.includes('当前正在等待你接手'),
            timelineShowsLoadFailed: allText.includes('网页加载失败'),
            paneRevealedOriginalTabA: addr.includes('/inbox'),
            paneAddressAtHandoff: addr,
            multiTabSelectorCount: tabSelect ? tabSelect.options.length : 0,
          };
        })()`);
        if (!res) return null;
        if (!dockFirstSeenAt) dockFirstSeenAt = Date.now();
        if (res.timelineHasHandoffBanner && res.paneRevealedOriginalTabA) {
          return { ...res, syncLagMs: Date.now() - dockFirstSeenAt };
        }
        return null;
      },
      40000,
    );
    assert.ok(handoffSync.syncLagMs <= 1500, `Handoff sync lagged ${handoffSync.syncLagMs}ms`);
    assert.equal(handoffSync.paneRevealedOriginalTabA, true, "BrowserPane must reveal original tab A for human_step");
    assert.ok(handoffSync.multiTabSelectorCount >= 2, "Expected multi-tab switcher with >=2 tabs");
    report.checks.handoffAndRevealTabA = handoffSync;
    report.screenshots.handoffAndBrowserPane = await snap("zero-start-01-browser-and-handoff");

    // c3–c10 操作 A、c11–c12 操作 B。C 加载失败之后回到 B，不能把两段 B 合在一起。
    const receipts = await js(`(() => {
      const cards = [...document.querySelectorAll('.desktop-receipt-card')];
      const sizes = cards.map(card => card.querySelector('.desktop-receipt-meta span')?.textContent);
      const inbox = cards.find(card => card.querySelector('.desktop-receipt-title')?.textContent === 'Modot Builtin Mail - #2');
      inbox?.querySelector('.desktop-receipt-actions button')?.click();
      return {sizes, summary:inbox?.querySelector('.desktop-receipt-notice strong')?.textContent};
    })()`);
    assert.deepEqual(receipts.sizes, [1,8,2,1,1,1,1].map(n => `共 ${n} 步`));
    assert.equal(receipts.summary, '已执行', 'A drag label is not a verified outcome');
    const expanded = await wait(() => js(`(() => {
      const rows = [...document.querySelectorAll('.desktop-receipt-step')];
      if (!rows.length) return null;
      return {steps:rows.map(row=>row.textContent), evidence:rows.filter(row=>row.querySelector('button')).length};
    })()`), 3000);
    assert.equal(expanded.steps.length, 8);
    assert.equal(expanded.evidence, 8);
    assert.match(expanded.steps[4], /填写验收备注.*输入值已核对/);
    assert.match(expanded.steps[5], /点击邮件 2.*已执行/);
    assert.equal(expanded.steps.filter(text=>text.includes('输入值已核对')).length, 1);
    const inspected = new Set();
    for (let index = 0; index < expanded.steps.length; index++) {
      await js(`document.querySelectorAll('.desktop-receipt-step button')[${index}].click()`);
      const action = await wait(() => js(`document.querySelector('.evidence-inspector .evidence-detail-card')?.dataset.actionId`), 8000);
      assert.ok(action && !inspected.has(action), 'Each step should open its own evidence');
      inspected.add(action);
      await js(`document.querySelector('.evidence-inspector > header button').click()`);
      await wait(() => js(`!document.querySelector('.evidence-inspector')`), 3000);
    }
    report.checks.groupedReceipts = {...receipts, evidence:inspected.size};
    await js(`document.querySelector('.desktop-receipt-step').closest('.desktop-receipt-card').querySelector('.desktop-receipt-actions button').click()`);

    // 验证 human_step 期间模拟焦点已清除
    const waitsDuringHandoff = await driver.request(`/api/v2/desktop/waits?conversationId=${encodeURIComponent(cid)}`);
    report.checks.focusClearedDuringHandoff = !waitsDuringHandoff.body?.focus?.active;
    assert.equal(report.checks.focusClearedDuringHandoff, true);

    // 通过内部 Electron CDP 调试口直读原页 A 页面内 25ms 焦点采样日志（实测验证 Spec 3：invoke/set_value/drag 均渲染了 .box 与 .cursor！）
    const cdpTargetsRes = await fetch(`http://127.0.0.1:${driver.cdpPort}/json/list`).then(r => r.json());
    const tabATarget = cdpTargetsRes.find(t => String(t.url || "").includes("/inbox"));
    assert.ok(tabATarget && tabATarget.webSocketDebuggerUrl, "Expected live WebContentsView CDP target for original tab A");
    const { connect } = require("./electron_cdp.cjs");
    const tabACdp = await connect(tabATarget.webSocketDebuggerUrl);
    try {
      const evalRes = await tabACdp.call("Runtime.evaluate", {
        expression: "JSON.stringify(window.__readFocusLog ? window.__readFocusLog() : [])",
        returnByValue: true,
      });
      const focusEntries = JSON.parse(evalRes.result?.value || "[]");
      facts.focusMarkersObserved.hadObservingFrame = focusEntries.some(e => e.stage === "observing" && e.hasFrame && !e.hasBox && !e.hasCursor);
      facts.focusMarkersObserved.hadControlBoxAndCursorOnInvoke = focusEntries.some(e => (e.stage === "preparing" || e.stage === "acted") && e.hasBox && e.hasCursor);
      facts.focusMarkersObserved.hadVerifiedBoxAndCursorOnSetValue = focusEntries.some(e => e.stage === "verified" && e.hasBox && e.hasCursor);
      const dragPositions = new Set(focusEntries.filter(e => e.hasCursor && !e.hasBox && e.cursorPos).map(e => e.cursorPos));
      facts.focusMarkersObserved.hadCursorMovementOnDrag = dragPositions.size >= 2;
      facts.focusMarkersObserved.hadClearedEvent = focusEntries.some(e => !e.hasHost && e.stage === "cleared");
      facts.focusMarkersObserved.sampleCount = focusEntries.length;
    } finally {
      tabACdp.socket.close();
    }

    // 点击「我操作完了，继续」
    assert.equal(facts.turns, facts.handoffTurn, "No model request is allowed while waiting for the user");
    await js(`(() => {
      const dock = document.querySelector('.bg-tasks-dock');
      const btn = Array.from(dock.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('我操作完了，继续'));
      btn.click();
    })()`);

    // 3. 等待最终回复送达并核对动态提取的核对码与焦点清空
    const finalCheck = await wait(
      () =>
        js(`(() => {
          const text = document.body.textContent || '';
          if (!text.includes('alive=true')) return null;
          if (!text.includes('${CODE_1}') || !text.includes('${CODE_2}')) return null;
          const dockWaiting = (document.querySelector('.bg-tasks-dock')?.textContent || '').includes('等待你操作');
          return { bothCodesQuoted: true, dockClearedWait: !dockWaiting };
        })()`),
      25000,
    );
    report.checks.finalReply = finalCheck;
    report.screenshots.finalReply = await snap("zero-start-02-final-summary");

    const waitsAfterEnd = await driver.request(`/api/v2/desktop/waits?conversationId=${encodeURIComponent(cid)}`);
    report.checks.focusClearedAfterRun = !waitsAfterEnd.body?.focus?.active;
    assert.equal(report.checks.focusClearedAfterRun, true);

    // 4. Standards 2：校验 browser-history.jsonl 中代理操作全部记为 actor="agent"
    const historyFile = path.join(out, "data", "browser-history.jsonl");
    assert.ok(fs.existsSync(historyFile), "browser-history.jsonl must exist");
    const historyRows = fs
      .readFileSync(historyFile, "utf8")
      .trim()
      .split(/\r?\n/)
      .filter(Boolean)
      .map(line => JSON.parse(line));
    const humanRows = historyRows.filter(r => r.actor !== "agent");
    report.checks.browserHistoryAttribution = {
      totalRows: historyRows.length,
      allAgent: historyRows.length >= 4 && humanRows.length === 0,
      actors: [...new Set(historyRows.map(r => r.actor))],
    };
    assert.equal(report.checks.browserHistoryAttribution.allAgent, true, "All agent browser opens/navigations must record actor='agent': " + JSON.stringify(historyRows));

    // 5. 全量后端与焦点硬断言
    assert.equal(facts.initialBuiltinStatus, "empty");
    assert.equal(facts.initialTabCount, 0);
    assert.equal(facts.canOpenBuiltinPage, true);
    assert.equal(facts.initialHadCodes, false);
    assert.equal(facts.passwordLeaked, false);
    assert.equal(facts.extractedCode1, CODE_1);
    assert.equal(facts.extractedCode2, CODE_2);
    assert.equal(facts.extractedStatusMarker, STATUS_MARKER);
    assert.equal(facts.mail1WindowShotOk, true);
    assert.equal(facts.setValueVerified, true);
    assert.equal(facts.dragCompleted, true);
    assert.equal(facts.oldPageTextPruned, true);
    assert.equal(facts.twoTabsAliveTogether, true, "Both tab A and tab B must stay alive together");
    assert.equal(facts.deadOpenOk, false);
    assert.equal(facts.deadOpenLoadFailed, true);
    assert.equal(facts.deadNavOk, false);
    assert.equal(facts.deadNavLoadFailed, true);
    assert.equal(facts.resumedByUserButton, true, "First request after handoff must carry user_button for this operation");
    assert.equal(facts.turns, facts.handoffTurn + 2, "One click must resume once for a page observation and a final reply");
    assert.equal(facts.tabAAliveAfterResume, true, "Spec 1: Original tab A must remain alive after resuming from human_step");
    assert.equal(facts.tabACode2StillPresentAfterResume, true, "Spec 1: Original tab A must retain its content after resuming");
    assert.equal(facts.focusMarkersObserved.hadObservingFrame, true, "Window observing must render frame without fake pointer");
    assert.equal(facts.focusMarkersObserved.hadControlBoxAndCursorOnInvoke, true, "Spec 3: Semantic invoke must render .box and .cursor");
    assert.equal(facts.focusMarkersObserved.hadVerifiedBoxAndCursorOnSetValue, true, "Spec 3: Semantic set_value must render verified .box and .cursor");
    assert.equal(facts.focusMarkersObserved.hadCursorMovementOnDrag, true, "Spec 3: Coordinate drag must move .cursor across page");
    assert.equal(facts.focusMarkersObserved.hadClearedEvent, true, "Focus overlay must be cleared on handoff/end");

    report.facts = facts;
    const resultPath = path.join(out, "result.json");
    fs.writeFileSync(resultPath, JSON.stringify(report, null, 2), "utf8");
    console.log("BUILTIN_ZERO_START_E2E_PASS", JSON.stringify({ resultPath, screenshotsDir, facts, checks: report.checks }, null, 2));
  } catch (err) {
    try {
      const diag = await js(`(() => ({
        dockText: document.querySelector('.bg-tasks-dock')?.textContent || null,
        browserPane: !!document.querySelector('.browser-pane'),
        paneAddr: document.querySelector('.browser-pane input[aria-label="网页地址"]')?.value || null,
        timelineText: (document.querySelector('.conversation-timeline')?.textContent || '').slice(-1500),
      }))()`);
      console.error("[ZERO_START_DIAG]", JSON.stringify({ facts, diag }, null, 2));
    } catch {}
    throw err;
  } finally {
    await driver.abort();
    provider.close();
    site.close();
  }
}
