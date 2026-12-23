// 验证发送瞬间清空输入框、气泡入场、模型首字节前正文流实时等待反馈，以及切换模型无遮挡弹窗与 Toast 顶置布局。
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");

if (process.versions.electron && process.type === "browser") {
  const { app, ipcMain } = require("electron");
  app.on("browser-window-created", (_event, win) => {
    win.on("show", () => {
      win.hide();
      process.exitCode = 1;
      console.error("The isolated test window became visible");
    });
  });
  const control = path.join(process.env.HARNESS_TEST_ROOT, "send-reply-fixture.json");
  const register = ipcMain.handle.bind(ipcMain);
  ipcMain.handle = (channel, listener) => register(channel, channel !== "workbench:request" ? listener :
    async (event, request, ...args) => {
      const fault = fs.existsSync(control) ? JSON.parse(fs.readFileSync(control, "utf8")) : null;
      const matches = fault && request.method === "POST" && (fault.target === "create"
        ? request.path === "/api/v2/conversations/threads"
        : request.path.endsWith("/send") && request.body.text === fault.text);
      if (!matches) return listener(event, request, ...args);
      fs.unlinkSync(control);
      if (fault.commit) await listener(event, request, ...args);
      fs.writeFileSync(path.join(process.env.HARNESS_TEST_ROOT, fault.id + ".held"), "");
      while (!fs.existsSync(path.join(process.env.HARNESS_TEST_ROOT, fault.id + ".release"))) {
        await new Promise(resolve => setTimeout(resolve, 20));
      }
      if (fault.commit) throw Error("fixture: lost response after successful send");
      return { status: 409, body: { ok: false, code: "fixture_declined", error: "fixture rejected " + fault.id } };
    });
  require("../desktop/main.js");
} else {
  run().catch(error => {
    console.error(error);
    process.exitCode = 1;
  });
}

