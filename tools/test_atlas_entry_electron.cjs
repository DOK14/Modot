// 首次打开须先确认。用真实应用壳、临时项目和主进程收到的请求核对加载时机。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {run} = require("./test_native_atlas_electron.cjs");

run({async exercise({driver, js, node, click, check, capture, expect, visible, seed, showChat, out}) {
  const item = await seed("a");
  await driver.page.call("Page.reload");
  await showChat(item);
  const graph = node("[data-surface=atlas]");
  const confirm = node("[data-atlas-entry-confirm]");
  const cancel = node("[data-atlas-entry-cancel]");
  const requests = () => JSON.parse(fs.readFileSync(path.join(out, "offscreen.json"), "utf8")).atlasStarts ?? [];
  const warning = async () => {
    await expect(visible(confirm), "Show the memory warning");
    const text = await js(confirm + ".closest('[role=dialog]').innerText");
    assert.match(text, /内存/);
    assert.match(text, /卡顿/);
    assert.equal(await js("!!" + graph), false);
    assert.deepEqual(requests(), []);
  };
  await check("Cancel from the rail, View menu and command palette without loading Atlas or losing the draft", async () => {
    const draft = "保留原对话草稿";
    await driver.type(draft);
    const paletteAtlas = "Array.from(document.querySelectorAll('.global-palette-item'))" +
      ".find(el => el.querySelector('.global-palette-item-label')?.textContent === '图谱')";
    for (const route of [
      [node("[data-builtin-app=atlas]")],
      [node("[data-app-menu=view]"), node("[data-menu-command=atlas]")],
      [node(".global-palette-trigger"), paletteAtlas],
    ]) {
      for (const step of route) await click(step);
      await warning();
      await click(cancel);
      await expect(visible(node("#agent-composer")) + " && " + node("#agent-composer") +
        ".value===" + JSON.stringify(draft), "Keep original chat and draft");
      assert.deepEqual(requests(), []);
    }
    return {requests: requests().length};
  });
  const locate = node("[data-workroom-locate-atlas]");
  const options = node(".workroom-file-options summary");
  const viewer = node("[data-modot-atlas-preview]") + "?.shadowRoot";
  await check("Cancel Locate in Atlas in the editor, then confirm with the same file selected", async () => {
    await click(node("[data-builtin-app=workbench]"));
    await click(node('.file-row[title="calc.py"]'));
    await click(options);
    await click(locate);
    await warning();
    await capture("entry");
    await click(cancel);
    await expect(visible(node(".workroom-text-editor .cm-content")) + " && " +
      node(".editor-toolbar") + ".innerText.includes('calc.py')", "Keep the current editor");
    assert.deepEqual(requests(), []);
    if (!await js(visible(locate))) await click(options);
    await click(locate);
    await warning();
    await click(confirm);
    await expect(viewer + "?.querySelector('.av-sym-node')?.textContent.includes('atlas_add_alpha')",
      "Locate calc.py on its function layer");
    assert.ok(requests().some(route => route.includes(item.endpoint + "/atlas-preview?")));
    return {firstFile: "calc.py", requests: requests().length};
  });
  await check("Refresh and return to the mounted graph without repeated confirmation", async () => {
    await click(viewer + "?.querySelector('[data-atlas-refresh]')");
    await showChat(item);
    await click(node("[data-builtin-app=atlas]"));
    await expect(visible(graph), "Return to the mounted Atlas page");
    assert.equal(await js("!!" + confirm), false);
  });
}}).catch(error => { console.error(error.stack); process.exitCode = 1; });
