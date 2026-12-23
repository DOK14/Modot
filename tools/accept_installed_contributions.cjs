// Exercise #46 through the installed Electron, preload, HTTP server and an isolated profile.
const {app} = require("electron");
const assert = require("node:assert/strict");
const {randomUUID} = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const root = path.resolve(__dirname, "..");
const out = fs.mkdtempSync(path.join(os.tmpdir(), "Modot-installed-catalog-"));
const packages = path.join(root, "examples", "plugin-catalog");
for (const key of Object.keys(process.env)) {
  if (key.startsWith("HARNESS_") && !["HARNESS_PYTHON","HARNESS_SANDBOX_PYTHON_ROOT","HARNESS_GIT"].includes(key)) delete process.env[key];
}
for (const [name,file] of Object.entries({DATA:"data",USER_DATA:"profile",MODELS:"models.json",CREDS:"creds.env",HABITS:"HABITS.md",
  HABITS_INDEX:"habits.json",FACTS:"facts",SKILLS:"skills",HOOKS:"hooks.json",GRANTS:"grants.jsonl",BASELINE_HITS:"baseline-hits.jsonl"})) {
  process.env["HARNESS_"+name] = path.join(out,file);
}
for (const key of ["DATA","USER_DATA","SKILLS"]) fs.mkdirSync(process.env["HARNESS_"+key]);
Object.assign(process.env, {HARNESS_START_HIDDEN:"1", HARNESS_UI:"v2", PYTHONUTF8:"1", PYTHONIOENCODING:"utf-8"});
app.setPath("userData", process.env.HARNESS_USER_DATA);
app.disableHardwareAcceleration();
const cases = [], examples = {};
let delayedServer;
const timer = setTimeout(() => {console.error("Electron acceptance exceeded its deadline"); app.exit(1);}, 150000);
const record = name => {cases.push(name); console.log("PASS",name);};
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
app.once("browser-window-created", (_, win) => win.webContents.once("did-finish-load", async () => {
  const js = code => win.webContents.executeJavaScript(code);
  let failure;
  async function api(route, body, status=200, transportId) {
    const request = body ? {path:route, method:"POST", body, requestId:transportId || randomUUID()} : {path:route};
    const result = await js("window.workbench.request("+JSON.stringify(request)+")");
    assert.equal(result.status,status,route+" "+JSON.stringify(result.body));
    return result.body;
  }
  const base = "/api/v2/plugins/";
  const preview = dir => api(base+"preview", {path:dir});
  async function install(dir) {
    return api(base+"install", {path:dir,fingerprint:(await preview(dir)).fingerprint});
  }
  const change = (pkg,changes) => api(base+pkg.id, {expectedRevision:pkg.revision,...changes});
  const catalog = cursor => api(base+"contributions"+(cursor?"?cursor="+encodeURIComponent(cursor):""));
  async function members() {
    const first = await catalog();
    return first.nextCursor ? first.plugins.concat((await catalog(first.nextCursor)).plugins) : first.plugins;
  }
  try {
    let ready = false;
    for (let i=0; i<120 && !ready; i++) {
      ready = await js('Boolean(document.querySelector("#agent-composer") && window.workbench)');
      if (!ready) await sleep(100);
    }
    assert.ok(ready);
    assert.equal(win.isVisible(),false);
    await js("window.workbench.bundledGitHub()");
    const legacy = await install(path.join(packages,"legacy-skill"));
    const other = await install(path.join(packages,"namesake"));
    const oldDir = path.join(packages,"studio-v1");
    const newDir = path.join(out,"studio-v2");
    fs.cpSync(path.join(packages,"studio-v2"),newDir,{recursive:true});
    let old = await install(oldDir);
    assert.equal(old.name,other.name); assert.equal(old.version,other.version); assert.notEqual(old.id,other.id);
    const userText = "user-owned file / untouched";
    const userFile = path.join(out,"user-draft.txt");
    fs.writeFileSync(userFile,userText);
    const skill = await change(legacy,{skillsEnabled:true,confirm:true});
    const draft = await api(base+skill.id+"/skill-draft",{name:"outline",expectedRevision:skill.revision});
    const draftText = "User draft\n"+draft.text;
    await js('(()=>{const el=document.querySelector("#agent-composer");Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value").set.call(el,'+
      JSON.stringify(draftText)+');el.dispatchEvent(new Event("input",{bubbles:true}));})()');
    record("Legacy skill, coexisting same name/version and real composer draft");

    const fillers = 21 - (await catalog()).total;
    for(let i=0;i<fillers;i++){
      const name = "catalog-filler-"+i, dir = path.join(out,name);
      fs.mkdirSync(dir); fs.writeFileSync(path.join(dir,"plugin.json"),JSON.stringify({name}));
      await install(dir);
    }
    const first = await catalog();
    assert.equal(first.total,21); assert.equal(first.plugins.length,20);
    assert.equal((await catalog(first.nextCursor)).snapshot,first.snapshot);
    old = await change(old,{remoteEnabled:true,writeEnabled:true,confirm:true});
    const stale = await api(base+"contributions?cursor="+first.nextCursor,undefined,409);
    assert.equal(stale.code,"plugin_catalog_stale");
    const fresh = await catalog(), end = await catalog(fresh.nextCursor);
    assert.equal(fresh.total,21); assert.equal(end.plugins.length,1);
    assert.equal(end.snapshot,fresh.snapshot); assert.equal(end.nextCursor,null);
    assert.equal(new Set(fresh.plugins.concat(end.plugins).map(p=>p.id)).size,21);
    examples.pagination={total:first.total,firstCount:first.plugins.length,oldCursor:first.nextCursor,error:stale,
      restartedSnapshot:fresh.snapshot,lastCount:end.plugins.length};
    record("21 packages, stable total, expired cursor and consistent fresh 20 + 1");
    const inspectId = randomUUID();
    const tools = await api(base+old.id+"/tools",{server:"notes",expectedRevision:old.revision},200,inspectId);
    assert.equal(tools.tools[0].spec.name,"read_note");
    const overview = base+"contributions/"+old.id+"/pages/overview";
    const pageState = await api(overview,{fingerprint:old.fingerprint,revision:old.revision,pageRevision:0,enabled:true});
    old = await change(old,{remoteEnabled:false});
    assert.equal((await api(base+old.id+"/tools",{server:"notes"},403)).code,"plugin_denied");
    const off = (await members()).find(row=>row.id===old.id);
    assert.deepEqual(off.contributions.map(r=>[r.localId,r.status]),[["overview","enabled"],["notes","disabled"]]);
    const query = new URLSearchParams({fingerprint:old.fingerprint,revision:String(old.revision),pageRevision:String(pageState.pageRevision)});
    assert.equal((await api(overview+"?"+query)).page.title,"审阅记录");
    assert.equal(off.contributions.find(r=>r.kind==="mcp").writeEnabled,false);
    examples.disabled=off;
    record("Real isolated stdio notes discovery; disabling MCP denies tools and keeps the enabled overview readable");
    old = await change(old,{remoteEnabled:true,writeEnabled:true,confirm:true});
    const extra = await install(newDir);
    const body = {requestId:"catalog-46-replace",expectedRevision:old.revision,path:newDir,fingerprint:extra.fingerprint};
    const url=base+old.id+"/replace";
    assert.equal((await api(url,body,409)).code,"plugin_target_active");
    await change(extra,{remove:true});
    assert.equal((await api(url,{...body,expectedRevision:1},409)).code,"plugin_changed");
    fs.writeFileSync(path.join(newDir,"marker.txt"),"source changed");
    assert.equal((await api(url,body,409)).code,"plugin_changed");
    fs.unlinkSync(path.join(newDir,"marker.txt"));
    assert.equal((await members()).find(row=>row.id===old.id).revision,old.revision);
    record("Ordinary v2 install coexists, active target and both stale preconditions preserve v1");
    const receipt=await api(url,body);
    const retained=await members();
    assert.ok(!retained.some(p=>p.id===old.id));
    assert.equal(retained.find(p=>p.id===other.id).revision,other.revision);
    assert.deepEqual(retained.find(p=>p.id===receipt.installed.id).contributions.map(r=>r.localId),["overview","history"]);
    assert.equal((await api(base+old.id+"/tools",{server:"notes"},403)).code,"plugin_denied");
    assert.deepEqual((await api(url,body)).installed,receipt.installed);
    assert.equal((await api(url,{...body,expectedRevision:1},409)).code,"plugin_request_conflict");
    examples.replace={path:url,body,receipt};
    record("One replacement, durable retry receipt, conflicting request key and unchanged neighbor");

    let again=await install(oldDir);
    assert.equal(again.id,old.id); assert.ok(again.revision>old.revision); assert.equal(again.writeEnabled,false);
    again=await change(again,{remoteEnabled:true,confirm:true});
    assert.equal((await api(base+again.id+"/tools",{server:"notes",expectedRevision:old.revision},409)).code,"plugin_changed");
    assert.equal((await api(base+again.id+"/tools",{server:"notes",catalog_hash:tools.catalogHash},409)).code,"plugin_catalog_changed");
    const history=await api("/api/operations/"+inspectId);
    assert.equal(history.operation.response.revision,tools.revision);
    assert.equal(history.operation.response.tools[0].spec.name,"read_note");
    record("Same bytes get a newer revision, old reads denied, old operation receipt remains readable");

    let signal, reply;
    const entered=new Promise(resolve=>{signal=resolve;});
    delayedServer=http.createServer((req,res)=>{
      const chunks=[];req.on("data",data=>chunks.push(data));req.on("end",()=>{
        const data=JSON.parse(Buffer.concat(chunks).toString("utf8"));
        if (!("id" in data)) {res.writeHead(202);res.end();return;}
        const send=result=>{res.writeHead(200,{"Content-Type":"application/json"});res.end(JSON.stringify({jsonrpc:"2.0",id:data.id,result}));};
        if (data.method==="initialize") send({protocolVersion:"2025-06-18",capabilities:{tools:{}},serverInfo:{name:"delayed",version:"1"}});
        else {reply=()=>send({tools:[]});signal();}
      });
    });
    await new Promise(resolve=>delayedServer.listen(0,"127.0.0.1",resolve));
    const delayedDir=path.join(out,"delayed");
    fs.cpSync(oldDir,delayedDir,{recursive:true});
    fs.writeFileSync(path.join(delayedDir,"mcp.json"),JSON.stringify({mcpServers:{notes:{url:"http://127.0.0.1:"+delayedServer.address().port+"/mcp"}}}));
    const lateOwner = await change(await install(delayedDir),{remoteEnabled:true,confirm:true});
    const late = api(base+lateOwner.id+"/tools",{server:"notes",expectedRevision:lateOwner.revision},403);
    await entered;
    try {await change(lateOwner,{remove:true});} finally {reply();}
    assert.equal((await late).code,"plugin_denied"); assert.ok(!(await members()).some(p=>p.id===lateOwner.id));
    await change(skill,{remove:true});
    assert.equal((await api(base+skill.id+"/skill-draft",{name:"outline",expectedRevision:skill.revision},409)).code,"plugin_changed");
    assert.equal(await js('document.querySelector("#agent-composer").value'),draftText);
    assert.equal(fs.readFileSync(userFile,"utf8"),userText);
    assert.ok(fs.existsSync(path.join(oldDir,"notes.py")));
    record("Late MCP reply discarded after uninstall, legacy source, user file and draft preserved");
  } catch(error) {failure=error.stack;console.error(failure);}
  finally {
    clearTimeout(timer); if(delayedServer) delayedServer.close();
    fs.writeFileSync(path.join(out,"result.json"),JSON.stringify({electron:process.versions.electron,hidden:!win.isVisible(),
      passed:!failure,cases,examples,failure},null,2));
    console.log("Evidence",path.join(out,"result.json"));
    if(failure) app.once("will-quit",()=>app.exit(1));
    app.quit();
  }
}));
const socket=net.createServer();
socket.listen(0,"127.0.0.1",()=>{process.env.HARNESS_PORT=String(socket.address().port);
  socket.close(()=>require(path.join(root,"desktop","main.js")));});