async function run() {
  const { Driver, wait } = require("./electron_cdp.cjs");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "modot-send-ux-"));
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");

  let gate = null;
  let finishGate = null;
  let onProviderHit = null;
  const requests = [];
  const provider = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ data: [{ id: "gemini-4-neon" }, { id: "deepseek-flash" }] }));
      return;
    }
    let payload = "";
    for await (const chunk of req) payload += chunk;
    const body = JSON.parse(payload);
    requests.push(body);
    const finishAfterFirstChunk = finishGate;
    if (onProviderHit) {
      const cb = onProviderHit;
      onProviderHit = null;
      cb();
    }
    if (gate) await gate;
    const content = requests.length === 1 ? "这是 README 的核心总结。" : "这是第二轮补充说明。";
    if (body.stream) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(
        "data: " +
          JSON.stringify({
            id: "send-ux-fixture",
            choices: [{ index: 0, delta: { content }, finish_reason: finishAfterFirstChunk ? null : "stop" }],
          }) +
          "\n\n",
      );
      if (finishAfterFirstChunk) {
        await finishAfterFirstChunk;
        res.write("data: " + JSON.stringify({
          id: "send-ux-fixture", choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
        }) + "\n\n");
      }
      res.end("data: [DONE]\n\n");
      return;
    }
    res.setHeader("Content-Type", "application/json");
    res.end(
      JSON.stringify({
        id: "send-ux-fixture",
        choices: [{ index: 0, message: { role: "assistant", content }, finish_reason: "stop" }],
      }),
    );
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
            id: "p-gemini-fixture",
            name: "gemini-4-neon",
            base_url: baseUrl,
            api_key: "local-fixture",
            model: "gemini-4-neon",
            at: "2026-12-11 18:00",
          },
          {
            id: "p-deepseek-fixture",
            name: "deepseek-flash",
            base_url: baseUrl,
            api_key: "local-fixture",
            model: "deepseek-flash",
            at: "2026-12-11 18:00",
          },
        ],
        main: "p-gemini-fixture",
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
      HARNESS_PYTHON: process.env.HARNESS_PYTHON,
      HARNESS_GIT: process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });

  const js = expression => driver.evaluate(expression);
  const submit = () =>
    wait(
      () =>
        js(`(() => {
          const button = document.querySelector("#go");
          if (!button || button.disabled) return false;
          button.click();
          return true;
        })()`),
      10000,
    );
  const inputEquals = text => () => js("document.querySelector('#agent-composer')?.value === " + JSON.stringify(text));
  const includesRecovered = text => () =>
    js("Array.from(document.querySelectorAll('.composer-recovered pre')).some(e => e.textContent === " + JSON.stringify(text) + ")");

  async function recoverWhileEditing({id, target, text, newer, commit}) {
    fs.writeFileSync(path.join(out, "send-reply-fixture.json"), JSON.stringify({id, target, text, commit}));
    await driver.type(text);
    await submit();
    await wait(() => fs.existsSync(path.join(out, id + ".held")), 10000);
    await wait(inputEquals(""), 10000);
    await driver.type(newer);
    await wait(inputEquals(newer), 10000);
    fs.writeFileSync(path.join(out, id + ".release"), "");
    await wait(includesRecovered(text), 10000);
    assert.equal(await inputEquals(newer)(), true, "a newer draft is left in the composer");
    await js("(() => { const row = Array.from(document.querySelectorAll('.composer-recovered pre')).find(e => e.textContent === " +
      JSON.stringify(text) + "); row.closest('details').open = true; row.parentElement.querySelector('button').click(); })()");
    await wait(inputEquals(text), 10000);
    await wait(includesRecovered(newer), 10000);
  }

  function holdProvider({ pauseAfterFirstChunk = false } = {}) {
    let release;
    let arrived;
    let finish;
    gate = new Promise(resolve => {
      release = resolve;
    });
    const hit = new Promise(resolve => {
      arrived = resolve;
    });
    finishGate = pauseAfterFirstChunk ? new Promise(resolve => { finish = resolve; }) : null;
    onProviderHit = arrived;
    return {
      hit,
      release: () => {
        gate = null;
        release();
      },
      finish: () => {
        finishGate = null;
        finish?.();
      },
    };
  }

  async function holdTurnPreparation(eventsPath) {
    const { findPython } = require("../desktop/find-python.cjs");
    const python = findPython();
    assert.ok(python, "Python is required to hold the run's correction lock");
    const heldPath = path.join(out, "preparation.held");
    const command = [
      "import sys",
      "from pathlib import Path",
      "sys.path.insert(0, sys.argv[1])",
      "from loop.filelock import FileLock",
      "with FileLock(sys.argv[2]):",
      "    Path(sys.argv[3]).touch()",
      "    sys.stdin.read()",
    ].join("\n");
    const locker = spawn(
      python.cmd,
      [...python.args, "-I", "-B", "-c", command, path.resolve(__dirname, ".."),
        path.join(path.dirname(eventsPath), "corrections.lock"), heldPath],
      { windowsHide: true, stdio: ["pipe", "ignore", "inherit"] },
    );
    const stopped = once(locker, "exit");
    try {
      await wait(() => fs.existsSync(heldPath), 10000);
    } catch (error) {
      locker.stdin.end();
      await stopped;
      throw error;
    }
    return async () => {
      locker.stdin.end();
      const [code] = await stopped;
      assert.equal(code, 0, "test process must release the correction lock");
    };
  }

  try {
    await driver.start();
    await wait(() => js("!!document.querySelector('.new-conversation-setup')"));

    // 1. 首条消息发送：模型尚未返回任何字节时，输入框立即清空，用户气泡与正文流等待反馈立即可见。
    const firstHold = holdProvider();
    const firstMsg = "能帮我总结一下这个readme的内容吗";
    const firstNewDraft = "建档等待期间新写的草稿";
    await recoverWhileEditing({id:"create",target:"create",text:firstMsg,newer:firstNewDraft});
    await driver.type(firstMsg);
    await submit();

    const firstImmediate = await wait(
      () =>
        js(`(() => {
          const waiting = document.querySelector("[data-agent-waiting]");
          const bubbles = Array.from(document.querySelectorAll("#feed .msg.user .body"), el => el.textContent.trim());
          const composer = document.querySelector("#agent-composer");
          if (!waiting || !waiting.checkVisibility() || !bubbles.includes(${JSON.stringify(firstMsg)})) return null;
          return {
            composerValue: composer ? composer.value : null,
            phase: waiting.dataset.agentWaiting,
            waitingText: waiting.textContent.trim(),
            bubbleCount: bubbles.filter(t => t === ${JSON.stringify(firstMsg)}).length,
          };
        })()`),
      10000,
    );
    assert.equal(firstImmediate.composerValue, "", "composer must clear immediately on send");
    assert.equal(firstImmediate.bubbleCount, 1);
    const waitingEye = await js(`(() => {
      const eye = document.querySelector("[data-agent-waiting] [data-modot-thinking-eye]");
      if (!eye) return null;
      return {
        scanAnim: getComputedStyle(eye.querySelector(".modot-eye-scan")).animationName,
        gazeAnim: getComputedStyle(eye.querySelector(".modot-eye-gaze")).animationName,
      };
    })()`);
    assert.equal(waitingEye?.scanAnim, "modot-eye-scan-spin", "normal mode waiting eye should animate scan ring");
    assert.equal(waitingEye?.gazeAnim, "modot-eye-gaze-sweep", "normal mode waiting eye should animate optical gaze");

    await firstHold.hit;
    // 等到进入会话主时间线并处于模型响应等待中，核对计时器与位置在用户气泡下方。
    const waitingInFeed = await wait(
      () =>
        js(`(() => {
          const waiting = document.querySelector(".conversation-timeline [data-agent-waiting]");
          const userBubbles = Array.from(document.querySelectorAll(".conversation-timeline .msg.user .body"));
          if (!waiting || !waiting.checkVisibility() || userBubbles.length !== 1) return null;
          const elapsed = waiting.querySelector(".agent-waiting-elapsed")?.textContent?.trim() || "";
          if (!elapsed) return null;
          const uRect = userBubbles[0].getBoundingClientRect();
          const wRect = waiting.getBoundingClientRect();
          return {
            phase: waiting.dataset.agentWaiting,
            text: waiting.textContent.trim(),
            elapsed,
            belowUser: wRect.top >= uRect.bottom - 2,
          };
        })()`),
      10000,
    );
    assert.equal(waitingInFeed.belowUser, true, "waiting presence must render directly below user bubble");
    assert.ok(
      waitingInFeed.text.includes("等待") || waitingInFeed.text.includes("已受理"),
      "unexpected waiting copy: " + waitingInFeed.text,
    );
    console.log("PASS first message clears composer immediately and shows live in-feed waiting indicator", JSON.stringify(waitingInFeed));

    firstHold.release();
    await wait(() => js("document.body.innerText.includes('这是 README 的核心总结。')"), 15000);
    await wait(() => js("!document.querySelector('[data-agent-waiting]')"), 10000);
    await wait(includesRecovered(firstNewDraft), 10000);
    console.log("PASS waiting indicator cleanly yields once real assistant reply arrives");
    console.log("PASS rejected conversation creation preserves both texts and carries the unsent draft into the retried chat");

    // 2. 已有会话追问：验证发消息瞬间清空输入框、气泡入场无重复，并在首字节前显示等待反馈。
    const secondHold = holdProvider({ pauseAfterFirstChunk: true });
    const secondMsg = "再帮我列一下关键模块";
    const secondNewDraft = "追问等待期间新写的草稿";
    await recoverWhileEditing({id:"reply",target:"send",text:secondMsg,newer:secondNewDraft});
    const threadId = await js("document.querySelector('[data-conversation-id] > [aria-current=page]')?.parentElement?.dataset.conversationId");
    assert.ok(threadId, "expected active thread id");
    const eventsPath = path.join(out, "data", "runs", threadId, "events.jsonl");
    const readEvents = () => fs.readFileSync(eventsPath, "utf8").trim().split(/\r?\n/).map(line => JSON.parse(line));
    const lastSequence = Math.max(...readEvents().map(row => row.seq || 0));
    const beforeSecond = requests.length;
    const releasePreparation = await holdTurnPreparation(eventsPath);
    try {
      await driver.type(secondMsg);
      await submit();
      const secondImmediate = await wait(
        () => js(`(() => {
          const waiting = document.querySelector(".conversation-timeline [data-agent-waiting]");
          const composer = document.querySelector("#agent-composer");
          const bubbles = Array.from(document.querySelectorAll(".conversation-timeline .msg.user .body"), el => el.textContent.trim());
          if (!waiting || !waiting.checkVisibility() || !bubbles.includes(${JSON.stringify(secondMsg)})) return null;
          return { composerValue: composer?.value, count: bubbles.filter(t => t === ${JSON.stringify(secondMsg)}).length };
        })()`),
        10000,
      );
      assert.equal(secondImmediate.composerValue, "");
      assert.equal(secondImmediate.count, 1);

      // The actual run reaches its "running" event, then blocks on corrections before the HTTP call.
      await wait(() => readEvents().some(row => row.seq > lastSequence && row.act === "role_phase" && row.state === "running"), 5000);
      const preparing = await wait(() => js(`(() => {
        const waiting = document.querySelector(".conversation-timeline [data-agent-waiting]");
        if (!document.querySelector("#stop") || !waiting?.checkVisibility()) return null;
        const seconds = Number.parseInt(waiting.querySelector(".agent-waiting-elapsed")?.textContent || "", 10);
        if (!(seconds >= 2)) return null;
        return waiting.querySelector(".agent-waiting-label").textContent.trim();
      })()`), 5000);
      assert.equal(requests.length, beforeSecond, "no HTTP request should arrive while preparation is held");
      assert.doesNotMatch(preparing, /已发送/);
      assert.match(preparing, /准备|受理|启动/);
      console.log("PASS active preparation never claims an HTTP request was sent", preparing);
    } finally {
      await releasePreparation();
    }

    await secondHold.hit;
    const sentModel = requests[beforeSecond].model;
    assert.equal(sentModel, "gemini-4-neon");
    const waitingLabel = () => js("document.querySelector('.conversation-timeline [data-agent-waiting=\"waiting_model\"] .agent-waiting-label')?.textContent.trim()");
    const originalLabel = await wait(async () => {
      const label = await waitingLabel();
      return label?.includes(sentModel) && label.includes("等待") ? label : null;
    }, 10000);
    await js("document.querySelector('#mset').click()");
    await wait(() => js(`!!document.querySelector('[data-profile-id="p-deepseek-fixture"]')`), 10000);
    await js(`document.querySelector('[data-profile-id="p-deepseek-fixture"]').click()`);
    await wait(() => js("document.querySelector('#mset')?.textContent.includes('deepseek-flash')"), 10000);
    await wait(async () => (await driver.request("/api/models")).body.main === "p-deepseek-fixture", 10000);
    await new Promise(resolve => setTimeout(resolve, 250));
    assert.equal(await waitingLabel(), originalLabel, "changing the default must not relabel the in-flight request");
    assert.equal(requests.length, beforeSecond + 1);
    assert.equal(await js("document.querySelectorAll('.ui-toast').length"), 0,
      "switching model must not emit a toast blocking the composer");
    console.log("PASS waiting label retains the model of the real in-flight HTTP request", JSON.stringify({ sentModel, originalLabel }));
    secondHold.release();
    try {
      await wait(() => js("document.body.innerText.includes('这是第二轮补充说明。')"), 15000);
      await wait(() => js("!document.querySelector('[data-agent-waiting]') && !!document.querySelector('#stop')"), 10000);
      console.log("PASS follow-up first streamed text clears the waiting label before the request ends");
    } finally {
      secondHold.finish();
    }
    await wait(() => js("!document.querySelector('#stop')"), 15000);
    console.log("PASS rejected existing send preserves both texts for an exact retry");

    const unconfirmed = "发送已处理但回执传输中断";
    const inFlightDraft = "回执等待期间新写的草稿";
    const beforeUnconfirmed = requests.length;
    await recoverWhileEditing({id:"lost-reply",target:"send",text:unconfirmed,newer:inFlightDraft,commit:true});
    await wait(() => requests.length === beforeUnconfirmed + 1, 10000);
    assert.equal(requests[beforeUnconfirmed].model, "deepseek-flash", "the next real turn should use the newly selected default");
    await submit();
    await wait(inputEquals(""), 10000);
    await wait(includesRecovered(inFlightDraft), 10000);
    await wait(() => js("!document.querySelector('[data-pending-message]')"), 10000);
    await wait(() => js("!!Array.from(document.querySelectorAll('#feed .msg.user .body')).find(e=>e.textContent.trim()===" +
      JSON.stringify(unconfirmed) + ")"), 10000);
    assert.equal(requests.length, beforeUnconfirmed + 1, "retry must verify the original send instead of sending again");
    assert.equal(await js("Array.from(document.querySelectorAll('#feed .msg.user .body')).filter(e=>e.textContent.trim()===" +
      JSON.stringify(unconfirmed) + ").length"), 1);
    console.log("PASS a lost reply can be retried verbatim without double dispatch and keeps the next draft");

    // 2b. 验证带附件发送时正文与附件在同一帧同步离开输入栏并共同出现在暂态气泡里；失败时双双无损恢复。
    const atomicMsg = "带图附件同步发出验证";
    const pngBase64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGP8lKbJgA0wYRUdtBIAMaYBkYAubuEAAAAASUVORK5CYII=";
    assert.equal(await js(`(() => {
      const composer = document.querySelector("#agent-composer");
      const bytes = Uint8Array.from(atob(${JSON.stringify(pngBase64)}), c => c.charCodeAt(0));
      const file = new File([bytes], "atomic-shot.png", {type: "image/png"});
      const data = new DataTransfer();
      data.items.add(file);
      return !composer.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: data}));
    })()`), true);
    await wait(() => js("!!document.querySelector('.legacy-composer .message-attachment[data-kind=\"image\"]:not([data-pending=\"true\"]) img')"), 10000);
    fs.writeFileSync(path.join(out, "send-reply-fixture.json"), JSON.stringify({id: "atomic-attach", target: "send", text: atomicMsg, commit: false}));
    await driver.type(atomicMsg);
    await submit();
    await wait(() => fs.existsSync(path.join(out, "atomic-attach.held")), 10000);
    const inFlightAtomic = await wait(() => js(`(() => {
      const composer = document.querySelector("#agent-composer");
      const composerChips = document.querySelectorAll(".legacy-composer .message-attachment").length;
      const pending = document.querySelector("[data-pending-message]");
      const pendingImg = pending?.querySelector('.message-attachment[data-kind="image"] img');
      if (!pending || !pendingImg) return null;
      return {
        composerValue: composer?.value,
        composerChips,
        pendingText: pending.textContent.trim(),
        pendingImgLoaded: pendingImg.complete && pendingImg.naturalWidth === 8,
      };
    })()`), 10000);
    assert.equal(inFlightAtomic.composerValue, "", "text must leave composer immediately");
    assert.equal(inFlightAtomic.composerChips, 0, "attachment chip must leave composer in the same frame as text");
    assert.ok(inFlightAtomic.pendingText.includes(atomicMsg), "pending bubble must include message text");
    assert.equal(inFlightAtomic.pendingImgLoaded, true, "pending bubble must render image preview immediately");
    fs.writeFileSync(path.join(out, "atomic-attach.release"), "");
    await wait(() => js("document.querySelector('#agent-composer')?.value === " + JSON.stringify(atomicMsg) +
      " && document.querySelectorAll('.legacy-composer .message-attachment[data-kind=\"image\"]').length === 1"), 10000);
    await js("document.querySelector('.legacy-composer .message-attachment[data-kind=\"image\"] .attachment-remove').click()");
    await wait(() => js("document.querySelectorAll('.legacy-composer .message-attachment').length === 0"), 10000);
    await driver.type("");
    console.log("PASS text and image attachment leave composer atomically and restore together on failed send", JSON.stringify(inFlightAtomic));

    // 3. 复制正文触发全局提示，验证 Toast 堆栈位于顶栏右上方。
    await js("document.querySelector('.conversation-message-side button[aria-label=\"复制 Markdown\"], .conversation-message-side button')?.click()");
    const toastGeometry = await wait(
      () =>
        js(`(() => {
          const stack = document.querySelector(".ui-toast-stack");
          const composer = document.querySelector(".legacy-composer");
          if (!stack || !composer) return null;
          const sRect = stack.getBoundingClientRect();
          const cRect = composer.getBoundingClientRect();
          if (!sRect.height) return null;
          return {
            top: Math.round(sRect.top),
            bottom: Math.round(sRect.bottom),
            composerTop: Math.round(cRect.top),
          };
        })()`),
      10000,
    );
    assert.ok(toastGeometry && toastGeometry.top < 140 && toastGeometry.bottom < toastGeometry.composerTop - 40,
      "toast stack must sit near top below header, clear of composer: " + JSON.stringify(toastGeometry));
    console.log("PASS model switch emits zero blocking toast and toast stack is relocated to top-right", JSON.stringify(toastGeometry));

    // 4. 验证「本轮角色进度」弹窗已简化：默认隐藏重复思考与内部 use_tool_group 项，点击关键步骤自动关闭并定位。
    const existingRows = readEvents();
    let seq = Math.max(...existingRows.map(row => row.seq || 0));
    const lastRun = [...existingRows].reverse().find(row => row.run_id)?.run_id || "run-progress-fixture";
    const synthetic = [
      { seq: ++seq, act: "think", role: "executor", run_id: lastRun, turn: 99, text: "先思考第一步", t: "18:01:00" },
      { seq: ++seq, act: "action", action_id: "act-tool-group", role: "executor", run_id: lastRun, tool: "use_tool_group", state: "completed", args: { group: "files" }, t: "18:01:01" },
      { seq: ++seq, act: "action", action_id: "act-read-readme", role: "executor", run_id: lastRun, tool: "read_file", state: "completed", args: { path: "README.md" }, t: "18:01:02" },
    ];
    fs.appendFileSync(eventsPath, synthetic.map(row => JSON.stringify(row)).join("\n") + "\n");
    await wait(() => js("!!document.querySelector('.history-rail-marks [aria-label=\"本轮角色进度\"]')"), 10000);
    await js("document.querySelector('.history-rail-marks [aria-label=\"本轮角色进度\"]').click()");
    const progressState = await wait(
      () =>
        js(`(() => {
          const dialog = document.querySelector('dialog[open][aria-label="本轮角色进度"]');
          const nav = dialog?.querySelector('.turn-progress-nav');
          const toggle = nav?.querySelector('.turn-progress-filter-toggle');
          const steps = Array.from(nav?.querySelectorAll('.turn-progress-step') || [], el => el.textContent.trim());
          const hasStageRoles = !!dialog?.querySelector('.stage-progress .stage-roles');
          if (!dialog || !nav || !steps.length || !toggle || !hasStageRoles) return null;
          return { steps, toggleText: toggle.textContent.trim(), hasStageRoles };
        })()`),
      10000,
    );
    assert.equal(progressState.hasStageRoles, true);
    assert.ok(!progressState.steps.some(text => text.includes("use_tool_group")), "internal use_tool_group should be folded by default: " + JSON.stringify(progressState));
    assert.ok(!progressState.steps.some(text => text.includes("梳理当前步骤")), "thoughtOnly placeholder should be folded by default: " + JSON.stringify(progressState));
    await js("document.querySelector('dialog[open][aria-label=\"本轮角色进度\"] .turn-progress-filter-toggle').click()");
    await wait(() => js("Array.from(document.querySelectorAll('dialog[open][aria-label=\"本轮角色进度\"] .turn-progress-step')).some(el => el.textContent.includes('use_tool_group'))"), 10000);
    await js("document.querySelector('dialog[open][aria-label=\"本轮角色进度\"] .turn-progress-step').click()");
    await wait(() => js("!document.querySelector('dialog[open][aria-label=\"本轮角色进度\"]')"), 10000);
    console.log("PASS turn progress dialog simplifies noisy steps, supports reveal toggle, and closes on jump", JSON.stringify(progressState));

    // 5. 验证设置 -> 模型页支持为「图谱副核心模型」独立指定档案并展示徽标，切回空值后恢复跟随主核心。
    await js("document.querySelector('#mset').click()");
    await wait(() => js("!!document.querySelector('.composer-model-settings')"), 10000);
    await js("document.querySelector('.composer-model-settings').click()");
    await wait(() => js("!!document.querySelector('select[aria-label=\"图谱副核心模型\"]')"), 10000);
    await js(`(() => {
      const sel = document.querySelector('select[aria-label="图谱副核心模型"]');
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, 'p-gemini-fixture');
      sel.dispatchEvent(new Event('change', { bubbles: true }));
    })()`);
    await wait(async () => (await driver.request("/api/models")).body.atlas === "p-gemini-fixture", 10000);
    const hasAtlasBadge = await wait(() => js("Array.from(document.querySelectorAll('.saved-model .ui-badge')).some(el => el.textContent.trim() === '图谱副核心')"), 10000);
    assert.equal(hasAtlasBadge, true);
    await js(`(() => {
      const sel = document.querySelector('select[aria-label="图谱副核心模型"]');
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, '');
      sel.dispatchEvent(new Event('change', { bubbles: true }));
    })()`);
    await wait(async () => (await driver.request("/api/models")).body.atlas === "", 10000);
    console.log("PASS Settings exposes dedicated Atlas Sidecar model selector with badge and fallback");
  } finally {
    gate = null;
    await driver.close().catch(() => driver.abort());
    provider.closeAllConnections();
    await new Promise(resolve => provider.close(resolve));
    console.log(out);
  }
}
