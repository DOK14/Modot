// Packaged performance and accessibility regression on a fixed synthetic fixture.
// Raw samples are retained; no desktop input, paid model, OS-cache flush or IME claim.
const fs = require("node:fs"),
  path = require("node:path"),
  os = require("node:os"),
  assert = require("node:assert/strict"),
  cp = require("node:child_process");
const { Driver, wait, sleep } = require("./electron_cdp.cjs");
const http = require("node:http");
let fixtureCalls = 0;
const fixture = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (b) => (raw += b));
  req.on("end", () => {
    if (req.method !== "POST" || !req.url.endsWith("/chat/completions")) {
      res.writeHead(404);
      res.end();
      return;
    }
    const body = JSON.parse(raw);
    fixtureCalls++;
    const seen = body.messages.some((m) => m.role === "tool");
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(
      "data: " +
        JSON.stringify({
          choices: [
            {
              delta: seen
                ? { content: "PERF_LOCAL_REPLY" }
                : {
                    tool_calls: [
                      {
                        index: 0,
                        id: "perf-publish",
                        type: "function",
                        function: {
                          name: "publish_artifact",
                          arguments: JSON.stringify({
                            title: "真实工具审查夹具",
                            format: "markdown",
                            text: "Evidence fixture " + "x".repeat(16000),
                          }),
                        },
                      },
                    ],
                  },
              finish_reason: seen ? "stop" : null,
            },
          ],
        }) +
        "\n\ndata: " +
        JSON.stringify({
          choices: [{ delta: {}, finish_reason: seen ? "stop" : "tool_calls" }],
        }) +
        "\n\ndata: [DONE]\n\n",
    );
  });
});
const exe = process.env.HARNESS_PACKAGED_EXE,
  root = process.env.HARNESS_TEST_ROOT;
if (!exe || !root)
  throw Error("HARNESS_PACKAGED_EXE and HARNESS_TEST_ROOT required");
const out = path.join(root, "release-metrics-" + Date.now());
fs.mkdirSync(out, { recursive: true });
const profile = path.join(out, "profile"),
  samples = [],
  passed = [];
