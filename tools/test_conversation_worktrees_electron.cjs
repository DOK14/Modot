// Real chat entry, isolated Git repo, existing offscreen window guard. No external model request.
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { Driver, wait } = require("./electron_cdp.cjs");

async function run() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "conversation-trees-"));
  const guard = path.join(out, "offscreen.json");
  const root = path.join(out, "sample");
  const file = directory => path.join(directory, "example.txt");
  const git = (...args) => execFileSync(process.env.HARNESS_GIT || "git", args, {cwd: root, windowsHide: true});
  fs.mkdirSync(root);
  git("init", "-b", "dev");
  fs.writeFileSync(file(root), "base");
  git("add", "example.txt");
  git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "baseline");
  const driver = new Driver({
    exe: process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron"),
    entry: path.join(__dirname, "test_project_chat_interactions_electron.cjs"), out,
    env: {
      MODOT_GUARD_LOG: guard, HARNESS_DATA: path.join(out, "data"), HARNESS_UI: "v2",
      HARNESS_PYTHON: process.env.HARNESS_PYTHON, HARNESS_GIT: process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT: process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      HARNESS_INDEX_DIR: path.join(out, "index"), MODOT_ATLAS_SHARED_CACHE: path.join(out, "atlas"),
      PYTHONUTF8: "1", PYTHONDONTWRITEBYTECODE: "1",
    },
  });
  const q = JSON.stringify;
  const el = selector => "document.querySelector(" + q(selector) + ")";
  const js = expression => driver.evaluate(expression);
  const until = expression => wait(() => js(expression), 15000);
  const click = async selector => {
    await until(el(selector) + "?.getClientRects().length && !" + el(selector) + ".disabled");
    await js(el(selector) + ".click()");
  };
  const fill = async (selector, value) => {
    await until(el(selector) + "?.getClientRects().length");
    await js(`(() => {
      const e = ${el(selector)};
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e), "value").set.call(e, ${q(value)});
      e.dispatchEvent(new Event(e.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
    })()`);
  };
  const api = async (route, body) => {
    const result = await driver.request(route, body);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    return result.body;
  };
  try {
    await driver.start();
    await js("window.workbench.displayLanguage('zh-CN')");
    const project = await api("/api/v2/projects", {path: root, confirm: true});
    const origin = project.folderResourceId;
    await driver.page.call("Page.reload");
    const home = '.new-conversation-destination select[aria-label="工作位置"]';
    const trigger = '.conversation-header button[aria-label="工作位置"]';
    const source = 'select[aria-label="工作树起点"]';
    await until("!!" + el('select[aria-label="归属"] option[value="' + project.id + '"]'));
    await fill('select[aria-label="归属"]', project.id);
    await until("!!" + el(home));
    assert.deepEqual(await js("Array.from(" + el(home) + ".options, o => o.value)"), ["", "local", origin]);
    assert.equal(await js(el(home) + ".selectedOptions[0].textContent"), "自动");
    await click(".new-conversation-confirm");
    await click(trigger);
    const thread = (await api("/api/v2/conversations/threads")).threads[0];
    const route = "/api/v2/conversations/threads/" + thread.id;
    const current = async () => (await api(route + "/scope")).resources.find(r => r.kind === "code");
    const choices = () => api(route + "/worktree-session?resource=" + origin + "&view=choices");
    const row = id => '[data-checkout-id="' + id + '"]';
    const selected = id => until("!!" + el(row(id) + '[aria-current=true]'));
    await selected(origin);
    assert.equal((await choices()).mode, "auto");
    const create = async (name, expected = "base") => {
      await fill('input[aria-label="工作树名称"]', name);
      await click("[data-create-worktree]");
      await until(el('[data-checkout-id][aria-current=true]') + "?.textContent.includes(" + q(name) + ")");
      const tree = await current();
      assert.equal(tree.worktreeOf, origin);
      assert.equal(fs.readFileSync(file(tree.path), "utf8"), expected);
      return tree;
    };
    const a = await create("搜索功能");
    fs.writeFileSync(file(a.path), "search draft");
    const b = await create("设置页面");
    assert.notEqual(a.path, b.path);
    fs.writeFileSync(file(b.path), "settings draft");
    await click(row(a.id));
    await selected(a.id);
    assert.equal(fs.readFileSync(file((await current()).path), "utf8"), "search draft");
    await click(row(origin));
    await selected(origin);
    assert.equal((await choices()).mode, "local");
    assert.equal(fs.readFileSync(file(root), "utf8"), "base");
    await click("[data-auto-worktree]");
    await until("!!" + el('[data-auto-worktree][aria-pressed=true]'));
    await selected(origin);
    assert.equal((await choices()).mode, "auto");
    await click(row(b.id));
    await selected(b.id);
    await driver.page.call("Page.reload");
    await click(trigger);
    await selected(b.id);
    assert.equal(fs.readFileSync(file((await current()).path), "utf8"), "settings draft");
    assert.equal((await choices()).items.length, 3);
    assert.ok((await js(el(trigger) + ".title")).includes(b.path));
    // 原有的交接会核对未提交文件，普通的切换不会把这些文件合进原目录。
    await click(".conversation-handoff > summary");
    await until(el(".conversation-handoff") + "?.textContent.includes('未提交')");
    await click(row(origin));
    await selected(origin);
    await until(el(".conversation-handoff header button") + "?.textContent.includes('确认移动到工作树')");
    await click(".conversation-handoff header button");
    await until(el(".conversation-handoff") + "?.textContent.includes('已切换至')");
    assert.equal((await choices()).items.length, 4);
    assert.equal(fs.readFileSync(file(a.path), "utf8"), "search draft");
    assert.equal(fs.readFileSync(file(b.path), "utf8"), "settings draft");
    await click(row(a.id));
    await selected(a.id);
    await fill(".conversation-checkouts " + source, "current");
    const copied = await create("搜索方案二", "search draft");
    fs.writeFileSync(file(copied.path), "copied draft");
    assert.equal(fs.readFileSync(file(a.path), "utf8"), "search draft");
    assert.equal(fs.readFileSync(file(b.path), "utf8"), "settings draft");
    fs.writeFileSync(file(root), "home draft");
    for (const [mode, value, from] of [["local", "local"], ["manual", origin], ["manual", origin, "current"]]) {
      await click("#newchat");
      await fill('select[aria-label="归属"]', project.id);
      await fill(home, value);
      if (from) await fill(".new-conversation-destination " + source, from);
      await click(".new-conversation-confirm");
      await until(el(trigger) + "?.getClientRects().length");
      const id = await js("JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'))");
      assert.notEqual(id, thread.id);
      const view = await api("/api/v2/conversations/threads/" + id + "/worktree-session?resource=" + origin + "&view=choices");
      assert.equal(view.mode, mode);
      assert.equal(view.items.length, mode === "local" ? 1 : 2);
      assert.equal(view.current === origin, mode === "local");
      const activePath = view.items.find(item => item.id === view.current).path;
      assert.equal(fs.readFileSync(file(activePath), "utf8"), mode === "local" || from === "current" ? "home draft" : "base");
      assert.ok(!view.items.some(item => item.id === a.id || item.id === b.id));
    }
    // 配了初始化脚本时，首页的起点选择在查看、确认和脚本结束后都应保留。
    const setup = process.platform === "win32" ? "echo setup" :
      "test -f untracked.txt && echo setup > setup-proof && cat setup-proof";
    await api(route + "/local-environment", {operation: "save", resourceId: origin,
      setup, actions: [], confirm: true, revision: "empty"});
    const extra = dir => path.join(dir, "untracked.txt");
    fs.writeFileSync(extra(root), "new file");
    const trees = () => git("worktree", "list", "--porcelain").toString().match(/^worktree /gm).length;
    const before = trees();
    await click("#newchat");
    await fill('select[aria-label="归属"]', project.id);
    await fill(home, origin);
    await fill(".new-conversation-destination " + source, "current");
    await click(".new-conversation-confirm");
    await until(el(".conversation-worktree-choice button") + "?.textContent.includes('核对工作树')");
    await click(".conversation-worktree-choice button");
    const confirm = ".conversation-handoff header button";
    await until(el(confirm) + "?.textContent.includes('创建工作树并初始化')");
    const preview = await js(el(".conversation-handoff") + ".innerText");
    for (const text of ["从当前内容", "example.txt", "untracked.txt", setup]) assert.ok(preview.includes(text), preview);
    assert.equal(trees(), before);
    const owner = await js("JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'))");
    await click(confirm);
    const session = "/api/v2/conversations/threads/" + owner + "/worktree-session?resource=" + origin;
    // 先等界面取回运行结束的预览。并发请求两份预览会互相占用工作区写锁。
    await until(el(".conversation-handoff") + "?.innerText.includes('运行完成')");
    await until(el(confirm) + "?.textContent.includes('确认移动到工作树') || !!" + el(confirm + ":nth-child(2)"));
    const finished = await api(session);
    assert.equal(finished.process.exitCode, 0);
    if (process.platform !== "win32") {
      assert.equal(finished.process.isolation, process.platform === "darwin" ? "seatbelt-task-copy" : "bubblewrap-task-copy");
      assert.equal(finished.setupReady, false);
      assert.ok(!fs.existsSync(path.join(finished.target, "setup-proof")));
      assert.ok(!fs.existsSync(path.join(root, "setup-proof")));
      await until(el(".conversation-handoff") + "?.innerText.includes('实际工作树尚未初始化')");
    }
    assert.equal(finished.setupSource, "current");
    assert.equal((await api(session + "&view=choices")).current, origin);
    const switchButton = finished.setupReady ? confirm : confirm + ":nth-child(2)";
    await until(el(switchButton) + "?.textContent.includes(" + q(finished.setupReady ? "确认移动到工作树" : "跳过初始化并切换") + ")");
    await click(switchButton);
    await until("!" + el(".conversation-worktree-choice"));
    const switched = await api(session + "&view=choices");
    assert.notEqual(switched.current, origin);
    assert.equal(switched.items.find(item => item.id === switched.current).path, finished.target);
    assert.equal(trees(), before + 1);
    for (const dir of [root, finished.target]) {
      assert.equal(fs.readFileSync(file(dir), "utf8"), "home draft");
      assert.equal(fs.readFileSync(extra(dir), "utf8"), "new file");
    }
    console.log("WORKTREES_OK", out);
  } finally {
    await driver.close();
    const log = JSON.parse(fs.readFileSync(guard, "utf8"));
    assert.ok(log.windows.length && log.windows.every(w => w.offscreen && !w.visible));
    assert.equal(log.visibleEvents + log.dialogs.length + log.displayAttempts.length, 0);
  }
}
run().catch(e => {console.error(e.stack); process.exitCode = 1;});
