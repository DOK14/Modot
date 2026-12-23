// Headless Windows Electron acceptance against an extracted Pilot installer.
// The fake model, its config, and all test conversations stay in a temporary profile.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { Driver, wait, sleep } = require("./electron_cdp.cjs");

const root = process.env.HARNESS_TEST_ROOT;
const exe = process.env.HARNESS_PACKAGED_EXE;
if (!root || !exe) throw Error("HARNESS_TEST_ROOT and HARNESS_PACKAGED_EXE required");
const out = fs.mkdtempSync(path.join(root, "runtime-"));
const home = path.join(out, "fake-home");
const profile = path.join(out, "profile");
const legacy = path.join(home, ".workbuddy", "harness");
const poison = path.join(out, "outside-models.json");
const report = { calls: [] };
let driver;
let activeResponse;
const server = http.createServer((req, res) => {
  if (!req.url.endsWith("/chat/completions")) {
    res.writeHead(404);
    res.end();
    return;
  }
  let request = "";
  req.on("data", chunk => request += chunk);
  req.on("end", () => {
    const body = JSON.parse(request);
    report.calls.push({ stream: body.stream === true, defaultModel: body.model === "pilot-fixture" });
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.flushHeaders();
    activeResponse = res;
  });
});
const sendChunk = (content, final = false) => {
  activeResponse.write("data: " + JSON.stringify({ choices: [
    { delta: { content }, finish_reason: final ? "stop" : null },
  ] }) + "\n\n");
  if (final) {
    activeResponse.end("data: [DONE]\n\n");
    activeResponse = undefined;
  }
};

