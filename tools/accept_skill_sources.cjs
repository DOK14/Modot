const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async function ({win, js, wait, request, out, passed}) {
  const base = "/api/v2/plugins";
  const query = selector => "document.querySelector(" + JSON.stringify(selector) + ")";
  async function post(route, body) {
    const result = await request(route, body);
    assert.equal(result.status, 200, route);
    return result.body;
  }
  async function click(selector) {
    const element = query(selector);
    await wait(element + "?.checkVisibility() && !" + element + ".disabled");
    await js(element + ".click()");
  }
  function createSkill(directory, name) {
    const folder = path.join(directory, name);
    fs.mkdirSync(folder, {recursive:true});
    fs.writeFileSync(path.join(folder, "SKILL.md"),
      "---\nname: " + name + "\ndescription: Inspect a compiler test result.\n---\nRead the recorded build output.\n", "utf8");
  }
  async function install(name, skill, mcp) {
    const source = path.join(out, name);
    const metadata = path.join(source, ".codex-plugin");
    fs.mkdirSync(metadata, {recursive:true});
    fs.writeFileSync(path.join(metadata, "plugin.json"), JSON.stringify({name, version:"1.0.0",
      ...(mcp ? {mcpServers:"./mcp.json"} : {})}));
    if (skill) createSkill(path.join(source,"skills"), skill);
    if (mcp) fs.writeFileSync(path.join(source, "mcp.json"), JSON.stringify({mcpServers:{
      compiler:{url:"http://127.0.0.1:1/mcp",type:"http"},
    }}));
    const preview = await post(base + "/preview", {path:source});
    assert.equal(preview.skills.length, skill ? 1 : 0);
    assert.equal(preview.servers.length, mcp ? 1 : 0);
    const pkg = await post(base + "/install", {path:source,fingerprint:preview.fingerprint});
    if (skill) await post(base + "/" + pkg.id, {expectedRevision:pkg.revision,skillsEnabled:true,confirm:true});
    return pkg;
  }
  const title = "编译器工程";
  const project = await post("/api/v2/projects", {name:title});
  const directory = path.join(out,"project");
  createSkill(process.env.HARNESS_SKILLS, "personal-audit");
  createSkill(path.join(directory,".harness","skills"), "project-audit");
  const resource = await post("/api/v2/projects/" + project.id + "/resources", {kind:"code",path:directory});
  await post("/api/v2/projects/" + project.id + "/resources/" + resource.id + "/permission", {permission:"read",confirm:true});
  const chat = await post("/api/v2/conversations/threads",{title,projectId:project.id});
  await post("/api/v2/conversations/threads/" + chat.id + "/scope",{projectId:project.id,resourceIds:[resource.id]});
  const parser = await install("parser-kit", "parser-audit", true);
  await install("format-kit", "format-audit", false);
  const tools = await install("compiler-tools", null, true);

  async function language(locale) {
    await js("window.workbench.displayLanguage("+JSON.stringify(locale)+")");
    const ready = new Promise(resolve=>win.webContents.once("did-finish-load", resolve));
    win.webContents.reload();
    await ready;
    await wait("document.documentElement.lang==="+JSON.stringify(locale));
  }
  const nav = '[data-catalog-key="nav-skills"]';
  const pluginNav = locale => '.application-navigation [aria-label="'+(locale==="en"?"Plugin manager":"插件管理")+'"]';
  const row = name => 'Array.from(document.querySelectorAll(".catalog-grid .catalog-row")).find(b=>b.querySelector("strong")?.textContent==='+JSON.stringify(name)+')';
  async function checkRows(locale) {
    const label = locale==="en" ? "Plugin skill · parser-kit · MCP services in package" : "插件技能 · parser-kit · 同包提供 MCP";
    await click(pluginNav(locale));
    await click(nav);
    await wait("!!"+row("parser-audit")+" && !!"+row("project-audit")+" && !!"+row("personal-audit"));
    const summaries = await js('['+["personal-audit","project-audit","format-audit","parser-audit"].map(name=>row(name)+"?.querySelector('small')?.textContent").join(',')+']');
    assert.match(summaries[0],locale==="en"?/^Personal skills$/:/^个人技能$/);
    assert.match(summaries[1],locale==="en"?/^Project skill · /:/^项目技能 · /);
    assert.equal(summaries[2],locale==="en"?"Plugin skill · format-kit":"插件技能 · format-kit");
    assert.equal(summaries[3], label);
    await js(row("parser-audit") + ".click()");
    await wait(query(".catalog-identity h1") + "?.textContent==='parser-audit'");
    assert.equal(await js(query(".catalog-identity small")+".textContent"), label);
    assert.ok(await js(query(".catalog-detail")+".innerText.includes("+
      JSON.stringify(locale==="en"?"enable the corresponding service":"启用对应的 MCP 服务")+")"));
  }

  await language("zh-CN");
  const toggle = '[data-project-group="'+project.id+'"] .sidebar-project-toggle';
  await wait(query(toggle)+"?.checkVisibility()");
  if (await js(query(toggle)+".getAttribute('aria-expanded')==='false'")) await click(toggle);
  await click('[data-conversation-id="'+chat.id+'"] > button');
  await checkRows("zh-CN");
  const shortcut = pkg => '[data-catalog-key="shortcut-'+pkg.id+'"]';
  await click(shortcut(parser));
  await wait(query(".catalog-intro h2")+"?.textContent.includes('包内技能')");
  assert.equal(await js(query(".catalog-intro [data-skill-source='来自插件'] small")+".textContent"),
    "插件技能 · parser-kit · 同包提供 MCP");
  await click(shortcut(tools));
  await wait(query(".catalog-intro h2")+"?.textContent.includes('包内技能')");
  const headings=await js('Array.from(document.querySelectorAll(".catalog-intro h2"),h=>h.textContent.trim())');
  assert.deepEqual(headings, ["包内技能 0", "MCP 服务"]);
  assert.equal(await js("document.querySelectorAll('.catalog-intro .catalog-row').length"),0);
  passed.push("personal, project, plugin-only and MCP-bundled skills show distinct sources; an MCP-only package shows zero skills");

  await click('.application-navigation [aria-label="对话"]');
  await click("#plus");
  await wait("document.querySelector('#composer-add-actions')?.innerText.includes('同包提供 MCP')");
  assert.ok(await js(query('#composer-add-actions [aria-label="MCP 服务"]')+"?.checkVisibility()"));
  passed.push("the conversation add menu separates bundled skills from MCP service entries");
  await language("en");
  await checkRows("en");
  passed.push("the English skill list and detail retain the same source distinction");
};
