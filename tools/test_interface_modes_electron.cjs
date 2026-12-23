// Compare the same completed turn and its original tool evidence in both interface modes.
// The native Atlas harness owns an offscreen app, isolated profile, temporary project and loopback model.
const assert = require("node:assert/strict");
const http = require("node:http");
const {run} = require("./test_native_atlas_electron.cjs");

const marker = "MODE_SOURCE_27";
const answer = "已核对本轮需求";
const thoughtHead = "先看本轮原文";
const thoughtTail = "已找到核对位置";

function makeProvider() {
  const model = "interface-mode-fixture";
  const received = [], problems = [];
  let callSeq = 0;
  const packet = (delta, finish_reason = null) =>
    "data: " + JSON.stringify({choices:[{index:0,delta,finish_reason}]}) + "\n\n";
  const server = http.createServer(async (req, res) => {
    try {
      if (req.method === "GET") {
        res.setHeader("Content-Type", "application/json");
        return res.end(JSON.stringify({data:[{id:model,context_window:131072,max_output_tokens:1024}]}));
      }
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      assert.ok(body.stream);
      const lastUser = body.messages.map(m => m.role).lastIndexOf("user");
      const receipt = body.messages.slice(lastUser + 1).find(message => message.role === "tool");
      res.setHeader("Content-Type", "text/event-stream");
      if (!receipt) {
        assert.ok(body.tools.some(tool => tool.function.name === "read_task_requirements"));
        received.push("read_task_requirements");
        const callId = "mode-read-" + (++callSeq);
        res.write(packet({reasoning_content:thoughtHead}));
        // Hold the next chunk until the test sees the live thought, without a timed delay.
        provider.finishThought = () => {
          res.write(packet({reasoning_content:"\n\n" + "核实原始要求。\n\n".repeat(42) + thoughtTail}));
          res.end(packet({tool_calls:[{index:0,id:callId,type:"function",
            function:{name:"read_task_requirements",arguments:"{}"}}]}, "tool_calls") + "data: [DONE]\n\n");
        };
        return;
      }
      const result = JSON.parse(receipt.content);
      assert.ok(result.ok && result.text.includes(marker));
      received.push("reply");
      const sendReply = () => {
        res.end(packet({content:"**" + answer + "**\n\n\x60" + marker + "\x60"}, "stop") + "data: [DONE]\n\n");
      };
      if (provider.holdNextReply) {
        provider.holdNextReply = false;
        provider.finishReply = sendReply;
        return;
      }
      sendReply();
    } catch (error) {
      problems.push(error.message);
      if (!res.headersSent) res.writeHead(400);
      res.end();
    }
  });
  const provider = {server, model, received, problems};
  return provider;
}

