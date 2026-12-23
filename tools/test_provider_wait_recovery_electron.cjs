// Real Electron E2E test for Modot L0 provider wait/recovery across Normal and Minimal UI modes.
// Uses an isolated HARNESS_DATA directory, a real local streaming HTTP server, and shortened test clocks.
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");
const { Driver, wait } = require("./electron_cdp.cjs");

async function test() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "provider-wait-e2e-"));
  const profile = path.join(out, "profile");
  const data = path.join(profile, "data");
  const models = path.join(data, "models.json");
  fs.mkdirSync(data, { recursive: true });

  const requests = [];
  const activeTimers = new Set();
  const schedule = (fn, ms) => {
    const id = setTimeout(() => {
      activeTimers.delete(id);
      fn();
    }, ms);
    activeTimers.add(id);
    return id;
  };
  const repeat = (fn, ms) => {
    const id = setInterval(fn, ms);
    activeTimers.add(id);
    return id;
  };

  const threadByIndex = (idx = 0) => {
    const reg = JSON.parse(fs.readFileSync(path.join(data, "runs/workbench/registry.json"), "utf8"));
    const rows = Object.values(reg.threads).sort((a, b) => (a.created || 0) - (b.created || 0));
    return rows[idx];
  };
  const activeThread = () => {
    const reg = JSON.parse(fs.readFileSync(path.join(data, "runs/workbench/registry.json"), "utf8"));
    const rows = Object.values(reg.threads).sort((a, b) => (a.created || 0) - (b.created || 0));
    return rows.at(-1);
  };

  let phase = "normal_warmup";
  const server = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      return res.end(JSON.stringify({ data: [{ id: "primary-model" }, { id: "backup-model" }] }));
    }
    let raw = "";
    req.setEncoding("utf8");
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    const reqIndex = requests.length;
    requests.push({ index: reqIndex, model: body.model, phase, messages: body.messages });
    assert.ok(body.stream, "normal L0 should stream");

    const send = (delta, finish_reason = null) => {
      if (res.writableEnded || res.destroyed) return;
      res.write("data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + "\n\n");
    };
    const keepAliveUntilClosed = () => {
      const iv = repeat(() => {
        if (res.writableEnded || res.destroyed) {
          clearInterval(iv);
          activeTimers.delete(iv);
          return;
        }
        try { res.write(": keep-alive\n\n"); } catch {}
      }, 200);
      res.on("close", () => {
        clearInterval(iv);
        activeTimers.delete(iv);
      });
    };

    if (phase === "wait_for_stop" || phase === "wait_for_interrupt") {
      // Accept the complete POST and leave it pending without headers.
      return;
    }
    if (phase === "answer_interrupt") {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      send({ content: "[[task:resume:1]]\n已收到新的要求。" }, "stop");
      res.end("data: [DONE]\n\n");
      return;
    }
    if (phase === "resume_after_stop") {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      send({ content: "已通过统一按钮继续原任务并完成。" }, "stop");
      res.end("data: [DONE]\n\n");
      return;
    }

    if (phase === "normal_warmup") {
      phase = "normal_write_alpha";
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      send({ content: "会话已就绪。" });
      send({}, "stop");
      res.end("data: [DONE]\n\n");
      return;
    }

    if (phase === "normal_write_alpha") {
      // Turn 1: slow TTFB (2.4s) so UI clearly shows 等待首段响应 + primary-model + timer, then write alpha.txt
      phase = "normal_stall_beta";
      schedule(() => {
        if (res.writableEnded || res.destroyed) return;
        const t = threadByIndex(0);
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        const args = {
          resource_id: t.workResource.id,
          relative_path: "alpha.txt",
          create: true,
          text: "ALPHA-E2E-1",
        };
        send({
          content: "[[task:new]]\n先写入 alpha.txt。",
          tool_calls: [{
            index: 0, id: "call_alpha_e2e", type: "function",
            function: { name: "write_project_file", arguments: JSON.stringify(args) },
          }],
        });
        send({}, "tool_calls");
        res.end("data: [DONE]\n\n");
      }, 2400);
      return;
    }

    if (phase === "normal_stall_beta") {
      // Turn 2 (all retry attempts): emit partial write_project_file for beta.txt + keep-alives until exhaustion -> paused
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      send({
        content: "准备写入 beta.txt。",
        tool_calls: [{
          index: 0, id: "call_beta_partial_" + reqIndex, type: "function",
          function: { name: "write_project_file", arguments: '{"relative_path":"beta.txt"' },
        }],
      });
      keepAliveUntilClosed();
      return;
    }

    if (phase === "resume_write_beta") {
      phase = "resume_done";
      const t = threadByIndex(0);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      const args = {
        resource_id: t.workResource.id,
        relative_path: "beta.txt",
        create: true,
        text: "BETA-E2E-2",
      };
      send({
        content: "[[task:resume:1]]\n继续写入 beta.txt。",
        tool_calls: [{
          index: 0, id: "call_beta_ok", type: "function",
          function: { name: "write_project_file", arguments: JSON.stringify(args) },
        }],
      });
      send({}, "tool_calls");
      res.end("data: [DONE]\n\n");
      return;
    }

    if (phase === "resume_done") {
      phase = "minimal_slow_then_stall";
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      send({ content: "已完成 beta.txt，未重复写入 alpha.txt。" });
      send({}, "stop");
      res.end("data: [DONE]\n\n");
      return;
    }

    if (phase === "minimal_slow_then_stall") {
      // Minimal mode Attempt 1: slow TTFB (2.4s), then partial tool + keep-alive stall -> triggers retry
      phase = "minimal_recover";
      schedule(() => {
        if (res.writableEnded || res.destroyed) return;
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        send({
          content: "极简模式尝试中",
          tool_calls: [{
            index: 0, id: "call_min_partial", type: "function",
            function: { name: "write_project_file", arguments: '{"relative_path":"never.txt"' },
          }],
        });
        keepAliveUntilClosed();
      }, 2400);
      return;
    }

    if (phase === "minimal_recover") {
      // Minimal mode Attempt 2: hold 1.6s so UI catches retry status in minimal mode, then complete cleanly
      phase = "done";
      schedule(() => {
        if (res.writableEnded || res.destroyed) return;
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        send({ content: "极简模式重连后恢复完成。" });
        send({}, "stop");
        res.end("data: [DONE]\n\n");
      }, 1600);
      return;
    }

    res.writeHead(200, { "Content-Type": "text/event-stream" });
    send({ content: "OK" });
    send({}, "stop");
    res.end("data: [DONE]\n\n");
  });

  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const baseUrl = "http://127.0.0.1:" + server.address().port + "/v1";
  const writeModels = (mainId) => {
    fs.writeFileSync(models, JSON.stringify({
      version: 1,
      main: mainId,
      profiles: [
        { id: "primary", name: "Primary", base_url: baseUrl, api_key: crypto.randomUUID(), model: "primary-model" },
        { id: "backup", name: "Backup", base_url: baseUrl, api_key: crypto.randomUUID(), model: "backup-model" },
      ],
    }));
  };
  writeModels("primary");

  let driver;
  const boot = async () => {
    driver = new Driver({
      exe: process.env.HARNESS_ELECTRON,
      entry: path.resolve(__dirname, "../desktop/main.js"),
      out,
      profile,
      env: {
        HARNESS_PYTHON: process.env.HARNESS_PYTHON,
        HARNESS_GIT: process.env.HARNESS_GIT,
        HARNESS_DATA: data,
        HARNESS_MODELS: models,
        HARNESS_UI: "v2",
        HARNESS_STREAM_IDLE_TIMEOUT: "2",
        HARNESS_FIRST_CHUNK_TIMEOUT: "5",
        HARNESS_RECOVERY_SECONDS: "4",
        HARNESS_SANDBOX_LIFECYCLE_ROOT: path.join(out, "lifecycle"),
        MODOT_ATLAS_SHARED_CACHE: path.join(out, "atlas"),
        HARNESS_INDEX_DIR: path.join(out, "index"),
      },
    });
    await driver.start();
    assert.equal(path.relative(data, (await driver.request("/api/health?full=1")).body.paths.data), "");
  };

  const runStatusText = () => driver.evaluate("document.querySelector('.composer-run-status')?.innerText || ''");
  const waitingText = () => driver.evaluate("document.querySelector('.agent-waiting')?.innerText || ''");
  const feedText = () => driver.evaluate("document.querySelector('#feed')?.innerText || ''");
  const send = async (text) => {
    await driver.type(text);
    await wait(() => driver.evaluate("!!document.querySelector('#go:enabled')"), 10000);
    await driver.evaluate("document.querySelector('#go').click()");
  };

  try {
    // =========================================================================
    // PART 1: Normal Mode — slow TTFB, write alpha, partial beta stall -> pause,
    //         restart does NOT auto-run paused task, switch model & resume -> beta once
    // =========================================================================
    await boot();
    assert.equal(await driver.evaluate("document.documentElement.dataset.interfaceMode"), "normal");

    // Create thread via a fast warm-up turn, then grant full write permissions before the write run.
    await send("建立测试会话");
    await wait(async () => (await feedText()).includes("会话已就绪。"), 15000);
    const t0 = threadByIndex(0);
    const dir0 = path.join(data, "runs", t0.id);
    const checkpoint0 = () => JSON.parse(fs.readFileSync(path.join(dir0, "session.json"), "utf8"));
    await wait(() => checkpoint0().status === "success", 10000);
    await wait(() => driver.evaluate("!document.querySelector('#stop')"), 10000);
    const permRoute = "/api/v2/conversations/threads/" + t0.id + "/permissions";
    const curPerm = (await driver.request(permRoute + "?view=profile")).body;
    assert.equal((await driver.request(permRoute, {
      mode: "full", sandboxDraft: false, confirm: true, expectedRevision: curPerm.revision,
    })).status, 200);
    await driver.close();
    await boot();
    await wait(async () => (await feedText()).includes("会话已就绪。"), 15000);
    await wait(() => driver.evaluate("!!document.querySelector('#agent-composer:not([disabled])') && !!document.querySelector('#composer-feedback')"), 10000);
    const footerHeight = () => driver.evaluate("Math.round((document.querySelector('.composer-feedback')?.getBoundingClientRect().height || 0) * 10) / 10");
    const idleFooterHeight = await footerHeight();
    assert.ok(idleFooterHeight >= 24 && idleFooterHeight <= 32, "single-line idle footer height: " + idleFooterHeight);

    await send("依次写入 alpha.txt 和 beta.txt");
    await wait(() => requests.length >= 2, 12000).catch(async (err) => {
      const fb = await driver.evaluate("document.querySelector('#composer-feedback')?.innerText || ''");
      const val = await driver.evaluate("document.querySelector('#agent-composer')?.value || ''");
      throw new Error(err.message + " | feedback=" + JSON.stringify(fb) + " | draft=" + JSON.stringify(val));
    });
    // Observe slow TTFB status + actual model + live elapsed timer + agent waiting presence
    await wait(async () => {
      const st = await runStatusText();
      return st.includes("等待首段响应") && st.includes("primary-model") && st.includes("秒");
    }, 10000);
    const seenNormalWait = await runStatusText();
    const seenWaitingRow = await waitingText();
    assert.ok(seenNormalWait.includes("primary-model"), "composer status should show actual model: " + seenNormalWait);
    assert.ok(seenWaitingRow.includes("primary-model"), "waiting indicator should show actual model: " + seenWaitingRow);
    const waitingFooterHeight = await footerHeight();
    assert.ok(Math.abs(waitingFooterHeight - idleFooterHeight) < 1,
      `footer height must not jump while waiting: idle=${idleFooterHeight} waiting=${waitingFooterHeight}`);
    // Verify adding a long historyNotice alongside running status + record status does not wrap to 2 lines
    const noticeFooterHeight = await driver.evaluate(`(() => {
      const el = document.querySelector('#composer-feedback');
      const prev = el.textContent;
      const had = el.hasAttribute('data-notice');
      el.setAttribute('data-notice', 'true');
      el.textContent = '历史前缀正在后台复核；当前页面尚不能证明完整，未重放任何动作';
      const h = Math.round((document.querySelector('.composer-feedback')?.getBoundingClientRect().height || 0) * 10) / 10;
      el.textContent = prev;
      if (!had) el.removeAttribute('data-notice');
      return h;
    })()`);
    assert.ok(Math.abs(noticeFooterHeight - idleFooterHeight) < 1,
      `footer height must stay single-line with long notice + record status: idle=${idleFooterHeight} withNotice=${noticeFooterHeight}`);

    // Wait for Turn 2 retry status to appear in ComposerRunStatus while beta stalls on keep-alives
    await wait(async () => {
      const st = await runStatusText();
      return (st.includes("输出中断") || st.includes("正在重试")) && st.includes("primary-model");
    }, 20000);
    const seenNormalRetry = await runStatusText();
    const retryFooterHeight = await footerHeight();
    assert.ok(Math.abs(retryFooterHeight - idleFooterHeight) < 1,
      `footer height must not jump during retry: idle=${idleFooterHeight} retry=${retryFooterHeight}`);

    // Wait for exhaustion -> paused
    await wait(() => checkpoint0().status === "paused", 25000);
    await wait(async () => (await runStatusText()).includes("已暂停 · 模型服务暂不可用"), 10000);
    const pausedStatus = await runStatusText();
    assert.ok(pausedStatus.includes("primary-model"), "paused status should retain actual model: " + pausedStatus);
    const pausedFooterHeight = await footerHeight();
    assert.ok(Math.abs(pausedFooterHeight - idleFooterHeight) < 1,
      `footer height must not jump when paused: idle=${idleFooterHeight} paused=${pausedFooterHeight}`);

    // Disk & timeline checks after pause
    const alphaPath = path.join(t0.workResource.path, "alpha.txt");
    const betaPath = path.join(t0.workResource.path, "beta.txt");
    assert.equal(fs.readFileSync(alphaPath, "utf8"), "ALPHA-E2E-1");
    const alphaMtime = fs.statSync(alphaPath).mtimeMs;
    assert.equal(fs.existsSync(betaPath), false, "incomplete tool call beta.txt must NOT execute");

    // The settled timeline folds execution details. Open them before inspecting their content.
    const expandSteps = () => driver.evaluate(`
      document.querySelectorAll('.conversation-process[data-expanded="false"] > summary').forEach(el => el.click())
    `);
    await wait(async () => {
      await expandSteps();
      return (await feedText()).includes("已停止自动重试");
    }, 5000);
    assert.equal((await feedText()).split("准备写入").length - 1, 1, "same interrupted draft appears only once");
    const interruptedCardCount = await driver.evaluate(
      "Array.from(document.querySelectorAll('#feed article')).filter(a => a.innerText.includes('上次响应中断')).length"
    );
    assert.equal(interruptedCardCount, 1, "repeated interrupts must update in place without spamming timeline");
    assert.ok((await feedText()).includes("已停止自动重试"), "exhausted interrupt card should stop claiming retrying");

    const reqCountAtPause = requests.length;
    assert.ok(requests.every(r => r.model === "primary-model"));

    // Restart Electron while paused: paused task must NOT auto-run!
    await driver.close();
    await boot();
    await new Promise(r => setTimeout(r, 2500));
    assert.equal(requests.length, reqCountAtPause, "paused task must NOT auto-resume on restart");

    // Switch default model to backup-model and send continue -> beta.txt written once, alpha.txt NOT replayed
    writeModels("backup");
    phase = "resume_write_beta";
    await send("继续完成 beta.txt");
    await wait(() => checkpoint0().status === "success", 25000);
    await wait(async () => (await feedText()).replace(/\s+/g, " ").includes("已完成 beta.txt"), 10000).catch(async (err) => {
      throw new Error(err.message + " | feed=" + JSON.stringify((await feedText()).slice(-400)));
    });

    assert.equal(fs.readFileSync(betaPath, "utf8"), "BETA-E2E-2");
    assert.equal(fs.statSync(alphaPath).mtimeMs, alphaMtime, "alpha.txt must not be rewritten on resume");
    const resumedReqs = requests.slice(reqCountAtPause);
    assert.ok(resumedReqs.length >= 2);
    assert.ok(resumedReqs.every(r => r.model === "backup-model"), "resumed run should use switched model");
    const events0 = fs.readFileSync(path.join(dir0, "events.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
    const writeEvents = events0.filter(e => e.act === "tool" && e.tool === "write_project_file" && e.ok);
    assert.equal(writeEvents.length, 2, "exactly 2 completed writes total (alpha once + beta once)");
    console.log("PASS Normal mode:", { seenNormalWait, seenNormalRetry, pausedStatus, reqCountAtPause });

    // =========================================================================
    // PART 2: Minimal Mode — slow TTFB, stream interrupt + retry -> recovery
    // =========================================================================
    await driver.evaluate(`localStorage.setItem("workbench-v2-preferences", JSON.stringify({
      interfaceMode: "minimal", theme: "system", fontSize: 14, compact: false, readingWidth: "standard"
    }))`);
    await driver.close();
    await boot();
    assert.equal(await driver.evaluate("document.documentElement.dataset.interfaceMode"), "minimal");

    await driver.evaluate("document.querySelector('#newchat').click()");
    await wait(() => driver.evaluate("!!document.querySelector('.new-conversation-setup')"), 10000);
    await send("极简模式重连验收");

    // Verify slow TTFB + live timer visible in minimal mode
    await wait(async () => {
      const st = await runStatusText();
      return st.includes("等待首段响应") && st.includes("backup-model") && st.includes("秒");
    }, 10000);
    const seenMinimalWait = await runStatusText();

    // Verify retry status visible in minimal mode
    await wait(async () => {
      const st = await runStatusText();
      return (st.includes("输出中断") || st.includes("正在重试")) && st.includes("backup-model");
    }, 15000);
    const seenMinimalRetry = await runStatusText();
    await wait(async () => {
      const st = await runStatusText();
      return st.includes("等待首段响应") && st.includes("第 2 次") && (await waitingText()).includes("第 2 次");
    }, 6000);

    // Wait for recovery completion
    await wait(async () => (await feedText()).includes("极简模式重连后恢复完成。"), 20000);
    const tMin = activeThread();
    const dirMin = path.join(data, "runs", tMin.id);
    await wait(() => JSON.parse(fs.readFileSync(path.join(dirMin, "session.json"), "utf8")).status === "success", 10000);
    // Completed run folds execution steps inside .conversation-process; expand it to verify non-spamming recovery rows.
    await wait(async () => {
      await expandSteps();
      return (await feedText()).includes("连接已恢复，继续任务");
    }, 5000);
    assert.ok(!(await feedText()).includes("正在重新请求"));
    const minInterruptedCount = await driver.evaluate(
      "Array.from(document.querySelectorAll('#feed article')).filter(a => a.innerText.includes('上次响应中断')).length"
    );
    assert.equal(minInterruptedCount, 1);
    assert.equal(fs.existsSync(path.join(tMin.workResource.path, "never.txt")), false, "incomplete tool call never executed");
    console.log("PASS Minimal mode:", { seenMinimalWait, seenMinimalRetry });

    const waitWithoutHeaders = async next => {
      phase = next;
      await driver.evaluate("document.querySelector('#newchat').click()");
      await wait(() => driver.evaluate("!!document.querySelector('.new-conversation-setup')"));
      await send("等待第一段");
      await wait(async () => requests.at(-1).phase === next && (await runStatusText()).includes("等待首段响应"), 10000);
      return requests.length;
    };
    const stopCount = await waitWithoutHeaders("wait_for_stop");
    // 运行中空草稿时，主按钮单一且处于 stop 态，不再并排出现两个按钮
    const runningBtnState = await driver.evaluate(`(() => ({
      count: document.querySelectorAll('.composer-toolbar .composer-primary-action').length,
      action: document.querySelector('.composer-toolbar .composer-primary-action')?.getAttribute('data-composer-action'),
      feedbackResumePill: !!document.querySelector('.composer-feedback .composer-resume-run'),
    }))()`);
    assert.deepEqual(runningBtnState, { count: 1, action: "stop", feedbackResumePill: false });
    await driver.evaluate("document.querySelector('#stop').click()");
    await wait(() => driver.evaluate("!document.querySelector('#stop')"), 5000);
    assert.equal(requests.length, stopCount);
    // 停止后同一按钮自动切换为继续（resume）态；输入草稿时即时切回发送（send）态，清空后还原继续态，点击继续可恢复原任务
    await wait(
      () => driver.evaluate("document.querySelector('.composer-toolbar .composer-primary-action')?.getAttribute('data-composer-action') === 'resume'"),
      8000,
    );
    const pausedBtnState = await driver.evaluate(`(() => ({
      count: document.querySelectorAll('.composer-toolbar .composer-primary-action').length,
      action: document.querySelector('.composer-toolbar .composer-primary-action')?.getAttribute('data-composer-action'),
      feedbackResumePill: !!document.querySelector('.composer-feedback .composer-resume-run'),
      feedbackHint: document.querySelector('#composer-feedback')?.textContent?.trim() || '',
    }))()`);
    assert.equal(pausedBtnState.count, 1);
    assert.equal(pausedBtnState.action, "resume");
    assert.equal(pausedBtnState.feedbackResumePill, false);
    assert.ok(pausedBtnState.feedbackHint.includes("继续原任务"), JSON.stringify(pausedBtnState));
    await driver.evaluate(`(() => {
      const ta = document.querySelector('#agent-composer');
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
      set.call(ta, '改发新消息');
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await wait(
      () => driver.evaluate("document.querySelector('.composer-toolbar .composer-primary-action')?.getAttribute('data-composer-action') === 'send'"),
      3000,
    );
    await driver.evaluate(`(() => {
      const ta = document.querySelector('#agent-composer');
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
      set.call(ta, '');
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await wait(
      () => driver.evaluate("document.querySelector('.composer-toolbar .composer-primary-action')?.getAttribute('data-composer-action') === 'resume'"),
      3000,
    );
    phase = "resume_after_stop";
    await driver.evaluate("document.querySelector('.composer-toolbar [data-composer-action=\"resume\"]').click()");
    await wait(
      async () => (await feedText()).includes("已通过统一按钮继续原任务并完成。") &&
        await driver.evaluate("!document.querySelector('#stop')"),
      12000,
    );
    assert.equal(requests.length, stopCount + 1);
    console.log("PASS Unified Send/Stop/Resume single action button lifecycle");

    const beforeInterrupt = await waitWithoutHeaders("wait_for_interrupt");
    await driver.evaluate(`(() => {
      const select = document.querySelector('[data-composer-send-mode]');
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(select, 'interrupt_now');
      select.dispatchEvent(new Event('change', { bubbles: true }));
    })()`);
    phase = "answer_interrupt";
    const instruction = "改为核对第二份报告";
    await send(instruction);
    await wait(async () => (await feedText()).includes("已收到新的要求。") &&
      await driver.evaluate("!document.querySelector('#stop')"), 10000);
    assert.equal(requests.length, beforeInterrupt + 1);
    assert.equal(JSON.stringify(requests.at(-1).messages).split(instruction).length - 1, 1);
    console.log("PASS Stop and interrupt before the first response");
  } finally {
    for (const id of activeTimers) { clearTimeout(id); clearInterval(id); }
    await driver?.abort();
    server.close();
    server.closeAllConnections();
    console.log(out);
  }
}

test().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
