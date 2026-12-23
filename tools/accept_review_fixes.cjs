const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({ js, wait, click, input, request, passed, out, first, holdScope }) => {
  const select = async (id, projectId) => {
    if (!projectId) {
      const all = await js("window.workbench.request({path:'/api/v2/conversations/threads'})");
      projectId = all.body.threads.find(thread => thread.id === id)?.projectId;
    }
    if (projectId) {
      const group = `document.querySelector('[data-project-group="${projectId}"] .sidebar-project-toggle')`;
      await wait(`!!${group}`);
      await js(`if (${group}.getAttribute('aria-expanded') === 'false') ${group}.click()`);
    }
    const selector = `[data-conversation-id="${id}"] > button`;
    await wait(`!!document.querySelector(${JSON.stringify(selector)})`);
    await js(`document.querySelector(${JSON.stringify(selector)}).click()`);
    await wait(`document.querySelector(${JSON.stringify(selector)})?.getAttribute('aria-current')==='page'`);
  };
  const create = async body => {
    const response = await request("/api/v2/conversations/threads", body);
    assert.equal(response.status, 200);
    return response.body.id;
  };
  const history = await create({ title: "长对话分页夹具" });
  const journal = path.join(process.env.HARNESS_DATA, "runs", history, "events.jsonl");
  fs.mkdirSync(path.dirname(journal), { recursive: true });
  const rows = Array.from({ length: 620 }, (_, i) => ({
    seq: i + 1, at: Date.now() / 1000, act: "user", role: "user",
    run_id: i.toString(16).padStart(32, "0"), text: `HISTORY_PAGE_${i}`,
  }));
  fs.writeFileSync(journal, rows.map(row => JSON.stringify(row)).join("\n") + "\n");
  await select(history);
  await wait("document.querySelector('#feed')?.textContent.includes('HISTORY_PAGE_619')");
  assert.equal(await js("document.querySelector('#feed').textContent.includes('HISTORY_PAGE_0')"), false);
  const scrollHistory=require("./scroll_history_electron.cjs");
  await scrollHistory(js,"document.querySelector('#feed')?.textContent.includes('HISTORY_PAGE_0')");
  await wait("document.querySelector('#feed')?.textContent.includes('HISTORY_PAGE_0')");
  await scrollHistory(js,"document.querySelector('#feed')?.textContent.includes('HISTORY_PAGE_619')","newer");
  await wait("document.querySelector('#feed')?.textContent.includes('HISTORY_PAGE_619')");
  passed.push("long conversation opens earlier history and returns to latest via real event pagination");

  const code = path.join(out, "review-position");
  fs.mkdirSync(code);
  for (const file of ["a.py", "b.py"]) fs.writeFileSync(path.join(code, file), "value = 1\n");
  for (const argv of [
    ["init", "-b", "agent/fixture"], ["add", "."],
    ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial"],
  ]) execFileSync(process.env.HARNESS_GIT, argv, { cwd: code, windowsHide: true });
  for (const file of ["a.py", "b.py"]) fs.writeFileSync(path.join(code, file), "value = 2\n");
  const project = (await request("/api/v2/projects", { name: "代码审查夹具" })).body.id;
  const resourceRoute = `/api/v2/projects/${project}/resources`;
  const resource = (await request(resourceRoute, { path: code, kind: "code" })).body.id;
  assert.equal((await request(`${resourceRoute}/${resource}/permission`, { permission: "read", confirm: true })).status, 200);
  const review = await create({ title: "审查阅读位置夹具", projectId: project });
  assert.equal((await request(`/api/v2/conversations/threads/${review}/scope`,
    { projectId: project, resourceIds: [resource] })).status, 200);
  await select(review, project);
  await input("保留本轮代码资料范围");
  await click("发送");
  await wait(`window.workbench.request({path:'/api/v2/conversations/threads'}).then(r=>r.body.threads.find(t=>t.id===${JSON.stringify(review)})?.runtime?.state==='completed')`);
  await click("查看代码改动");
  const visible = ".code-review-drawer:not([hidden])";
  await wait(`!!document.querySelector('${visible} [aria-label=代码审查范围]')`);
  await js(`(()=>{const select=document.querySelector('${visible} [aria-label=代码审查范围]');select.value='workspace';select.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  await wait(`document.querySelectorAll('${visible} .review-file').length===2`);
  await js(`document.querySelectorAll('${visible} .review-file')[1].click()`);
  await wait(`document.querySelector('${visible} .review-file[aria-current=true]')?.textContent.includes('b.py')`);
  await click("改后第 1 行");
  await click("收起代码审查");
  await wait(`!document.querySelector('${visible}')`);
  await select(first.id);
  await click("查看代码改动");
  await wait(`!!document.querySelector('${visible} [aria-label=代码审查范围]')`);
  await js(`(()=>{const scope=document.querySelector('${visible} [aria-label=代码审查范围]');scope.value='task';scope.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  await select(review, project);
  await click("查看代码改动");
  assert.equal(await js(`document.querySelector('${visible} [aria-label=代码审查范围]').value`), "workspace");
  await wait(`document.querySelector('${visible} .review-file[aria-current=true]')?.textContent.includes('b.py')`);
  await wait(`document.querySelector('${visible} .code-selection-feedback')?.textContent.includes('第 1 行')`);
  await select(first.id);
  await wait(`document.querySelector('${visible} [aria-label=代码审查范围]')?.value==='task'`);
  await select(review, project);
  await wait(`document.querySelector('${visible} [aria-label=代码审查范围]')?.value==='workspace'`);
  await wait(`document.querySelector('${visible} .review-file[aria-current=true]')?.textContent.includes('b.py')`);
  await click("收起代码审查");
  passed.push("code review retains scope and selected file after close and conversation switch");
  assert.equal((await request(`${resourceRoute}/${resource}/permission`, { permission: "none" })).status, 200);
  let reached = false;
  const release = holdScope(`/api/v2/conversations/threads/${review}/scope?review=1`,()=>{reached=true;});
  try {
    await click("查看代码改动");
    await wait(`document.querySelector('${visible}')?.textContent.includes('正在核对当前代码读取权限')`);
    for(let i=0;!reached&&i<100;i++)await new Promise(resolve=>setTimeout(resolve,40));
    assert.ok(reached, 'the reopened view must request a fresh permission snapshot');
    assert.equal(await js(`!!document.querySelector('${visible} .source-code-table, ${visible} .review-file')`), false);
  } finally {
    release();
  }
  await wait(`document.querySelector('${visible}')?.textContent.includes('当前没有可读代码资料')`);
  assert.equal(await js(`!!document.querySelector('${visible} .source-code-table')`), false);
  passed.push("reopened code review hides cached files during and after a delayed revoked scope response");
  await click("收起代码审查");
  await select(first.id);
};