run({makeProvider, async exercise({driver, js, node, click, check, expect, visible, seed, showChat,
                                  showAtlas, searchSymbol, provider}) {
  const project = await seed("a");
  const mode = node('#settings-appearance [data-setting-item="interface-mode"] select');
  const saved = "JSON.parse(localStorage.getItem('workbench-v2-preferences') || '{}')";
  const composer = node("#agent-composer");

  async function reload() {
    const start = await js("performance.timeOrigin");
    await driver.page.call("Page.reload");
    await expect("performance.timeOrigin!==" + start + " && " + visible(composer), "Wait for the new renderer");
    await showChat(project);
  }
  async function openAppearance() {
    await click(node(".application-settings-trigger"));
    await click(node("#tab-appearance"));
    await expect(visible(mode), "Open Settings → Appearance → Interface mode");
  }
  async function choose(value) {
    await js(`(() => {const field=${mode};field.value=${JSON.stringify(value)};
      field.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    await expect(mode + ".value===" + JSON.stringify(value) + " && " + saved + ".interfaceMode===" +
      JSON.stringify(value), "Store the selected mode");
    await click(node(".settings-dialog header button"));
    await expect("!document.querySelector('.settings-dialog')", "Close settings");
  }
  async function assertMode(value) {
    await expect("document.documentElement.dataset.interfaceMode===" + JSON.stringify(value), "Apply " + value);
    const prefs = await js(saved);
    assert.equal(prefs.interfaceMode, value);
    assert.equal(prefs.theme, "light");
    assert.equal(prefs.compact, true);
    assert.equal(prefs.readingWidth, "wide");
    assert.equal(await js("document.documentElement.dataset.theme"), "light");
    assert.equal(await js("document.documentElement.dataset.density"), "compact");
  }

  await reload();
  await check("Normal by default, minimal keeps theme, density and reading width", async () => {
    await openAppearance();
    assert.equal(await js(mode + ".value"), "normal");
    assert.equal(await js("document.documentElement.dataset.interfaceMode"), "normal");
    assert.deepEqual(await js("Array.from(" + mode + ".options,o=>[o.value,o.text])"),
      [["normal","正常模式"],["minimal","极简模式"]]);
    await click(node('[data-theme-choice="light"]'));
    await click(node('[data-setting-item="density"] input'));
    await click(node('[data-reading-width-choice="wide"]'));
    await choose("minimal");
    await assertMode("minimal");
    assert.equal(await js("getComputedStyle(document.documentElement).getPropertyValue('--shadow-lg').trim()"),"none");
  });

  await check("Minimal streams a thought before the tool call and displays the completed answer", async () => {
    await driver.type("核对本轮原文中的标记 " + marker);
    await click(node("#go"));
    const live = "Array.from(document.querySelectorAll('#feed article.activity summary'))" +
      ".find(e=>e.textContent.includes('正在梳理当前步骤'))";
    try {
      await expect(visible(live), "Show live reasoning", 30000);
      if (await js(live + ".getAttribute('aria-expanded')==='false'")) await click(live);
      await expect(node("#feed .thought-block") + "?.innerText.includes(" + JSON.stringify(thoughtHead) + ")",
        "The first thought chunk is readable before completion");
      assert.equal(await js("!!" + live + ".querySelector('[data-modot-thinking-eye]')"), true,
        "Live thinking row must display the Modot optical eye indicator");
      assert.equal(await js("!!" + live + ".querySelector('[data-modot-live-ticker]')"), false,
        "Minimal mode must show only the extracted thought title without a rolling preview");
      assert.equal(await js(live + ".querySelector('.step-headline')?.textContent?.includes(" + JSON.stringify(thoughtHead) + ")"), true,
        "Minimal mode live thinking row must show the high-entropy extracted headline");
      assert.equal(await js("getComputedStyle(" + live + ".querySelector('.modot-eye-scan')).animationName"), "none",
        "Minimal mode must pause the optical eye scan animation");
      assert.equal(await js("getComputedStyle(" + live + ".querySelector('.conversation-step-label')).animationName"),"none");
      assert.equal(await js("getComputedStyle(" + live + ".querySelector('.step-headline')).animationName"),"none");
      await click(live);
      await expect(live + ".getAttribute('aria-expanded')==='false'", "Collapse the live thought");
    } finally {
      provider.finishThought?.();
    }
    await expect(node("#feed .msg.agent .body strong") + "?.innerText===" + JSON.stringify(answer),
                 "Render the Markdown answer", 30000);
    await expect(visible(node("#feed .conversation-process > summary")), "Finish the conversation process");
  });

  let action;
  async function readTurn(value) {
    await reload();
    await assertMode(value);
    const body = node("#feed .msg.agent .body");
    await expect(body + "?.querySelector('strong')?.innerText===" + JSON.stringify(answer) +
      " && " + body + "?.querySelector('code')?.innerText===" + JSON.stringify(marker),
      "Restore the answer and its inline code");
    await click(node("#feed .conversation-process > summary"), "Expand the recorded process");
    const thought = "Array.from(document.querySelectorAll('#feed .conversation-process article.activity summary'))" +
      ".find(e=>e.textContent.includes('思考详情'))";
    await click(thought, "Expand the completed thought");
    const box = node("#feed .thought-block");
    await expect(visible(box) + " && " + box + ".scrollHeight>" + box + ".clientHeight", "Keep thought scrolling");
    assert.ok(await js(box + ".innerText.includes(" + JSON.stringify(thoughtHead) + ")"));
    assert.ok(await js(box + ".innerText.includes(" + JSON.stringify(thoughtTail) + ")"));
    await js(box + ".scrollTop=" + box + ".scrollHeight");
    await expect(box + ".scrollTop>0", "Read the end of a long thought");
    await click(node('#feed .conversation-process [aria-label="审查这次调用"]'), "Inspect this tool call");
    const inspector = node(".evidence-inspector [data-action-id]");
    await expect(visible(inspector), "Show the original evidence");
    const id = await js(inspector + ".dataset.actionId");
    assert.ok(id);
    if (action) assert.equal(id, action);
    action = id;
    await click(node(".evidence-inspector .evidence-record-drawer > summary"), "Open the call record");
    const record = node(".evidence-inspector .evidence-record-content");
    await expect(record + "?.innerText.includes('read_task_requirements') && " +
      inspector + "?.innerText.includes(" + JSON.stringify(marker) + ")", "Verify tool and original output");
    await click(node(".evidence-inspector header button"));
    await expect("!document.querySelector('.evidence-inspector')", "Return to chat");
    return {action:id};
  }

  await check("Minimal survives reload with answer, scrollable thought and raw evidence", () => readTurn("minimal"));
  await check("Minimal Atlas opens the original source and preserves the unsent draft", async () => {
    const draft = "从图谱回来继续";
    await driver.type(draft);
    await showAtlas();
    await click(await searchSymbol("atlas_add_alpha"));
    const atlas = selector => node("[data-modot-atlas-preview]") + "?.shadowRoot?.querySelector(" + JSON.stringify(selector) + ")";
    assert.equal(await js("getComputedStyle("+atlas(".av-shell")+").getPropertyValue('--shadow-card').trim()"),"none");
    await click(atlas('[data-atlas-code-tab="source"]'));
    await click(atlas("[data-atlas-preview-open-source]"));
    const editor = node(".workroom-text-editor .cm-content") + "?.cmTile?.root?.view";
    await expect(editor + "?.state.doc.toString().includes('def atlas_add_alpha') && " +
      editor + ".state.doc.lineAt(" + editor + ".state.selection.main.head).number===3", "Open calc.py at line 3");
    // 验证代码工作间「项目范围」下拉浮层严格压在编辑器路径栏上方，不被 .editor-toolbar 穿插遮挡。
    const workroomPicker = '.application-surface[data-surface="workbench"] .workroom-project-picker';
    await click(node(workroomPicker + " > summary"), "Open Workroom project scope popover");
    const stacking = await js(`(() => {
      const picker = document.querySelector(${JSON.stringify(workroomPicker + " .workroom-project-options")});
      const toolbar = document.querySelector('.application-surface[data-surface="workbench"] .workroom-workspace .editor-toolbar');
      if (!picker || !toolbar) return null;
      const pr = picker.getBoundingClientRect();
      const tr = toolbar.getBoundingClientRect();
      const left = Math.max(pr.left, tr.left), right = Math.min(pr.right, tr.right);
      const top = Math.max(pr.top, tr.top), bottom = Math.min(pr.bottom, tr.bottom);
      if (right <= left || bottom <= top) return { overlap: false, pickerZ: getComputedStyle(picker).zIndex, toolbarZ: getComputedStyle(toolbar).zIndex };
      const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
      return {
        overlap: true,
        hitInsidePicker: !!hit && picker.contains(hit),
        hitTag: hit?.className || hit?.tagName || "",
      };
    })()`);
    assert.ok(stacking && (!stacking.overlap || stacking.hitInsidePicker),
      "Workroom project scope popover must stack above .editor-toolbar: " + JSON.stringify(stacking));
    await click(node(workroomPicker + " > summary"), "Close Workroom project scope popover");
    await showChat(project);
    await expect(composer + ".value===" + JSON.stringify(draft), "Keep the unsent draft");
    await assertMode("minimal");
    await openAppearance();
    assert.equal(await js(mode + ".value"), "minimal");
    await choose("normal");
    await assertMode("normal");
    assert.equal(await js(composer + ".value"), draft);
  });
  await check("Normal survives reload and reads the very same action without replay", () => readTurn("normal"));
  await check("Normal mode displays animated MOSS optical eye and live rolling thought ticker", async () => {
    await js(`(() => { const el = ${composer}; if (el) { const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set; setter.call(el, ''); el.dispatchEvent(new Event('input', { bubbles: true })); } })()`);
    provider.holdNextReply = true;
    await driver.type("正常模式再次核对 " + marker);
    await click(node("#go"));
    const liveNormal = "Array.from(document.querySelectorAll('#feed [data-modot-run-stage] article.activity[data-live-thought-core] summary')).at(-1)";
    try {
      await expect(visible(liveNormal), "Show normal-mode MOSS live thought core inside unified run stage", 30000);
      assert.equal(await js("!!" + liveNormal + ".querySelector('[data-modot-thinking-eye].modot-thinking-eye--lg')"), true,
        "Normal mode live thought core must show the large MOSS optical eye");
      assert.equal(await js("getComputedStyle(" + liveNormal + ".querySelector('.modot-eye-scan')).animationName"), "modot-eye-scan-spin",
        "Normal mode MOSS eye scan ring must animate");
      assert.equal(await js("getComputedStyle(document.querySelector('#feed [data-modot-run-stage] .modot-live-anchor')).animationName"), "none",
        "Live anchor must not replay twitchy entry animations");
      assert.equal(await js("!!(window.__trackedMossEye = document.querySelector('#feed [data-modot-run-stage] [data-modot-thinking-eye]'))"), true);
      await expect(visible(liveNormal + ".querySelector('[data-modot-live-ticker]')"),
        "Normal mode must display the live rolling thought preview ticker");
      assert.equal(await js(liveNormal + ".querySelector('[data-modot-live-ticker]')?.textContent?.includes(" + JSON.stringify(thoughtHead) + ")"), true,
        "Live ticker must stream the active reasoning tail");
      assert.equal(await js(liveNormal + ".querySelector('.step-headline')?.textContent?.includes(" + JSON.stringify(thoughtHead) + ")"), true,
        "Normal mode live thought core must display the high-entropy headline");
      provider.finishThought?.();
      provider.finishThought = null;
      await expect("!!document.querySelector('#feed [data-modot-run-stage] [data-agent-waiting=\"waiting_model\"]')",
        "Unified run stage transitions seamlessly from thought to tool + waiting_model", 30000);
      assert.equal(
        await js("window.__trackedMossEye !== null && window.__trackedMossEye === document.querySelector('#feed [data-modot-run-stage] [data-modot-thinking-eye]')"),
        true,
        "The MOSS optical eye DOM element must stay continuously mounted across thought -> tool -> waiting transitions",
      );
    } finally {
      provider.finishThought?.();
      provider.finishReply?.();
    }
    await expect("document.querySelectorAll('#feed .conversation-process > summary').length>=2",
      "Finish the second normal-mode turn", 30000);
  });
  await check("Reset appearance also resets interface mode", async () => {
    await openAppearance();
    await choose("minimal");
    await openAppearance();
    await click("Array.from(document.querySelectorAll('#settings-appearance button')).find(b=>b.textContent.includes('恢复默认外观'))");
    await expect(mode+".value==='normal' && "+saved+".interfaceMode==='normal'","Restore normal mode");
    await click(node(".settings-dialog header button"));
  });
  assert.deepEqual(provider.received, ["read_task_requirements","reply","read_task_requirements","reply"]);
}}).catch(error => { console.error(error.stack); process.exitCode = 1; });
