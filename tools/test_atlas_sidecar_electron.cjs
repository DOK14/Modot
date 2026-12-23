/* Run with the same bundled runtime settings as test_native_atlas_electron.cjs.
 * Only the model is a loopback fixture. The renderer, workbench and git worktrees are real. */
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { run } = require("./test_native_atlas_electron.cjs");
const { wait } = require("./electron_cdp.cjs");

const threads = "/api/v2/conversations/threads";
const ask = "这个文件具体做什么，实际返回什么？";
const followUp = "刚才说的差值是怎么计算的？";
const answerA = "函数名写的是加法，实际返回两个参数的差。";
const answerB = "当前检出里实际返回两个参数的和。";
const summary = "计算两个输入值的差。";
const q = JSON.stringify;

function makeProvider() {
  const model = "main-without-turns", atlasModel = "atlas-panel-fixture";
  const received = [], problems = [];
  const state = { invalid: false };
  const server = http.createServer(async (req, res) => {
    const respond = data => {
      res.writeHead(200, {"Content-Type": "application/json"});
      res.end(q(data));
    };
    try {
      if (req.method === "GET") {
        return respond({data:[model, atlasModel].map(id => ({id, context_window:262144, max_output_tokens:1024}))});
      }
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      assert.equal(body.model, atlasModel, "The main model must not receive Atlas questions");
      const packet = q(body.messages);
      const tools = (body.tools ?? []).map(row => row.function.name);
      const receipt = body.messages.filter(row => row.role === "tool").at(-1);
      const last = receipt && JSON.parse(receipt.content);
      const reply = message => {
        const finish_reason = message.tool_calls ? "tool_calls" : "stop";
        return respond({model:atlasModel, choices:[{index:0, message:{role:"assistant", ...message}, finish_reason}]});
      };
      const call = (name, args) => {
        assert.ok(tools.includes(name), "Tool must be available: " + name);
        received.push(name);
        return reply({tool_calls:[{id:"atlas-" + received.length, type:"function",
          function:{name, arguments:q(args)}}]});
      };
      if (packet.includes(ask)) {
        assert.ok(!tools.includes("save_atlas_annotations"), "File questions must be read-only");
        assert.match(packet, /calc\.py/);
        const minus = packet.includes("return a - b"), plus = packet.includes("return a + b");
        assert.notEqual(minus, plus, "The model must see exactly one checkout's source");
        if (plus) assert.ok(!packet.includes(answerA), "Cross-checkout answer in model input");
        if (packet.includes(followUp)) {
          assert.ok(packet.includes(answerA), "Follow-up has the previous answer for this file");
          received.push("follow-up");
          await new Promise(resolve => { state.finishQuestion = resolve; res.once("close", resolve); });
          if (!res.destroyed) return reply({content:"迟到的回答"});
          return;
        }
        received.push(minus ? "ask-A" : "ask-B");
        return reply({content: minus ? answerA : answerB});
      }
      if (!receipt) return call("read_file", {path:"calc.py"});
      if (last?.path === "calc.py") {
        assert.ok(last.lines.includes("    return a - b"));
        if (state.invalid) return call("save_atlas_annotations", {items:[]});
        // Do not let the generation finish before the UI has asked and answered a question.
        await new Promise(resolve => { state.resume = resolve; res.once("close", resolve); });
        if (res.destroyed) return;
        return call("save_atlas_annotations", {annotations:[
          {targetType:"file", target:"calc.py", summary:"计算两个输入值。"},
          {targetType:"file", target:"calc.py", summary},
        ]});
      }
      if (state.invalid) assert.equal(last.code, "invalid_arguments");
      else assert.equal(last.saved, 1);
      return reply({content:"结束"});
    } catch (error) {
      problems.push(error.message);
      res.writeHead(400, {"Content-Type":"application/json"});
      res.end(q({error:{message:error.message}}));
    }
  });
  return {model, atlasModel, received, problems, state, server};
}

