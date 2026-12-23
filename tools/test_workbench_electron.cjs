// Real Electron + Python + Git integration; never shows or focuses a window.
const { app, BrowserWindow } = require("electron");
const fs = require("node:fs"),
  path = require("node:path"),
  cp = require("node:child_process"),
  assert = require("node:assert/strict");
process.on("uncaughtException", (e) => {
  console.error(e.stack);
  try {
    fs.writeFileSync(
      path.join(process.env.HARNESS_TEST_ROOT, "v2-fatal.log"),
      e.stack,
    );
  } catch {}
  app.exit(1);
});
if (!process.env.HARNESS_TEST_ROOT || !process.env.HARNESS_GIT)
  throw Error("Set HARNESS_TEST_ROOT and HARNESS_GIT");
const out = path.join(process.env.HARNESS_TEST_ROOT, "v2-" + Date.now());
fs.mkdirSync(out, { recursive: true });
const project = path.join(out, "fixture");
fs.mkdirSync(project);
fs.writeFileSync(
  path.join(project, "hello.py"),
  "value = 41\nvalue += 1\nprint(value)\n",
);
const git = (args) =>
  cp.execFileSync(process.env.HARNESS_GIT, ["-C", project, ...args], {
    windowsHide: true,
  });
git(["init", "-b", "agent/native"]);
git(["config", "user.name", "Test"]);
git(["config", "user.email", "test@example.invalid"]);
git(["add", "."]);
git(["commit", "-m", "fixture"]);
process.env.HARNESS_DATA = path.join(out, "data");
process.env.HARNESS_PORT = process.env.HARNESS_TEST_PORT || "18890";
process.env.HARNESS_UI = "v2";
const store = path.join(process.env.HARNESS_DATA, "runs", "workbench");
fs.mkdirSync(store, { recursive: true });
fs.writeFileSync(
  path.join(store, "registry.json"),
  JSON.stringify({
    workspaces: {
      fixture: {
        id: "fixture",
        name: "native-project",
        path: project,
        kind: "local",
      },
    },
    threads: {},
    presets: {},
    reviews: {},
  }),
);
app.setPath("userData", path.join(out, "profile"));
const passed = [],
  errors = [];
