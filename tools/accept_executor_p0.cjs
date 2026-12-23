const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {execFileSync} = require("node:child_process");

module.exports = async ({js, wait, request, out, passed, setFixture}) => {
  const get = route => js(`window.workbench.request({path:${JSON.stringify(route)}})`);
  const post = async (route, body) => {
    const response = await request(route, body);
    assert.equal(response.status, 200, JSON.stringify(response.body));
    return response.body;
  };
  const root = path.join(out, "executor-p0-workspace");
  fs.mkdirSync(root);
  const source = path.join(root, "calc.py");
  fs.writeFileSync(source, "# 用户备注\ndef fee():\n    return 8\n");
  const git = (...args) => execFileSync(process.env.HARNESS_GIT, args, {cwd: root, windowsHide: true});
  git("init", "-b", "agent/p0");
  git("add", ".");
  git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial");
  const base = "/api/v2/conversations/threads";
  const project = await post("/api/v2/projects", {name: "单执行者 P0 验收"});
  const resources = `/api/v2/projects/${project.id}/resources`;
  const resource = await post(resources, {path: root, kind: "code"});
  await post(`${resources}/${resource.id}/permission`, {permission: "read", write: true, execute: true, confirm: true});
  const thread = await post(base, {title: "单执行者 · 编辑、澄清和产物", projectId: project.id});
  const route = base + "/" + thread.id;
  await post(route + "/scope", {projectId: project.id, resourceIds: [resource.id]});
  const execution = (await get(route + "/execution")).body;
  await post(route + "/execution", {expectedRevision: execution.next.revision, crew: "l0", charter: "off", modelCalls: 30});
  const directory = path.join(out, "data", "runs", thread.id);
  const checkpoint = () => JSON.parse(fs.readFileSync(path.join(directory, "session.json"), "utf8"));
  const progress = `window.workbench.request({path:${JSON.stringify(route + "/progress")}})`;
  const settle = async state => {
    await wait(`${progress}.then(r=>!r.body.runtime.active && r.body.runtime.state===${JSON.stringify(state)})`, 60000);
    if (errors.length) throw errors[0];
    return checkpoint();
  };
  const errors = [];
  const inspect = {resource_id: resource.id, relative_path: "calc.py"};
  let step = 0, check, output, required, proof;
  const reply = (res, content) => {
    res.writeHead(200, {"Content-Type":"text/event-stream"});
    res.end("data: " + JSON.stringify({choices: [{delta: {content}, finish_reason: "stop"}]}) + "\n\ndata: [DONE]\n\n");
  };
  setFixture((body, res, tool) => {
    const messages = JSON.stringify(body.messages);
    if (!messages.includes("EXECUTOR_P0")) return false;
    if (String(body.messages.at(-1)?.content).includes("EXECUTOR_P0_MISSING_PROOF")) {
      reply(res, "我认为已经验证。");
      return true;
    }
    const last = body.messages.at(-1);
    const send = (name, args) => tool(res, name, args, "p0-" + step);
    try {
      assert.doesNotMatch(String(body.messages[0].content), /你是「(规划者|复核者)」/);
      const result = last.role === "tool" ? JSON.parse(last.content) : {};
      switch (step++) {
        case 0: send("search_project_code", {...inspect, query: "return 8"}); break;
        case 1:
          assert.equal(result.ok, true);
          send("inspect_code", {...inspect, line: 2, line_count: 2}); break;
        case 2:
          assert.match(result.text, /return 8/);
          send("ask_human", {question: "基础运费改成多少？", options: ["12", "15"]}); break;
        case 3:
          assert.match(messages, /12.*补充：保留用户备注/);
          send("inspect_code", inspect); break;
        case 4:
          send("edit_project_file", {...inspect, expected_revision: result.revision,
            old_text: "return 8", new_text: "return 12"}); break;
        case 5:
          assert.equal(result.ok, true);
          check = {resource_id: resource.id, expected_revision: result.projectRevision};
          send("publish_artifact", {title: "运费验证脚本", format: "text",
            text: "from pathlib import Path\nfrom calc import fee\nassert fee() == 12\nPath('.harness-check/result.html').write_text('<p>fee=12</p>', encoding='utf8')"}); break;
        case 6:
          assert.equal(result.ok, true);
          check = {...check, argv: [process.env.HARNESS_PYTHON, ".harness-check/input.py"],
            material: {artifact_id: result.id, version_id: result.version.id}, retain_output: "result.html"};
          send("run_project_check", check); break;
        case 7:
          assert.equal(result.verification.status, "passed", JSON.stringify(result));
          output = result.process.retainedOutput;
          proof = result._harnessEvidence.actionId;
          assert.ok(output?.versionId, JSON.stringify(result));
          send("run_project_check", check); break;
        case 8:
          assert.equal(result.code, "verification_closed");
          assert.deepEqual(result.retainedOutput, output);
          send("read_artifact", {artifact_id: output.artifactId, version_id: output.versionId}); break;
        case 9:
          assert.match(result.text, /<p>fee=12<\/p>/);
          assert.equal(result.version.source.logicalTaskId, checkpoint().taskInput.id);
          assert.equal(result.version.source.demandRevision, 2);
          send("record_delivery_evidence", {payload: {operation: "coverage",
            expectedRevision: required.revision, requirementId: required.record.id,
            target: {kind: "code", id: resource.id, revision: check.expected_revision},
            kind: "automatic", actionId: proof, note: "运行断言核对基础运费为 12。"}}); break;
        case 10:
          assert.equal(result.ok, true, JSON.stringify(result));
          reply(res, "运费已改成 12，隔离验证通过，用户备注已保留。"); break;
        case 11:
          assert.match(messages, /新任务：EXECUTOR_P0/);
          reply(res, "独立任务已收到，当前基础运费是 12。"); break;
        case 12:
          assert.match(messages, /EXECUTOR_P0_CUTOFF/);
          setTimeout(() => {
            if (!res.destroyed) reply(res, "超过请求截止的答复。");
          }, 6500);
          break;
        case 13:
          assert.match(messages, /EXECUTOR_P0_AFTER_CUTOFF/);
          reply(res, "截止后的新请求已单独处理。"); break;
        default: throw Error("Unexpected P0 call");
      }
    } catch (error) {
      errors.push(error);
      reply(res, "测试回执异常。");
    }
    return true;
  });
  try {
    await post(route + "/send", {text: "EXECUTOR_P0 更新基础运费并验证。"});
    const first = await settle("waiting_approval");
    assert.equal(first.taskInput.kind, "new");
    assert.equal(first.waitQuestion, true);
    required = await post(route + "/delivery", {id: "p0-required-fee-check", operation: "requirement",
      expectedRevision: 0, required: true, target: {kind: "code", id: resource.id},
      text: "必须运行检查，验证基础运费是用户选定的值"});
    await post(route + "/send", {text: "12\n补充：保留用户备注。"});
    const second = await settle("completed");
    assert.equal(second.taskInput.id, first.taskInput.id);
    assert.equal(second.taskInput.kind, "answer_amend");
    assert.equal(second.taskInput.revision, 2);
    assert.equal(second.taskInput.questionRunId, first.run_id);
    assert.equal(second.verify.codeChecks.status, "checked");
    assert.equal(second.verify.acceptance.requirements[0].status, "passed");
    assert.equal(fs.readFileSync(source, "utf8"), "# 用户备注\ndef fee():\n    return 12\n");
    assert.equal(fs.existsSync(path.join(root, ".harness-check")), false);
    await post(route + "/send", {text: "新任务：EXECUTOR_P0 告诉我当前基础运费。"});
    const third = await settle("completed");
    assert.equal(third.taskInput.kind, "new");
    assert.notEqual(third.taskInput.id, second.taskInput.id);
    const deadlineFile = path.join(directory, "benchmark-deadline.json");
    const cutoff = Number(execFileSync(process.env.HARNESS_PYTHON,
      ["-c", "import time; print(time.monotonic()+5)"], {windowsHide: true}).toString());
    fs.writeFileSync(deadlineFile, JSON.stringify({work: cutoff, review: cutoff}));
    await post(route + "/send", {text: "EXECUTOR_P0_CUTOFF 这次请求将到期。"});
    const timedOut = await settle("interrupted");
    fs.unlinkSync(deadlineFile);
    assert.equal(timedOut.status, "paused");
    await post(route + "/send", {text: "EXECUTOR_P0_AFTER_CUTOFF 这是下一项工作。"});
    const after = await settle("completed");
    assert.equal(after.taskInput.kind, "new");
    assert.equal(after.taskInput.previousStatus, "paused");
    assert.notEqual(after.taskInput.id, timedOut.taskInput.id);
    assert.equal(step, 14);
    const blocked = await post(base, {title: "单执行者 · 缺少必验凭据", projectId: project.id});
    const blockedRoute = base + "/" + blocked.id;
    await post(blockedRoute + "/scope", {projectId: project.id, resourceIds: [resource.id]});
    await post(blockedRoute + "/execution", {expectedRevision: 1, crew: "l0", charter: "off"});
    const threadButton = `[data-conversation-id="${blocked.id}"] > button`;
    await wait(`!!document.querySelector(${JSON.stringify(threadButton)})`);
    await js(`document.querySelector(${JSON.stringify(threadButton)}).click()`);
    await wait("!!document.querySelector('.delivery-review summary')");
    await js("document.querySelector('.delivery-review summary').click()");
    const option = "code:" + resource.id;
    await wait(`Array.from(document.querySelector('[aria-label="验收目标"]')?.options || []).some(o=>o.value===${JSON.stringify(option)})`);
    await js(`(()=>{const e=document.querySelector('[aria-label="验收目标"]');e.value=${JSON.stringify(option)};e.dispatchEvent(new Event('change',{bubbles:true}))})()`);
    await wait("!!document.querySelector('[aria-label=当前验收版本]')");
    await js(`(()=>{
      const text=document.querySelector('[aria-label="新增验收要求"]');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(text,'必须有实际检查回执');
      text.dispatchEvent(new Event('input',{bubbles:true}));
      text.closest('fieldset').querySelector('input[type=checkbox]').click();
    })()`);
    await wait("Array.from(document.querySelectorAll('.delivery-review button')).some(b=>b.textContent.trim()==='登记要求'&&!b.disabled)");
    await js("Array.from(document.querySelectorAll('.delivery-review button')).find(b=>b.textContent.trim()==='登记要求').click()");
    await wait("Array.from(document.querySelectorAll('.delivery-review ol>li')).some(row=>row.textContent.includes('必须有实际检查回执')&&row.textContent.includes('必验项'))");
    await post(blockedRoute + "/send", {text: "EXECUTOR_P0_MISSING_PROOF 执行验收。"});
    const blockedProgress = `window.workbench.request({path:${JSON.stringify(blockedRoute + "/progress")}})`;
    await wait(`${blockedProgress}.then(r=>!r.body.runtime.active && r.body.runtime.state==="interrupted")`, 45000);
    const blockedState = JSON.parse(fs.readFileSync(path.join(out, "data", "runs", blocked.id, "session.json"), "utf8"));
    assert.equal(blockedState.verify.acceptance.ok, false);
    assert.equal(blockedState.verify.acceptance.requirements[0].status, "unverified");
    passed.push("L0 search, line read, question and amendment preserve one task; a new request gets a new task");
    passed.push("L0 scoped edit, actual isolated fixture, retained HTML, duplicate receipt and final version close correctly");
    passed.push("L0 request cutoff settles before the next ordinary message starts a fresh task");
    passed.push("L0 mandatory delivery requires current evidence and rejects an unsupported success claim");
  } finally {
    setFixture(null);
  }
};