(async () => {
  try {
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    const model = { id: "pilot-local-model", name: "Local Pilot fixture", model: "pilot-fixture",
      base_url: "http://127.0.0.1:" + server.address().port + "/v1", api_key: "synthetic-pilot-model-key" };
    const config = { version: 1, profiles: [model], main: model.id, review: "", plan: "" };
    fs.mkdirSync(legacy, { recursive: true });
    fs.writeFileSync(path.join(legacy, "models.json"), JSON.stringify(config));
    fs.writeFileSync(poison, JSON.stringify(config));
    const env = { USERPROFILE: home, HARNESS_MODELS: "", HARNESS_CREDS: "",
      HARNESS_BASE_URL: "", HARNESS_MODEL: "", HARNESS_API_KEY: "" };
    driver = new Driver({ exe, out: path.join(out, "first"), profile, env });
    await driver.start();
    const first = await driver.request("/api/models");
    assert.equal(first.status, 200);
    report.legacyModelLoaded = first.body.profiles.some(p => p.id === model.id);
    report.coldStartMs = Math.round(driver.firstScreenMs);
    const shortcut = '.application-shortcuts [data-plugin-application=github]';
    const githubReady = `document.querySelector(${JSON.stringify(shortcut)})?.dataset.available === 'true'`;
    // Let the packaged first-install transaction settle before a planned restart.
    await wait(() => driver.evaluate(githubReady), 12000);
    await driver.close();
    driver = new Driver({ exe, out: path.join(out, "second"), profile, env: {
      ...env, HARNESS_MODELS: poison, HARNESS_MODEL: "developer-only-model",
      HARNESS_API_KEY: "synthetic-developer-environment-key",
    } });
    await driver.start();
    const second = await driver.request("/api/models");
    report.developerOverrideLoaded = second.body.profiles.some(p => p.id === model.id);
    if (!report.developerOverrideLoaded) {
      const saved = await driver.request("/api/models", { act: "save", name: model.name,
        base_url: model.base_url, model: model.model, api_key: model.api_key, expectedRevision: second.body.revision });
      assert.equal(saved.body.ok, true);
      const updated = (await driver.request("/api/models")).body;
      const selected = updated.profiles.find(p => p.name === model.name);
      assert.ok(selected?.has_key);
      assert.equal((await driver.request("/api/models", {
        act: "select", role: "main", id: selected.id, expectedRevision: updated.revision,
      })).body.ok, true);
      report.modelsSavedInAppData = fs.existsSync(path.join(profile, "data", "models.json"));
    }
    const created = await driver.request("/api/v2/conversations/threads", { title: "Pilot stream fixture" });
    assert.equal(created.status, 200);
    const owner = created.body.id;
    const base = "/api/v2/conversations/threads/" + owner;
    const row = '[data-conversation-id="' + owner + '"] > button';
    const js = expression => driver.evaluate(expression);
    await wait(() => js(`!!document.querySelector(${JSON.stringify(row)})`));
    await js(`document.querySelector(${JSON.stringify(row)}).click()`);
    await driver.type("Draft through settings");
    await driver.click("设置");
    report.settingsRailEnabled = await js("!document.querySelector('.application-navigation [aria-label=对话]').disabled");
    report.closeBehavior = await js("window.workbench.closeBehavior?.() ?? null");
    if (report.closeBehavior) {
      await driver.click("常规");
      await wait(() => js("document.querySelector('[aria-label=关闭窗口时]')?.value === 'background'"));
      const select = "(value)=>{const node=document.querySelector('[aria-label=关闭窗口时]');node.value=value;node.dispatchEvent(new Event('change',{bubbles:true}));}";
      await js(`(${select})('quit')`);
      await wait(() => js("window.workbench.closeBehavior().then(value=>value==='quit')"));
      report.closeBehaviorSaved = true;
    }
    await driver.click(report.settingsRailEnabled ? "对话" : "返回");
    await wait(() => js("!document.querySelector('.settings-page')"));
    report.draftPreserved = await js("document.querySelector('#agent-composer').value==='Draft through settings'");
    if (report.settingsRailEnabled) {
      await driver.click("设置");
      await driver.click("工作间");
      await wait(() => js("!document.querySelector('.settings-page') && !document.querySelector('[data-surface=workbench]').hidden"));
      await driver.click("对话");
      report.workroomNavigationPreservedDraft = await js("document.querySelector('#agent-composer').value==='Draft through settings'");
      await wait(() => js(githubReady), 12000);
      await js(`document.querySelector(${JSON.stringify(shortcut)}).click()`);
      const connectAvailable = selector => js(`[...document.querySelectorAll(${JSON.stringify(selector)})].some(b=>b.textContent.trim()==='连接 GitHub 账号' && !b.disabled)`);
      await wait(() => connectAvailable('.plugin-home-service button'), 6000);
      await driver.click("管理插件");
      await wait(() => connectAvailable('.catalog-management button'));
      const createToken = 'a[href="https://github.com/settings/personal-access-tokens/new"]';
      await wait(() => js(`!!document.querySelector(${JSON.stringify(createToken)})`));
      await js("[...document.querySelectorAll('.catalog-management summary')].find(s=>s.textContent.includes('用访问令牌连接')).click()");
      await wait(() => js("!!document.querySelector('.catalog-management details[open] input[type=password]:enabled')"));
      report.githubConnectionEntry = true;
      await driver.click("对话");
    }
    await driver.type("Pilot first streamed turn");
    await wait(() => js("!!document.querySelector('button[aria-label=发送]:enabled')"));
    await driver.click("发送");
    await wait(() => activeResponse);
    sendChunk("PILOT_FIRST_LIVE_MARKER", true);
    await wait(() => js("document.querySelector('#feed')?.textContent.includes('PILOT_FIRST_LIVE_MARKER')"), 8000);
    await wait(() => js("!!document.querySelector('#feed article[data-role=user]')"));
    report.emptyActionSpacePx = await js("document.querySelector('#feed article[data-role=user] .conversation-message-actions:empty')?.getBoundingClientRect().height ?? 0");
    await wait(async () => !(await driver.request(base + "/progress")).body.runtime.active);
    await driver.type("Pilot second streamed turn");
    await wait(() => js("!!document.querySelector('button[aria-label=发送]:enabled')"));
    await driver.click("发送");
    await wait(() => activeResponse);
    // Leave the legacy file at the previous revision while the new run has no text.
    fs.writeFileSync(path.join(profile, "data", "runs", owner, "stream.txt"), "PILOT_FIRST_LIVE_MARKER");
    await js(`(() => {
      const feed = document.querySelector('#feed');
      const observed = window.pilotStream = { duplicate: false, firstAt: null, finalAt: null, longTasks: [] };
      const now = performance.now();
      if (PerformanceObserver.supportedEntryTypes.includes('longtask'))
        new PerformanceObserver(list => observed.longTasks.push(...list.getEntries().map(e=>Math.round(e.duration)))).observe({entryTypes:['longtask']});
      const observer = new MutationObserver(() => {
        const text = feed.textContent;
        if (text.split('PILOT_FIRST_LIVE_MARKER').length > 2) observed.duplicate = true;
        if (observed.firstAt === null && text.includes('PILOT_SECOND_LIVE_MARKER')) observed.firstAt = performance.now() - now;
        if (observed.finalAt === null && text.includes('PILOT_FINAL_LIVE_MARKER')) observed.finalAt = performance.now() - now;
      });
      observer.observe(feed, { childList: true, characterData: true, subtree: true });
    })()`);
    await sleep(1000);
    assert.equal((await driver.request(base + "/progress")).body.runtime.active, true);
    sendChunk("PILOT_SECOND_LIVE_MARKER " + "读".repeat(2400));
    await wait(() => js("window.pilotStream.firstAt !== null"));
    const sentAt = performance.now();
    sendChunk(" PILOT_FINAL_LIVE_MARKER", true);
    await wait(() => js("window.pilotStream.finalAt !== null"), 13000);
    report.finalDisplayWaitMs = Math.round(performance.now() - sentAt);
    report.stream = await js("window.pilotStream");
    if (!process.env.HARNESS_EXPECT_OLD_PILOT) {
      const fresh = await driver.request("/api/v2/conversations/threads", { title: "Fresh Pilot conversation" });
      assert.equal(fresh.status, 200);
      const freshRow = '[data-conversation-id="' + fresh.body.id + '"] > button';
      await wait(() => js(`!!document.querySelector(${JSON.stringify(freshRow)})`));
      await js(`document.querySelector(${JSON.stringify(freshRow)}).click()`);
      await driver.type("Start a fresh conversation");
      await wait(() => js("!!document.querySelector('button[aria-label=发送]:enabled')"));
      await driver.click("发送");
      await wait(() => activeResponse);
      sendChunk("PILOT_FRESH_MARKER", true);
      await wait(() => js("document.querySelector('#feed')?.textContent.includes('PILOT_FRESH_MARKER')"));
      report.freshConversationIsolated = await js("!document.querySelector('#feed').textContent.includes('PILOT_FINAL_LIVE_MARKER')");
    }
    await driver.close();
    driver = new Driver({ exe, out: path.join(out, "restart"), profile, env });
    await driver.start();
    report.restartedCloseBehavior = await js("window.workbench.closeBehavior?.() ?? null");
    report.modelsAfterRestart = (await driver.request("/api/models")).body.profiles.length;
    if (!process.env.HARNESS_EXPECT_OLD_PILOT) {
      assert.equal(report.legacyModelLoaded, false);
      assert.equal(report.developerOverrideLoaded, false);
      assert.equal(report.modelsSavedInAppData, true);
      assert.equal(report.settingsRailEnabled, true);
      assert.equal(report.closeBehavior, "background");
      assert.equal(report.restartedCloseBehavior, "quit");
      assert.equal(report.draftPreserved, true);
      assert.equal(report.workroomNavigationPreservedDraft, true);
      assert.equal(report.githubConnectionEntry, true);
      assert.ok(report.calls.every(call => call.defaultModel));
      assert.equal(report.stream.duplicate, false);
      assert.equal(report.freshConversationIsolated, true);
      assert.equal(report.emptyActionSpacePx, 0);
      assert.ok(report.finalDisplayWaitMs < 1200);
    }
  } catch (error) {
    report.error = error.stack;
    process.exitCode = 1;
  } finally {
    activeResponse?.destroy();
    await driver?.abort();
    server.close();
    fs.writeFileSync(path.join(out, "result.json"), JSON.stringify(report, null, 2));
    console.log(JSON.stringify({ out, ...report }));
  }
})();
