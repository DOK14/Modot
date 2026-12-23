const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({
  js, wait, click, request, passed, out, holdScope, data, get, post, until,
  select, trigger, dialog, activity, activityPath, project, resources, readerResource,
  isolatedResource, isolated, file, paused, related, unrelated, separate,
}) => {
  const report = [];
  const reportPath = path.join(out, "project-activity-edges.json");
  function check(name, observed, bug) {
    report.push({ name, result: bug ? "bug" : "passed", observed });
    fs.writeFileSync(reportPath, JSON.stringify(report, null, 2) + "\n");
    if (!bug) passed.push(name);
  }
  const grant = permission => post(`${resources}/${readerResource}/permission`, {
    permission, ...(permission === "read" ? { confirm: true } : {}),
  });
  const ack = (actor, seq) => post(activityPath(actor), { through: seq });
  const reset = async actor => {
    for (;;) {
      const page = await activity(actor);
      if (!page.notices.length) return;
      await ack(actor, page.notices.at(-1).seq);
    }
  };
  async function save(route, name, text) {
    const before = data(await get(route + "?path=" + name));
    const result = await post(route, { path: name, text, expectedRevision: before.revision });
    assert.notEqual(result.revision, before.revision);
    return result.humanActionId;
  }
  async function followup(suffix) {
    const before = (await activity(paused)).history.filter(run => run.conversationId === paused.id).length;
    await post(paused.url + "/send", { crew: "l0", text: "ACTIVITY_PAUSED_" + suffix });
    await until(async () => (await activity(paused)).history.filter(run => run.conversationId === paused.id).length > before,
      "follow-up archived: " + suffix);
    return paused.requests.filter(item => item.followup === suffix);
  }
  const open = () => js(`document.querySelector('${trigger}').click()`);
  const close = () => click("返回对话");

  await grant("read");
  await reset(paused);
  await reset(related);
  await select(paused.id);
  const savedIds = [];
  for (let i = 1; i <= 25; i++) {
    savedIds.push(await save(file, "shared.txt", "EDGE_PAGE_" + i));
  }
  const firstPage = await activity(paused);
  assert.equal(firstPage.noticesHasMore, true);
  assert.deepEqual(firstPage.notices.map(item => item.evidenceId), savedIds.slice(0, 20));
  const lastOnPage = firstPage.notices.at(-1).seq;
  assert.equal((await request(activityPath(paused), { through: lastOnPage + 1 })).status, 409);
  assert.equal((await request(activityPath(unrelated), { through: lastOnPage })).status, 409);
  await Promise.all([
    post(activityPath(paused), {sequences:firstPage.notices.map(notice=>notice.seq)}),
    ack(paused, lastOnPage),
    save(file, "shared.txt", "EDGE_PAGE_26").then(id => savedIds.push(id)),
  ]);
  assert.deepEqual((await activity(paused)).notices.map(item => item.evidenceId), savedIds.slice(20));
  assert.deepEqual((await activity(related)).notices.map(item => item.evidenceId), savedIds.slice(0, 20));
  await reset(paused);
  assert.deepEqual((await activity(paused)).notices, []);
  await reset(related);
  check("26 notices preserve exact pagination across concurrent acknowledgements and a new save",
    { firstPage: 20, nextPage: 6, unseenCursor: 409, unrelatedCursor: 409 });

  const revokedId = await save(file, "shared.txt", "EDGE_REVOKE_CACHE");
  await grant("none");
  assert.deepEqual((await activity(paused)).notices, []);
  await open();
  await wait(`!!document.querySelector('${dialog} [aria-label=任务留档]')`);
  assert.doesNotMatch(await js(`document.querySelector('${dialog}').textContent`),/shared\.txt|已核对本页变更/);
  await close();
  check("Revocation hides notices internally and the progress panel never displays file paths",
    { evidenceId: revokedId, serverNotices: 0 });
  await grant("read");
  await reset(paused);
  await reset(related);

  await post(paused.url + "/scope", { projectId: project.id, resourceIds: [readerResource, isolatedResource] });
  const dual = await followup("DUAL");
  assert.match(dual[1]?.result, /ACTIVITY_OTHER/);
  const isolatedWorkspace = await post("/api/v2/workspaces", { path: isolated });
  const secondary = `/api/v2/workspaces/${isolatedWorkspace.id}/file`;
  const older = await save(file, "shared.txt", "EDGE_HIDDEN_OLDER");
  const beforeRevoke = (await activity(paused)).notices;
  assert.deepEqual(beforeRevoke.map(item => item.evidenceId), [older]);
  await grant("none");
  const newer = await save(secondary, "other.txt", "EDGE_VISIBLE_NEWER");
  const whileRevoked = (await activity(paused)).notices;
  assert.deepEqual(whileRevoked.map(item => item.evidenceId), [newer]);
  const stalePage = await request(activityPath(paused), { sequences: [beforeRevoke[0].seq, whileRevoked[0].seq] });
  assert.equal(stalePage.status, 409);
  assert.deepEqual((await activity(paused)).notices, whileRevoked);
  await post(activityPath(paused), { sequences: [whileRevoked[0].seq] });
  await grant("read");
  const restored = (await activity(paused)).notices;
  const control = (await activity(related)).notices;
  assert.ok(control.some(item => item.evidenceId === older));
  check("Confirming a visible file does not discard an older notice hidden by temporary revocation",
    { hiddenSeq: beforeRevoke[0].seq, confirmedSeq: whileRevoked[0].seq,
      afterRegrant: restored.map(item => item.seq), controlAfterRegrant: control.map(item => item.seq) },
    restored.length !== 1 || restored[0].evidenceId !== older);
  await reset(paused);
  await reset(related);

  const quietFile = await save(secondary, "other.txt", "EDGE_QUIET_CHANGE");
  for (let i = 1; i <= 6; i++) await save(file, "shared.txt", "EDGE_NOISY_" + i);
  const all = (await activity(paused)).notices;
  assert.equal(all.length, 7);
  assert.equal(all[0].evidenceId, quietFile);
  const resumed = (await followup("BURST"))[0];
  assert.equal(resumed.notices.length, 1);
  const entries = JSON.parse(resumed.notices[0].match(/\[.*\]/)?.[0]);
  const automaticPaths = entries.map(item => item.path);
  check("Repeated edits to one file leave room in the automatic notice for other affected files",
    { uiPaths: [...new Set(all.map(item => item.path))], automaticPaths },
    automaticPaths.length !== 2 || !automaticPaths.includes("other.txt") || !automaticPaths.includes("shared.txt"));
  for (const actor of [unrelated, separate]) assert.deepEqual((await activity(actor)).notices, []);
  check("A separate worktree and a reader of another file remain unaffected during the burst",
    { events: 7, unrelatedNotices: 0, isolatedNotices: 0 });
  assert.deepEqual(report.filter(item => item.result === "bug"), [], "Project activity regressions remain");
};
