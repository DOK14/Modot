const assert = require("node:assert/strict");

module.exports = async ({ win, js, wait, click, select, writer, related, revokeReader, holdScope, passed }) => {
  const call = title => `Array.from(document.querySelectorAll('article.activity > details')).find(d=>d.querySelector('summary')?.textContent.includes(${JSON.stringify(title)}))`;
  const writerCall = call("修改 shared.txt");
  await select(writer.id);
  await wait(`!!(${writerCall})`);
  await js(`(()=>{const group=(${writerCall}).closest('.tool-step-batch');if(group&&!group.open)group.querySelector('summary').click()})()`);
  assert.equal(await js(`(${writerCall}).open`), false);
  assert.equal(await js("!!document.querySelector('.inline-code-file')"), false);
  const evidence = `(${writerCall}).querySelector('summary button[aria-label="审查这次调用"]')`;
  await js(`${evidence}.focus()`);
  assert.equal(await js(`document.activeElement===${evidence}`),true);
  await js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}))");
  await wait("!!document.querySelector('.evidence-inspector .evidence-detail-card')");
  assert.equal(await js(`(${writerCall}).open`), false);
  await click("关闭证据审查");
  await js(`(${writerCall}).querySelector('summary').click()`);
  await wait(`!!(${writerCall}).querySelector('[aria-label="调用日志"]') && !!(${writerCall}).querySelector('.inline-code-scroll')`);
  assert.match(await js(`(${writerCall}).textContent`), /代码改动/);
  assert.doesNotMatch(await js(`(${writerCall}).textContent`), /展开当前片段/);
  const diff = `(${writerCall}).querySelector('.inline-code-scroll')`;
  await js(`(()=>{const node=${diff};node.scrollTop=node.scrollHeight;})()`);
  await wait(`(${writerCall}).textContent.includes('review_line_340') && (${writerCall}).textContent.includes('已到差异末尾')`);
  await js(`(${writerCall}).querySelector('[aria-label="改后第 341 行"]').click()`);
  await wait("document.querySelector('.code-review-drawer:not([hidden]) [data-new-line=\"341\"][data-code-anchor]')?.textContent.includes('review_line_340')");
  assert.match(await js("document.querySelector('.code-review-drawer:not([hidden])').textContent"), /shared\.txt/);
  await click("收起代码审查");
  await js(`(${writerCall}).querySelector('summary').click()`);
  await wait(`!(${writerCall}).querySelector('.inline-code-scroll')`);
  passed.push("collapsed tool row opens evidence by keyboard; expandable body separates logs and scrolls 341 source lines across pages into pinned review");

  const size = win.getSize();
  try {
    win.setSize(960, 720);
    await select(related.id);
    const lastRead = `Array.from(document.querySelectorAll('article.activity > details')).filter(d=>d.closest('[data-tool-group="read_project_resource"]')||d.querySelector('summary')?.textContent.includes('shared.txt')).at(-1)`;
    await wait(`!!(${lastRead})`);
    await js(`(()=>{const group=(${lastRead}).closest('.tool-activity-group');if(group&&!group.open)group.querySelector('summary').click()})()`);
    if (!await js(`(${lastRead}).open`)) await js(`(${lastRead}).querySelector('summary').click()`);
    await wait(`(${lastRead}).querySelector('pre')?.scrollHeight > (${lastRead}).querySelector('pre')?.clientHeight`);
    const end = `(${lastRead}).querySelector('summary button[aria-label$="末尾"]')`;
    await wait(`!!${end}`);
    await js(`${end}.click()`);
    await wait(`(()=>{const p=(${lastRead}).querySelector('pre');return p.scrollHeight-p.clientHeight-p.scrollTop<12})()`);
    assert.equal(await js(`(${lastRead}).open`), true);
    assert.equal(await js(`!!${end}`), false);
    passed.push("the narrow tool row exposes a tail icon only for a long log away from its end; activating it keeps the details open");
    const releaseScope = holdScope(related.url + "/scope");
    try {
      await revokeReader();
      await wait(`(${lastRead}).open && !(${lastRead}).querySelector('pre') && !!(${lastRead}).querySelector('[aria-label="调用日志"] [role="alert"]')`);
    } finally {
      releaseScope();
    }
    passed.push("revoking a resource hides an expanded log even before the conversation scope refresh returns");
  } finally {
    win.setSize(...size);
  }
};
