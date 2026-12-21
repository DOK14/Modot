// Exercise the actual project picker, terminal, Git diff and Atlas on the same checkout.
// All grants, files and Git objects live in a disposable profile. No model is used.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {execFileSync} = require("node:child_process");
const {Driver, wait} = require("./electron_cdp.cjs");

async function test() {
  const out = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "Modot M2 工作间-")));
  const root = path.join(out, "项目 #1");
  fs.mkdirSync(root);
  const git = (dir, ...args) => execFileSync(process.env.HARNESS_GIT || "/usr/bin/git",
    ["-c", "user.name=Modot", "-c", "user.email=m2@example.invalid", "-c", "commit.gpgsign=false", ...args],
    {cwd:dir, encoding:"utf8"});
  git(root, "init", "-b", "master");
  const original = "def origin_only():\n    return 1\n";
  const edited = "def checkout_only():\n    return 2\n";
  const file = "计算.py";
  fs.writeFileSync(path.join(root, file), original);
  git(root, "add", file);
  git(root, "commit", "-m", "fixture");
  const packaged = process.argv[2];
  const desktop = path.resolve(__dirname, "../desktop");
  const driver = new Driver({out, entry:packaged ? undefined : desktop,
    exe:packaged || process.env.HARNESS_ELECTRON || require(path.join(desktop, "node_modules/electron")),
    env:{HARNESS_DATA:path.join(out, "data"), HARNESS_TEST_ROOT:out,
      HARNESS_PYTHON:process.env.HARNESS_PYTHON || "python3", HARNESS_GIT:process.env.HARNESS_GIT || "/usr/bin/git",
      MODOT_ATLAS_SHARED_CACHE:path.join(out, "atlas"), HARNESS_INDEX_DIR:path.join(out, "index")}});
  const js = expr => driver.evaluate(expr);
  const q = JSON.stringify;
  const el = sel => "document.querySelector(" + q(sel) + ")";
  const until = expr => wait(() => js(expr), 16000);
  const click = async expr => {
    await until("(" + expr + ")?.getClientRects().length && !(" + expr + ").disabled");
    await js("(" + expr + ").click()");
  };
  const button = (sel, label) => "Array.from(document.querySelectorAll(" + q(sel) +
    ")).find(b=>b.textContent.trim().startsWith(" + q(label) + "))";
  const api = async (route, body, expected = 200) => {
    const r = await driver.request(route, body);
    assert.equal(r.status, expected, JSON.stringify(r.body).slice(0,300));
    return r.body;
  };
  console.log(out);
  try {
    await driver.start();
    await js("window.workbench.displayLanguage('zh-CN')");
    const projects = "/api/v2/projects";
    const threads = "/api/v2/conversations/threads";
    const project = await api(projects, {path:root,confirm:true});
    const thread = await api(threads, {title:"M2 双目录",projectId:project.id});
    const route = threads + "/" + thread.id;
    await api(route + "/scope", {projectId:project.id,resourceIds:[project.folderResourceId]});
    // Exercise the Mac renderer bindings on Linux separately from the ordinary Ctrl run.
    if (process.platform === "linux" && process.env.MODOT_M2_MAC_KEYS === "1") {
      await driver.page.call("Emulation.setUserAgentOverride", {
        userAgent:await js("navigator.userAgent"), platform:"MacIntel",
      });
    }
    const row = el('[data-conversation-id="' + thread.id + '"] > button');
    const toggle = el('.sidebar-project-toggle[aria-expanded=false]');
    const reopen = async () => {
      // Public 1.0.8 starts with no active thread. Select the saved thread
      // through the sidebar instead of relying on private UI preferences.
      await driver.page.call("Page.reload");
      await until(row + "?.getClientRects().length || " + toggle + "?.getClientRects().length");
      if (!await js(row + "?.getClientRects().length")) await click(toggle);
      await click(row);
      await until(el(".conversation-header")+"?.textContent.includes('M2 双目录')");
    };
    await reopen();
    const where = el('.conversation-header button[aria-label="工作位置"]');
    await click(where);
    const name = el('input[aria-label="工作树名称"]');
    await until("!!"+name);
    await js("(()=>{const n="+name+";Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(n,'工作间验证');n.dispatchEvent(new Event('input',{bubbles:true}))})()");
    await click(el("[data-create-worktree]"));
    const tree = await wait(async () => (await api(route+"/scope")).resources.find(r=>r.worktreeOf===project.folderResourceId), 18000);
    assert.notEqual(tree.path,root);
    assert.equal(git(tree.path,"rev-parse","HEAD"),git(root,"rev-parse","HEAD"));
    await click(el("[data-builtin-app=workbench]"));
    await click(el('.file-row[title="' + file + '"]'));
    const view = el(".workroom-text-editor .cm-content") + "?.cmTile?.root?.view";
    await until(view + "?.state.doc.toString().includes('origin_only')");
    const mac = await js("navigator.platform.startsWith('Mac')");
    const shortcut = async (key, modifiers) => {
      const code = key === "Escape" ? key : "Key"+key.toUpperCase();
      for (const type of ["keyDown","keyUp"])
        await driver.page.call("Input.dispatchKeyEvent",{type,key,code,modifiers,
          windowsVirtualKeyCode:key === "Escape" ? 27 : key.toUpperCase().charCodeAt(0)});
    };
    await js(view+".focus()");
    for (const shift of [0,8]) {
      await shortcut("p",(mac ? 4 : 2) | shift);
      await until(el(".quick-open-input input")+"?.getAttribute('aria-label')==="+q(shift ? "搜索工程命令":"快速打开文件"));
      await shortcut("Escape",0);
      await until("!"+el(".quick-open-input"));
    }
    await js("(()=>{const v="+view+";v.dispatch({changes:{from:0,to:v.state.doc.length,insert:"+q(edited)+"}})})()");
    await until(el(".workroom-save")+"?.disabled===false");
    await shortcut("s",mac ? 4 : 2);
    await wait(()=>fs.readFileSync(path.join(tree.path,file),"utf8")===edited,8000);
    console.log("PASS quick open, command palette and save",mac ? "Meta" : "Ctrl");
    assert.equal(fs.readFileSync(path.join(root,file),"utf8"),original);
    await click(button(".nav-tabs button","变更"));
    await click(button(".change-row button","M"));
    await until(el(".diff-view")+"?.textContent.includes('checkout_only')");
    assert.match(git(tree.path,"diff","--",file),/\+def checkout_only/);
    assert.equal(git(root,"status","--porcelain"),"");
    console.log("PASS separate checkout, editor save, Git diff and unchanged original");

    const scope = await api("/api/v2/workroom?conversationId="+thread.id);
    const checkout = scope.roots.find(r=>fs.realpathSync(r.path)===fs.realpathSync(tree.path));
    assert.ok(checkout);
    const binding = await api("/api/v2/workroom/open", {conversationId:thread.id,resourceId:checkout.resourceId,
      scopeRevision:scope.scopeRevision});
    const terminals="/api/v2/workspaces/"+binding.workspaceId+"/terminals";
    assert.equal((await api(terminals,{confirm:true},503)).code,"sandbox_transport");
    const permissions="/api/v2/permissions";
    await api(permissions,{mode:"full",confirm:true,expectedRevision:(await api(permissions)).revision});
    await reopen();
    await click(el("[data-builtin-app=workbench]"));
    await until(el(".workroom-checkout")+"?.textContent.includes('独立工作树')");
    const expand = el('.workroom-run-bar button[aria-expanded=false]');
    await until(el(".workroom-run-bar")+"?.getClientRects().length");
    if (await js("!!"+expand)) await click(expand);
    const select = el('select[aria-label="运行面板"]');
    await until(select+"?.getClientRects().length");
    await js("(()=>{const s="+select+";s.value='terminal';s.dispatchEvent(new Event('change',{bubbles:true}))})()");
    await click(button(".workroom-run-content button","新建真实终端"));
    const input = el(".terminal-host .xterm-helper-textarea");
    await until("!!"+input);
    const run = await wait(async()=> (await api(terminals)).processes.find(p=>p.kind==="terminal"&&p.state==="running"),6000);
    const output = () => api("/api/v2/processes/"+run.id);
    await js(input+".focus()");
    await driver.page.call("Input.insertText",{text:"printf 'M2_%s\\n' 中文; pwd -P; stty size"});
    for (const type of ["keyDown","keyUp"])
      await driver.page.call("Input.dispatchKeyEvent",{type,key:"Enter",code:"Enter",windowsVirtualKeyCode:13});
    const log = await wait(async()=>{const r=await output();return r.text.includes("M2_中文")&&r.process.atPrompt&&r;},8000);
    assert.ok(log.text.includes(fs.realpathSync(tree.path)),log.text);
    assert.match(log.text,/\d+ \d+\r?\n/);
    await click(button(".terminal-pane button","结束进程"));
    await wait(async()=> (await output()).process.state==="interrupted",8000);
    console.log("PASS restricted terminal blocked, approved PTY, xterm input, cwd, dimensions and stop");

    await click(el("[data-workroom-atlas-open]"));
    await click(el("[data-atlas-entry-confirm]"));
    const viewer = el("[data-modot-atlas-preview]")+"?.shadowRoot";
    await until(viewer+"?.querySelector('.av-shell')");
    await click(el("[data-builtin-app=workbench]"));
    await click(button(".nav-tabs button","文件"));
    await click(el('.file-row[title="' + file + '"]'));
    await click(el(".workroom-file-options summary"));
    await click(el("[data-workroom-locate-atlas]"));
    await until(viewer+"?.querySelector('.av-sym-node')?.textContent.includes('checkout_only')");
    assert.equal(fs.readFileSync(path.join(root,file),"utf8"),original);
    console.log("PASS workroom to Atlas opens the edited checkout's function");
    await driver.close();
  } catch (error) {
    if (driver.page) console.error(await js("document.body.innerText.slice(-680)").catch(()=>""));
    throw error;
  } finally {
    await driver.abort();
  }
}

test().catch(e=>{console.error(e);process.exitCode=1;});
