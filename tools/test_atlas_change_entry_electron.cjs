// Exercise the ordinary Workroom button with and without a Git baseline.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { wait } = require("./electron_cdp.cjs");
const { run } = require("./test_native_atlas_electron.cjs");

async function exercise(hasHead, { driver, roots, out, seed, provider, api, js, showChat, showAtlas,
  click, expect, visible, check, capture }) {
  if (!hasHead) {
    const plain = path.join(out, "plain");
    fs.mkdirSync(plain);
    for (const file of ["calc.py", "test_atlas_math.py"]) {
      fs.copyFileSync(path.join(roots.a, file), path.join(plain, file));
    }
    roots.a = plain;
  }
  const item = await seed("a");
  provider.setResource(item.resource.id);
  await driver.page.call("Page.reload");
  await showChat(item);
  const sent = Date.now();
  await api(item.endpoint + "/send", { text: "修正 calc.py 的加法，并用指定的 unittest 单项验证。" });
  await wait(async () => {
    const { threads } = await api("/api/v2/conversations/threads");
    return !threads.find(t => t.id === item.thread.id)?.runtime?.active &&
      fs.readFileSync(path.join(roots.a, "calc.py"), "utf8").includes("return a + b");
  }, 75000);
  const done = Date.now();
  const root = "document.querySelector('[data-modot-atlas-preview]')?.shadowRoot";
  const el = selector => root + "?.querySelector(" + JSON.stringify(selector) + ")";
  const press = selector => click(el(selector), selector);
  const flow = '[data-atlas-mode="flow"]', arch = '[data-atlas-mode="arch"]';
  const stamp = el("[data-atlas-turn-time]");
  const map = el("[data-atlas-change-level]");
  const menu = "[data-atlas-scope-btn]";
  const working = el(".av-scope-label") + "?.textContent.includes('工作区')";
  const entered = async () => {
    await expect(visible(map) + " && " + visible(stamp), "One click opens the dated map", 20000);
    assert.equal(await js("!!" + el("[data-atlas-flow-banner]")), false);
    return js(stamp + ".innerText");
  };
  let label;
  for (const reload of [false, true]) {
    await check((reload ? "Reopened" : "First") + " Workroom, Git HEAD = " + hasHead, async () => {
      if (reload) {
        await driver.page.call("Page.reload");
        await showChat(item);
      }
      await showAtlas();
      await expect(working + " && !" + el(menu) + "?.disabled", "Working graph ready");
      await press(arch);
      await press(flow);
      if (hasHead) {
        await expect(visible(map), "Workspace keeps the comparison against HEAD");
        assert.equal(await js("!!" + stamp), false);
        await press(menu);
        // First paint may come from the shared graph. The same open menu must
        // populate when the session history arrives, without a second click.
        const run = '[data-atlas-scope-option^="run:"]';
        await expect(visible(el(run)), "Retained run appears in the already open scope menu");
        await press(run);
      }
      const text = await entered();
      assert.match(text, /^改动时间 \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/);
      const captured = Date.parse(text.slice(5, 24).replace(" ", "T"));
      assert.ok(captured >= sent - 1000 && captured <= done, text);
      if (reload) assert.equal(text, label);
      label = text;
      await capture(reload ? "reopened" : "first");
      await press("[data-atlas-read-flow]");
      await expect(visible(el("[data-atlas-flow-banner]")), "Explicit walkthrough remains available");
      assert.equal(await js(stamp + ".innerText"), label);
      await press(arch);
      await press(flow);
      assert.equal(await entered(), label);
      await press(menu);
      assert.ok((await js(el("[data-atlas-scope-popover]") + ".innerText")).includes(label));
      await press(menu);
      await press("[data-atlas-repo-return]");
      await expect(working, "Return to the original checkout");
      return { label, hasHead, reload };
    });
  }
}

(async () => {
  for (const hasHead of [false, true]) {
    await run({ exercise: context => exercise(hasHead, context) });
    if (process.exitCode) break;
  }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
