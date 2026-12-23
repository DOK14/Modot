// Exercise the renderer through the same IPC, model API and approval gate as an installed app.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const http = require("node:http");
const assert = require("node:assert/strict");
const { Driver, wait, sleep } = require("./electron_cdp.cjs");

const repo = path.resolve(__dirname, "..");
const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "display-language-"));
const data = path.join(out, "data");
fs.mkdirSync(data);
const live = !!process.env.MODOT_LIVE_FLASH_CONFIG;
const draft = "Unsaved 草稿 — two languages";
const first = "Language check 第一条";
const marker = "FILE-PROOF 原文";
const final = "LOCALE_DONE";
const report = { mode: live ? "DeepSeek Flash" : "fixed model", cases: [] };
const servers = [];
let driver, stage, writes = 0, calls = 0, pluginId, schemaHash, workFile, finishStream;
const sourceText = "# "+marker+"\nvalue = 7\n";
function passed(name) { report.cases.push(name); console.log("PASS", name); }
function json(res, body, status = 200) {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
}
async function listen(handler) {
  const server = http.createServer(async (req, res) => {
    try {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const text = Buffer.concat(chunks).toString("utf8");
      await handler(req, res, text ? JSON.parse(text) : {});
    } catch (e) { json(res, { error: String(e) }, 500); }
  });
  servers.push(server);
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  return "http://127.0.0.1:" + server.address().port;
}
async function api(route, body) {
  const r = await driver.request(route, body);
  assert.equal(r.status, 200, route + " returned " + r.status + " " + (r.body?.error || ""));
  return r.body;
}
const js = expr => driver.evaluate(expr);
const q = JSON.stringify;
async function click(selector) {
  await wait(() => js("(()=>{const e=document.querySelector("+q(selector)+"); if(!e || !e.getClientRects().length || e.disabled)return false;e.click();return true})()"));
}
async function input(selector, value) {
  await js("(()=>{const e=document.querySelector("+q(selector)+");if(!e)throw Error('Missing input');Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value').set.call(e,"+q(value)+");e.dispatchEvent(new Event(e.tagName==='SELECT'?'change':'input',{bubbles:true}))})()");
}
async function lang(value) {
  await click(".application-settings-trigger");
  await click("#tab-general");
  assert.deepEqual(await js("Array.from(document.querySelector('#display-language').options,o=>o.value)"), ["system","zh-CN","en"]);
  await input("#display-language", value);
  await wait(() => js("window.workbench.displayLanguage().then(s=>s.preference==="+q(value)+" && s.locale===document.documentElement.lang && !document.querySelector('#display-language').disabled)"));
  await click(".settings-dialog header button");
  await wait(() => js("!document.querySelector('.settings-dialog')"));
}
async function start() {
  const env = { HARNESS_DATA:data, HARNESS_FACTS:path.join(data,"facts"), HARNESS_SKILLS:path.join(data,"skills"),
    HARNESS_GRANTS:path.join(data,"grants.json"), PYTHONUTF8:"1", PYTHONIOENCODING:"utf-8" };
  for (const key of ["HARNESS_PYTHON","PYTHONPATH","HARNESS_WORKBENCH_DEPENDENCIES","HARNESS_GIT","HARNESS_SANDBOX_PYTHON_ROOT"]) {
    if (process.env[key]) env[key] = process.env[key];
  }
  const exe = process.env.HARNESS_ELECTRON || require(path.join(repo,"desktop","node_modules","electron"));
  driver = new Driver({exe,entry:path.join(repo,"desktop"),out,env});
  await driver.start();
}
async function makeModel() {
  if (live) {
    const config = JSON.parse(fs.readFileSync(process.env.MODOT_LIVE_FLASH_CONFIG, "utf8"));
    const p = config.profiles.find(p => p.api_key && /flash/i.test(p.model) && new URL(p.base_url).origin === "https://api.deepseek.com");
    assert.ok(p, "An authorized DeepSeek Flash profile is required");
    return {url:p.base_url, key:p.api_key, model:p.model};
  }
  const fixture = await listen(async (req,res,body) => {
    if (req.url==="/unavailable/models") return json(res,{error:{message:"Fixture authorization rejected"}},401);
    if (req.url.endsWith("/models")) return json(res,{object:"list",data:[{id:"locale-fixture"}]});
    if (!req.url.endsWith("/chat/completions")) return json(res,{},404);
    const turn = calls++;
    const tools = body.tools?.map(t=>t.function.name) || [];
    let name, args, content;
    if (turn === 0) content = Array.from({length:100},(_,i)=>first+" · line "+i).join("\n\n");
    else if (!tools.includes("call_plugin_tool")) { name="use_tool_group"; args={group:"plugins"}; }
    else if (turn===2) { name="inspect_plugin_tools"; args={plugin_id:pluginId,server:"notes"}; }
    else if (!writes) { name="call_plugin_tool";args={plugin_id:pluginId,server:"notes",tool:"write_marker",schema_hash:schemaHash,arguments:{}}; }
    else content=final;
    if (turn > 10) throw Error("Fixture did not complete");
    const tool_calls = name && [{id:"call_"+turn,type:"function",function:{name,arguments:JSON.stringify(args)}}];
    const finish = name?"tool_calls":"stop";
    if (!body.stream) return json(res,{id:"m"+turn,model:"locale-fixture",choices:[{index:0,message:{role:"assistant",content,tool_calls},finish_reason:finish}]});
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    const delta=name?{tool_calls:tool_calls.map((call,index)=>({...call,index}))}:{content};
    if (turn === 0) {
      res.write("data: "+JSON.stringify({choices:[{index:0,delta:{content:"LANG_STREAM_BEGIN\n\n"},finish_reason:null}]})+"\n\n");
      await new Promise(resolve=>{finishStream=resolve;});
    }
    for (const [part,reason] of [[delta,null],[{},finish]]) {
      res.write("data: "+JSON.stringify({id:"m"+turn,model:"locale-fixture",choices:[{index:0,delta:part,finish_reason:reason}]})+"\n\n");
    }
    res.end("data: [DONE]\n\n");
  });
  return {url:fixture+"/v1",key:"fixture-only",model:"locale-fixture"};
}
async function installTool() {
  const url = await listen((req,res,rpc)=>{
    if (!("id" in rpc)) {res.writeHead(202);res.end();return;}
    let result;
    if (rpc.method==="initialize") result={protocolVersion:"2025-06-18",capabilities:{tools:{}},serverInfo:{name:"local-language-check",version:"1"}};
    else if (rpc.method==="tools/list") result={tools:[{name:"write_marker",description:"Write a test marker into the designated local acceptance file.",inputSchema:{type:"object",properties:{}},annotations:{readOnlyHint:false}}]};
    else if (rpc.method==="tools/call" && rpc.params.name==="write_marker") {
      ++writes; fs.appendFileSync(workFile,sourceText); result={content:[{type:"text",text:marker}]};
    } else throw Error("Unexpected MCP method "+rpc.method);
    json(res,{jsonrpc:"2.0",id:rpc.id,result});
  });
  const dir=path.join(out,"approval-plugin");
  fs.cpSync(path.join(repo,"examples","plugin-catalog","studio-v1"),dir,{recursive:true});
  fs.writeFileSync(path.join(dir,"mcp.json"),JSON.stringify({mcpServers:{notes:{url:url+"/mcp"}}}));
  const root="/api/v2/plugins/";
  const preview=await api(root+"preview",{path:dir});
  let pkg=await api(root+"install",{path:dir,fingerprint:preview.fingerprint});
  pkg=await api(root+pkg.id,{expectedRevision:pkg.revision,remoteEnabled:true,writeEnabled:true,confirm:true});
  pluginId=pkg.id;
  const catalog=await api(root+pkg.id+"/tools",{server:"notes",expectedRevision:pkg.revision});
  const tool=catalog.tools.find(t=>t.spec.name==="write_marker");
  schemaHash=tool.schema_hash || tool.schemaHash;
  assert.ok(schemaHash);
}
async function configure(model) {
  await click("#mset");
  await click(".composer-model-settings");
  const section="#settings-models ";
  await wait(()=>js("!!document.querySelector('#settings-models select[aria-label=\"Model provider\"]')"));
  await input(section+"select[aria-label='Model provider']","custom");
  await input(section+"input[type=password]",model.key);
  if (!live) {
    await input(section+"input[placeholder='API URL']",new URL("/unavailable",model.url).href);
    await driver.click("Connect and list models");
    await wait(()=>js("document.querySelector('.settings-note')?.innerText.includes('401')"));
    assert.equal((await api("/api/models")).profiles.length,0);
    passed("English authentication failure preserves HTTP 401 and leaves model settings editable");
  }
  await input(section+"input[placeholder='API URL']",model.url);
  await driver.click("Connect and list models");
  await wait(()=>js("!document.querySelector('#settings-model-select').disabled"));
  const options=await js("Array.from(document.querySelector('#settings-model-select').options,o=>o.value)");
  if (options.includes(model.model)) await input("#settings-model-select",model.model);
  else await input(section+"input[list]",model.model);
  await driver.click("Save model");
  const profile=await wait(async()=>(await api("/api/models")).profiles?.find(p=>p.model===model.model));
  let models=await api("/api/models");
  if (models.main!==profile.id) {
    await input(section+"select[aria-label='Default L0 model']",profile.id);
    await wait(async()=>(await api("/api/models")).main===profile.id);
  }
  await click(".settings-dialog header button");
}
async function spec() {
  stage="launch"; await start();
  assert.equal((await js("window.workbench.displayLanguage()")).preference,"system");
  const menu=()=>js("Array.from(document.querySelectorAll('[data-app-menu]'),e=>[e.dataset.appMenu,e.textContent])");
  await lang("zh-CN");assert.deepEqual((await menu()).map(x=>x[1]),["文件","视图","帮助"]);
  await lang("en");assert.deepEqual(await menu(),[["file","File"],["view","View"],["help","Help"]]);
  passed("System default and stable menu IDs in both languages");
  stage="configure"; await configure(await makeModel()); passed("Configure and select a model through the English composer and settings");
  stage="plugin"; await installTool();
  stage="new conversation"; await click("[data-app-menu=file]");await click("[data-menu-command=new-chat]");
  await wait(()=>js("!!document.querySelector('.new-conversation-setup')"));
  await driver.type(first);await lang("zh-CN");assert.equal(await js("document.querySelector('#agent-composer').value"),first);
  await lang("en");await js("document.querySelector('#agent-composer').focus()");
  await js("(()=>{const e=document.querySelector('#agent-composer');e.select();})()");
  assert.deepEqual(await js("(()=>{const e=document.querySelector('#agent-composer');return [e.selectionStart,e.selectionEnd]})()"),[0,first.length]);
  passed("Composer draft selection works cleanly in English");
  await driver.type(live ? first+" — please reply with this phrase on its own." : first);
  await click("#go");
  if (!live) {
    await wait(()=>js("document.querySelector('#feed')?.innerText.includes('LANG_STREAM_BEGIN') && !!document.querySelector('#stop')"));
    await lang("zh-CN");
    assert.equal(await js("!!document.querySelector('#stop')"),true);
    await lang("en");
    assert.equal(calls,1);
    finishStream();
    passed("An in-flight SSE response resumes on the same model call after switching languages");
  }
  await wait(()=>js("!document.querySelector('.new-conversation-setup') && document.querySelector('#feed')?.innerText.includes("+q(live?first:first+" · line 99")+") && !!document.querySelector('.composer-record button')"));
  await wait(()=>js("Array.from(document.querySelectorAll('#feed .msg.agent .body')).some(e=>e.textContent.includes("+q(first)+")) && !document.querySelector('#stop')"),90000);
  passed("New conversation draft survives language changes, then sends");
  stage="request approval";
  const workspaceParent=path.join(data,"workspaces","conversations");
  const folders=fs.readdirSync(workspaceParent,{withFileTypes:true}).filter(e=>e.isDirectory());
  assert.equal(folders.length,1);
  workFile=path.join(workspaceParent,folders[0].name,"ui_probe.py");
  const task="Use the installed review-board plugin's notes service to call write_marker exactly once to write the local acceptance file. Inspect its catalog for the schema first. After it succeeds reply "+final+".";
  await driver.type(task);await click("#go");
  const pending=await wait(async()=>(await api("/api/v2/permissions")).requests.find(r=>r.state==="pending"),live?180000:35000);
  assert.equal(writes,0);await wait(()=>js("!!document.querySelector('.composer-approval-actions button:not(:disabled)')"));
  await driver.type(draft);
  report.before=await js("(()=>{window.feedProbe=document.querySelector('#feed');window.draftProbe=document.querySelector('#agent-composer');window.draftProbe.setSelectionRange(2,8);const f=window.feedProbe;f.scrollTop=Math.min(275,Math.max(0,f.scrollHeight-f.clientHeight-120));f.dispatchEvent(new Event('scroll'));return {scroll:f.scrollTop,max:f.scrollHeight-f.clientHeight};})()");
  if (!live) assert.ok(report.before.scroll>60);
  await lang("zh-CN");assert.equal(await js("document.querySelector('.composer-approval-actions button').textContent"),"批准这一次");
  await lang("en");
  report.after=await js("(()=>{const f=document.querySelector('#feed'),e=document.querySelector('#agent-composer');return {scroll:f.scrollTop,sameFeed:f===window.feedProbe,sameInput:e===window.draftProbe,draft:e.value,selection:[e.selectionStart,e.selectionEnd]};})()");
  assert.equal(report.after.sameInput,true);assert.equal(report.after.sameFeed,true);assert.equal(report.after.draft,draft);
  assert.deepEqual(report.after.selection,[2,8]);
  assert.ok(Math.abs(report.after.scroll-report.before.scroll)<=2, "Scroll changed: "+report.before.scroll+" -> "+report.after.scroll);
  const same=(await api("/api/v2/permissions")).requests.find(r=>r.state==="pending"&&r.id===pending.id);
  assert.ok(same);assert.equal(same.runId,pending.runId);assert.equal(same.fingerprint,pending.fingerprint);assert.equal(writes,0);
  passed("Pending tool call, unsent draft and transcript scroll survive a language round trip");
  stage="approve";await driver.click("Approve once");
  await wait(()=>writes===1,80000);await wait(()=>js("Array.from(document.querySelectorAll('#feed .msg.agent .body')).some(e=>e.textContent.includes("+q(final)+")) && !document.querySelector('#stop') && document.querySelector('.composer-record [data-state=saved]')!==null && !document.querySelector('.composer-approval-actions button')"),100000);
  assert.equal((await api("/api/v2/permissions")).requests.find(r=>r.id===pending.id)?.state,"consumed");
  assert.equal(fs.readFileSync(workFile,"utf8"),sourceText);
  passed("Original approval consumed once; authorized MCP tool wrote the file exactly once");
  stage="open file"; await driver.click("Open record in workroom");await wait(()=>js("document.querySelector('.workroom-record-body')?.textContent.includes("+q(final)+")"));
  assert.ok(await js("document.querySelector('.workroom-record-body').textContent.includes("+q(first)+")"));
  assert.equal(await js("document.querySelector('#workroom-record-title').textContent"),"Chat record");
  passed("Open the saved working Markdown file in the English workroom; original bilingual text is intact");
  await driver.click("Back to workroom");await click('button.file-row[title="ui_probe.py"]');
  await wait(()=>js("document.querySelector('.workroom-text-editor .cm-content')?.innerText.includes("+q(marker)+")"));
  assert.ok(await js("document.querySelector('.workroom-text-editor .cm-content').innerText.includes('value = 7')"));
  passed("Open the approved tool's actual Python source file from the file tree");
  stage="scheduled page";
  await click('[data-builtin-app="schedules"]');
  await wait(()=>js("!!document.querySelector('[data-surface=schedules] #schedule-heading')?.getClientRects().length"));
  assert.equal(await js("document.querySelector('#schedule-heading').textContent"),"Scheduled tasks");
  await click('[data-builtin-app="agent"]');
  assert.equal(await js("document.querySelector('#agent-composer')===window.draftProbe && window.draftProbe.value==="+q(draft)),true);
  passed("The rail opens a separate schedules page and returns to the very same chat composer and draft");
  stage="restart";await driver.close();await start();assert.deepEqual(await js("window.workbench.displayLanguage()"),{preference:"en",locale:"en"});
  assert.equal((await menu())[0][1],"File");passed("Explicit English restored on a real app restart");
  await lang("system");const system=await js("window.workbench.displayLanguage()");await driver.close();await start();
  assert.deepEqual(await js("window.workbench.displayLanguage()"),system);passed("Follow system restored on a second real app restart");
}
(async()=>{
  try {await spec();}
  catch(e){report.failure={stage,message:e.message};console.error("FAILED",stage,e.message);process.exitCode=1;}
  finally{
    finishStream?.();
    if(driver) await driver.abort();
    for(const s of servers){s.closeAllConnections();s.close();}
    if(live) fs.rmSync(path.join(out,"profile","models.json"),{force:true});
    fs.writeFileSync(path.join(out,"result.json"),JSON.stringify(report,null,2));
    console.log("Evidence:",path.join(out,"result.json"));
  }
})();
