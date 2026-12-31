// Start an isolated desktop and capture only the requests to a local provider.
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

async function run() {
  const { Driver, wait } = require("./electron_cdp.cjs");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "modot-first-attachments-"));
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const requests = [];
  const provider = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({data: [{ id: "attachment-fixture" }]}));
      return;
    }
    let payload = "";
    for await (const chunk of req) payload += chunk;
    const body = JSON.parse(payload);
    requests.push(body);
    const content = "Attachment fixture finished.";
    if (body.stream) {
      res.writeHead(200, {"Content-Type": "text/event-stream"});
      res.end("data: " + JSON.stringify({id: "attachment-fixture",
        choices: [{index: 0, delta: {content}, finish_reason: "stop"}]}) + "\n\ndata: [DONE]\n\n");
      return;
    }
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({id: "attachment-fixture",
      choices: [{index: 0, message: {role: "assistant", content}, finish_reason: "stop"}]}));
  });
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  const driver = new Driver({exe, out, entry: __filename, env: {
    HARNESS_DATA: path.join(out, "data"),
    HARNESS_BASE_URL: "http://127.0.0.1:" + provider.address().port + "/v1",
    HARNESS_MODEL: "attachment-fixture",
    HARNESS_API_KEY: "local-fixture",
    HARNESS_PYTHON: process.env.HARNESS_PYTHON,
    HARNESS_GIT: process.env.HARNESS_GIT,
    HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT,
    HARNESS_ATTACHMENT_COUNT: "5",
    HARNESS_ATTACHMENT_TOTAL_BYTES: "8192",
    PYTHONDONTWRITEBYTECODE: "1",
  }});
  const firstQuestion = "FIRST_ATTACHMENT_FIXTURE Compare the three selected files.";
  const threads = "/api/v2/conversations/threads";
  const names = ["fixture-accepted.txt", "fixture-unavailable.txt", "fixture-not-attempted.txt"];
  const files = names.map(name => {
    const filename = path.join(out, name);
    fs.writeFileSync(filename, name + "\n");
    return filename;
  });
  const request = async endpoint => {
    const result = await driver.request(endpoint);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    return result.body;
  };
  const js = expression => driver.evaluate(expression);
  const pasteText = (text, start, end) => js(`(() => {
    const composer = document.querySelector("#agent-composer");
    composer.setSelectionRange(${start}, ${end});
    const data = new DataTransfer();
    data.setData("text/plain", ${JSON.stringify(text)});
    return !composer.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: data}));
  })()`);
  const submit = () => wait(() => js(`(() => {
    const button = document.querySelector("#go");
    if (!button || button.disabled) return false;
    button.click();
    return true;
  })()`), 10000);
  let moved = false;
  try {
    await driver.start();
    await wait(() => js("!!document.querySelector('.new-conversation-setup')"));
    const {root: document} = await driver.page.call("DOM.getDocument");
    const {nodeId} = await driver.page.call("DOM.querySelector", {
      nodeId: document.nodeId,
      selector: 'input[type="file"]',
    });
    assert.notEqual(nodeId, 0);
    await driver.page.call("DOM.setFileInputFiles", {nodeId, files});
    await wait(() => js("document.querySelectorAll('.new-conversation-setup .attachment-name').length === 3"));
    await driver.type(firstQuestion);
    fs.renameSync(files[1], files[1] + ".moved");
    moved = true;
    await submit();
    const created = await wait(async () => (await request(threads)).threads.find(thread => thread.title === firstQuestion));
    const attachmentRoute = threads + "/" + created.id + "/attachments";
    const attachments = async () => (await request(attachmentRoute)).attachments;
    await wait(() => js(`document.querySelector("#composer-feedback")?.textContent.includes(${JSON.stringify(names[1])})`));
    assert.equal(await js('document.querySelector("#agent-composer").value'), firstQuestion);
    const partiallyReady = await attachments();
    assert.deepEqual(partiallyReady.map(item => item.name), [names[0]]);
    assert.equal(partiallyReady[0].storage, "local_reference");
    assert.equal(requests.length, 0, "do not send the first question with missing attachments");

    fs.renameSync(files[1] + ".moved", files[1]);
    moved = false;
    await submit();
    await wait(() => requests.length);
    assert.equal(requests.length, 1);
    const wire = JSON.stringify(requests[0].messages);
    assert.ok(wire.includes(firstQuestion));
    for (const name of names) assert.ok(wire.includes(name), name + " absent from first request");
    const ready = await attachments();
    assert.deepEqual(ready.map(item => item.name), names);
    assert.ok(ready.every(item => item.storage === "local_reference"));
    assert.equal(ready[0].id, partiallyReady[0].id, "retry must reuse the accepted attachment");
    console.log("PASS first attachment failure preserves draft; retry sends all three and reuses the accepted ID");

    await wait(() => js("document.body.innerText.includes('Attachment fixture finished.')"));

    // 1. 验证助手消息底部操作栏默认常驻显示，且紧跟在底部元信息（时间戳/模型/用量）后面而非飘到最右侧。
    const metaLayout = await wait(() => js(`(() => {
      const row = document.querySelector(".conversation-message-meta-row");
      const footer = row?.querySelector(".conversation-message-footer");
      const side = row?.querySelector(".conversation-message-side");
      if (!row || !footer || !side) return null;
      const style = getComputedStyle(side);
      const rowRect = row.getBoundingClientRect();
      const footerRect = footer.getBoundingClientRect();
      const sideRect = side.getBoundingClientRect();
      if (!footerRect.width || !sideRect.width) return null;
      return {
        opacity: parseFloat(style.opacity),
        pointerEvents: style.pointerEvents,
        gapFromFooter: sideRect.left - footerRect.right,
        rightSlack: rowRect.right - sideRect.right,
      };
    })()`), 10000);
    assert.ok(metaLayout.opacity >= 0.6, "message action bar must stay visible without hover: " + JSON.stringify(metaLayout));
    assert.equal(metaLayout.pointerEvents, "auto");
    assert.ok(metaLayout.gapFromFooter >= -2 && metaLayout.gapFromFooter <= 40, "action bar must sit right after footer metadata: " + JSON.stringify(metaLayout));
    console.log("PASS message action bar stays visible right after footer metadata", JSON.stringify(metaLayout));

    // 2. 验证粘贴 PNG 图片在 CSP 下可正常显示胶囊缩略图，点开大图弹窗无裂图报错。
    const pngBase64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGP8lKbJgA0wYRUdtBIAMaYBkYAubuEAAAAASUVORK5CYII=";
    const pastedPng = await js(`(() => {
      const composer = document.querySelector("#agent-composer");
      const bytes = Uint8Array.from(atob(${JSON.stringify(pngBase64)}), c => c.charCodeAt(0));
      const file = new File([bytes], "pasted-shot.png", {type: "image/png"});
      const data = new DataTransfer();
      data.items.add(file);
      return !composer.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: data}));
    })()`);
    assert.equal(pastedPng, true);
    const thumbLoaded = await wait(() => js(`(() => {
      const img = document.querySelector('.legacy-composer .message-attachment[data-kind="image"]:not([data-pending="true"]) button.attachment-thumbnail img');
      return img && img.complete && img.naturalWidth === 8 && img.naturalHeight === 8 ? img.src : null;
    })()`), 10000);
    assert.ok(thumbLoaded, "pasted PNG thumbnail must load without CSP block");
    await js("document.querySelector('.legacy-composer .message-attachment[data-kind=\"image\"]:not([data-pending=\"true\"]) button.attachment-thumbnail').click()");
    const fullLoaded = await wait(() => js(`(() => {
      const dialog = document.querySelector('dialog.is-floating-viewer[open]');
      const img = dialog?.querySelector('.image-viewport img');
      const dock = dialog?.querySelector('.image-floating-dock');
      const alert = dialog?.querySelector('[role="alert"]');
      if (alert) return {error: alert.textContent};
      if (!dialog || !img || !dock || !img.complete || img.naturalWidth !== 8) return null;
      const dialogStyle = getComputedStyle(dialog);
      const dockRect = dock.getBoundingClientRect();
      return {
        ok: true,
        src: img.src,
        backgroundColor: dialogStyle.backgroundColor,
        borderTopWidth: dialogStyle.borderTopWidth,
        hasHeader: !!dialog.querySelector('header'),
        dockNearBottom: dockRect.bottom > window.innerHeight * 0.65,
      };
    })()`), 10000);
    assert.equal(fullLoaded.ok, true, "pasted PNG full preview must load cleanly: " + JSON.stringify(fullLoaded));
    assert.equal(fullLoaded.backgroundColor, "rgba(0, 0, 0, 0)", "floating image viewer must be frameless and transparent");
    assert.equal(fullLoaded.borderTopWidth, "0px");
    assert.equal(fullLoaded.hasHeader, false, "floating image viewer must not render a boxed modal header");
    assert.equal(fullLoaded.dockNearBottom, true, "floating controls dock must sit near the bottom");
    await js("document.querySelector('dialog.is-floating-viewer[open] .image-floating-close').click()");
    await wait(() => js("!document.querySelector('dialog.is-floating-viewer[open]')"));
    await js("document.querySelector('.legacy-composer .message-attachment[data-kind=\"image\"] .attachment-remove').click()");
    await wait(() => js("!document.querySelector('.legacy-composer .message-attachment[data-kind=\"image\"]')"));
    console.log("PASS pasted PNG thumbnail and frameless floating preview render cleanly under CSP");

    // 3. 验证复制渲染态 HTML（含标题、表格、代码块和语言标签/复制按钮）粘贴后自动还原为 GFM Markdown 并正确排版预览。
    const copiedSource = 'message = """first  \n\n\nlast"""';
    const richHtml = [
      "<h1>附件与会话资料改造</h1>",
      "<h2>1. 分支与合并方式</h2>",
      "<table><thead><tr><th>项</th><th>值</th></tr></thead><tbody>",
      "<tr><td>分支</td><td>gemini/preview-and-message-actions</td></tr>",
      "<tr><td>状态</td><td>已验证</td></tr>",
      "</tbody></table>",
      "<div><div>powershell</div><button>复制</button><pre><code class=\"language-powershell\"># 方式一：两个分支一起合（推荐）\ngit checkout master\ngit merge --ff-only feature\n</code></pre></div>",
      "<h2>Example</h2><pre><code class=\"language-python\">" + copiedSource + "\n</code></pre>",
      "<ul>" + Array.from({length: 14}, (_, i) => `<li>变更说明条目 ${i + 1}</li>`).join("") + "</ul>",
    ].join("");
    const flattenedPlain = [
      "附件与会话资料改造",
      "1. 分支与合并方式 项 值 分支 gemini/preview-and-message-actions 状态 已验证",
      "powershell",
      "# 方式一：两个分支一起合（推荐）",
      "git checkout master",
      "git merge --ff-only feature",
      "Example",
      copiedSource,
      ...Array.from({length: 14}, (_, i) => `变更说明条目 ${i + 1}`),
    ].join("\n");
    const pastedRich = await js(`(() => {
      const composer = document.querySelector("#agent-composer");
      const data = new DataTransfer();
      data.setData("text/plain", ${JSON.stringify(flattenedPlain)});
      data.setData("text/html", ${JSON.stringify(richHtml)});
      return !composer.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: data}));
    })()`);
    assert.equal(pastedRich, true);
    await wait(() => js(`Array.from(document.querySelectorAll('.legacy-composer .message-attachment:not([data-pending="true"]) .attachment-name')).some(el => el.textContent === '附件与会话资料改造.md')`), 10000);
    await js(`Array.from(document.querySelectorAll('.legacy-composer .message-attachment:not([data-pending="true"])')).find(el => el.querySelector('.attachment-name')?.textContent === '附件与会话资料改造.md').querySelector('.attachment-meta').click()`);
    const mdPreview = await wait(() => js(`(() => {
      const box = document.querySelector('dialog.legacy-tool-dialog[open] .attachment-text-preview.md');
      if (!box) return null;
      return {
        hasH1: !!box.querySelector('h1'),
        tableCells: box.querySelectorAll('table th, table td').length,
        hasCode: !!box.querySelector('pre code'),
        leakedCopyBtn: box.textContent.includes('复制\\n'),
      };
    })()`), 10000);
    assert.equal(mdPreview.hasH1, true);
    assert.equal(mdPreview.tableCells, 6, "GFM table must render all 6 cells: " + JSON.stringify(mdPreview));
    assert.equal(mdPreview.hasCode, true);
    assert.equal(mdPreview.leakedCopyBtn, false);
    const actions = "dialog.legacy-tool-dialog[open] .attachment-preview-actions button";
    const labels = await js(`Array.from(document.querySelectorAll('${actions}'), b => b.textContent.trim())`);
    const raw = labels.findIndex(name => ["查看原文", "Raw source"].includes(name));
    assert.ok(raw >= 0, JSON.stringify(labels));
    await js(`document.querySelectorAll('${actions}')[${raw}].click()`);
    const rawMarkdown = await wait(() => js("document.querySelector('dialog.legacy-tool-dialog[open] .attachment-raw-preview')?.textContent"));
    assert.ok(!rawMarkdown.includes("\npowershell\n"), "A copied language badge belongs on the code fence");
    assert.ok(rawMarkdown.includes("## Example\n\n```python\n" + copiedSource + "\n```"),
      "Headings and whitespace inside copied code must survive the HTML conversion");
    await js("document.querySelector('dialog.legacy-tool-dialog[open] .tool-title-close').click()");
    await wait(() => js("!document.querySelector('dialog.legacy-tool-dialog[open]')"));
    await js(`Array.from(document.querySelectorAll('.legacy-composer .message-attachment')).find(el => el.querySelector('.attachment-name')?.textContent === '附件与会话资料改造.md').querySelector('.attachment-remove').click()`);
    await wait(() => js(`!Array.from(document.querySelectorAll('.legacy-composer .attachment-name')).some(el => el.textContent === '附件与会话资料改造.md')`));
    console.log("PASS rich HTML clipboard converts to GFM Markdown with real table/code rendering", JSON.stringify(mdPreview));

    const clipboardNames = ["Small Clipboard Direct.md", "Small Clipboard Stream.md"];
    const clipboardDocuments = clipboardNames.map(name =>
      "# " + name.slice(0, -3) + "\n\n" + "Markdown fixture. ".repeat(320).trimEnd());
    for (const document of clipboardDocuments) assert.equal(await pasteText(document, 0, 0), true);
    const clipboardItems = await wait(async () => {
      const items = (await attachments()).filter(item => clipboardNames.includes(item.name));
      return items.length === 2 ? items : null;
    });
    assert.deepEqual(clipboardItems.map(item => item.name), clipboardNames);
    const registry = JSON.parse(fs.readFileSync(path.join(out, "data", "runs", "workbench", "registry.json"), "utf8"));
    const stored = registry.threads[created.id].attachments;
    assert.notEqual(stored[clipboardItems[0].id].storage, "streamed_copy", "Ordinary small paste keeps the fast path");
    assert.equal(stored[clipboardItems[1].id].storage, "streamed_copy", "Paste over the direct byte quota uses streaming");
    for (const [index, item] of clipboardItems.entries()) {
      assert.equal(fs.readFileSync(path.join(stored[item.id].path, item.name), "utf8"), clipboardDocuments[index]);
      const remove = "document.querySelector('.legacy-composer [data-attachment-id=\"" + item.id + "\"] .attachment-remove')";
      await wait(() => js("!!" + remove + " && !" + remove + ".disabled"));
      await js(remove + ".click()");
      await wait(() => js("!" + remove));
    }
    await wait(async () => (await attachments()).length === names.length);
    console.log("PASS a second small paste streams when the direct quota is exhausted, with both originals intact");

    const before = "请看旧内容结束";
    const edited = "请看后来修改的内容结束";
    const markdown = "# Restore Clipboard\n\n" + "Markdown fixture. ".repeat(300);
    await driver.type(before);
    assert.equal(await pasteText(markdown, 2, 5), true);
    await wait(() => js("!!document.querySelector('.ui-toast-action')"));
    await driver.type(edited);
    await js("document.querySelector('.ui-toast-action').click()");
    await wait(() => js(`document.querySelector("#agent-composer").value === ${JSON.stringify(edited + "\n\n" + markdown)}`));
    assert.deepEqual((await attachments()).map(item => item.name), names);
    console.log("PASS Markdown undo preserves later draft edits and removes the converted attachment");

    const filler = await driver.request(attachmentRoute, { name: "fixture-capacity.txt", data: "VEVTVA==" });
    assert.equal(filler.status, 200);
    const secondFiller = await driver.request(attachmentRoute, { name: "fixture-capacity-2.txt", data: "VEVTVA==" });
    assert.equal(secondFiller.status, 200);
    const rejectedMarkdown = "# Rejected Clipboard\n\n" + "Markdown fixture. ".repeat(300);
    await driver.type(before);
    assert.equal(await pasteText(rejectedMarkdown, 2, 5), true);
    await wait(() => js(`document.querySelector("#agent-composer").value === ${JSON.stringify(before.slice(0, 2) + rejectedMarkdown + before.slice(5))}`));
    assert.ok(await js("Array.from(document.querySelectorAll('.ui-toast[data-tone=danger]')).some(toast => toast.textContent.includes('Rejected Clipboard.md'))"));
    assert.deepEqual((await attachments()).map(item => item.name),
      [...names, "fixture-capacity.txt", "fixture-capacity-2.txt"]);
    assert.equal(requests.length, 1);
    console.log("PASS Markdown upload failure restores the clipboard text and reports the failed filename");
  } finally {
    if (moved) fs.renameSync(files[1] + ".moved", files[1]);
    await driver.close().catch(() => driver.abort());
    provider.closeAllConnections();
    await new Promise(resolve => provider.close(resolve));
    console.log(out);
  }
}
