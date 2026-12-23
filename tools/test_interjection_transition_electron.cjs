// 验证运行中（思考/工具阶段）发送插话（立即打断重审）：
// 1. 暂态气泡始终位于光学眼上方，绝不在 /send 返回 queued 后瞬移到底部或弹出重复 QueuedFollowups；
// 2. 光学眼舞台跨「旧轮暂停 -> 新轮启动」全程不断档、不误溶出，并显示「已收到插话」过渡文案；
// 3. 新轮正式答复到达后平滑交接，历史事件完整落盘。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");
const { Driver, wait } = require("./electron_cdp.cjs");

if (process.versions.electron && process.type === "browser") {
  require("./test_project_chat_interactions_electron.cjs");
} else {
  run().catch(error => {
    console.error(error);
    process.exitCode = 1;
  });
}

async function run() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "interjection-transition-"));
  const guard = path.join(out, "offscreen.json");
  let releaseNewRun = null;
  const newRunGate = new Promise(resolve => { releaseNewRun = resolve; });
  let onNewRunHit = null;
  const newRunHit = new Promise(resolve => { onNewRunHit = resolve; });
  const calls = [];

  const provider = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      res.setHeader("Content-Type", "application/json");
      return res.end(JSON.stringify({ data: [{ id: "deepseek-flash" }] }));
    }
    const chunks = [];
    for await (const part of req) chunks.push(part);
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    const interrupted = JSON.stringify(body.messages).includes("改查平均值");
    calls.push(interrupted);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    if (!interrupted) {
      // 首轮只流式输出思考链并保持连接打开，确保处于活跃光学眼思考舞台而非正式正文态
      res.write(
        "data: " +
          JSON.stringify({
            id: "interj-1",
            choices: [{ index: 0, delta: { reasoning_content: "正在检查历史数据分布与耗时记录，准备进一步排查细节。" }, finish_reason: null }],
          }) +
          "\n\n",
      );
      return;
    }
    onNewRunHit?.();
    // 故意延迟 450ms 再吐正文，方便逐帧验证「已收到插话」光学眼衔接态
    await newRunGate;
    res.write(
      "data: " +
        JSON.stringify({
          id: "interj-2",
          choices: [{ index: 0, delta: { content: "已经按平均值重新核对。" }, finish_reason: "stop" }],
        }) +
        "\n\n",
    );
    res.end("data: [DONE]\n\n");
  });
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");

  const driver = new Driver({
    exe: process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron"),
    out,
    entry: __filename,
    env: {
      MODOT_GUARD_LOG: guard,
      MODOT_SCOPE_REPO: path.resolve(__dirname, ".."),
      HARNESS_DATA: path.join(out, "data"),
      HARNESS_INDEX_DIR: path.join(out, "index"),
      HARNESS_SANDBOX_LIFECYCLE_ROOT: path.join(out, "lifecycle"),
      MODOT_ATLAS_SHARED_CACHE: path.join(out, "atlas"),
      HARNESS_PYTHON: process.env.HARNESS_PYTHON,
      HARNESS_GIT: process.env.HARNESS_GIT,
      HARNESS_BASE_URL: "http://127.0.0.1:" + provider.address().port + "/v1",
      HARNESS_MODEL: "deepseek-flash",
      HARNESS_API_KEY: "local-fixture",
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });

  const js = expression => driver.evaluate(expression);
  const send = async text => {
    await driver.type(text);
    await wait(() => js("!!document.querySelector('#go:enabled')"), 10000);
    await js("document.querySelector('#go').click()");
  };

  try {
    await driver.start();
    await wait(() => js("!!document.querySelector('.new-conversation-setup')"), 15000);
    await send("帮我核对历史数据");

    // 等待首轮进入光学眼实时思考舞台且出现发送模式选择器
    await wait(
      () =>
        js(`(() => {
          const stage = document.querySelector("[data-modot-run-stage]");
          const eye = stage?.querySelector("[data-modot-thinking-eye]");
          const mode = document.querySelector("[data-composer-send-mode]");
          return !!(stage && eye && mode && stage.textContent.includes("正在思考"));
        })()`),
      20000,
    );

    // 切换到「立即打断重审」
    await js(`(() => {
      const e = document.querySelector('[data-composer-send-mode]');
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(e, 'interrupt_now');
      e.dispatchEvent(new Event('change', { bubbles: true }));
    })()`);

    // 启动高频逐帧观测器，监测插话全程是否出现气泡下跳、重复 QueuedFollowups 或光学眼溶出断档
    await js(`(() => {
      window.__interjAudit = {
        frames: 0,
        sawInterjectionStart: false,
        sawIngestBubble: false,
        sawPending: false,
        sawInterjectionAckCopy: false,
        phasesObserved: [],
        duplicateFollowupFrames: 0,
        pendingBelowStageFrames: 0,
        stageExitingBeforeReplyFrames: 0,
        stageMissingBeforeReplyFrames: 0,
        pausedStatusFlashFrames: 0,
        resumeButtonFlashFrames: 0,
        modeSelectMissingBeforeReplyFrames: 0,
        eyeLeftBaseline: null,
        eyeMaxHorizontalDriftPx: 0,
        trace: [],
        lastSig: '',
        done: false,
      };
      const tick = () => {
        const a = window.__interjAudit;
        if (a.done) return;
        a.frames++;
        const feedText = document.querySelector('#feed')?.innerText || '';
        const hasReplyStarted = feedText.includes('已经') || !!document.querySelector('[data-tail-reply="true"] .msg.agent');
        const ingestBubble = document.querySelector('[data-interjection-ingest="true"]');
        const pending = document.querySelector('[data-pending-message]');
        const followups = document.querySelectorAll('[data-followup-receipt]');
        const stage = document.querySelector('[data-modot-run-stage]');
        const eyeEl = stage?.querySelector('.modot-anchor-eye');
        const exiting = document.querySelector('[data-modot-run-stage-exiting]');
        const phase = stage?.getAttribute('data-interjection-phase') || null;
        if (eyeEl && stage && !phase && !stage.hasAttribute('data-interjection-glide')) {
          const left = eyeEl.getBoundingClientRect().left;
          if (a.eyeLeftBaseline === null) a.eyeLeftBaseline = left;
          else a.eyeMaxHorizontalDriftPx = Math.max(a.eyeMaxHorizontalDriftPx, Math.abs(left - a.eyeLeftBaseline));
        }
        const runStatusText = document.querySelector('.composer-run-status')?.textContent?.trim() || '';
        const resumeBtn = document.querySelector('.composer-resume-run');
        const modeSelect = document.querySelector('[data-composer-send-mode]');
        const sig = JSON.stringify({
          ph: phase,
          ing: !!ingestBubble,
          p: !!pending,
          f: followups.length,
          s: stage ? (stage.textContent || '').trim().slice(0, 26) : null,
          ex: exiting ? (exiting.textContent || '').trim().slice(0, 24) : null,
          st: runStatusText.slice(0, 18),
          u: document.querySelectorAll('#feed .msg.user').length,
          r: hasReplyStarted,
        });
        if (sig !== a.lastSig) {
          a.lastSig = sig;
          a.trace.push({ frame: a.frames, sig });
        }
        if (phase && a.phasesObserved.at(-1) !== phase) a.phasesObserved.push(phase);
        if (ingestBubble) {
          a.sawIngestBubble = true;
          a.sawInterjectionStart = true;
        }
        if (pending) {
          a.sawPending = true;
          a.sawInterjectionStart = true;
        }
        if (phase) a.sawInterjectionStart = true;
        if (stage && (stage.textContent.includes('已收到插话') || stage.textContent.includes('正在消化插话'))) {
          a.sawInterjectionAckCopy = true;
        }
        if (a.sawInterjectionStart && !hasReplyStarted) {
          if (followups.length > 0) a.duplicateFollowupFrames++;
          if (pending && stage) {
            const pr = pending.getBoundingClientRect();
            const sr = stage.getBoundingClientRect();
            if (pr.top > sr.top + 4) a.pendingBelowStageFrames++;
          }
          if (exiting) a.stageExitingBeforeReplyFrames++;
          if (!stage) a.stageMissingBeforeReplyFrames++;
          if (runStatusText.includes('暂停') || runStatusText.includes('中断')) a.pausedStatusFlashFrames++;
          if (resumeBtn) a.resumeButtonFlashFrames++;
          if (!modeSelect) a.modeSelectMissingBeforeReplyFrames++;
        }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    })()`);

    await send("改查平均值");
    await newRunHit;
    // 留出完整 1.75s 窗口，逐帧验收放慢后的「吞入(460ms) → 消化(620ms) → 排出(540ms) → 续跑」完整三拍编排
    await new Promise(resolve => setTimeout(resolve, 1750));
    releaseNewRun();

    await wait(
      () => js("document.querySelector('#feed')?.innerText.includes('已经按平均值重新核对。') && !document.querySelector('#stop')"),
      25000,
    );

    const audit = await js(`(() => {
      window.__interjAudit.done = true;
      return {
        ...window.__interjAudit,
        pendingLeft: document.querySelectorAll('[data-pending-message]').length,
        followupLeft: document.querySelectorAll('[data-followup-receipt]').length,
        userTexts: Array.from(document.querySelectorAll('#feed .msg.user .body'), el => el.textContent.trim()),
      };
    })()`);

    assert.equal(audit.sawIngestBubble, true, "must observe ingesting bubble diving into optical eye: " + JSON.stringify(audit));
    assert.deepEqual(audit.phasesObserved, ["ingesting", "digesting", "expelling"], "must play ingest -> digest -> expel choreography in order: " + JSON.stringify(audit));
    assert.equal(audit.sawInterjectionAckCopy, true, "must observe interjection digest/ack copy in optical eye stage");
    assert.equal(audit.duplicateFollowupFrames, 0, "QueuedFollowups must never duplicate/teleport pending interjection: " + JSON.stringify(audit));
    assert.equal(audit.pendingBelowStageFrames, 0, "pending interjection bubble must stay strictly above optical eye stage: " + JSON.stringify(audit));
    assert.equal(audit.stageExitingBeforeReplyFrames, 0, "optical eye stage must not dissolve out during pause->new-run handoff: " + JSON.stringify(audit));
    assert.equal(audit.stageMissingBeforeReplyFrames, 0, "optical eye stage must stay mounted uninterrupted until reply: " + JSON.stringify(audit));
    assert.equal(audit.pausedStatusFlashFrames, 0, "composer footer must never flash paused/interrupted during interjection handoff: " + JSON.stringify(audit));
    assert.equal(audit.resumeButtonFlashFrames, 0, "composer footer must never flash resume button during interjection handoff: " + JSON.stringify(audit));
    assert.equal(audit.modeSelectMissingBeforeReplyFrames, 0, "send-mode selector must remain stable during interjection handoff: " + JSON.stringify(audit));
    assert.ok(audit.eyeMaxHorizontalDriftPx <= 1, "optical eye must never jitter horizontally across states: " + JSON.stringify(audit));
    assert.equal(audit.pendingLeft, 0, "pending bubble must clear cleanly once published");
    assert.equal(audit.followupLeft, 0, "followup receipt must clear cleanly once published");
    assert.deepEqual(audit.userTexts, ["帮我核对历史数据", "改查平均值"]);
    assert.deepEqual(calls, [false, true]);
    console.log("PASS smooth interjection transition (zero teleport, zero duplicate followup, zero eye dropout)", JSON.stringify(audit));
  } finally {
    await driver.abort();
    provider.closeAllConnections();
    provider.close();
  }
  const report = JSON.parse(fs.readFileSync(guard, "utf8"));
  assert.ok(report.windows.length && report.windows.every(w => w.offscreen && !w.visible));
  assert.equal(report.visibleEvents + report.displayAttempts.length + report.dialogs.length, 0);
}
