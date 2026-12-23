const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { createHash } = require("node:crypto");

module.exports = async ({ win, js, wait, click, request, out, passed, setFixture }) => {
  const base = "/api/v2/conversations/threads";
  const get = route => js(`window.workbench.request({path:${JSON.stringify(route)}})`);
  const post = async (route, body) => {
    const response = await request(route, body);
    assert.equal(response.status, 200, JSON.stringify(response.body));
    return response.body;
  };
  const workspace = path.join(out, "delivery");
  fs.mkdirSync(workspace);
  const original = "BASE = 8\n";
  fs.writeFileSync(path.join(workspace, "delivery.py"), original);
  fs.writeFileSync(path.join(workspace, ".gitignore"), ".local-setup\n");
  for (const args of [["init", "-b", "agent/side-demo"], ["add", "."],
    ["-c", "user.name=Harness", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Base"]]) {
    execFileSync(process.env.HARNESS_GIT, args, { cwd: workspace, windowsHide: true });
  }
  const project = await post("/api/v2/projects", { name: "右侧总览验收 · 运费规则" });
  const resources = `/api/v2/projects/${project.id}/resources`;
  const resource = await post(resources, { path: workspace, kind: "code", name: "运费工作区" });
  const permission = resources + "/" + resource.id + "/permission";
  await post(permission, { permission: "read", write: true, confirm: true });
  const parent = await post(base, { title: "长对话验收 · 昵称、工作树和事实区", projectId: project.id });
  const other = await post(base, { title: "空白对照 · 无工作区" });
  const peer = await post(base, { title: "并行对照 · 留在本地工作区", projectId: project.id });
  const root = base + "/" + parent.id;
  const peerRoute = base + "/" + peer.id;
  await post(root + "/scope", { projectId: project.id, resourceIds: [resource.id] });
  await post(peerRoute + "/scope", { projectId: project.id, resourceIds: [resource.id] });
  const sessionFact = {title: "本会话运费审查事实", body: "验收事实 4821：本轮曾单独核对舍入边界。", tree: "facts"};
  const projectFact = {title: "项目共享运费审查事实", body: "验收事实 4822：地区运费与金额舍入分别校验。", tree: "facts"};
  const memory = (await get(root + "/memory")).body;
  const sessionSaved = await post(root + "/memory", {...sessionFact, expectedRevision: memory.scopeRevisions.session});
  assert.equal(sessionSaved.scope, "session");
  const projectSaved = await post(root + "/memory", {...projectFact, scope: "project", expectedRevision: memory.scopeRevisions.project});
  assert.equal(projectSaved.scope, "project");
  const discussion = await post(root + "/discussions", {
    title: "旁问 · 如何理解运费舍入", background: "请独立说明金额舍入的验收口径。",
  });
  await post(base + "/" + discussion.id + "/send", { crew: "l0", text: "请用一句话说明舍入的验收口径。" });
  const turns = [
    "验收第一轮：委派核对旧运费规则和历史样例。",
    "验收第二轮：只汇总已有判断，不需要委派。",
    "验收第三轮：重新核对规则，并更新运费计算。",
    ...Array.from({length: 5}, (_, i) => `验收第 ${i + 4} 轮：跟进运费规则的验收记录。`),
    "验收第 9 轮：在工作树独立更新免邮门槛，并保留之前的规则。",
    "验收第 10 轮：切回本地之后核对免邮门槛和共享项目事实。",
    "验收第 11 轮：重用之前的工作树并核对已经交接的免邮门槛。",
  ];
  const attempts = new Map();
  const memorySeen = new Map();
  const recordMemory = (key, messages) => {
    const input = JSON.stringify(messages);
    memorySeen.set(key, {session: input.includes(sessionFact.body), project: input.includes(projectFact.body)});
  };
  let activeResource = resource.id;
  const watchPrompt = "并行对照：在本地读取运费文件，登记依赖。";
  const planText = "我会先核对现有运费规则，再在工作树里加入免邮门槛。";
  const verifyText = "免邮门槛已写入。我会重新读取文件，确认其他规则也都保留。";
  const reply = (res, content) => {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end("data: " + JSON.stringify({ choices: [{ delta: { content }, finish_reason: "stop" }] }) + "\n\ndata: [DONE]\n\n");
  };
  function assign(res, round, jobs) {
    toolBatch(res, "", jobs.map(([goal, ids], index) => ["create_subtask", {
        goal, kind: "report", resource_ids: ids, model_calls: 3, request_key: `case-${index}`,
    }, `assign-${round}-${index}`]));
  }
  function toolBatch(res, content, calls) {
    const tool_calls = calls.map(([name, args, id], index) => ({index, id, type: "function",
      function: {name, arguments: JSON.stringify(args)}}));
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    if (content) res.write("data: " + JSON.stringify({ choices: [{ delta: {content}, finish_reason: null }] }) + "\n\n");
    res.end("data: " + JSON.stringify({ choices: [{ delta: {tool_calls}, finish_reason: null }] }) +
      "\n\ndata: " + JSON.stringify({ choices: [{ delta: {}, finish_reason: "tool_calls" }] }) + "\n\ndata: [DONE]\n\n");
  }
  setFixture((body, res, tool) => {
    const users = body.messages.filter(m => m.role === "user").map(m => m.content);
    const child = users[0];
    if (typeof child === "string" && child.includes(watchPrompt)) {
      if (!attempts.has("watch")) {
        attempts.set("watch", 1);
        recordMemory("peer", body.messages);
        tool(res, "inspect_code", {resource_id: resource.id, relative_path: "delivery.py"}, "peer-watch");
      } else reply(res, "已在原本地工作区核对运费文件。");
      return true;
    }
    if (typeof child === "string" && child.startsWith("委派验收 ")) {
      reply(res, child.includes("旧版样例")
        ? "核对旧版样例时缺少可比较的基准，已将限制交回。"
        : "核对了地区运费的计算顺序，确认基础运费与附加规则可独立验证。");
      return true;
    }
    const round = [...users].reverse().map(user =>
      typeof user === "string" ? turns.findIndex(text => user.includes(text)) : -1).find(index => index >= 0) ?? -1;
    if (round < 0) return false;
    const step = attempts.get(round) ?? 0;
    attempts.set(round, step + 1);
    if (step === 0 && round >= 8) recordMemory(round, body.messages);
    if (round === 0 && step === 0) assign(res, round, [["委派验收 核对地区规则", [resource.id]], ["委派验收 核对旧版样例", []]]);
    else if (round === 2 && step === 0) assign(res, round, [["委派验收 核对地区规则", [resource.id]]]);
    else if (round === 2 && step === 1) tool(res, "write_project_file", {
      resource_id: resource.id, relative_path: "delivery.py",
      expected_revision: createHash("sha256").update(original).digest("hex"),
      text: "BASE = 12\nREMOTE = 4\n",
    }, "side-change");
    else if (round === 7 && step === 0) tool(res, "write_project_file", {
      resource_id: resource.id, relative_path: "delivery.py",
      expected_revision: createHash("sha256").update("BASE = 12\nREMOTE = 4\n").digest("hex"),
      text: "BASE = 12\nREMOTE = 4\nROUNDING = 2\n",
    }, "side-final-change");
    else if (round === 8 && step === 0) toolBatch(res, planText, [["inspect_code", {
      resource_id: activeResource, relative_path: "delivery.py",
    }, "worktree-before"], ["write_project_file", {
      resource_id: activeResource, relative_path: "delivery.py",
      expected_revision: createHash("sha256").update("BASE = 12\nREMOTE = 4\nROUNDING = 2\n").digest("hex"),
      text: "BASE = 12\nREMOTE = 4\nROUNDING = 2\nFREE_MINIMUM = 60\n",
    }, "worktree-change"]]);
    else if (round === 8 && step === 1) toolBatch(res, verifyText, [["inspect_code", {
      resource_id: activeResource, relative_path: "delivery.py",
    }, "worktree-after"]]);
    else if ((round === 9 || round === 10) && step === 0) tool(res, "inspect_code", {
      resource_id: activeResource, relative_path: "delivery.py",
    }, `worktree-check-${round}`);
    else reply(res, `验收记录 ${round + 1}。已汇总本轮发现，并保留可核对的后续事项。`);
    return true;
  });
  const selector = id => `[data-conversation-id="${id}"] > button`;
  const select = async id => {
    await wait(`!!document.querySelector(${JSON.stringify(selector(id))})`);
    await js(`document.querySelector(${JSON.stringify(selector(id))}).click()`);
    await wait(`document.querySelector(${JSON.stringify(selector(id))})?.getAttribute('aria-current')==='page'`);
  };
  const run = async (text, index) => {
    await post(root + "/send", { crew: "l0", text });
    await wait(`document.querySelector('#feed').textContent.includes('验收记录 ${index + 1}。')`, 45000);
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(base)}});return !r.body.threads.find(t=>t.id===${JSON.stringify(parent.id)}).runtime?.active})()`);
  };
  try {
    await select(parent.id);
    for (let i = 0; i < 8; i++) await run(turns[i], i);
    assert.equal(fs.readFileSync(path.join(workspace, "delivery.py"), "utf8"), "BASE = 12\nREMOTE = 4\nROUNDING = 2\n");
    const overview = await get(root + "/subtasks/overview");
    assert.equal(overview.status, 200);
    assert.equal(overview.body.tasks.length, 3);
    assert.equal(new Set(overview.body.tasks.map(row => row.runId)).size, 2);
    assert.equal(overview.body.tasks.filter(row => row.title === "委派验收 核对地区规则").length, 2);
    assert.ok(overview.body.tasks.every(row => row.state === "completed" && row.summary));
    assert.ok(overview.body.tasks.every(row => Object.keys(row).sort().join(",") === "created,id,nickname,runId,state,summary,title"));
    assert.equal(new Set(overview.body.tasks.map(row => row.nickname)).size, 3);
    passed.push("eight actual parent turns, three finished subagents across two rounds, same-name tasks and a real Git-tracked edit");
    const codeRun = overview.body.tasks[0].runId;
    const draft = "保留这段验收草稿";
    await js(`(()=>{const e=document.querySelector('#agent-composer');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,${JSON.stringify(draft)});e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
    await wait(`document.querySelector('#agent-composer').value===${JSON.stringify(draft)}`);
    await js("(()=>{const feed=document.querySelector('#feed');feed.scrollTop=0;feed.dispatchEvent(new Event('scroll'));})()");
    await click("新标签页");
    await click("子 Agent");
    await wait("document.querySelector('.agent-overview').textContent.includes('这个范围还没有')");
    await js(`(()=>{const field=document.querySelector('[aria-label="子 Agent 范围"]');field.value="all";field.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    await wait("document.querySelectorAll('.side-agent-row').length===3");
    await js("document.querySelector('.side-agent-row').click()");
    await wait("!!document.querySelector('.side-agent-detail')");
    assert.ok(await js(`document.querySelector(${JSON.stringify(selector(parent.id))}).getAttribute('aria-current')==='page'`));
    assert.ok(await js("!document.querySelector('.subtask-tree,.subtask-tabs') && !document.querySelector('.conversation-side-tabs').innerText.includes('delivery.py')"));
    await click("收起右侧栏");
    await wait("document.querySelector('.conversation-side-tabs').hidden");
    await click("展开右侧栏");
    await wait("!!document.querySelector('.side-agent-detail').getClientRects().length");
    await click("返回列表");
    assert.equal(await js(`document.querySelector('[aria-label="子 Agent 范围"]').value`), "all");
    assert.equal(await js("document.querySelector('#agent-composer').value"), draft);
    assert.ok(await js("document.querySelector('#feed').scrollTop<30"));
    await click("新标签页");
    await click("浏览器");
    await wait("!!document.querySelector('.browser-pane').getClientRects().length");
    await click("对话总览");
    await js("Array.from(document.querySelectorAll('.side-overview-row')).find(b=>b.textContent.includes('如何理解运费舍入')).click()");
    await wait("document.querySelector('[aria-label=关联聊天记录]')?.textContent.includes('一句话说明舍入')");
    assert.ok(await js(`document.querySelector(${JSON.stringify(selector(parent.id))}).getAttribute('aria-current')==='page'`));
    await click("对话总览");
    await click("查看全部");
    await wait("document.querySelector('[aria-label=来源汇总]').textContent.includes('已选资料')");
    await post(permission, { permission: "none", confirm: true });
    await wait("document.querySelector('[aria-label=来源汇总]').textContent.includes('暂无可核对来源')");
    const revoked = (await get(root + "/subtasks/overview")).body.tasks;
    assert.equal(revoked.filter(row => row.summary).length, 1);
    await post(permission, { permission: "read", write: true, confirm: true });
    await wait("document.querySelector('[aria-label=来源汇总]').textContent.includes('已选资料')");
    passed.push("overview tab drill-down, exact back range, hide and restore, browser coexistence and revocation of selected sources and scoped summaries");
    await click("对话总览");
    await click("工作区操作");
    await click("Git 操作");
    await click("读取 Git 状态");
    await wait("document.querySelector('[aria-label=\"Git 操作\"].side-content').textContent.includes('delivery.py')");
    await js("document.querySelector('.side-git-file input').click()");
    await click("暂存");
    await wait("document.querySelector('.side-git-file small').textContent.startsWith('M')");
    await click("取消暂存");
    await wait("document.querySelector('.side-git-file small').textContent.startsWith(' M')");
    await click("对话总览");
    await wait("document.querySelector('.side-overview-row .change-counts')?.textContent.includes('+1')");
    await js("Array.from(document.querySelectorAll('.side-overview-row')).find(b=>b.textContent.includes('变更')).click()");
    await wait("document.querySelector('.code-review-drawer:not([hidden]) .review-totals')?.textContent.includes('+1')");
    await select(other.id);
    await click("对话总览");
    await wait("document.querySelector('.side-overview').textContent.includes('未关联工作区')");
    await select(parent.id);
    await wait("!!document.querySelector('.code-review-drawer:not([hidden])')");
    passed.push("Git reads and real stage/unstage use the selected workspace; parent tabs restore after visiting an empty conversation");
    await click("对话总览");
    await wait("document.querySelector('.side-overview .change-counts')?.textContent.includes('+1') && !document.querySelector('.side-overview [aria-label=\"查看子 Agent 概述\"]')");
    const snap = async file => {
      await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
      fs.writeFileSync(path.join(out, file), (await win.webContents.capturePage()).toPNG());
    };
    await snap("01-overview.png");
    await click("新标签页");
    await click("子 Agent");
    await wait("!!document.querySelector('.agent-overview').getClientRects().length");
    if ((await js(`document.querySelector('[aria-label="子 Agent 范围"]').value`)) !== "all")
      await js(`(()=>{const field=document.querySelector('[aria-label="子 Agent 范围"]');field.value="all";field.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    await wait("document.querySelectorAll('.side-agent-row').length===3");
    await snap("02-subagents.png");
    const oldChange = (await get(root + "/changes")).body.changes.find(change => change.fileCount);
    const changeFile = change => root + `/changes/${change.id}/files/0?revision=${change.revision}&view=after`;
    const git = (cwd, ...args) => execFileSync(process.env.HARNESS_GIT, args, {cwd, windowsHide: true, encoding: "utf8"});
    const commit = (cwd, message) => {
      git(cwd, "add", "delivery.py");
      git(cwd, "-c", "user.name=Harness", "-c", "user.email=fixture@example.invalid", "commit", "-m", message);
    };
    const handoff = root + "/worktree-session?resource=" + resource.id;
    const environment = root + "/local-environment?resource=" + resource.id;
    const openWorkspace = async label => {
      await click("对话总览");
      await click("工作区操作");
      await click(label);
    };
    await openWorkspace("移动到工作树");
    await wait("document.querySelector('[aria-label=切换执行目录]').textContent.includes('源工作区有未提交改动')");
    assert.equal((await get(handoff)).body.sourceFiles[0].path, "delivery.py");
    commit(workspace, "记录本地运费基准");
    await post(peerRoute + "/send", {crew: "l0", text: watchPrompt});
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(peerRoute+"/evidence?tool=inspect_code")}});return r.body.actions?.some(a=>a.state==='completed')})()`);
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(base)}});return !r.body.threads.find(t=>t.id===${JSON.stringify(peer.id)}).runtime?.active})()`);
    const branch = "agent/" + path.basename((await get(handoff)).body.target);
    git(workspace, "branch", branch);
    assert.ok((await get(handoff)).body.blocked.some(reason => reason.includes("分支已存在")));
    git(workspace, "branch", "-d", branch);
    await openWorkspace("设置本地环境");
    const setSetup = async value => {
      await wait("!!document.querySelector('[aria-label=初始化脚本]')");
      await js(`(()=>{const field=document.querySelector('[aria-label=初始化脚本]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(field,${JSON.stringify(value)});field.dispatchEvent(new Event('input',{bubbles:true}));})()`);
      await click("保存本地环境");
      await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(environment)}});return r.body.setup===${JSON.stringify(value)}})()`);
    };
    await setSetup("Write-Output 'initialization failed on purpose'; exit 7");
    await openWorkspace("移动到工作树");
    await click("刷新预览");
    await wait("[...document.querySelectorAll('button')].some(b=>b.textContent==='创建工作树并初始化'&&!b.disabled)");
    await click("创建工作树并初始化");
    await wait("document.querySelector('[aria-label=切换执行目录]').textContent.includes('initialization failed on purpose')");
    await wait("[...document.querySelectorAll('button')].some(b=>b.textContent==='重试初始化'&&!b.disabled)");
    const worktree = (await get(handoff)).body.target;
    assert.equal((await get(root + "/scope")).body.resources[0].path, workspace);
    await openWorkspace("设置本地环境");
    await setSetup("Set-Content -Path .local-setup -Value 'initialized'; Write-Output 'initialized'");
    await openWorkspace("移动到工作树");
    await click("刷新预览");
    await wait("[...document.querySelectorAll('button')].some(b=>b.textContent==='创建工作树并初始化'&&!b.disabled)");
    await click("创建工作树并初始化");
    await wait("[...document.querySelectorAll('button')].some(b=>b.textContent==='确认移动到工作树'&&!b.disabled)");
    await snap("04-handoff.png");
    await click("确认移动到工作树");
    await wait("document.querySelector('[aria-label=切换执行目录]').textContent.includes('已切换至')");
    assert.match(fs.readFileSync(path.join(worktree, ".local-setup"), "utf8"), /initialized/);
    assert.ok(!fs.existsSync(path.join(workspace, ".local-setup")));
    const checkout = (await get(root + "/scope")).body.resources[0];
    assert.equal(checkout.worktreeOf, resource.id);
    assert.equal(checkout.path, worktree);
    activeResource = checkout.id;
    await run(turns[8], 8);
    const batch = `Array.from(document.querySelectorAll('[data-tool-prelude]')).find(el=>el.textContent.includes(${JSON.stringify(planText)}))?.nextElementSibling`;
    const verification = `Array.from(document.querySelectorAll('[data-tool-prelude]')).find(el=>el.textContent.includes(${JSON.stringify(verifyText)}))?.nextElementSibling`;
    await wait(`(${batch})?.classList.contains('tool-step-batch') && (${verification})?.classList.contains('tool-step-batch')`);
    assert.equal(await js(`(${batch}).open`), false);
    assert.equal(await js(`(${batch}).querySelectorAll('li').length`), 2);
    assert.equal(await js(`(${verification}).querySelectorAll('li').length`), 1);
    await click("收起右侧栏");
    await js(`(${batch}).querySelector('summary').scrollIntoView({block:'center'})`);
    await snap("05-operations-collapsed.png");
    await js(`(${batch}).querySelector('summary').click()`);
    const writeStep = `Array.from((${batch}).querySelectorAll('article > details')).find(el=>el.querySelector('summary').textContent.includes('修改 delivery.py'))`;
    await wait(`(${writeStep})?.getClientRects().length`);
    assert.equal(await js(`(${writeStep}).open`), false);
    await js(`(${writeStep}).querySelector('summary').click()`);
    await wait(`(${writeStep}).querySelector('.inline-code-scroll')?.textContent.includes('FREE_MINIMUM') && !!(${writeStep}).querySelector('[aria-label="调用日志"]')`);
    await snap("06-operations-expanded.png");
    await js(`(${writeStep}).querySelector('.inline-code-scroll').scrollIntoView({block:'nearest'})`);
    await snap("07-operations-diff.png");
    await js(`(${batch}).querySelector('summary').click()`);
    await wait(`!(${batch}).open && !(${writeStep}).querySelector('.inline-code-scroll')`);
    await js(`(${batch}).querySelector('summary').click()`);
    await wait(`(${writeStep}).open && !!(${writeStep}).querySelector('.inline-code-scroll')`);
    await js(`(${writeStep}).querySelector('summary').click()`);
    await wait(`!(${writeStep}).open`);
    await js(`(${batch}).querySelector('summary').click()`);
    await click("展开右侧栏");
    passed.push("two real same-turn batches follow separate public preludes; expanding each layer independently exposes the existing log and retained diff");
    assert.match(fs.readFileSync(path.join(worktree, "delivery.py"), "utf8"), /FREE_MINIMUM = 60/);
    assert.doesNotMatch(fs.readFileSync(path.join(workspace, "delivery.py"), "utf8"), /FREE_MINIMUM/);
    assert.deepEqual((await get(peerRoute + "/project-activity?view=notices")).body.notices, []);
    const retained = await get(changeFile(oldChange));
    assert.equal(retained.status, 200);
    assert.doesNotMatch(JSON.stringify(retained.body), /FREE_MINIMUM/);
    const oldRunChanges = await get(root + `/change-ranges?scope=run-summary&runId=${oldChange.source.runId}`);
    assert.equal(oldRunChanges.status, 200);
    assert.ok(oldRunChanges.body.files.some(file => file.path === "delivery.py"));
    const oldAction = await get(root + `/evidence/${oldChange.source.actionId}`);
    assert.ok(oldAction.body.review.files.some(file => file.path === "delivery.py"));
    const treeChange = (await get(root + "/changes")).body.changes.find(change => change.resourceId === checkout.id && change.fileCount);
    assert.ok(treeChange);
    fs.writeFileSync(path.join(workspace, "untracked-case.txt"), "dirty target");
    const dirty = (await get(handoff)).body;
    assert.ok(dirty.blocked.some(reason => reason.includes("目标工作区有未提交改动")));
    assert.equal(dirty.targetFiles[0].status, "??");
    fs.unlinkSync(path.join(workspace, "untracked-case.txt"));
    commit(worktree, "增加免邮门槛");
    await click("刷新预览");
    await wait("document.querySelector('[aria-label=切换执行目录]').textContent.includes('增加免邮门槛')");
    await click("确认切回本地");
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(root+"/scope")}});return r.body.resources[0].id===${JSON.stringify(resource.id)}})()`);
    activeResource = resource.id;
    assert.match(fs.readFileSync(path.join(workspace, "delivery.py"), "utf8"), /FREE_MINIMUM = 60/);
    assert.ok((await get(peerRoute + "/project-activity?view=notices")).body.notices.some(item => item.path === "delivery.py"));
    await run(turns[9], 9);
    assert.ok(await js("[...document.querySelectorAll('[data-tool-prelude]')].some(el=>el.textContent.includes('接下来会读取相关资料')&&el.nextElementSibling?.classList.contains('tool-step-batch'))"));
    assert.equal((await get(changeFile(treeChange))).status, 200);
    assert.ok((await get(root + "/evidence?tool=inspect_code")).body.actions.some(action => action.state === "completed"));
    assert.equal((await get(peerRoute + "/scope")).body.resources[0].path, workspace);
    const ownerNodes = (await get(root + "/memory")).body.nodes;
    const peerNodes = (await get(peerRoute + "/memory")).body.nodes;
    const otherNodes = (await get(base + "/" + other.id + "/memory")).body.nodes;
    assert.ok(ownerNodes.some(node => node.id === sessionSaved.id && node.scope === "session" && node.body === sessionFact.body));
    assert.ok(ownerNodes.some(node => node.id === projectSaved.id && node.scope === "project" && node.body === projectFact.body));
    assert.ok(!peerNodes.some(node => node.id === sessionSaved.id), "session memory must stay in its owning conversation");
    assert.ok(peerNodes.some(node => node.id === projectSaved.id && node.scope === "project" && node.body === projectFact.body));
    assert.ok(!otherNodes.some(node => node.id === sessionSaved.id || node.id === projectSaved.id), "unassociated conversations must not see either fact");
    assert.deepEqual(memorySeen.get("peer"), {session: false, project: true}, "same-project peer model request memory");
    for (const round of [8, 9]) {
      assert.deepEqual(memorySeen.get(round), {session: true, project: true}, "owner model request memory for turn " + (round + 1));
    }
    passed.push("session memory stays private while an explicit project fact is visible to another conversation in the same project, including actual model requests");
    await click("刷新预览");
    await wait("[...document.querySelectorAll('button')].some(b=>b.textContent==='确认移动到工作树'&&!b.disabled)");
    await click("确认移动到工作树");
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(root+"/scope")}});return r.body.resources[0].id===${JSON.stringify(checkout.id)}})()`);
    activeResource = checkout.id;
    await run(turns[10], 10);
    assert.deepEqual(memorySeen.get(10), {session: true, project: true}, "owner model request memory after reusing the worktree");
    assert.equal((await get(root + "/scope")).body.resources[0].path, worktree);
    await click("刷新预览");
    await wait("[...document.querySelectorAll('button')].some(b=>b.textContent==='确认切回本地'&&!b.disabled)");
    await click("确认切回本地");
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(root+"/scope")}});return r.body.resources[0].id===${JSON.stringify(resource.id)}})()`);
    const stale = (await get(handoff)).body.token;
    fs.writeFileSync(path.join(workspace, "untracked-case.txt"), "stale preview");
    assert.equal((await request(handoff.split("?")[0], {resourceId: resource.id, confirm: true, token: stale})).status, 409);
    fs.unlinkSync(path.join(workspace, "untracked-case.txt"));
    await post(permission, {permission: "none", confirm: true});
    assert.equal((await get(handoff)).status, 403);
    assert.equal((await get(changeFile(oldChange))).status, 403);
    assert.equal((await get(changeFile(treeChange))).status, 403);
    await post(permission, {permission: "read", write: true, confirm: true});
    passed.push("actual worktree setup failure and retry, isolated write, committed fast-forward return, worktree reuse and historical diffs with live revocation");
    await click("新标签页");
    await click("子 Agent");
    await wait("!!document.querySelector('.agent-overview').getClientRects().length");
    const [width, height] = win.getContentSize();
    win.setContentSize(720, 690);
    assert.ok(await js("document.querySelector('.conversation-side-tabs').getBoundingClientRect().width <= innerWidth"));
    await click("收起右侧栏");
    await click("展开右侧栏");
    await wait("document.querySelectorAll('.side-agent-row').length===3");
    passed.push("narrow sidebar stays inside the window and restores the open historical overview");
    win.setContentSize(width, height);
    for (const theme of ["light", "dark"]) {
      await click("外观");
      await wait("!!document.querySelector('.settings-dialog [aria-label=主题]')");
      await js(`(()=>{const field=document.querySelector('.settings-dialog [aria-label=主题]');field.value=${JSON.stringify(theme)};field.dispatchEvent(new Event('change',{bubbles:true}));})()`);
      await wait(`document.documentElement.dataset.theme===${JSON.stringify(theme)}`);
      await click("关闭");
      await wait("!document.querySelector('.settings-dialog') && !!document.querySelector('.agent-overview').getClientRects().length");
      await snap(`03-subagents-${theme}.png`);
    }
    await new Promise(resolve => {
      win.webContents.once("did-finish-load", resolve);
      win.webContents.reload();
    });
    await wait(`document.querySelector(${JSON.stringify(selector(parent.id))})?.getAttribute('aria-current')==='page' && document.querySelectorAll('.side-agent-row').length===3`);
    assert.deepEqual((await get(root + "/subtasks/overview")).body.tasks.map(row => [row.id,row.nickname]), overview.body.tasks.map(row => [row.id,row.nickname]));
    assert.equal(await js("document.documentElement.dataset.theme"), "dark");
    passed.push("light and dark sidebar render and the selected parent, tab, range and theme survive Electron reload");
    fs.writeFileSync(path.join(out, "cases.json"), JSON.stringify({ parent: parent.id, other: other.id, peer: peer.id, discussion: discussion.id, codeRun, workspace, worktree, turns }, null, 2));
    const gitPath = process.env.HARNESS_GIT;
    const repo = path.resolve(__dirname, "..");
    const launcher = [
      "@echo off", "setlocal DisableDelayedExpansion",
      ...Object.entries({ HARNESS_DATA: "%~dp0data", HARNESS_USER_DATA: "%~dp0profile",
        HARNESS_MODELS: "%~dp0models.json", HARNESS_CREDS: "%~dp0no-credentials",
        HARNESS_HOOKS: "%~dp0no-user-hooks.json", HARNESS_HABITS: "%~dp0owned-habits.md",
        HARNESS_HABITS_INDEX: "%~dp0owned-habits-index.json", HARNESS_PORT: process.env.HARNESS_TEST_CASE_PORT || "18976",
        HARNESS_UI: "v2", HARNESS_COMPILED_CORE: "", HARNESS_START_HIDDEN: "",
        HARNESS_API_KEY: "", HARNESS_MODEL: "", HARNESS_BASE_URL: "",
        HARNESS_PYTHON: process.env.HARNESS_PYTHON, HARNESS_GIT: gitPath })
        .map(([key, value]) => `set "${key}=${value}"`),
      `call "${path.join(repo, "desktop", "start.bat")}"`, "",
    ].join("\r\n");
    fs.writeFileSync(path.join(out, "Open-Harness-Worktree-Cases.bat"), launcher);
  } finally { setFixture(null); }
};
