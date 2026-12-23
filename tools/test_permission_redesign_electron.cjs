// 端到端离线 Electron 验收：权限档位与独立「沙箱草稿」开关解耦、设置页默认开关，
// 以及普通无项目会话在 full 档下调用 open_workroom_file 跨目录打开 .md 文件并在右侧栏默认渲染阅读。
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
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
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "modot-perm-redesign-"));
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const outsideDir = path.join(out, "outside-readme-worktree");
  fs.mkdirSync(outsideDir, { recursive: true });
  const outsideReadme = path.join(outsideDir, "README.md");
  const sibling = path.join(outsideDir, "unapproved.md");
  const largeReadme = path.join(outsideDir, "LARGE.md");
  fs.writeFileSync(
    outsideReadme,
    "# Modot 跨目录阅读测试\n\n| 功能 | 状态 |\n| --- | --- |\n| 跨目录标签页 | 已生效 |\n\n```js\nconsole.log('modot-ok');\n```\n",
    "utf8",
  );
  fs.writeFileSync(sibling, "# Unapproved sibling\n\nManual link opened cleanly.\n", "utf8");
  const fixtureLine = "这是用于验证超过 2 MiB 外部 Markdown 文件分页阅读的测试行内容。\n";
  const oldPageMarker = "上一版第二页标记";
  const firstLines = Math.ceil(76 * 1024 / Buffer.byteLength(fixtureLine));
  const largeContent = "# 超大外部 Markdown 分页验收\n\n" + fixtureLine.repeat(firstLines) + "\n" +
    oldPageMarker + "\n\n" + fixtureLine.repeat(32000 - firstLines) + "\n文件末尾标记。\n";
  fs.writeFileSync(largeReadme, largeContent, "utf8");
  assert.ok(fs.statSync(largeReadme).size > 2 * 1024 * 1024);

  const openResults = [];
  const shellResults = [];
  const shellGate = path.join(outsideDir, "finish.txt");
  const shellPrompt = "BACKGROUND_HOST_FIXTURE";
  const largePrompt = "LARGE_MD_FIXTURE";
  const manualLinkPrompt = "MANUAL_LINK_FIXTURE";
  const shellOutput = "host background finished";
  const provider = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ data: [{ id: "perm-fixture" }] }));
      return;
    }
    let payload = "";
    for await (const chunk of req) payload += chunk;
    const body = JSON.parse(payload);
    const hasToolResult = (body.messages || []).some(m => m.role === "tool");
    const shell = (body.messages || []).some(m => m.role === "user" && JSON.stringify(m.content).includes(shellPrompt));
    const large = (body.messages || []).some(m => m.role === "user" && JSON.stringify(m.content).includes(largePrompt));
    const manualLink = (body.messages || []).some(m => m.role === "user" && JSON.stringify(m.content).includes(manualLinkPrompt));
    if (manualLink) {
      const linkUrl = "file:///" + sibling.replace(/\\/g, "/");
      const content = `你可以直接点击打开：[手动打开外部说明](${linkUrl})`;
      if (body.stream) {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end("data: " + JSON.stringify({ id: "perm-fixture-link", choices: [{ index: 0, delta: { content }, finish_reason: "stop" }] }) + "\n\ndata: [DONE]\n\n");
        return;
      }
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ id: "perm-fixture-link", choices: [{ index: 0, message: { role: "assistant", content }, finish_reason: "stop" }] }));
      return;
    }
    if (!hasToolResult) {
      const toolCall = {
        id: shell ? "call_background_host_1" : large ? "call_open_large_1" : "call_open_readme_1",
        type: "function",
        function: shell ? {
          name: "run_project_shell",
          arguments: JSON.stringify({
            argv: [process.env.HARNESS_PYTHON || "python", "-c",
              "import time\nfrom pathlib import Path\nwhile not Path('finish.txt').exists():\n    time.sleep(0.02)\nprint(" + JSON.stringify(shellOutput) + ")"],
            cwd: outsideDir, timeout: 25, yield_time_ms: 0, await_result: true,
          }),
        } : {
          name: "open_workroom_file",
          arguments: JSON.stringify({ path: large ? largeReadme : outsideReadme }),
        },
      };
      if (body.stream) {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end(
          "data: " + JSON.stringify({
            id: "perm-fixture-1",
            choices: [{ index: 0, delta: { role: "assistant", tool_calls: [{ index: 0, ...toolCall }] }, finish_reason: "tool_calls" }],
          }) + "\n\ndata: [DONE]\n\n",
        );
        return;
      }
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({
        id: "perm-fixture-1",
        choices: [{ index: 0, message: { role: "assistant", content: "", tool_calls: [toolCall] }, finish_reason: "tool_calls" }],
      }));
      return;
    }
    for (const message of body.messages.filter(item => item.role === "tool")) {
      if (message.tool_call_id === "call_open_readme_1") openResults.push(message.content);
      if (message.tool_call_id === "call_background_host_1") shellResults.push(JSON.parse(message.content));
    }
    const content = shell ? "已收到后台命令回执。" : large
      ? `已打开大文件。[大文件原文](file:///${largeReadme.replace(/\\/g, "/")})`
      : "已在右侧新标签页为你打开 README.md。";
    if (body.stream) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " + JSON.stringify({
          id: "perm-fixture-2",
          choices: [{ index: 0, delta: { content }, finish_reason: "stop" }],
        }) + "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({
      id: "perm-fixture-2",
      choices: [{ index: 0, message: { role: "assistant", content }, finish_reason: "stop" }],
    }));
  });
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");

  const driver = new Driver({
    exe,
    out,
    entry: __filename,
    env: {
      HARNESS_DATA: path.join(out, "data"),
      HARNESS_BASE_URL: "http://127.0.0.1:" + provider.address().port + "/v1",
      HARNESS_MODEL: "perm-fixture",
      HARNESS_API_KEY: "local-fixture",
      HARNESS_PYTHON: process.env.HARNESS_PYTHON,
      HARNESS_GIT: process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });
  const js = expr => driver.evaluate(expr);
  const visitAtlas = async () => {
    const firstVisit = await js("!document.querySelector('[data-surface=atlas]')");
    await js("document.querySelector('[data-builtin-app=atlas]').click()");
    if (firstVisit) {
      await wait(() => js("document.querySelector('[data-atlas-entry-confirm]')?.checkVisibility()"));
      await js("document.querySelector('[data-atlas-entry-confirm]').click()");
    }
    await wait(() => js("document.querySelector('[data-surface=atlas]')?.checkVisibility()"));
  };
  const returnToChat = async () => {
    await js("document.querySelector('.application-rail-brand').click()");
    await wait(() => js("document.querySelector('[data-surface=agent]')?.checkVisibility()"));
  };
  const sidebarState = id => js(`document.querySelector('[data-conversation-id="${id}"] .sidebar-status-dot')?.dataset.state`);
  const api = async (route, body) => {
    const res = await driver.request(route, body);
    assert.equal(res.status, 200, route + ": " + JSON.stringify(res.body));
    return res.body;
  };

  try {
    await driver.start();
    await wait(() => js("!!document.querySelector('.new-conversation-setup') && !!document.querySelector('#cgatesel')"));

    // 1. 新会话默认 sandboxDraft 为关闭，点击权限菜单可独立开关「沙箱草稿」且不改变权限档位。
    const initState = await js(`(() => ({
      policy: document.querySelector('#cgatesel')?.dataset.policy,
      sandbox: document.querySelector('#cgatesel')?.dataset.sandboxDraft ?? null,
    }))()`);
    assert.equal(initState.policy, "ask");
    assert.equal(initState.sandbox, null);

    await js("document.querySelector('#cgatesel').click()");
    await wait(() => js("!!document.querySelector('button[data-sandbox-toggle=true]')"));
    await js("document.querySelector('button[data-sandbox-toggle=true]').click()");
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.sandboxDraft === 'true' && !!document.querySelector('.composer-sandbox-pill')"));
    assert.equal(await js("document.querySelector('#cgatesel')?.dataset.policy"), "ask");
    // 关闭沙箱草稿回到默认关闭状态
    await js("document.querySelector('button[data-sandbox-toggle=true]').click()");
    await wait(() => js("!document.querySelector('#cgatesel')?.dataset.sandboxDraft && !document.querySelector('.composer-sandbox-pill')"));
    console.log("PASS composer independent sandboxDraft toggle works without changing mode");

    // 2. 设置页 → 权限包含「默认开启沙箱草稿」开关且可读写后端配置。
    await js("document.querySelector('.application-settings-trigger').click()");
    await wait(() => js("!!document.querySelector('#tab-permissions')"));
    await js("document.querySelector('#tab-permissions').click()");
    await wait(() => js("!!document.querySelector('[data-setting-item=\"sandbox-draft\"] input[type=\"checkbox\"]')"));
    const defaultCheckedBefore = await js("document.querySelector('[data-setting-item=\"sandbox-draft\"] input[type=\"checkbox\"]').checked");
    assert.equal(defaultCheckedBefore, false);
    await js("document.querySelector('[data-setting-item=\"sandbox-draft\"] input[type=\"checkbox\"]').click()");
    await wait(async () => (await api("/api/v2/permissions")).sandboxDraft === true, 8000);
    await wait(() => js("(() => { const el = document.querySelector('[data-setting-item=\"sandbox-draft\"] input[type=\"checkbox\"]'); return !!el && !el.disabled && el.checked === true; })()"), 8000);
    await js("document.querySelector('[data-setting-item=\"sandbox-draft\"] input[type=\"checkbox\"]').click()");
    await wait(async () => (await api("/api/v2/permissions")).sandboxDraft === false, 8000);
    await wait(() => js("(() => { const el = document.querySelector('[data-setting-item=\"sandbox-draft\"] input[type=\"checkbox\"]'); return !!el && !el.disabled && el.checked === false; })()"), 8000);
    await js("document.querySelector('.settings-dialog header button').click()");
    await wait(() => js("!document.querySelector('.settings-dialog')"));
    console.log("PASS Settings -> Permissions default sandboxDraft switch persists cleanly");

    // 3. 创建一条普通无项目会话（完全访问权限 + sandboxDraft=false），在会话里独立验证沙箱草稿开关落盘。
    const created = await api("/api/v2/conversations/threads", {
      title: "跨目录打开 README 测试",
      projectId: null,
      workFolder: true,
      permissionMode: "full",
      confirmFullAccess: true,
      sandboxDraft: false,
    });
    const permRoute = "/api/v2/conversations/threads/" + encodeURIComponent(created.id) + "/permissions";
    const createdPerm = await api(permRoute);
    assert.equal(createdPerm.mode, "full");
    assert.equal(createdPerm.sandboxDraft, false);

    // 选中这条会话
    await wait(() => js(`Array.from(document.querySelectorAll('.chat-list-item, .sidebar-thread, button')).some(b => b.textContent?.includes('跨目录打开 README 测试'))`), 10000);
    await js(`(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes('跨目录打开 README 测试'));
      btn?.click();
    })()`);
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'full'"), 10000);

    // 在 full 档会话中临时打开再关闭沙箱草稿，不触发重新确认也不改变 full 档位。
    await js("document.querySelector('#cgatesel').click()");
    await wait(() => js("!!document.querySelector('button[data-sandbox-toggle=true]')"));
    await js("document.querySelector('button[data-sandbox-toggle=true]').click()");
    await wait(async () => (await api(permRoute)).sandboxDraft === true, 8000);
    await wait(() => js("(() => { const el = document.querySelector('button[data-sandbox-toggle=true]'); return !!el && !el.disabled && el.getAttribute('aria-checked') === 'true'; })()"), 8000);
    await js("document.querySelector('button[data-sandbox-toggle=true]').click()");
    await wait(async () => (await api(permRoute)).sandboxDraft === false, 8000);
    await wait(() => js("(() => { const el = document.querySelector('button[data-sandbox-toggle=true]'); return !!el && !el.disabled && el.getAttribute('aria-checked') === 'false'; })()"), 8000);
    await js("document.querySelector('#cgatesel').click()");
    assert.equal((await api(permRoute)).mode, "full");
    console.log("PASS active full-mode chat toggles sandboxDraft independently without losing full mode");

    // 4. 发送消息让模型调用 open_workroom_file 打开项目外 README.md，验证右侧栏新标签页打开且默认渲染 Markdown！
    await js(`(() => {
      const box = document.querySelector('#agent-composer');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(box, '帮我在新标签页打开这个md文件');
      box.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await wait(() => js("(() => { const b = document.querySelector('#go'); if (!b || b.disabled) return false; b.click(); return true; })()"), 10000);

    // 等待右侧栏出现渲染好的 Markdown 文件阅读视图！
    await wait(() => js(`(() => {
      const pane = document.querySelector('.linked-file-review');
      if (!pane) return false;
      const h1 = pane.querySelector('.linked-file-markdown h1');
      const td = pane.querySelector('.linked-file-markdown table td');
      return !!h1 && h1.textContent.includes('Modot 跨目录阅读测试') && !!td;
    })()`), 20000);

    // 验证「查看源码」↔「渲染阅读」切换按钮正常工作！
    const toggleToSource = await js(`(() => {
      const btn = Array.from(document.querySelectorAll('.linked-file-header-actions button')).find(b => b.textContent.trim() === '查看源码');
      if (!btn) return false;
      btn.click();
      return true;
    })()`);
    assert.equal(toggleToSource, true, "Expected '查看源码' toggle button on Markdown tab");
    await wait(() => js("!!document.querySelector('.linked-file-review .cm-editor')"), 10000);

    const toggleBack = await js(`(() => {
      const btn = Array.from(document.querySelectorAll('.linked-file-header-actions button')).find(b => b.textContent.trim() === '渲染阅读');
      if (!btn) return false;
      btn.click();
      return true;
    })()`);
    assert.equal(toggleBack, true, "Expected '渲染阅读' toggle button in source mode");
    await wait(() => js("!!document.querySelector('.linked-file-markdown h1')"), 10000);
    console.log("PASS cross-directory open_workroom_file opens rendered Markdown tab with source toggle in ordinary full-mode chat");

    // 5. 在 ask 档普通会话下调用 open_workroom_file：弹窗显示「批准这一次 / 本会话允许 / 拒绝原因输入框」，点击「本会话允许」后打开渲染视图！
    const askChat = await api("/api/v2/conversations/threads", {
      title: "ask档本会话允许验收",
      projectId: null,
      workFolder: true,
      permissionMode: "ask",
      sandboxDraft: false,
    });
    await wait(() => js(`Array.from(document.querySelectorAll('button')).some(b => b.textContent?.includes('ask档本会话允许验收'))`), 10000);
    await js(`(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes('ask档本会话允许验收'));
      btn?.click();
    })()`);
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'ask'"), 10000);
    await js(`(() => {
      const box = document.querySelector('#agent-composer');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(box, '在 ask 档也帮我打开这个 md');
      box.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await wait(() => js("(() => { const b = document.querySelector('#go'); if (!b || b.disabled) return false; b.click(); return true; })()"), 10000);
    await wait(() => js(`(() => {
      const card = document.querySelector('.composer-approval');
      if (!card) return false;
      const allowSession = card.querySelector('button.approval-allow-session');
      const noteInput = card.querySelector('input.composer-approval-note');
      return !!allowSession && !allowSession.disabled && !!noteInput;
    })()`), 15000);
    await visitAtlas();
    await wait(async () => (await sidebarState(askChat.id)) === "waiting");
    await returnToChat();
    await js("document.querySelector('.composer-approval button.approval-allow-session').click()");
    await wait(() => js(`(() => {
      const pane = document.querySelector('.side-tab-body:not([hidden]) .linked-file-review');
      const h1 = pane?.querySelector('.linked-file-markdown h1');
      return !!h1 && h1.textContent.includes('Modot 跨目录阅读测试');
    })()`), 20000);
    console.log("PASS ask-mode approval card shows session-grant + deny-note input and opens rendered Markdown tab on Allow for session");

    // 6. 单次批准打开同一个文件的右栏，读取内容后才给工具回执。
    const onceTitle = "ask档单次打开验收";
    const onceChat = await api("/api/v2/conversations/threads", {
      title: onceTitle, projectId: null, workFolder: true, permissionMode: "ask",
    });
    await wait(() => js(`(() => {
      const button = [...document.querySelectorAll('button')].find(b => b.textContent?.includes(${JSON.stringify(onceTitle)}));
      if (!button) return false;
      button.click();
      return true;
    })()`), 10000);
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'ask' && !document.querySelector('.side-tab-body:not([hidden]) .linked-file-review')"));
    const beforeOnce = openResults.length;
    await js(`(() => {
      const box = document.querySelector('#agent-composer');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(box, '只批准一次打开这个 Markdown 文件');
      box.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await wait(() => js("(() => { const b = document.querySelector('#go'); if (!b || b.disabled) return false; b.click(); return true; })()"), 10000);
    await wait(() => js(`(() => {
      const button = [...document.querySelectorAll('.composer-approval button')]
        .find(b => b.textContent.trim() === '批准这一次');
      if (!button || button.disabled) return false;
      button.click();
      return true;
    })()`), 15000);
    await wait(() => js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-markdown h1')?.textContent.includes('Modot 跨目录阅读测试')"), 20000);
    await wait(() => openResults.length > beforeOnce, 10000);
    assert.match(String(openResults.at(-1)), /"workroomTabOpened"\s*:\s*true/);
    await js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-header-actions button').click()");
    await wait(() => js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-review .cm-content')?.textContent.includes(\"console.log('modot-ok');\")"), 10000);

    const oncePolicy = await api("/api/v2/conversations/threads/" + encodeURIComponent(onceChat.id) + "/permissions");
    const approved = oncePolicy.requests.find(row => row.state === "consumed");
    assert.ok(approved);
    const query = new URLSearchParams({
      conversationId: onceChat.id, path: sibling, resourceId: "local", scopeRevision: "local:" + approved.id,
    });
    assert.equal((await driver.request("/api/v2/workroom/linked-file?" + query)).status, 404,
      "the once approval must not let the user open a sibling file without asking");
    query.delete("resourceId");
    query.delete("scopeRevision");
    query.set("path", outsideReadme);
    assert.equal((await driver.request("/api/v2/workroom/linked-file?" + query)).status, 404,
      "the exact path still needs an approval for a new open request");
    console.log("PASS one-time approval displays the exact Markdown and confirms the tool without creating a folder grant");

    const shellChat = await api("/api/v2/conversations/threads", {
      title: "后台宿主命令验收", projectId: null, workFolder: true, permissionMode: "full",
      confirmFullAccess: true, sandboxDraft: false,
    });
    await wait(() => js(`(() => {
      const button = [...document.querySelectorAll('button')].find(b => b.textContent?.includes('后台宿主命令验收'));
      if (!button) return false;
      button.click();
      return true;
    })()`), 10000);
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'full'"));
    await driver.type(shellPrompt);
    await wait(() => js("(() => { const b = document.querySelector('#go'); if (!b || b.disabled) return false; b.click(); return true; })()"), 10000);
    const started = await wait(() => shellResults.find(result => result.background === true), 15000);
    assert.ok(started.operationId && started.awaitResult, started);
    assert.ok(!fs.existsSync(shellGate), "The tool must return while the real command is still waiting");
    await visitAtlas();
    fs.writeFileSync(shellGate, "finish", "utf8");
    const eventRoute = "/api/v2/conversations/threads/" + encodeURIComponent(shellChat.id) + "/events";
    const terminal = await wait(async () => (await api(eventRoute + "?tail=1&limit=500")).events.find(
      row => row.backgroundProcess && row.operationId === started.operationId && row.checkState === "completed"), 12000);
    assert.equal(terminal.state, "completed");
    await wait(async () => (await sidebarState(shellChat.id)) === "unread", 15000);
    await returnToChat();
    await wait(async () => !(await sidebarState(shellChat.id)), 10000);
    console.log("PASS switching to Atlas preserves pending approval and unread background completion");
    console.log("PASS an external host command returns a background receipt before exit and publishes its own terminal result");

    // 8. 超过 2 MiB 的大外部 Markdown 文件在右栏自动进入分页渲染预览，并支持点击「继续加载更多」。
    await api("/api/v2/conversations/threads", {
      title: "大外部MD分页验收", projectId: null, workFolder: true, permissionMode: "full",
      confirmFullAccess: true, sandboxDraft: false,
    });
    await wait(() => js(`(() => {
      const button = [...document.querySelectorAll('button')].find(b => b.textContent?.includes('大外部MD分页验收'));
      if (!button) return false;
      button.click();
      return true;
    })()`), 10000);
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'full'"));
    await driver.type(largePrompt);
    await wait(() => js("(() => { const b = document.querySelector('#go'); if (!b || b.disabled) return false; b.click(); return true; })()"), 10000);
    await wait(() => js(`(() => {
      const pane = document.querySelector('.side-tab-body:not([hidden]) .linked-file-review');
      return !!pane?.querySelector('.linked-file-markdown h1')?.textContent.includes('超大外部 Markdown 分页验收')
        && !!pane?.querySelector('.linked-file-paging button');
    })()`), 20000);
    const beforePagingText = await js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-paging span')?.textContent || ''");
    await js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-paging button').click()");
    await wait(() => js(`(() => {
      const current = document.querySelector('.side-tab-body:not([hidden]) .linked-file-paging span')?.textContent || '';
      return current && current !== ${JSON.stringify(beforePagingText)};
    })()`), 10000);
    console.log("PASS >2 MiB external Markdown renders via paging and loads additional pages cleanly");

    // 复制走真实的链接菜单，替换剪贴板写入仅为保护当前用户的剪贴板。
    await js(`Object.defineProperty(navigator.clipboard, "writeText", { configurable: true,
      value: async text => {
        const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
        window.__copiedLargeFileHash = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
      },
    })`);
    await wait(() => js(`(() => {
      const link = [...document.querySelectorAll("a")].find(a => a.textContent === "大文件原文");
      if (!link) return false;
      link.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true }));
      return true;
    })()`), 10000);
    await wait(() => js(`(() => {
      const copy = [...document.querySelectorAll(".resource-link-menu button")]
        .find(button => !button.disabled && button.textContent.trim() === "复制文件内容");
      if (!copy) return false;
      copy.click();
      return true;
    })()`), 10000);
    const copiedHash = await wait(() => js("window.__copiedLargeFileHash"), 25000);
    assert.equal(copiedHash, createHash("sha256").update(largeContent, "utf8").digest("hex"));
    console.log("PASS copying a paged Markdown link copies the full file through the last byte");

    await wait(() => js(`document.querySelector(".side-tab-body:not([hidden]) .linked-file-markdown")
      ?.textContent.includes(${JSON.stringify(oldPageMarker)})`), 10000);
    fs.writeFileSync(largeReadme, "# 外部 Markdown 更新后的版本\n\n" + fixtureLine.repeat(32000), "utf8");
    await js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-paging button').click()");
    await wait(() => js("!!document.querySelector('.side-tab-body:not([hidden]) .linked-file-paging [role=alert]')"), 10000);
    await wait(() => js(`(() => {
      const retry = [...document.querySelectorAll(".side-tab-body:not([hidden]) .linked-file-review button")]
        .find(button => !button.disabled && button.textContent.trim() === "重新读取");
      if (!retry) return false;
      retry.click();
      return true;
    })()`), 10000);
    await wait(() => js(`(() => {
      const visible = document.querySelector(".side-tab-body:not([hidden]) .linked-file-markdown");
      return visible?.querySelector("h1")?.textContent === "外部 Markdown 更新后的版本"
        && !visible.textContent.includes(${JSON.stringify(oldPageMarker)});
    })()`), 10000);
    console.log("PASS a changed paged file reloads from page one without mixing versions");

    // 9. ask 档下用户手动点击聊天正文中的外部文件链接：弹出内联确认菜单，点击「仅打开这一次」后直接右栏渲染打开。
    await api("/api/v2/conversations/threads", {
      title: "ask手点外部链接验收", projectId: null, workFolder: true, permissionMode: "ask",
    });
    await wait(() => js(`(() => {
      const button = [...document.querySelectorAll('button')].find(b => b.textContent?.includes('ask手点外部链接验收'));
      if (!button) return false;
      button.click();
      return true;
    })()`), 10000);
    await wait(() => js("document.querySelector('#cgatesel')?.dataset.policy === 'ask'"));
    await driver.type(manualLinkPrompt);
    await wait(() => js("(() => { const b = document.querySelector('#go'); if (!b || b.disabled) return false; b.click(); return true; })()"), 10000);
    await wait(() => js(`(() => {
      const link = [...document.querySelectorAll('a')].find(a => a.textContent?.includes('手动打开外部说明'));
      if (!link) return false;
      link.click();
      return true;
    })()`), 15000);
    await wait(() => js("!!document.querySelector('.resource-link-approval button.resource-link-approve-primary')"), 10000);
    await js("document.querySelector('.resource-link-approval button.resource-link-approve-primary').click()");
    await wait(() => js("document.querySelector('.side-tab-body:not([hidden]) .linked-file-markdown h1')?.textContent.includes('Unapproved sibling')"), 15000);
    console.log("PASS manual click on external link in ask mode offers inline confirmation and opens rendered Markdown tab");
  } finally {
    await driver.close().catch(() => driver.abort());
    provider.closeAllConnections();
    await new Promise(resolve => provider.close(resolve));
    console.log(out);
  }
}