let finished = false;
const timer = setTimeout(() => finish(Error("Timeout")), 180000);
function finish(error) {
  if (finished) return;
  finished = true;
  clearTimeout(timer);
  const result = {
    passed,
    error: error?.stack || null,
    rendererErrors: errors,
  };
  fs.writeFileSync(
    path.join(out, "result.json"),
    JSON.stringify(result, null, 2),
  );
  console.log(JSON.stringify({ out, ...result }));
  for (const w of BrowserWindow.getAllWindows()) w.close();
  process.exitCode = error ? 1 : 0;
  app.quit();
}
app.on("browser-window-created", (_e, win) => {
  win.show = () => {};
  win.showInactive = () => {};
  win.webContents.on("console-message", (e) => {
    if (e.level === "error" || e.level === 3) errors.push(e.message);
  });
  win.webContents.once("did-finish-load", async () => {
    const js = (code) => win.webContents.executeJavaScript(code);
    async function wait(code) {
      const deadline = Date.now() + 20000;
      while (Date.now() < deadline) {
        if (await js(code)) return;
        await new Promise((r) => setTimeout(r, 100));
      }
      throw Error("Timed out: " + code);
    }
    try {
      await wait("!!document.querySelector('.surface-navigation [aria-label=工程工具]')");
      await js("document.querySelector('.surface-navigation [aria-label=工程工具]').click()");
      await wait("document.body.textContent.includes('native-project')");
      const bootCapabilities = await js("window.workbench.request({path:'/api/v2/bootstrap'}).then(r=>r.body.workspaces[0]?.capabilities)");
      assert.ok(bootCapabilities?.debug, "Fixture backend must expose debugpy: " + JSON.stringify(bootCapabilities));
      assert.equal(win.isVisible(), false);
      assert.equal(
        new URL(win.webContents.getURL()).searchParams.has("token"),
        false,
      );
      assert.equal(await js("typeof require"), "undefined");
      passed.push("secure hidden React workbench starts without token in URL");
      await wait(
        "Array.from(document.querySelectorAll('.file-row')).some(b=>b.textContent.includes('hello.py'))",
      );
      await js(
        "Array.from(document.querySelectorAll('.file-row')).find(b=>b.textContent.includes('hello.py')).click()",
      );
      await wait(
        "document.querySelector('.cm-content')?.textContent.includes('value = 41')",
      );
      passed.push("real file opened in CodeMirror");
      await js("document.querySelector('.cm-content').focus()");
      await win.webContents.insertText("# UNSAVED_NAVIGATION_CHECK\n");
      await wait("document.querySelector('.cm-content').textContent.includes('UNSAVED_NAVIGATION_CHECK')");
      assert.ok(!fs.readFileSync(path.join(project, "hello.py"), "utf8").includes("UNSAVED_NAVIGATION_CHECK"));
      await js("document.querySelector('.surface-navigation [aria-label=对话]').click()");
      await wait("!!document.querySelector('[data-surface=agent]:not([hidden])')");
      await js("document.querySelector('.surface-navigation [aria-label=工程工具]').click()");
      await wait("document.querySelector('.cm-content').textContent.includes('UNSAVED_NAVIGATION_CHECK')");
      passed.push("unsaved editor content survives conversation/tool navigation without disk writes or desktop input");
      // Restore the fixture before its later breakpoint/line-number assertions.
      await js("document.querySelector('.cm-content').focus()");
      win.webContents.sendInputEvent({type:"keyDown", keyCode:"Z", modifiers:["control"]});
      win.webContents.sendInputEvent({type:"keyUp", keyCode:"Z", modifiers:["control"]});
      await wait("!document.querySelector('.cm-content').textContent.includes('UNSAVED_NAVIGATION_CHECK')");
      const response = await js(
        "window.workbench.request({path:'/api/v2/workspaces/fixture/file?path=hello.py'})",
      );
      const saved = await js(
        "window.workbench.request(" +
          JSON.stringify({
            path: "/api/v2/workspaces/fixture/file",
            method: "POST",
            requestId: "native-save-" + Date.now(),
            body: {
              path: "hello.py",
              text: "value = 42\nprint(value)\n",
              expectedRevision: response.body.revision,
            },
          }) +
          ")",
      );
      assert.equal(saved.status, 200);
      assert.ok(
        fs
          .readFileSync(path.join(project, "hello.py"), "utf8")
          .includes("value = 42"),
      );
      const conflict = await js(
        "window.workbench.request(" +
          JSON.stringify({
            path: "/api/v2/workspaces/fixture/file",
            method: "POST",
            requestId: "native-conflict-" + Date.now(),
            body: {
              path: "hello.py",
              text: "BAD",
              expectedRevision: response.body.revision,
            },
          }) +
          ")",
      );
      assert.equal(conflict.status, 409);
      passed.push("versioned save and external edit conflict through IPC");
      await js(
        "Array.from(document.querySelectorAll('.editor-toolbar button')).find(b=>b.textContent==='保存').click()",
      );
      await wait(
        "document.querySelector('[aria-label=文件版本冲突]')?.textContent.includes('value = 41')",
      );
      assert.ok(
        await js(
          "document.querySelector('[aria-label=文件版本冲突]').textContent.includes('value = 42')",
        ),
      );
      await js(
        "Array.from(document.querySelectorAll('.conflict-dialog button')).find(b=>b.textContent.includes('保留草稿')).click()",
      );
      passed.push(
        "conflict dialog preserves draft and exposes disk comparison",
      );
      await js(
        "Array.from(document.querySelectorAll('.nav-tabs button')).find(b=>b.textContent.includes('变更')).click()",
      );
      await wait(
        "document.querySelector('.change-row')?.textContent.includes('hello.py')",
      );
      await js("document.querySelector('.change-row button').click()");
      await wait(
        "document.querySelector('.diff-view')?.textContent.includes('+value = 42')",
      );
      passed.push("actual Git change and diff displayed");
      await js(
        "Array.from(document.querySelectorAll('.nav-tabs button')).find(b=>b.textContent.includes('任务')).click()",
      );
      await js(
        "Array.from(document.querySelectorAll('.task-actions button')).find(b=>b.textContent==='旁问').click()",
      );
      await wait(
        "document.querySelector('.task-row')?.textContent.includes('临时旁问')",
      );
      await js("document.querySelector('.task-row').click()");
      await wait(
        "document.querySelector('textarea[aria-label=任务输入]')?.disabled===false",
      );
      assert.ok(
        await js(
          "document.querySelector('.run-state').textContent.includes('只读讨论')",
        ),
      );
      passed.push(
        "readonly side question uses persisted thread and separate context",
      );
      // These terminal and debugger fixtures explicitly exercise host access in this profile only.
      const permission = await js(`(async()=>{
        const current=await window.workbench.request({path:"/api/v2/permissions"});
        return window.workbench.request({path:"/api/v2/permissions",method:"POST",
          requestId:crypto.randomUUID(),body:{mode:"full",expectedRevision:current.body.revision,confirm:true}});
      })()`);
      assert.equal(permission.status, 200, JSON.stringify(permission.body));
      const run = await js(
        "window.workbench.request(" +
          JSON.stringify({
            path: "/api/v2/workspaces/fixture/checks",
            method: "POST",
            requestId: "native-check-" + Date.now(),
            body: {
              argv: [process.env.HARNESS_PYTHON, "-c", 'print("V2_NATIVE_OK")'],
            },
          }) +
          ")",
      );
      assert.equal(run.status, 200);
      await wait(
        "document.querySelector('select[aria-label=选择运行]').options.length>1",
      );
      passed.push("real check run discoverable in workbench");
      await js(
        "Array.from(document.querySelectorAll('.tool-tabs button')).find(b=>b.textContent==='交互终端').click()",
      );
      await js(
        "Array.from(document.querySelectorAll('button')).find(b=>b.textContent==='新建真实终端').click()",
      );
      await wait("document.querySelector('.xterm')!==null");
      const runs = await js(
        "window.workbench.request({path:'/api/v2/workspaces/fixture/checks'})",
      );
      const terminal = runs.body.processes.find((p) => p.kind === "terminal");
      assert.ok(terminal);
      await js(
        "window.workbench.request(" +
          JSON.stringify({
            path: "/api/v2/processes/" + terminal.id + "/input",
            method: "POST",
            body: { text: "echo V2_TERMINAL_UI_OK\r\n" },
          }) +
          ")",
      );
      await wait(
        `(async()=>{const r=await window.workbench.request({path:'/api/v2/processes/${terminal.id}'});return r.body.text.includes('V2_TERMINAL_UI_OK')})()`,
      );
      passed.push("xterm UI connected to real ConPTY and command output");
      await js(
        "(()=>{const ta=document.querySelector('.xterm-helper-textarea');for(let i=0;i<2;i++){const data=new DataTransfer();data.setData('text/plain','echo V2_REPEAT_OK\\r');ta.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true}))}})()",
      );
      await wait(
        `(async()=>{const r=await window.workbench.request({path:'/api/v2/processes/${terminal.id}'});return r.body.text.split('V2_REPEAT_OK').length>=5})()`,
      );
      passed.push(
        "repeated identical terminal input remains ordered and is not deduplicated",
      );
      const repeated = await js(
        `window.workbench.request({path:'/api/v2/processes/${terminal.id}'})`,
      );
      await wait(
        `Number(document.querySelector('.terminal-host')?.dataset.outputCursor||0)>=${repeated.body.next}`,
      );
      await js(
        "Array.from(document.querySelectorAll('.terminal-pane button')).find(b=>b.textContent==='附到当前任务').click()",
      );
      await wait(
        "document.querySelector('textarea[aria-label=任务输入]').value.includes('V2_REPEAT_OK')",
      );
      const threads = await js(
        "window.workbench.request({path:'/api/v2/workspaces/fixture/threads'})",
      );
      const question = threads.body.threads.find((t) => t.kind === "question");
      const events = path.join(
        process.env.HARNESS_DATA,
        "runs",
        question.id,
        "events.jsonl",
      );
      const rows = [];
      for (let seq = 1; seq <= 50000; seq++)
        rows.push(
          JSON.stringify({
            seq,
            act: "say",
            text:
              seq === 50000
                ? "**HISTORY_50000_OK**\n```python\nprint(42)\n```\n<script>window.HARNESS_XSS=1</script>\n[blocked](javascript:alert(1))"
                : "history " + seq,
          }),
        );
      fs.writeFileSync(events, rows.join("\n") + "\n");
      const reloadStarted = Date.now();
      const reloaded = new Promise(resolve => win.webContents.once("did-finish-load", resolve));
      win.webContents.reload();
      await reloaded;
      await wait("!!document.querySelector('.surface-navigation [aria-label=工程工具]')");
      await js("document.querySelector('.surface-navigation [aria-label=工程工具]').click()");
      await wait(
        "document.querySelector('.xterm')!==null && document.querySelector('textarea[aria-label=任务输入]')?.value.includes('V2_REPEAT_OK')",
      );
      await wait(
        "document.querySelector('.conversation-feed')?.textContent.includes('HISTORY_50000_OK')",
      );
      const visibleEvents = await js("document.querySelectorAll('.conversation-feed .event').length");
      assert.equal(await js("typeof window.HARNESS_XSS"), "undefined");
      assert.equal(
        await js("document.querySelector('.event a[href^=javascript]')!==null"),
        false,
      );
      fs.writeFileSync(
        path.join(out, "history-performance.json"),
        JSON.stringify({
          fixtureEvents: 50000,
          visibleEvents: await js(
            "document.querySelectorAll('.conversation-feed .event').length",
          ),
          reloadToHistoryMs: Date.now() - reloadStarted,
        }),
      );
      passed.push("Untrusted history Markdown cannot run HTML or script links");
      const recovered = await js(
        `window.workbench.request({path:'/api/v2/processes/${terminal.id}'})`,
      );
      assert.equal(recovered.body.process.pid, terminal.pid);
      assert.equal(recovered.body.process.state, "running");
      passed.push(
        "renderer reload restores scoped draft and reconnects same live terminal",
      );
      await wait("document.querySelector('.cm-content')?.textContent.includes('value = 41')");
      await js("Array.from(document.querySelectorAll('.terminal-pane button')).find(b=>b.textContent==='结束进程').click()");
      await wait(`window.workbench.request({path:'/api/v2/processes/${terminal.id}'}).then(r=>['completed','interrupted','failed'].includes(r.body.process.state))`);
      await js(
        "Array.from(document.querySelectorAll('.tool-tabs button')).find(b=>b.textContent==='Python 调试').click()",
      );
      await js(
        "(()=>{const input=document.querySelector('input[aria-label=断点行]');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'2');input.dispatchEvent(new Event('input',{bubbles:true}));})()",
      );
      await wait("Array.from(document.querySelectorAll('button')).some(b=>b.textContent==='在此行断点启动')");
      assert.equal(await js("Array.from(document.querySelectorAll('button')).find(b=>b.textContent==='在此行断点启动').disabled"), false);
      await js(
        "Array.from(document.querySelectorAll('button')).find(b=>b.textContent==='在此行断点启动').click()",
      );
      await wait(
        "document.querySelector('.debug-pane')?.textContent.includes('断点/暂停')",
      );
      await wait(
        "document.querySelector('.debug-columns')?.textContent.includes('value')",
      );
      passed.push("actual Python breakpoint, call stack and variable panel");
      await js(
        "Array.from(document.querySelectorAll('.debug-pane button')).find(b=>b.textContent==='结束').click()",
      );
      await js(
        "window.workbench.request(" +
          JSON.stringify({
            path: "/api/v2/processes/" + terminal.id + "/stop",
            method: "POST",
            body: {},
          }) +
          ")",
      );
      fs.writeFileSync(
        path.join(out, "workbench.png"),
        (await win.webContents.capturePage()).toPNG(),
      );
      assert.equal(win.isVisible(), false);
      assert.deepEqual(errors, []);
      passed.push("no renderer errors and no desktop input");
      assert.ok(visibleEvents <= 200, `Expected at most 200 visible history events; got ${visibleEvents}`);
      passed.push("50000-event history loads bounded tail");
      finish();
    } catch (e) {
      try { fs.writeFileSync(path.join(out, "failure-ui.txt"), await js("document.body.textContent"), "utf8"); } catch {}
      finish(e);
    }
  });
});
require("../desktop/main.js");
