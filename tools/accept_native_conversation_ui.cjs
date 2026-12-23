const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { randomUUID } = require("node:crypto");

module.exports = async ({ win, js, wait, click, input, request, out, passed, baseUrl, setFixture }) => {
  const base = "/api/v2/conversations/threads";
  const draft = "这段未发送草稿在切换模型和返回设置后仍应保留。";
  const modelButton = "document.querySelector('.composer-model > button')";
  const progressButton = 'document.querySelector(".history-rail-marks [aria-label=本轮角色进度]")';
  const progressDialog = 'dialog[open][aria-label="本轮角色进度"]';
  const progressCard = `document.querySelector(${JSON.stringify(progressDialog + " .completion-summary")})`;
  const read = route => `window.workbench.request({path:${JSON.stringify(route)}}).then(r=>r.body)`;
  const get = route => js(read(route));
  const post = async (route, body) => {
    const result = await request(route, body);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    assert.notEqual(result.body.ok, false, JSON.stringify(result.body));
    return result.body;
  };
  const writeModel = async body => post("/api/models", { ...body, expectedRevision: (await get("/api/models")).revision });
  const option = id => `document.querySelector('.composer-model-options [data-profile-id=${JSON.stringify(id)}]')`;
  const waitSelected = id => wait(`${option(id)}?.getAttribute('aria-pressed')==='true' && !${option(id)}.disabled`);
  const openPicker = async () => {
    if (!await js("!!document.querySelector('.composer-model-popover')")) await click("选择模型");
  };
  const select = async id => {
    const button = `document.querySelector('[data-conversation-id="${id}"] > button')`;
    await wait(`!!${button}`);
    await js(`${button}.click()`);
    await wait(`${button}.getAttribute('aria-current')==='page'`);
  };
  const newThread = async title => {
    const thread = await post(base, { title });
    await select(thread.id);
    return thread.id;
  };
  const start = async text => {
    const previous = (await get(base)).threads.map(thread => thread.id);
    await click("新聊天");
    await wait("!!document.querySelector('.new-conversation-home')");
    await input(text);
    assert.equal((await get(base)).threads.length, previous.length);
    assert.equal(await js("document.querySelector('.new-conversation-destination select[aria-label=归属]').value"), "");
    await click("发送");
    const active = "document.querySelector('[data-conversation-id] > button[aria-current=page]')?.parentElement.dataset.conversationId";
    await wait(`${active} && !${JSON.stringify(previous)}.includes(${active})`);
    const id = await js(active);
    const scope = await get(`${base}/${id}/scope`);
    assert.equal(scope.projectId, null);
    assert.equal(scope.resources.filter(resource => resource.kind === "code" && resource.write).length, 1);
    return id;
  };
  const snapshot = async (name) => {
    win.webContents.invalidate();
    await win.webContents.capturePage();
    await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
    const shot = await win.webContents.capturePage();
    assert.ok(!shot.isEmpty(), name);
    fs.writeFileSync(path.join(out, name), shot.toPNG());
  };
  const done = async (id, marker) => {
    await wait(`document.querySelector('#feed').textContent.includes(${JSON.stringify(marker)})`);
    await wait(`${read(base+"/"+id+"/progress")}.then(r=>!r.runtime.active && r.runtime.state==='completed')`);
    await wait("!!document.querySelector('#state[data-run-outcome=success]') && !document.querySelector('#state.live')");
  };
  const selectValue = (selector, value) => js(`(()=>{
    const field=document.querySelector(${JSON.stringify(selector)});
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(field,${JSON.stringify(value)});
    field.dispatchEvent(new Event('change',{bubbles:true}));
  })()`);
  const setTheme = async theme => {
    await click("外观");
    await selectValue("[aria-label=主题]", theme);
    await click("关闭");
    await wait(`document.documentElement.dataset.theme===${JSON.stringify(theme)}`);
  };
  const setOutput = async output => {
    await click("显示");
    await selectValue("#dp-output", output);
    await click("关闭");
    await wait(`!!document.querySelector('.output-${output}')`);
  };

  const requests = [], replay = [], faults = [];
  const conclusion = "演示结论\n\n已核对草稿、应用默认模型和历史记录。\n\n- 会话保留原请求记录\n- 后续任务使用当前默认值";
  const reply = (res, text, toolCall) => {
    const packet = (delta, finish_reason) =>
      "data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + "\n\n";
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(packet({ content: text }, toolCall ? null : "stop") + (toolCall
      ? packet({ tool_calls: [{ index: 0, id: "ui-approval", type: "function", function: toolCall }] }, "tool_calls")
      : "") + "data: [DONE]\n\n");
  };
  let heldChild, parentProposedFinish = false, childRequested;
  const childReady = new Promise(resolve => { childRequested = resolve; });
  const approvalHead = "先核对应用目录里的登记信息。";
  const approvalTail = "审批前正文末尾";
  setFixture((body, res, tool) => {
    try {
      const messages = body.messages.filter(message => message.role === "user");
      const lastTool = body.messages.findLast(message => message.role === "tool");
      const labels = ["UI_NATIVE_PARENT", "UI_NATIVE_APPROVAL", "界面验收主模型乙", "界面验收主模型甲", "界面验收新会话"];
      const label = JSON.stringify(messages[0]?.content)?.includes("UI_NATIVE_CHILD") ? "UI_NATIVE_CHILD"
        : labels.find(marker => messages.some(message => JSON.stringify(message.content)?.includes(marker)));
      assert.ok(label, "request must belong to this fixture");
      requests.push({ label, model: body.model, toolReceipt: lastTool?.tool_call_id });
      if (label === "UI_NATIVE_CHILD") {
        heldChild = res;
        childRequested();
      } else if (label === "UI_NATIVE_PARENT") {
        if (!lastTool) tool(res, "use_tool_group", { group: "subtasks" }, "ui-group");
        else if (lastTool.tool_call_id === "ui-group") {
          tool(res, "create_subtask", { goal: "UI_NATIVE_CHILD 核对一个只读问题", request_key: "ui-native",
            resource_ids: [], kind: "report", model_calls: 3 }, "ui-child");
        } else if (body.messages.some(message => typeof message.content === "string" && message.content.startsWith("系统实际子任务汇总"))) {
          reply(res, "子任务归属已核对，父方已取得该结果。");
        } else {
          parentProposedFinish = true;
          reply(res, "父方已完成独立核对，等待子任务回执。");
        }
      } else if (label === "UI_NATIVE_APPROVAL") {
        if (!lastTool) tool(res, "list_plugin_catalog", {}, "ui-package-list");
        else {
          assert.equal(lastTool.tool_call_id, "ui-package-list");
          const entry = JSON.parse(lastTool.content).plugins.find(plugin => plugin.catalogId === "github");
          reply(res, approvalHead + "核对本次安装确认与目录状态。".repeat(350) + approvalTail, {
            name: "install_catalog_plugin", arguments: JSON.stringify({ catalog_id: "github", fingerprint: entry.fingerprint }),
          });
        }
      } else {
        reply(res, label === "界面验收主模型乙" ? "同一会话的新运行已使用模型乙。" : conclusion);
      }
    } catch (error) {
      faults.push(error.message);
      if (!res.headersSent) res.writeHead(500);
      res.end("fixture error");
    }
    return true;
  });

  try {
    await wait("document.title==='Modot' && document.querySelector('.sidebar-brand')?.textContent==='Modot'");
    assert.equal(win.getTitle(), "Modot");
    const noModel = await get("/api/models");
    assert.equal(noModel.effective.main.model, "");
    assert.equal(noModel.effective.plan.model, "");
    assert.equal(noModel.effective.review.model, "");
    await input(draft);
    await openPicker();
    await click("管理模型");
    await wait("document.querySelector('#settings-models')?.hidden===false");
    assert.doesNotMatch(await js("document.querySelector('#settings-models').textContent"), /规划者|测试者|互换|复核档案/);
    await click("关闭");
    await wait("document.activeElement===document.querySelector('.new-conversation-toolbar #mset')");
    assert.equal(await js("document.querySelector('#agent-composer').value"), draft);
    passed.push("Modot opens the connection settings from an unconfigured composer and restores the draft and focus");

    const firstProfile = await writeModel({ act: "save", name: "会话测试甲", model: "fixture-ui-a", base_url: baseUrl, api_key: "local-fixture" });
    const secondProfile = await writeModel({ act: "save", name: "会话测试乙", model: "fixture-ui-b", base_url: baseUrl, api_key: "local-fixture" });
    await click("模型");
    await click("关闭");
    await click("创建会话");
    await wait("!document.querySelector('.new-conversation-home')");
    await openPicker();
    await wait(`!!${option(firstProfile.id)} && !!${option(secondProfile.id)}`);
    assert.equal(await js("!!document.querySelector('#crewsel,#mplan,#mreview,#mswap')"), false);
    await js(`${option(firstProfile.id)}.click()`);
    await waitSelected(firstProfile.id);
    const first = await start("界面验收主模型甲");
    await done(first, "已核对草稿");
    assert.equal(await js("document.querySelectorAll('.composer-model > #mset').length"), 1);
    const firstActual = await get(`${base}/${first}/context`);
    assert.equal(firstActual.snapshot.role, "executor");
    assert.equal(firstActual.snapshot.model.name, "fixture-ui-a");
    await wait("document.querySelector('.role-heartbeat[data-role=executor]')?.dataset.state==='completed'");
    await wait(`${progressButton}?.getClientRects().length > 0`);
    const gap = await js(`(() => {
      const reading = document.querySelector('.dialogue-reading');
      const composer = document.querySelector('.legacy-composer');
      const column = [...reading.parentElement.children];
      return column.slice(column.indexOf(reading) + 1, column.indexOf(composer))
        .filter(node => node.getClientRects().length).map(node => node.id || node.className);
    })()`);
    assert.deepEqual(gap, ["cresize"]);
    assert.equal(await js("!!document.querySelector('.composer-feedback .composer-run-status[data-state], #stop') || !!document.querySelector('.completion-summary').getClientRects().length"), false);
    const feedHeight = await js("document.querySelector('#feed').clientHeight");
    await js(`${progressButton}.focus(); ${progressButton}.click()`);
    await wait(`${progressCard}?.getClientRects().length > 0`);
    assert.equal(await js("document.querySelector('#feed').clientHeight"), feedHeight);
    await snapshot("08-run-progress.png");
    await js(`document.querySelector(${JSON.stringify(progressDialog + " > header button")}).click()`);
    await wait(`!${progressCard} && document.activeElement === ${progressButton}`);
    await snapshot("07-clear-composer.png");
    passed.push("completion and check details are available from the history rail without a row between the transcript and composer");
    await click("对话总览");
    await wait("!!document.querySelector('.side-overview')");
    assert.equal(await js("!!document.querySelector('.side-overview [aria-label=\"查看子 Agent 概述\"]')"), false);
    await js("document.querySelector('[aria-label=对话总览]').click()");

    await input(draft);
    await openPicker();
    await waitSelected(firstProfile.id);
    await writeModel({ act: "save", id: secondProfile.id, name: "会话测试乙 · 新修订", model: "fixture-ui-b" });
    await js(`${option(secondProfile.id)}.click()`);
    await wait("document.querySelector('.composer-model-popover [role=alert]')?.textContent.includes('模型配置已变化')");
    assert.equal(await js("document.querySelector('#agent-composer').value"), draft);
    assert.equal((await get("/api/models")).main, firstProfile.id);
    await click("刷新当前选择");
    await wait("!document.querySelector('.composer-model-popover [role=alert]')");
    await js(`${option(secondProfile.id)}.click()`);
    await waitSelected(secondProfile.id);
    assert.equal((await get(`${base}/${first}/context`)).snapshot.model.name, "fixture-ui-a");
    await input("界面验收主模型乙");
    await click("发送");
    await done(first, "同一会话的新运行已使用模型乙");
    assert.equal((await get(`${base}/${first}/context?run=${firstActual.snapshot.runId}`)).snapshot.model.name, "fixture-ui-a");
    const third = await start("界面验收新会话");
    await done(third, "已核对草稿");
    assert.deepEqual(requests.map(row => row.model), ["fixture-ui-a", "fixture-ui-b", "fixture-ui-b"]);
    const config = await get("/api/models");
    assert.equal(config.main, secondProfile.id);
    assert.equal(config.plan, "");
    assert.equal(config.review, "");
    assert.equal(config.effective.plan.model, "");
    assert.equal(config.effective.review.model, "");
    passed.push("three real native L0 requests use A/B/B, the old request keeps A, and a real stale revision preserves the draft and main selection");

    const approval = await start("UI_NATIVE_APPROVAL");
    await wait("!!document.querySelector('.composer-approval') && !document.querySelector('.composer-approval button')?.disabled");
    await wait("document.querySelector('.composer-feedback .composer-run-status')?.textContent==='等待批准'");
    assert.equal(await js(`(()=>{
      const button=document.querySelector('.composer-approval button');
      const {left,top,width,height}=button.getBoundingClientRect();
      return button.contains(document.elementFromPoint(left+width/2,top+height/2));
    })()`), true);
    await wait(`document.querySelector('#feed').textContent.includes(${JSON.stringify(approvalHead)})`);
    replay.push({ case: "approval", observed: "approval with confirmed action", priorTextComplete: await js(
      `document.querySelector('#feed').textContent.includes(${JSON.stringify(approvalTail)})`) });
    assert.equal(replay.at(-1).priorTextComplete, false);
    await snapshot("04-approval.png");
    assert.equal((await get(`${base}/${approval}/progress`)).runtime.active, true);
    await click("拒绝");
    await wait(`${read(base+"/"+approval+"/progress")}.then(r=>!r.runtime.active)`);
    await wait("!document.querySelector('.composer-approval') && !document.querySelector('#state.live')");
    passed.push("the exact approval is actionable while preceding text is still revealing, with refusal recorded by the runtime");

    const parent = await start("UI_NATIVE_PARENT");
    await wait(`${read(base+"/"+parent+"/subtasks/overview")}.then(r=>r.tasks[0]?.state==='running')`);
    await wait("!!document.querySelector('#state.live')");
    await wait("document.querySelector('.composer-feedback .composer-run-status')?.textContent==='运行中' && document.querySelector('#stop')?.disabled===false");
    await wait("document.querySelector('#feed').textContent.includes('父方已完成独立核对')");
    let childTimeout;
    try {
      await Promise.race([childReady, new Promise((_, reject) => {
        childTimeout = setTimeout(() => reject(Error("Child did not reach the local provider")), 20000);
      })]);
    } finally { clearTimeout(childTimeout); }
    assert.ok(heldChild);
    assert.ok(parentProposedFinish);
    await click("对话总览");
    await wait("!!document.querySelector('.side-agent-icons .subagent-avatar')");
    const task = (await get(`${base}/${parent}/subtasks/overview`)).tasks[0];
    await click(`查看 ${task.nickname} 概述`);
    await wait("document.querySelector('.side-agent-detail')?.textContent.includes('进行中')");
    const beforeJoin = await get(`${base}/${parent}/events?tail=1`);
    assert.equal(beforeJoin.events.some(event => event.act === "subtasks_joined" || (event.act === "say" && event.roleSummary)), false);
    assert.equal((await get(`${base}/${parent}/progress`)).runtime.active, true);
    reply(heldChild, "已核对委派的简短报告。");
    heldChild = undefined;
    await done(parent, "父方已取得该结果");
    await wait("document.querySelector('.side-agent-detail')?.textContent.includes('已核对委派的简短报告')");
    const joined = (await get(`${base}/${parent}/events?tail=1&limit=500`)).events.filter(event => event.act === "subtasks_joined");
    assert.equal(joined.length, 1);
    assert.equal(joined[0].result.tasks[0].id, task.id);
    assert.equal((await get(`${base}/${parent}/subtasks/overview`)).tasks[0].resultDelivery, undefined);
    replay.push({ case: "real parent and child", stateBefore: "running", joinedEvents: joined.length, final: "success" });
    passed.push("the real parent stays active until its real child exits, and the sidebar shows the correct task and short result");

    // Replay controlled arrival from isolated conversation logs through the normal event API.
    const replayThread = await newThread("会话事件到达顺序");
    const file = path.join(out, "data", "runs", replayThread, "events.jsonl");
    fs.mkdirSync(path.dirname(file), { recursive: true });
    let seq = 0;
    const emit = (run_id, rows, at = Date.now() / 1000) => fs.appendFileSync(file,
      rows.map(row => JSON.stringify({ seq: ++seq, run_id, at, t: "10:00:00", ...row }) + "\n").join(""), "utf8");
    const legacyRun = randomUUID().replaceAll("-", "");
    emit(legacyRun, [
      { act: "execution_config", config: { crew: "l3", purpose: "execute" } },
      { act: "say", role: "planner", text: "旧记录：规划者梳理条件。", turn: 1 },
      { act: "say", role: "executor", text: "旧记录：执行者报告改动。", turn: 1 },
      { act: "say", role: "reviewer", text: "旧记录：测试者保留证据。", turn: 1 },
    ], 1000);
    await wait("document.querySelector('#feed').textContent.includes('测试者保留证据')");
    const oldSelector = `article[data-history-run="${legacyRun}"]`;
    assert.deepEqual(await js(`[...document.querySelectorAll(${JSON.stringify(oldSelector)})].map(row=>row.dataset.role)`),
      ["planner", "executor", "reviewer"]);
    await setTheme("dark");
    await snapshot("05-legacy-history.png");
    const debuggerClient = win.webContents.debugger;
    debuggerClient.attach("1.3");
    try {
      for (const mode of ["type", "block", "reduced"]) {
        await setOutput(mode === "block" ? "block" : "type");
        if (mode === "reduced") {
          await debuggerClient.sendCommand("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "reduce" }] });
          await wait("matchMedia('(prefers-reduced-motion: reduce)').matches");
        }
        const run = randomUUID().replaceAll("-", "");
        const message = `article.message[data-role=executor][data-history-run="${run}"]`;
        const chunk = `显示顺序 ${mode}。\n\n` + "前文正在逐步展开，保留原有段落与阅读位置。\n\n".repeat(275);
        const finalTail = `收束末尾 ${mode}`;
        const prelude = "文本块结束标记";
        emit(run, [
          { act: "execution_config", config: { crew: "l0", purpose: "execute" } },
          { act: "user", text: `演示 ${mode} 的事件顺序` },
          { act: "agent_message_chunk", role: "executor", turn: 1, text: chunk + prelude },
        ]);
        await wait(`document.querySelector(${JSON.stringify(message)})?.textContent.includes('显示顺序')`);
        const id = await js(`document.querySelector(${JSON.stringify(message)}).dataset.conversationItemId`);
        const batch = `article.activity[data-history-run="${run}"]`;
        emit(run, [{ act: "tool_start", tool: "read_memory_tree", summary: "读取演示资料", role: "executor", turn: 1, action_id: "read" }]);
        await wait(`!!document.querySelector(${JSON.stringify(batch)})`);
        const early = await js(`(()=>{
          const message=document.querySelector(${JSON.stringify(message)});
          const tool=document.querySelector(${JSON.stringify(batch)});
          return { textComplete:message.textContent.includes(${JSON.stringify(prelude)}),
            toolAfterText:!!(message.compareDocumentPosition(tool)&Node.DOCUMENT_POSITION_FOLLOWING),
            batchCollapsed:!tool.closest('.tool-step-batch').open };
        })()`);
        assert.equal(early.textComplete, mode !== "type", mode);
        assert.equal(early.toolAfterText, true);
        assert.equal(early.batchCollapsed, true);
        emit(run, [
          { act: "tool", tool: "read_memory_tree", role: "executor", turn: 1, action_id: "read", ok: false, summary: "读取演示资料失败" },
          { act: "say", role: "executor", turn: 1, toolPrelude: true, text: chunk + prelude + finalTail },
          { act: "error", role: "executor", error: "示例失败事件" },
          { act: "end", status: "failed" },
        ]);
        await wait(`document.querySelector(${JSON.stringify(batch)})?.textContent.includes('未成功') && document.querySelector('#feed').textContent.includes('示例失败事件')`);
        await wait(`document.querySelector(${JSON.stringify(message)})?.textContent.includes(${JSON.stringify(finalTail)})`);
        assert.deepEqual(await js(`[...document.querySelectorAll(${JSON.stringify(message)})].map(row=>row.dataset.conversationItemId)`), [id]);
        await js(`document.querySelector(${JSON.stringify(batch)}).closest('.tool-step-batch').querySelector('summary').click()`);
        assert.equal(await js(`document.querySelector(${JSON.stringify(batch)}).querySelector('details').open`), false);
        await js(`document.querySelector(${JSON.stringify(batch)}).querySelector('summary').click()`);
        await wait(`document.querySelector(${JSON.stringify(batch)}).querySelector('details').open`);
        replay.push({ case: mode, ...early, failedToolRows: 1, lateTextRows: 1, sameReplyId: id });
      }
    } finally { debuggerClient.detach(); }
    const reloaded = new Promise(resolve => win.webContents.once("did-finish-load", resolve));
    win.webContents.reload();
    await reloaded;
    await wait("document.querySelector('#feed').textContent.includes('收束末尾 reduced')");
    assert.equal(await js("[...document.querySelectorAll('#feed article.message')].filter(row=>row.textContent.includes('收束末尾 reduced')).length"), 1);
    passed.push("recorded multi-role ownership and type/block/reduced modes retain chronological facts, both folds, and a single reply after late final text");

    await select(first);
    await wait("!!document.querySelector('#state[data-run-outcome=success]') && !document.querySelector('#state.live')");
    await setTheme("dark");
    await openPicker();
    await waitSelected(secondProfile.id);
    await snapshot("01-modot-dark.png");
    await js(`${modelButton}.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))`);
    assert.equal(await js(`document.activeElement===${modelButton} && !document.querySelector('.composer-model-popover')`), true);
    await setTheme("light");
    await snapshot("02-modot-light.png");
    await setTheme("contrast");
    await click("帮助");await click("关于 Modot");
    await wait("document.querySelector('[aria-label=\"关于 Modot\"]')?.textContent.includes('Modot')");
    assert.equal(await js("getComputedStyle(document.querySelector('.application-help').parentElement).backgroundColor"), "rgba(0, 0, 0, 0.2)");
    assert.equal(await js(`(()=>{
      const help=document.querySelector('.application-help');
      const {left,top,width,height}=help.getBoundingClientRect();
      return help.contains(document.elementFromPoint(left+width/2,top+height/2)) && help.contains(document.activeElement);
    })()`), true);
    await snapshot("06-modot-contrast.png");
    await click("关闭");
    await setTheme("dark");
    const previousWidth = await js("document.querySelector('#conversation-sidebar').getBoundingClientRect().width");
    await js("document.querySelector('#splitter').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}))");
    await wait(`document.querySelector('#conversation-sidebar').getBoundingClientRect().width===${previousWidth+12}`);
    await select(parent);
    await click("对话总览");
    await click(`查看 ${task.nickname} 概述`);
    await wait("document.querySelector('.side-agent-detail')?.textContent.includes('已核对委派的简短报告')");
    win.setContentSize(720, 650);
    await wait("innerWidth<=730");
    await click("收起会话侧栏");
    await openPicker();
    await waitSelected(secondProfile.id);
    const narrow = await js(`(()=>{
      const panel=document.querySelector('.composer-model-popover').getBoundingClientRect();
      const composer=document.querySelector('#agent-composer').getBoundingClientRect();
      return panel.left>=0 && panel.right<=innerWidth && composer.width>180 && document.documentElement.scrollWidth===innerWidth;
    })()`);
    assert.equal(narrow, true);
    await snapshot("03-modot-narrow.png");
    for (const [label, surface, content] of [["工作间", "workbench", ".project-workroom"], ["记忆", "memory", ".memory-tree-page"],
      ["插件管理", "extensions", ".extension-catalog"]]) {
      const button = `document.querySelector('.surface-navigation [aria-label=${JSON.stringify(label)}]')`;
      await wait(`!!${button} && !${button}.disabled`);
      await js(`${button}.click()`);
      await wait(`!document.querySelector('[data-surface="${surface}"]')?.hidden && !!document.querySelector('[data-surface="${surface}"] ${content}')`);
      assert.equal(await js("document.querySelector('.application-titlebar .application-brand').textContent"), "Modot");
    }
    assert.equal(win.isVisible(), false);
    assert.deepEqual(faults, []);
    passed.push("dark, light, contrast and 720px layouts preserve the model popover, keyboard dismissal, resizable sidebar and shared Modot surfaces");
  } finally {
    heldChild?.destroy();
    setFixture(null);
    fs.writeFileSync(path.join(out, "native-conversation-ui.json"), JSON.stringify({ requests, replay, faults, windowHidden: !win.isVisible() }, null, 2));
  }
};