let d, tid, other;
async function selected(driver, title) {
  await wait(() =>
    driver.evaluate(
      `Array.from(document.querySelectorAll('.agent-sidebar button')).some(b=>b.textContent.startsWith(${JSON.stringify(title)}))`,
    ),
  );
  await driver.evaluate(
    `(()=>{const b=Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.startsWith(${JSON.stringify(title)}));b.focus();b.click()})()`,
  );
  await wait(() =>
    driver.evaluate(
      `document.querySelector('.agent-dialogue h1')?.textContent===${JSON.stringify(title)}`,
    ),
  );
}
async function painted(driver) {
  // Hidden windows may suppress requestAnimationFrame; use a bounded timer and
  // document-layout read. This measures readiness/layout, not visible compositor.
  await driver.evaluate(
    "new Promise(r=>setTimeout(()=>r(document.body.getBoundingClientRect().width),32))",
  );
}
async function memory(driver) {
  await driver.page.call("HeapProfiler.collectGarbage");
  const heap = await driver.page.call("Runtime.getHeapUsage"),
    dom = await driver.page.call("Memory.getDOMCounters");
  const processes = (await driver.browser.call("SystemInfo.getProcessInfo"))
    .processInfo;
  const ownershipText = fs.readFileSync(
    path.join(driver.out, "main.stdout.log"),
    "utf8",
  );
  const ownershipLine = ownershipText
    .split("\n")
    .find((s) => s.includes("HARNESS_OWNERSHIP "));
  if (!ownershipLine) throw Error("Missing actual backend ownership marker");
  const backend = JSON.parse(
    ownershipLine.slice(ownershipLine.indexOf("HARNESS_OWNERSHIP ") + 18),
  );
  const ids = [
    ...new Set([
      ...processes.map((p) => p.id),
      backend.controllerPid,
      backend.memberPid,
    ]),
  ].filter(Number.isInteger);
  const r = cp.spawnSync(
    "powershell.exe",
    [
      "-NoProfile",
      "-Command",
      `Get-Process -Id ${ids.join(",")} -ErrorAction SilentlyContinue | Select-Object Id,WorkingSet64,PrivateMemorySize64 | ConvertTo-Json -Compress`,
    ],
    { encoding: "utf8", windowsHide: true },
  );
  if (r.status !== 0)
    throw Error("Process memory measurement failed: " + r.stderr);
  const rows = JSON.parse(r.stdout);
  const list = Array.isArray(rows) ? rows : [rows];
  return {
    heapUsed: heap.usedSize,
    heapBacking: heap.backingStorageSize,
    ...dom,
    processes: list,
    backendControllerPid: backend.controllerPid,
    backendMemberPid: backend.memberPid,
    workingSetBytes: list.reduce((sum, p) => sum + p.WorkingSet64, 0),
    privateBytes: list.reduce((sum, p) => sum + p.PrivateMemorySize64, 0),
  };
}
function summarize(values) {
  const a = [...values].sort((x, y) => x - y);
  return {
    p50: a[Math.ceil(a.length * 0.5) - 1],
    p95: a[Math.ceil(a.length * 0.95) - 1],
    samples: a.length,
  };
}
(async () => {
  let error, hardware, accessibility;
  try {
    await new Promise((resolve) => fixture.listen(0, "127.0.0.1", resolve));
    const model = "http://127.0.0.1:" + fixture.address().port + "/v1";
    d = new Driver({
      exe,
      out: path.join(out, "setup"),
      profile,
      env: {
        HARNESS_BASE_URL: model,
        HARNESS_API_KEY: "local-fixture",
        HARNESS_MODEL: "fixture",
      },
    });
    await d.start();
    const a = await d.request("/api/v2/conversations/threads", {
        title: "五万事件夹具",
      }),
      b = await d.request("/api/v2/conversations/threads", {
        title: "切换夹具",
      });
    assert.equal(a.status, 200);
    assert.equal(b.status, 200);
    tid = a.body.id;
    other = b.body.id;
    const dir = path.join(profile, "data", "runs", tid);
    assert.ok(fs.existsSync(dir));
    const send = await d.request(
      "/api/v2/conversations/threads/" + tid + "/send",
      { text: "Publish the synthetic audit artifact", crew: "l0" },
    );
    assert.equal(send.status, 200, JSON.stringify(send.body));
    await wait(async () => {
      const p = await d.request(
        "/api/v2/conversations/threads/" + tid + "/progress",
      );
      return !p.body.runtime.active && p.body.runtime.state === "completed";
    });
    const original = fs.readFileSync(path.join(dir, "events.jsonl"), "utf8");
    const lastSeq = Math.max(
      ...original
        .trim()
        .split("\n")
        .map((s) => JSON.parse(s).seq),
    );
    const stream = fs.openSync(path.join(dir, "events.jsonl"), "a");
    try {
      for (let i = lastSeq + 1; i <= 50000; i++)
        fs.writeSync(
          stream,
          JSON.stringify({
            seq: i,
            act: "say",
            text: "事件 " + i + " " + "x".repeat(100),
            run_id: "fixture-history",
          }) + "\n",
        );
    } finally {
      fs.closeSync(stream);
    }
    const otherDir = path.join(profile, "data", "runs", other);
    fs.writeFileSync(
      path.join(otherDir, "events.jsonl"),
      JSON.stringify({ seq: 1, act: "say", text: "另一事项" }) + "\n",
    );
    await d.close();
    for (let i = 0; i < 10; i++) {
      d = new Driver({
        exe,
        out: path.join(out, "sample-" + String(i + 1).padStart(2, "0")),
        profile,
        env: { HARNESS_BASE_URL: model },
      });
      await d.start();
      hardware ||= {
        os: os.type() + " " + os.release(),
        arch: os.arch(),
        cpu: os.cpus()[0].model,
        logicalCPUs: os.cpus().length,
        totalMemoryBytes: os.totalmem(),
        runtime: await d.browser.call("Browser.getVersion"),
        exe: path.basename(exe),
        node: process.version,
      };
      const firstScreenMs = d.firstScreenMs,
        targetMs = d.targetMs;
      let start = performance.now();
      await selected(d, "五万事件夹具");
      await wait(() =>
        d.evaluate(
          "document.querySelector('.agent-messages')?.textContent.includes('事件 50000')",
        ),
      );
      await painted(d);
      const historyOpenMs = performance.now() - start;
      const page = await d.request(
        "/api/v2/conversations/threads/" + tid + "/events?tail=1&limit=200",
      );
      assert.equal(page.body.total, 50000);
      assert.equal(page.body.events.at(-1).seq, 50000);
      assert.ok(page.body.events.length <= 200);
      assert.ok(
        await d.evaluate(
          "document.querySelectorAll('.conversation-timeline>article').length>0&&document.querySelectorAll('.conversation-timeline>article').length<=200",
        ),
      );
      const cursor = page.body.events[0].sourceOffset;
      const prev = await d.request(
        "/api/v2/conversations/threads/" +
          tid +
          "/events?tail=1&limit=200&before_offset=" +
          cursor +
          "&generation=" +
          encodeURIComponent(page.body.generation),
      );
      assert.ok(prev.body.events.at(-1).sourceOffset < cursor);
      start = performance.now();
      assert.equal(await d.evaluate("!!document.querySelector('.legacy-sidebar-footer')"),false);
      await require('./open_timeline_evidence.cjs')(
        expression=>d.evaluate(expression),expression=>wait(()=>d.evaluate(expression)),
      );
      await wait(() =>
        d.evaluate("!!document.querySelector('[aria-label=工具证据审查]')"),
      );
      await wait(() =>
        d.evaluate(
          "document.querySelector('[aria-label=工具证据审查]')?.textContent.includes('publish_artifact')",
        ),
      );
      await painted(d);
      const auditOpenMs = performance.now() - start;
      await d.click("关闭证据审查");
      start = performance.now();
      await selected(d, "切换夹具");
      await wait(() =>
        d.evaluate(
          "document.querySelector('.agent-messages')?.textContent.includes('另一事项')",
        ),
      );
      await painted(d);
      const switchMs = performance.now() - start;
      const before = await memory(d);
      if (i === 0) {
        // Actual Chromium keyboard delivery, routed via CDP to the hidden target.
        await d.click("模型");
        await d.evaluate("document.querySelector('#tab-models').click()");
        await wait(() =>
          d.evaluate(
            "document.querySelector('[role=dialog]')?.contains(document.activeElement)",
          ),
        );
        const ax = await d.page.call("Accessibility.getFullAXTree");
        assert.ok(
          ax.nodes.some(
            (n) => n.role?.value === "dialog" && n.name?.value === "应用设置",
          ),
        );
        await d.evaluate(
          `(()=>{const dialog=document.querySelector('[role=dialog]');const items=Array.from(dialog.querySelectorAll('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],summary,[tabindex="0"]')).filter(e=>e.getClientRects().length);window.__firstFocus=items[0];window.__lastFocus=items.at(-1);window.__lastFocus.focus()})()`,
        );
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown",
          key: "Tab",
          code: "Tab",
          windowsVirtualKeyCode: 9,
        });
        assert.equal(
          await d.evaluate("document.activeElement===window.__firstFocus"),
          true,
        );
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown",
          key: "Tab",
          code: "Tab",
          windowsVirtualKeyCode: 9,
          modifiers: 8,
        });
        assert.equal(
          await d.evaluate("document.activeElement===window.__lastFocus"),
          true,
        );
        await d.evaluate("document.querySelector('[aria-label=模型供应商]').focus()");
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9,
        });
        assert.equal(await d.evaluate("document.activeElement===document.querySelector('.model-advanced > summary')"),true);
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: "\r",
        });
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13,
        });
        await wait(()=>d.evaluate("document.querySelector('.model-advanced').open"));
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9,
        });
        assert.equal(await d.evaluate("document.activeElement?.getAttribute('aria-label')==='显示名称（可选）'"),true);
        await d.page.call("Emulation.setEmulatedMedia", {
          features: [{ name: "forced-colors", value: "active" }],
        });
        assert.equal(
          await d.evaluate("matchMedia('(forced-colors:active)').matches"),
          true,
        );
        assert.equal(
          await d.evaluate(
            "getComputedStyle(document.querySelector('[role=dialog] button')).borderStyle",
          ),
          "solid",
        );
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown",
          key: "Escape",
          code: "Escape",
          windowsVirtualKeyCode: 27,
        });
        await wait(() =>
          d.evaluate("!document.querySelector('[role=dialog]')"),
        );
        assert.equal(
          await d.evaluate("document.activeElement?.textContent"),
          "模型",
        );
        await d.page.call("Emulation.setEmulatedMedia", { features: [] });
        await d.type("中文输入尚未确认");
        await d.evaluate(
          "document.querySelector('#agent-composer').dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true,data:'中文'}))",
        );
        await d.evaluate(
          "document.querySelector('#agent-composer').dispatchEvent(new KeyboardEvent('keydown',{bubbles:true,key:'Enter',ctrlKey:true,isComposing:true}))",
        );
        await sleep(150);
        assert.equal(
          await d.evaluate("document.querySelector('#agent-composer').value"),
          "中文输入尚未确认",
        );
        const frozen = await d.request(
          "/api/v2/conversations/threads/" + other + "/progress",
        );
        assert.equal(frozen.body.runtime.active, false);
        await d.evaluate(
          "document.querySelector('#agent-composer').dispatchEvent(new CompositionEvent('compositionend',{bubbles:true,data:'中文'}))",
        );
        const tree = await d.page.call("Accessibility.getFullAXTree");
        assert.ok(
          tree.nodes.some(
            (n) =>
              n.role?.value === "textbox" &&
              n.name?.value === "告诉 Agent 你想做什么",
          ),
        );
        accessibility = {
          dialog: true,
          focusTrap: true,
          focusReturn: true,
          foldedOptionsKeyboard: true,
          forcedColors: true,
          compositionGuard: true,
          accessibleComposer: true,
          actualOSIME: "not-assessed",
          screenReaderSpeech: "not-assessed",
          axNodes: tree.nodes.length,
        };
        fs.writeFileSync(
          path.join(out, "accessibility.json"),
          JSON.stringify(accessibility, null, 2),
        );
        // Professional quick-open uses the same modal focus ownership contract.
        await d.evaluate("document.querySelector('.surface-navigation [aria-label=工程工具]').click()");
        await wait(() => d.evaluate("!!document.querySelector('.workbench')"));
        await d.evaluate(
          "(()=>{const e=Array.from(document.querySelectorAll('.workbench button')).find(b=>!b.disabled&&b.getClientRects().length);window.__paletteOpener=e;e.focus()})()",
        );
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown",
          key: "p",
          code: "KeyP",
          windowsVirtualKeyCode: 80,
          modifiers: 2,
        });
        await wait(() =>
          d.evaluate(
            "document.querySelector('[aria-label=快速打开]')?.contains(document.activeElement)",
          ),
        );
        await d.page.call("Input.dispatchKeyEvent", {
          type: "keyDown",
          key: "Escape",
          code: "Escape",
          windowsVirtualKeyCode: 27,
        });
        await wait(() =>
          d.evaluate("!document.querySelector('[aria-label=快速打开]')"),
        );
        assert.equal(
          await d.evaluate("document.activeElement===window.__paletteOpener"),
          true,
        );
        accessibility.professionalQuickOpenFocusReturn = true;
        await d.evaluate("document.querySelector('.surface-navigation [aria-label=对话]').click()");
        await wait(() =>
          d.evaluate("!!document.querySelector('#agent-composer')"),
        );
        fs.writeFileSync(
          path.join(out, "accessibility.json"),
          JSON.stringify(accessibility, null, 2),
        );
        // Repeated navigation retains only bounded active history/query windows.
        for (let j = 0; j < 40; j++) {
          await selected(d, j % 2 ? "切换夹具" : "五万事件夹具");
          await painted(d);
        }
      }
      const after = await memory(d);
      samples.push({
        index: i + 1,
        firstScreenMs,
        targetMs,
        historyOpenMs,
        auditOpenMs,
        switchMs,
        before,
        after,
      });
      fs.writeFileSync(
        path.join(out, "samples.json"),
        JSON.stringify({ hardware, samples }, null, 2),
      );
      await d.close();
    }
    passed.push(
      "50,000 real JSONL records remain reachable by physical cursors with at most 200 displayed events",
    );
    passed.push(
      "Chromium keyboard focus trap/return, AX labels, forced colors and composition guard checked without desktop input",
    );
    const summary = Object.fromEntries(
      [
        "targetMs",
        "firstScreenMs",
        "historyOpenMs",
        "auditOpenMs",
        "switchMs",
      ].map((key) => [key, summarize(samples.map((s) => s[key]))]),
    );
    summary.indexedHistoryMs = summarize(
      samples.slice(1).map((s) => s.historyOpenMs),
    );
    summary.heapUsed = summarize(samples.map((s) => s.after.heapUsed));
    summary.workingSetBytes = summarize(
      samples.map((s) => s.after.workingSetBytes),
    );
    fs.writeFileSync(
      path.join(out, "summary.json"),
      JSON.stringify(
        {
          hardware,
          summary,
          definition:
            "Fresh application process and backend, warm OS disk cache, reused synthetic profile; hidden document layout readiness, not visible compositor latency. p95 nearest rank over 10 independent processes.",
          gates:
            "First integrated baseline; thresholds recorded separately after measurement.",
        },
        null,
        2,
      ),
    );
    const limits = require("./release-performance-limits.json");
    assert.equal(
      hardware.cpu,
      limits.cpu,
      "hardware changed; record a new baseline",
    );
    for (const [actual, maximum, label] of [
      [summary.firstScreenMs.p95, limits.firstScreenP95Ms, "first screen"],
      [
        samples[0].historyOpenMs,
        limits.firstHistoryIndexMs,
        "initial history index",
      ],
      [
        summary.indexedHistoryMs.p95,
        limits.indexedHistoryP95Ms,
        "indexed history",
      ],
      [summary.auditOpenMs.p95, limits.auditOpenP95Ms, "actual tool audit"],
      [summary.switchMs.p95, limits.switchP95Ms, "conversation switch"],
      [
        summary.workingSetBytes.p95,
        limits.applicationWorkingSetP95Bytes,
        "Electron + Python working set",
      ],
      [summary.heapUsed.p95, limits.rendererHeapP95Bytes, "renderer heap"],
      [
        samples[0].after.heapUsed - samples[0].before.heapUsed,
        limits.fortySwitchHeapGrowthBytes,
        "40 switch heap growth",
      ],
      [samples[0].after.nodes, limits.domNodesAfterSwitches, "DOM nodes"],
    ])
      assert.ok(
        actual <= maximum,
        label + ": " + actual + " exceeds " + maximum,
      );
    passed.push(
      "post-baseline performance and bounded-memory gates pass on the recorded hardware",
    );
  } catch (e) {
    error = e.stack;
    try {
      fs.writeFileSync(
        path.join(out, "failure-ui.txt"),
        await d.evaluate("document.body.textContent"),
      );
    } catch {}
  } finally {
    await d?.abort();
    fixture.close();
    fs.writeFileSync(
      path.join(out, "result.json"),
      JSON.stringify(
        {
          passed,
          samples: samples.length,
          accessibility,
          fixtureCalls,
          realModelCalls: 0,
          humanExperience: "not-assessed",
          error: error || null,
        },
        null,
        2,
      ),
    );
    console.log(
      JSON.stringify({
        out,
        passed,
        samples: samples.length,
        error: error || null,
      }),
    );
    process.exitCode = error ? 1 : 0;
  }
})();
