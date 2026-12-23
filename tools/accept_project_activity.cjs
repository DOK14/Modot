const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");

module.exports = async ({ win, js, wait, click, input, request, passed, out, first, holdScope, setFixture }) => {
  const base = "/api/v2/conversations/threads";
  const get = route => js(`window.workbench.request({path:${JSON.stringify(route)}})`);
  const data = response => {
    assert.equal(response.status, 200, JSON.stringify(response.body));
    return response.body;
  };
  const post = async (route, body) => data(await request(route, body));
  const workspace = path.join(out, "shared-source");
  const isolated = path.join(out, "isolated-source");
  const original = "ACTIVITY_ORIGINAL\n";
  const written = "ACTIVITY_AGENT_CHANGE\n" + Array.from({length:340}, (_, i) => `review_line_${i+1}\n`).join("");
  fs.mkdirSync(workspace);
  fs.writeFileSync(path.join(workspace, "shared.txt"), original);
  fs.writeFileSync(path.join(workspace, "other.txt"), "ACTIVITY_OTHER\n");
  const git = (...argv) => execFileSync(process.env.HARNESS_GIT, argv, { cwd: workspace, windowsHide: true });
  git("init", "-b", "agent/activity");
  git("add", ".");
  git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial");
  git("worktree", "add", "-b", "agent/activity-isolated", isolated);
  const project = await post("/api/v2/projects", { name: "项目动态验收" });
  const resources = `/api/v2/projects/${project.id}/resources`;
  async function resource(folder, write = false) {
    const item = await post(resources, { path: folder, kind: "code" });
    await post(`${resources}/${item.id}/permission`, { permission: "read", confirm: true, write });
    return item.id;
  }
  const readerResource = await resource(workspace);
  const writerResource = await resource(workspace, true);
  const isolatedResource = await resource(isolated);
  const actors = new Map();
  async function actor(marker, title, rid, file = "shared.txt") {
    const thread = await post(base, { title, projectId: project.id });
    const url = `${base}/${thread.id}`;
    await post(url + "/scope", { projectId: project.id, resourceIds: [rid] });
    const item = { marker, id: thread.id, url, rid, file, requests: [] };
    actors.set(marker, item);
    return item;
  }
  const related = await actor("RELATED", "共享读取中", readerResource);
  const paused = await actor("PAUSED", "共享暂停会话", readerResource);
  const unrelated = await actor("OTHER", "读取另一文件", readerResource, "other.txt");
  const separate = await actor("ISOLATED", "隔离工作树", isolatedResource);
  const writer = await actor("WRITER", "共享写入者", writerResource);
  const readers = [related, paused, unrelated, separate];
  const activityPath = actor => actor.url + "/project-activity";
  const activity = async actor => data(await get(activityPath(actor)));
  const until = async (predicate, label) => {
    const end = Date.now() + 45000;
    while (Date.now() < end) {
      if (await predicate()) return;
      await new Promise(resolve => setTimeout(resolve, 125));
    }
    throw Error(label + " timed out");
  };
  const select = async id => {
    const selector = `[data-conversation-id="${id}"] > button`;
    await wait(`!!document.querySelector(${JSON.stringify(selector)})`);
    await js(`document.querySelector(${JSON.stringify(selector)}).click()`);
    await wait(`document.querySelector(${JSON.stringify(selector)})?.getAttribute('aria-current')==='page'`);
  };
  const trigger = ".project-activity-trigger";
  const dialog = "dialog[open][aria-label=项目动态]";
  const answer = (res, content) => {
    if (!res.headersSent) res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end("data: " + JSON.stringify({ choices: [{ delta: { content }, finish_reason: "stop" }] }) + "\n\ndata: [DONE]\n\n");
  };
  setFixture((body, res, tool) => {
    const latest = [...body.messages].reverse().find(message => message.role === "user")?.content;
    const marker = typeof latest === "string" && latest.match(/ACTIVITY_(RELATED|PAUSED|OTHER|ISOLATED|WRITER)(?:_(RESUME|AFTER|DUAL|BURST|RECHECK|FAILREAD))?\b/);
    if (!marker) return false;
    const current = actors.get(marker[1]);
    const result = body.messages.at(-1)?.role === "tool" ? body.messages.at(-1).content : null;
    current.requests.push({
      followup: marker[2], result,
      notices: body.messages.filter(message => message.role === "system" && message.content.startsWith("项目动态：")).map(message => message.content),
    });
    if (marker[2] === "DUAL" && !result) tool(res, "read_project_resource", {
      resource_id: isolatedResource, path: "other.txt",
    }, "activity-secondary-resource");
    else if (["RECHECK", "FAILREAD"].includes(marker[2]) && !result) tool(res, "read_project_resource", {
      resource_id: current.rid, path: marker[2] === "RECHECK" ? current.file : "missing.txt",
    }, "activity-" + marker[2]);
    else if (marker[2] === "AFTER" && !result) tool(res, "read_project_activity", {}, "activity-project-summary");
    else if (marker[2]) answer(res, "ACTIVITY_FOLLOWUP_DONE");
    else if (current === writer) {
      if (!result) tool(res, "write_project_file", {
        resource_id: current.rid, relative_path: current.file,
        text: written, expected_revision: createHash("sha256").update(original).digest("hex"),
      }, "activity-write");
      else answer(res, "ACTIVITY_WRITE_DONE");
    } else if (!result) {
      tool(res, "read_project_resource", { resource_id: current.rid, path: current.file }, "activity-read");
    } else if (result.includes("activity-recheck") || current.release) {
      answer(res, "ACTIVITY_READ_DONE");
    } else {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(": held at request boundary\n\n");
      const heartbeat = setInterval(() => res.write(": waiting\n\n"), 200);
      res.on("close", () => clearInterval(heartbeat));
      current.release = () => {
        if (res.destroyed) return;
        tool(res, "read_project_resource", { resource_id: current.rid, path: current.file }, "activity-recheck");
      };
    }
    return true;
  });
  try {
    await Promise.all(readers.map(current => post(current.url + "/send", { text: "ACTIVITY_" + current.marker, crew: "l0" })));
    await until(() => readers.every(current => current.release), "four simultaneous readers");
    for (const current of readers) {
      assert.match(current.requests[1].result, /ACTIVITY_(ORIGINAL|OTHER)/);
      assert.deepEqual(current.requests[1].notices, []);
    }
    assert.equal((await activity(paused)).active.length, 4);
    await select(paused.id);
    await click("请求停止");
    await until(async () => fs.existsSync(path.join(process.env.HARNESS_DATA, "runs", paused.id, "control.json")), "pause requested");
    paused.release();
    await until(async () => (await activity(paused)).history.some(run => run.conversationId === paused.id && run.state === "interrupted"), "paused task archive");
    await post(writer.url + "/send", { text: "ACTIVITY_WRITER", crew: "l0" });
    await until(async () => (await activity(writer)).history.some(run => run.conversationId === writer.id && run.state === "completed"), "writer archive");
    assert.equal(fs.readFileSync(path.join(workspace, "shared.txt"), "utf8"), written, writer.requests[1]?.result);
    assert.equal(fs.readFileSync(path.join(isolated, "shared.txt"), "utf8"), original);
    const notices = (await activity(paused)).notices;
    assert.equal(notices.length, 1);
    assert.equal(notices[0].path, "shared.txt");
    assert.equal(notices[0].conversationId, writer.id);
    assert.deepEqual((await activity(related)).notices, notices);
    for (const current of [unrelated, separate, writer]) assert.deepEqual((await activity(current)).notices, []);
    for (const current of [related, unrelated, separate]) current.release();
    await until(() => [related, unrelated, separate].every(current => current.requests.length >= 3), "next model boundaries");
    assert.match(related.requests[2].result, /ACTIVITY_AGENT_CHANGE/);
    assert.deepEqual(related.requests[2].notices, []);
    for (const current of [unrelated, separate]) assert.deepEqual(current.requests[2].notices, []);
    passed.push("four overlapping Electron conversations share one verified file event only with two actual readers; sibling files and a real Git worktree stay isolated");

    const reload = new Promise(resolve => win.webContents.once("did-finish-load", resolve));
    win.webContents.reload();
    await reload;
    await select(paused.id);
    await wait(`document.querySelector('${trigger}')?.textContent.trim()==='项目动态'`);
    await js(`document.querySelector('${trigger}').click()`);
    await wait(`[...document.querySelectorAll('${dialog} .project-activity-entry')].some(row=>row.textContent.includes('共享写入者') && row.textContent.includes('ACTIVITY_WRITE_DONE'))`);
    const panel = await js(`document.querySelector('${dialog}').textContent`);
    assert.match(panel, /共享暂停会话.*已暂停/);
    assert.match(panel, /ACTIVITY_WRITE_DONE/);
    assert.doesNotMatch(panel, /共享文件变更|shared\.txt|已核对本页变更/);
    await click("返回对话");
    await input("ACTIVITY_PAUSED_RESUME 继续");
    await click("发送");
    await until(() => paused.requests.some(item => item.followup === "RESUME"), "resumed provider request");
    assert.match(paused.requests.find(item => item.followup === "RESUME").notices.join(" "), /shared\.txt/);
    await until(async () => (await activity(paused)).history.some(run => run.conversationId === paused.id && run.state === "completed"), "resumed task archive");
    assert.deepEqual((await activity(paused)).notices, notices);
    await until(async () => (await activity(related)).notices.length === 0, "independent reader confirmed by rereading");
    for (const suffix of ["FAILREAD", "RECHECK"]) {
      await post(paused.url + "/send", { crew:"l0", text:"ACTIVITY_PAUSED_"+suffix });
      await until(async () => (await activity(paused)).history.some(run=>run.conversationId===paused.id && run.task?.includes(suffix)), suffix+" archived");
      const [before, after] = paused.requests.filter(item=>item.followup===suffix);
      assert.match(before.notices.join(" "), /shared\.txt/);
      if (suffix==="FAILREAD") {
        assert.equal(JSON.parse(after.result).ok,false);
        assert.deepEqual((await activity(paused)).notices,notices);
      } else {
        assert.match(after.result,/ACTIVITY_AGENT_CHANGE/);
        assert.deepEqual(after.notices,[]);
        assert.deepEqual((await activity(paused)).notices,[]);
      }
    }
    await js(`document.querySelector('${trigger}').click()`);
    await wait(`document.querySelectorAll('${dialog} .project-activity-group .project-activity-entry').length>=3`);
    await click("返回对话");
    await input("ACTIVITY_PAUSED_AFTER 再次核对");
    await click("发送");
    await until(() => paused.requests.some(item => item.followup === "AFTER"), "acknowledged provider request");
    assert.deepEqual(paused.requests.find(item => item.followup === "AFTER").notices, []);
    await until(() => paused.requests.some(item => item.followup === "AFTER" && item.result), "on-demand project activity tool");
    const summary = JSON.parse(paused.requests.find(item => item.followup === "AFTER" && item.result).result);
    assert.equal(summary.ok, true, JSON.stringify(summary));
    const foreign = summary.history.find(run => run.conversationId === writer.id && run.state === "completed");
    assert.ok(foreign);
    assert.equal(foreign.title,"项目会话");
    assert.equal(foreign.task,null);
    assert.equal(foreign.result,null);
    assert.ok(!JSON.stringify(summary).includes("ACTIVITY_WRITER"));
    const archive = (await activity(paused)).history;
    const writerIndex = archive.findIndex(run=>run.conversationId===writer.id);
    const relatedIndex = archive.findIndex(run=>run.conversationId===related.id);
    assert.match(archive[writerIndex].task,/ACTIVITY_WRITER/);
    assert.ok(relatedIndex>=0 && relatedIndex<writerIndex, "reader started first and finished later, so it appears above the writer");
    assert.ok(summary.history.some(run => run.conversationId === paused.id && run.state === "interrupted"));
    assert.deepEqual(summary.notices, []);
    assert.ok(!JSON.stringify(summary).includes("ACTIVITY_AGENT_CHANGE"));
    passed.push("progress UI has distinct run tasks and no file notices; resumed notice survives delivery and failed reads, then a real version read confirms it only for that session");
    passed.push("actual model tool receives another conversation's status without its title, prompt or result; human archive retains them and orders by completion");

    const ws = await post("/api/v2/workspaces", { path: workspace });
    const file = `/api/v2/workspaces/${ws.id}/file`;
    const previous = data(await get(file + "?path=shared.txt"));
    const unchanged = await post(file, { path: "shared.txt", text: previous.text, expectedRevision: previous.revision });
    assert.equal(unchanged.revision, previous.revision);
    assert.equal((await activity(paused)).notices.length, 0);
    const saved = await post(file, { path: "shared.txt", text: "ACTIVITY_HUMAN_CHANGE\n", expectedRevision: previous.revision });
    assert.notEqual(saved.revision, previous.revision);
    const human = (await activity(paused)).notices;
    assert.equal(human.length, 1);
    assert.equal(human[0].evidenceId, saved.humanActionId);
    const stale = await request(file, { path: "shared.txt", text: "STALE", expectedRevision: previous.revision });
    assert.equal(stale.status, 409);
    assert.deepEqual((await activity(paused)).notices, human);
    if (process.env.HARNESS_TEST_REVIEW_REFRESH === "1") {
      await require("./accept_review_refresh.cjs")({
        win,js,wait,click,select,writer,related,holdScope,passed,
        revokeReader: () => post(`${resources}/${readerResource}/permission`, { permission: "none" }),
      });
    }
    await post(`${resources}/${readerResource}/permission`, { permission: "none" });
    for (const current of [paused, related]) assert.deepEqual((await activity(current)).notices, []);
    passed.push("manual editor save produces one audited notice, a no-op produces none, and revocation immediately removes file notices");
    if (process.env.HARNESS_TEST_PROJECT_ACTIVITY_EDGE === "1") {
      await require("./probe_project_activity_edges.cjs")({
        js, wait, click, request, passed, out, holdScope, data, get, post, until,
        select, trigger, dialog, activity, activityPath, project, resources, readerResource,
        isolatedResource, isolated, file, paused, related, unrelated, separate,
      });
    }
  } finally {
    for (const current of readers) current.release?.();
    setFixture(null);
    await select(first.id);
  }
};