async function exercise({driver, api, js, node, click, check, capture, expect, visible, seed,
                         showChat, showAtlas, searchSymbol, graphOverview, provider, fixture, roots, git, out}) {
  const a = await seed("a");
  const b = path.join(fixture, "atlas-panel-B");
  execFileSync(git, ["-C", roots.a, "worktree", "add", "--detach", b, "HEAD"], {windowsHide:true, stdio:"pipe"});
  const original = fs.readFileSync(path.join(roots.a, "calc.py"), "utf8");
  fs.writeFileSync(path.join(b, "calc.py"), original.replace("return a - b", "return a + b"));
  const ctx = await api("/api/v2/workroom?conversationId=" + a.thread.id);
  const resources = "/api/v2/projects/" + ctx.project.id + "/resources";
  const second = await api(resources, {kind:"code", path:b});
  await api(resources + "/" + second.id + "/permission", {permission:"read", confirm:true});
  await api(a.endpoint + "/scope", {projectId:ctx.project.id, resourceIds:[a.resource.id, second.id]});
  await driver.page.call("Page.reload");
  await showChat(a);
  const draft = "旁问不应覆盖的聊天草稿";
  await driver.type(draft);
  await expect(node("#agent-composer") + "?.value===" + q(draft), "Keep a chat draft");
  const mainState = async () => {
    const run = path.join(out, "data", "runs", a.thread.id);
    const session = path.join(run, "session.json");
    const events = path.join(run, "events.jsonl");
    return {
      threads:(await api(threads)).threads.map(row => row.id).sort(),
      messages:fs.existsSync(session) ? JSON.parse(fs.readFileSync(session, "utf8")).msgs : [],
      events:fs.existsSync(events) ? fs.statSync(events).size : 0,
    };
  };
  const before = await mainState();
  const field = suffix => node("[data-atlas-sidecar-" + suffix + "]");
  const panel = field("panel");
  const question = field("question");
  const open = async () => {
    if (!await js(visible(panel))) await click(field("open"), "Open the Atlas sidecar");
    await expect(visible(panel), "Sidecar is visible");
  };
  const answer = text => expect("Array.from(document.querySelectorAll('[data-atlas-sidecar-answer=ready]'))" +
    ".some(el=>el.textContent.includes(" + q(text) + "))", "Read the file answer " + text);
  const compose = async text => {
    await expect(field("file") + "?.value==='calc.py'", "Selected symbol identifies calc.py");
    await js("(()=>{const input=" + question + ";Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(input," +
      q(text) + ");input.dispatchEvent(new Event('input',{bubbles:true}));})()");
  };
  const send = async text => {
    await compose(text);
    await click(field("send"), "Send a question without a main chat turn");
  };
  const switchRoot = async (resource, dir) => {
    const picker = node('[data-surface="atlas"] .workroom-project-picker');
    await click(picker + ".querySelector('summary')", "Select another checkout of this repository");
    const select = picker + ".querySelector('select[aria-label=项目代码目录]')";
    await expect(visible(select), "Show the checkout selector");
    await js("(()=>{const input=" + select + ";input.value=" + q(resource.id) +
      ";input.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await expect(picker + ".querySelector('summary').title===" + q(dir), "Switch the real checkout");
    await js(picker + ".open=false");
    await click(await searchSymbol("atlas_add_alpha"), "Select a symbol in the new checkout");
    await open();
  };

  await showAtlas();
  await check("Update reveals live tool results and a file question runs during generation", async () => {
    await click(await searchSymbol("atlas_add_alpha"), "Choose calc.py from the canvas");
    await click(field("action=refresh"), "Start generating annotations");
    await expect(visible(panel), "Update opens the sidecar without a second click");
    await wait(() => provider.state.resume, 15000);
    await expect(field("step=read") + "?.textContent.includes('calc.py')", "The read step shows the actual path");
    await send(ask);
    await answer(answerA);
    await expect(visible(field("update=cancel")), "Asking did not interrupt generation");
    await capture("sidecar-question");
    return {read:"calc.py", model:provider.atlasModel, answer:answerA};
  });
  await check("Stopping a follow-up leaves generation running", async () => {
    await send(followUp);
    await wait(() => provider.state.finishQuestion, 15000);
    await click(field("stop"), "Cancel only the follow-up");
    await expect(visible(field("answer=cancelled")), "Follow-up stopped");
    provider.state.finishQuestion();
    await expect(visible(field("update=cancel")), "The annotation job is still running");
    return {cancelled:"follow-up"};
  });
  await check("Collapsed work completes, refreshes the real graph and retains the conversation", async () => {
    const unsent = "待会儿再问的内容";
    await compose(unsent);
    await click(field("close"));
    await expect("!" + visible(panel), "Collapse the panel");
    await expect(visible(field("state=running")), "Collapsed control still shows the update");
    await capture("sidecar-collapsed");
    provider.state.resume();
    await expect(visible(field("state=ready")), "Generation finished with the panel closed");
    await open();
    await answer(answerA);
    await expect(question + ".value===" + q(unsent), "Collapsing keeps the unsent question");
    await compose("");
    await expect(visible(field("answer=cancelled")), "Cancelled follow-up stayed cancelled");
    assert.equal(await js(panel + ".textContent.includes('迟到的回答')"), false);
    const staged = await js("Array.from(document.querySelectorAll('[data-atlas-sidecar-step=save]'), el => el.textContent)");
    assert.equal(staged.length, 2, "Both drafts are visible, but only the latter survives");
    assert.ok(staged[0].includes("计算两个输入值。"));
    assert.ok(staged[1].includes(summary));
    const graph = await graphOverview(a);
    assert.equal(graph.overview.files.find(entry => entry.path === "calc.py").summary, summary);
    await expect(node("[data-modot-atlas-preview]") +
      "?.shadowRoot?.querySelector('.av-sym-node')?.textContent.includes('atlas_add_alpha')",
      "The selected symbol is still visible after the update");
    const transcript = await js(panel + ".textContent");
    assert.doesNotMatch(transcript, /基于之前的版本/, "Annotation changes do not make unchanged source stale");
    assert.deepEqual(transcript.match(/已(?:保存|写入) 1 条白话标注/g), ["已保存 1 条白话标注"],
      "Show the completed save only once in the sidecar");
    await capture("sidecar-saved");
    return {saved:summary};
  });
  await check("The same file in another git worktree gets its own answer", async () => {
    await switchRoot(second, b);
    await send(ask);
    await answer(answerB);
    assert.equal(await js(panel + ".textContent.includes(" + q(answerA) + ")"), false);
    await switchRoot(a.resource, roots.a);
    await answer(answerA);
    assert.equal(await js(panel + ".textContent.includes(" + q(answerB) + ")"), false);
    return {worktrees:2, path:"calc.py", answer:answerB};
  });
  await check("Rejected save arguments surface a concrete error without losing previous annotations", async () => {
    provider.state.invalid = true;
    await click(field("update=refresh"));
    await expect(visible(field("state=error")), "Wait for the update failure");
    await expect(visible(field("step=error")) + " && " + field("step=error") + ".textContent.includes('annotations')",
      "The failed step identifies the missing annotations argument");
    await capture("sidecar-error");
    const graph = await graphOverview(a);
    assert.equal(graph.overview.files.find(entry => entry.path === "calc.py").summary, summary);
    return {rejected:"invalid_arguments", preserved:summary};
  });
  await check("Atlas has not written to either checkout or the main conversation", async () => {
    await showChat(a);
    await expect(node("#agent-composer") + "?.value===" + q(draft), "Draft remains intact");
    assert.deepEqual(await mainState(), before);
    assert.equal(fs.readFileSync(path.join(roots.a, "calc.py"), "utf8"), original);
    assert.equal(fs.readFileSync(path.join(b, "calc.py"), "utf8"), original.replace("return a - b", "return a + b"));
    return {mainTurns:0, newThreads:0, draftKept:true, unchangedFiles:2};
  });
}

run({makeProvider, exercise}).catch(error => { console.error(error.stack); process.exitCode = 1; });
