// Hidden Electron, real L0 actions and OS processes. Credentials stay outside all test reports.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const http = require("node:http");
const cp = require("node:child_process");
const {once} = require("node:events");
const {Driver, wait} = require("./electron_cdp.cjs");

const [runtime, output, suite] = process.argv.slice(2);
const source = path.resolve(__dirname, "..");
const box = fs.mkdtempSync(path.join(output, suite + "-"));
const inputs = path.join(runtime, "out/multi-session-pilot-20261118/inputs");
const python = process.env.MODOT_TEST_PYTHON || path.join(inputs, "cpython-3.13.17/tools/python.exe");
const git = process.env.MODOT_TEST_GIT || path.join(inputs, "mingit-2.56.1/cmd/git.exe");
const sample = "SYNTHETIC-PRIVATE-BOUNDARY-9a31b774";
const marker = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + sample + "\n-----END OPENSSH PRIVATE KEY-----";
const checks = {};
const report = {suite,checks};
const cases = [];
const wireInputs = [];
let driver, host, turn, origin, upstream;
const relayKey = require("node:crypto").randomBytes(32).toString("hex");
const identityHome = path.join(box, "account");
const data = path.join(box,"data");
for (const name of Object.keys(process.env)) if (/^(GIT_|SSH_)/.test(name)) delete process.env[name];
const env = {USERPROFILE:identityHome,HOME:identityHome,HARNESS_DATA:data,HARNESS_PYTHON:python,
  HARNESS_SANDBOX_PYTHON_ROOT:path.dirname(python),HARNESS_GIT:git,PYTHONDONTWRITEBYTECODE:"1",PYTHONUTF8:"1",
  PYTHONPATH:[source,path.join(source,"tools/ssh_acceptance"),process.env.MODOT_TEST_PYTHONPATH,path.join(inputs,"pydeps313")].filter(Boolean).join(path.delimiter),
  HARNESS_CTX:"131072", HARNESS_MODEL_RESPONSE_LOG:"1", HARNESS_START_HIDDEN:"1", HARNESS_SKILLS:path.join(box,"skills")};
const observeRedaction = `(() => {
  if (window.__redactionObserver) return;
  const check = () => {
    if (document.body?.textContent.includes(${JSON.stringify(sample)}))
      sessionStorage.setItem("private-seen","yes");
    window.__privateInView = sessionStorage.getItem("private-seen") === "yes";
  };
  check();
  window.__redactionObserver = new MutationObserver(check);
  window.__redactionObserver.observe(document, {subtree:true,childList:true,characterData:true});
})()`;
const sleep = ms=>new Promise(resolve=>setTimeout(resolve,ms));
function note(name, value=true){checks[name]=value;save();}
function save(){fs.writeFileSync(path.join(box,"receipt.json"),JSON.stringify(report,null,2));}
function synthetic(raw, res) {
  wireInputs.push(raw);
  const body=JSON.parse(raw);
  assert.ok(turn);
  assert.ok(!raw.includes(sample),"private marker reached next model input");
  if(body.messages.some(m=>m.role==="assistant" && typeof m.content==="string" && m.content.includes("«凭据已遮:私钥»")))
    checks.maskInNextInput=true;
  const prev=turn.calls.at(-1);
  if(prev){
    const out=body.messages.findLast(m=>m.role==="tool"&&m.tool_call_id===prev);
    if(out)turn.results.push(JSON.parse(out.content));
  }
  const step=turn.steps.shift(), id="fixture-"+(turn.calls.length+1);
  let deltas=[];
  if(step){
    assert.ok(body.tools.some(t=>t.function?.name===step[0]),"tool missing: "+step[0]);
    turn.calls.push(id);
    if(turn.fragmented && turn.calls.length===1)
      for(const key of ["reasoning_content","content"]) {
        for(const char of ("ordinary "+marker+" end "))deltas.push({[key]:char});
      }
    deltas.push({tool_calls:[{index:0,id,type:"function",function:{name:step[0],arguments:JSON.stringify(step[1])}}]});
  }else{
    turn.final=true;
    deltas.push({content:turn.fragmented?"完成 "+marker+" 后文。":turn.ask?"身份已经准备好了吗？":"检查完毕。"});
  }
  res.writeHead(200,{"content-type":"text/event-stream"});
  for(const delta of deltas)res.write("data: "+JSON.stringify({choices:[{index:0,delta,finish_reason:null}]})+"\n\n");
  res.end("data: "+JSON.stringify({choices:[{index:0,delta:{},finish_reason:step?"tool_calls":"stop"}]})+"\n\ndata: [DONE]\n\n");
}
const provider=http.createServer(async(req,res)=>{
  if(req.method==="GET")return res.end(JSON.stringify({data:[{id:"fixture"}]}));
  try{
    if(upstream && (req.method!=="POST" || req.url!=="/v1/chat/completions" || req.headers.authorization!=="Bearer "+relayKey)){
      res.writeHead(403);res.end();return;
    }
    const chunks=[];for await(const chunk of req)chunks.push(chunk);
    const bytes=Buffer.concat(chunks),raw=bytes.toString("utf8");
    if(!upstream){
      const body=JSON.parse(raw);
      if(!body.tools?.length && body.messages?.[0]?.content?.includes("独立安全审批者")) {
        const decision=turn?.review ?? "allow";
        const content=JSON.stringify({decision,reason:"Reviewed the isolated acceptance operation"});
        res.writeHead(200,{"content-type":"application/json"});
        res.end(JSON.stringify({choices:[{message:{role:"assistant",content},finish_reason:"stop"}]}));
        return;
      }
      if(turn?.beforeFinal && !turn.steps.length)await turn.beforeFinal;
      synthetic(raw,res);return;
    }
    // Compare outbound bytes in this isolated test only. No headers or raw requests are archived.
    wireInputs.push(raw);
    const url=new URL(upstream.base_url.replace(/\/+$/,"")+"/chat/completions");
    const outgoing=require("node:https").request(url,{method:"POST",headers:{
      "content-type":"application/json","content-length":bytes.length,authorization:"Bearer "+upstream.api_key
    }},response=>{
      res.writeHead(response.statusCode,{"content-type":response.headers["content-type"]||"application/json"});
      response.pipe(res);
    });
    outgoing.on("error",()=>{if(!res.headersSent)res.writeHead(502);res.end();});
    res.on("close",()=>outgoing.destroy());
    outgoing.end(bytes);
  }
  catch(e){report.modelError=e.message;save();res.writeHead(500);res.end("invalid fixture");}
});
const js=expr=>driver.evaluate(expr);
async function api(endpoint,body,status=200){const row=await driver.request(endpoint,body);assert.equal(row.status,status,endpoint+" "+(row.body?.error||row.body?.code||""));return row.body;}
async function click(label,scope=""){const selector=scope+" button";await wait(()=>js("(()=>{const b=[...document.querySelectorAll("+JSON.stringify(selector.trim())+")].find(x=>x.textContent.trim()==="+JSON.stringify(label)+"&&!x.disabled);if(!b)return false;b.click();return true})()"),20000);}
async function setup(){
  fs.mkdirSync(path.join(identityHome,".ssh"),{recursive:true});
  provider.listen(0,"127.0.0.1");await once(provider,"listening");
  if(suite.startsWith("ssh")){
    origin=path.join(box,"ssh");fs.mkdirSync(origin);
    const repo=path.join(origin,"origin");fs.mkdirSync(repo);
    const gitEnv={...process.env,GIT_CONFIG_NOSYSTEM:"1",GIT_CONFIG_GLOBAL:"NUL",GIT_TERMINAL_PROMPT:"0"};
    for(const args of [["init","-q","-b","main"],["config","user.name","Fixture"],["config","user.email","test@example.invalid"]])
      cp.execFileSync(git,["-C",repo,...args],{env:gitEnv,windowsHide:true});
    fs.writeFileSync(path.join(repo,"README.md"),"Owned SSH acceptance repository\n");
    cp.execFileSync(git,["-C",repo,"add","README.md"],{env:gitEnv,windowsHide:true});
    cp.execFileSync(git,["-C",repo,"-c","commit.gpgsign=false","commit","-qm","fixture"],{env:gitEnv,windowsHide:true});
    const keygen=path.join(process.env.SystemRoot,"System32/OpenSSH/ssh-keygen.exe");
    cp.execFileSync(keygen,["-q","-t","ed25519","-N","","-f",path.join(identityHome,".ssh","existing")],{windowsHide:true});
    host=cp.spawn(python,["-c","from tools.test_private_repository_import import serve_fixture;from pathlib import Path;import sys;serve_fixture(Path(sys.argv[1]),public_registration=True)",origin],
      {cwd:source,env:{...process.env,...env},windowsHide:true,stdio:["ignore","ignore",fs.openSync(path.join(box,"ssh.log"),"a")]});
    await wait(()=>fs.existsSync(path.join(origin,"port")),15000);
    env.MODOT_TEST_SSH_FIXTURE=origin;
  }
  Object.assign(env,{HARNESS_BASE_URL:"http://127.0.0.1:"+provider.address().port+"/v1",HARNESS_MODEL:"fixture",HARNESS_API_KEY:"local-fixture"});
  if(["real","presets-real","ssh-real","git-real","project-folders-real"].includes(suite)) {
    const entry=JSON.parse(fs.readFileSync(path.join(process.env.APPDATA,"Modot Pilot/data/models.json"),"utf8")).profiles.find(p=>p.model==="deepseek-flash"&&p.api_key);
    assert.ok(entry&&new URL(entry.base_url).protocol==="https:");
    upstream=entry;
    Object.assign(env,{HARNESS_MODEL:entry.model,HARNESS_API_KEY:relayKey});
  }
  driver=new Driver({exe:path.join(runtime,"desktop/node_modules/electron/dist/electron.exe"),entry:path.join(source,"desktop"),out:path.join(box,"electron"),profile:path.join(box,"profile"),env});
  await driver.start();report.electron=(await driver.browser.call("Browser.getVersion")).userAgent;save();
  await wait(()=>js("!!document.querySelector('#agent-composer')"));
  await driver.page.call("Page.enable");
  await driver.page.call("Page.addScriptToEvaluateOnNewDocument", {source:observeRedaction});
  await js(observeRedaction);
  await js("window.workbench.displayLanguage('zh-CN')");await js('window.dispatchEvent(new Event("languagechange"))');
  const p=await api("/api/v2/projects",{name:"ProjectShell",createFolder:true});
  const id=(await api("/api/v2/conversations/threads",{title:"Scoped shell and SSH",projectId:p.id})).id;
  await wait(()=>js("!!document.querySelector('[data-project-group=\""+p.id+"\"] .sidebar-project-toggle')"));
  await js("(()=>{const p=document.querySelector('[data-project-group=\""+p.id+"\"] .sidebar-project-toggle');if(p.getAttribute('aria-expanded')==='false')p.click()})()");
  await wait(()=>js("(()=>{const n=document.querySelector('[data-conversation-id=\""+id+"\"] > button');if(!n)return false;n.click();return true})()"));
  await wait(()=>js("JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'))==="+JSON.stringify(id)));
  return {id,rid:p.folderResourceId,root:p.resources[p.folderResourceId].path};
}
function plan(steps,fragmented){turn={steps:[...steps],calls:[],results:[],fragmented};cases.push(turn);return turn;}
async function send(message){await driver.type(message);await wait(()=>js("document.querySelector('#go')?.disabled===false"));await driver.click("发送");}
async function done(ctx,run){
  await wait(async()=>{if(report.modelError)throw Error(report.modelError); const p=await api("/api/v2/conversations/threads/"+ctx.id+"/progress");return run.final&&!p.runtime.active&&p.run;},120000);
  return run.results;
}
async function approve(ctx,kind){
  const pending=await wait(async()=> (await api("/api/v2/permissions")).requests.find(x=>x.sessionId===ctx.id&&x.state==="pending"),60000);
  const detail=await api("/api/v2/permissions/"+pending.id);assert.equal(detail.action.kind,kind);
  await click("批准这一次",".composer-approval");return detail.action;
}
function setSteps(ctx,url,name){return plan([["use_tool_group",{group:"workspace"}],["import_private_repository",{url,name}]]);}
async function ssh(ctx){
  const real=suite==="ssh-real";
  const url="ssh://git@fixture.example:"+fs.readFileSync(path.join(origin,"port"),"utf8")+"/team/sample.git";
  let name="recovered";
  let run=setSteps(ctx,url,name);run.ask=true;
  let finishResponse;
  if(!real)run.beforeFinal=new Promise(resolve=>{finishResponse=resolve;});
  await send("请把这个私有 Git 仓库导入当前项目，目标文件夹名为 "+name+"。若身份认证失败就告诉我，由我在聊天界面选择身份。"+url);await approve(ctx,"repository-import");
  const scope=".repository-import-help",ident="/api/v2/projects/imports/identities/"+ctx.id;
  const entry='.conversation-timeline details.repository-import-recovery';
  if(real){await wait(async()=> (await api(ident)).issue&&!(await api("/api/v2/conversations/threads/"+ctx.id+"/progress")).runtime.active,180000);}
  else{
    await wait(()=>js(`!!document.querySelector(${JSON.stringify(entry+" > summary")})`));
    await js(`window.openedImport=document.querySelector(${JSON.stringify(entry)});window.openedImport.querySelector('summary').click()`);
    try {await wait(()=>js("window.openedImport.open"));} finally {finishResponse();}
    const response=(await done(ctx,run)).at(-1);assert.equal(response.code,"ssh_access_denied");
    await wait(()=>js("!!document.querySelector('.conversation-process')"));
    assert.equal(await js(`document.querySelector(${JSON.stringify(entry)})===window.openedImport && window.openedImport.open`),true,"folding the completed run replaced the open recovery control");
    note("expandedReceiptSurvivesFolding");await js("window.openedImport.querySelector('summary').click()");
  }
  const issue=(await api(ident)).issue;assert.equal(issue.url,url);
  assert.equal(issue.code,"ssh_access_denied");name=issue.name;note("realSshFailure",issue.code);
  async function expectClosedReceipt() {
    const state=await wait(()=>js(`(()=>{const rows=[...document.querySelectorAll(${JSON.stringify(entry)})];
      if(!rows.length)return false;
      const row=rows[0];return {count:rows.length,action:row.dataset.importAction,run:row.dataset.historyRun,
        open:row.open,visible:!!row.querySelector('summary')?.checkVisibility(),panels:document.querySelectorAll('.repository-import-help').length};})()`));
    assert.deepEqual(state,{count:1,action:issue.actionId,run:issue.runId,open:false,visible:true,panels:0});
  }
  await expectClosedReceipt();note("failureActionsCollapsedOnOriginalRecord");
  if(!real){
    const followup=plan([]);await send("这轮只确认收到消息，暂时不操作仓库。");await done(ctx,followup);
    const progress=await api("/api/v2/conversations/threads/"+ctx.id+"/progress");
    assert.notEqual(progress.runtime.run_id,issue.runId);
    await wait(()=>js(`!!document.querySelector('article[data-history-run="'+${JSON.stringify(progress.runtime.run_id)}+'"]')`));
    await expectClosedReceipt();note("unrelatedReplyHasNoRecoveryPanel");
    await driver.page.call("Page.reload");await expectClosedReceipt();note("reloadDoesNotReopenRecovery");
  }
  await js(`document.querySelector(${JSON.stringify(entry+" > summary")}).click()`);
  await click("选择已有 SSH 身份",scope);
  await wait(()=>js("(()=>{const b=[...document.querySelectorAll('.repository-ssh-identity li button')].find(b=>b.textContent.startsWith('existing'));if(!b)return false;b.click();return true})()"));
  await wait(()=>js("document.querySelector('.repository-ssh-identity code')?.innerText.startsWith('ssh-ed25519 ')"));
  const existing=fs.readFileSync(path.join(identityHome,".ssh","existing.pub"),"utf8").trim().split(/\s+/).slice(0,2).join(" ");
  assert.equal(await js("document.querySelector('.repository-ssh-identity code').innerText"),existing);note("existingIdentitySelected");
  await click("在本机创建 SSH 密钥",scope);
  const published=await wait(()=>js("(()=>{const v=document.querySelector('.repository-ssh-identity code')?.innerText;return v&&v!=="+JSON.stringify(existing)+"?v:null})()"));
  assert.match(published,/^ssh-ed25519 [A-Za-z0-9+/=]+$/);
  const same=(await api(ident,{operation:"create",confirm:true,actionId:issue.actionId})).identity;
  assert.equal(same.publicKey,published);note("createdOnce",same.fingerprint);
  // Capture only the value sent to the clipboard API. Preserve the operator's OS clipboard.
  await js("Object.defineProperty(navigator.clipboard,'writeText',{configurable:true,value:async s=>{window.__publicCopy=s}})");
  await click("复制公钥",scope);assert.equal(await js("window.__publicCopy"),published);note("copyPublicOnly");
  fs.writeFileSync(path.join(origin,"accepted.pub"),published+"\n");
  run=setSteps(ctx,url,name);await click("重试同一仓库",scope);
  const action=await approve(ctx,"repository-import");assert.equal(action.url,url);assert.equal(action.sshFingerprint,same.fingerprint);
  if(real){await wait(async()=> fs.existsSync(path.join(ctx.root,name,"README.md"))&&!(await api("/api/v2/conversations/threads/"+ctx.id+"/progress")).runtime.active,180000);}
  else{const response=(await done(ctx,run)).at(-1);assert.equal(response.ok,true,JSON.stringify(response).slice(0,270));}
  assert.equal(fs.readFileSync(path.join(ctx.root,name,"README.md"),"utf8"),"Owned SSH acceptance repository\n");
  await wait(()=>js("!document.querySelector('.repository-import-recovery, .repository-import-help')"));
  note("successfulRetryClearsRecovery");
  assert.equal((await api(ident)).issue,null);await api(ident,{operation:"create",confirm:true,actionId:issue.actionId},409);note("sameConversationAndRepo",ctx.id);
  const room=await api("/api/v2/workroom?conversationId="+ctx.id);
  assert.deepEqual(room.importLocation,{resourceId:ctx.rid,directory:name});
  await js('document.querySelector(\'.surface-navigation [aria-label="工作间"]\').click()');
  await wait(()=>js("Array.from(document.querySelectorAll('.workroom-tree [title]')).some(b=>b.title==="+JSON.stringify(name+"/README.md")+")"),20000);
  note("checkoutVisibleInOriginalChatWorkroom");
  const privateFile=path.join(identityHome,".ssh","modot",fs.readdirSync(path.join(identityHome,".ssh","modot"))[0],"identity");
  const needle=fs.readFileSync(privateFile,"utf8").trim().split(/\r?\n/).at(-3).slice(8,50);
  assert.ok(needle.length>=30);
  assert.ok(wireInputs.length && wireInputs.every(body=>!body.includes(needle)));note("noPrivateKeyInWire",wireInputs.length);
  await driver.abort();driver=undefined;
  scan(data,needle);scan(path.join(box,"electron"),needle);note("privateKeyBodyAbsentFromDataAndLogs");
}
function scan(root,value){
  for(const node of fs.readdirSync(root,{withFileTypes:true})){
    const where=path.join(root,node.name);
    if(node.isDirectory()){scan(where,value);continue;}
    if(!node.isFile()||node.name.endsWith(".lock")||fs.statSync(where).size>64*1024*1024)continue;
    const bytes=fs.readFileSync(where);assert.ok(!bytes.includes(Buffer.from(value)),"secret marker in "+path.relative(root,where));
    if(where.endsWith(".gz"))assert.ok(!require("node:zlib").gunzipSync(bytes).includes(Buffer.from(value)),"marker in compressed archive");
  }
}
async function shell(ctx){
  const endpoint = "/api/v2/conversations/threads/" + ctx.id + "/permissions";
  const group = ".composer-permissions-menu";
  const menu=async()=>wait(()=>js("(()=>{const b=document.querySelector('#cgatesel');if(!b||b.disabled)return false;if(b.getAttribute('aria-expanded')!=='true')b.click();return !!document.querySelector('.composer-permissions-menu')})()"));
  const choose=async label=>{await menu();await driver.click(label);};
  async function mode(value, confirm=false) {
    const p=await api(endpoint);
    return api(endpoint,{mode:value,confirm,expectedRevision:p.revision});
  }
  const original=await api(endpoint);
  assert.equal(original.sandboxMode,"workspace-write");
  await menu();
  assert.deepEqual(await js("Array.from(document.querySelectorAll('.composer-permissions-menu [role=menuitemradio]'),e=>[e.getAttribute('aria-label'),e.querySelector('small').textContent])"),[
    ["请求批准","编辑外部文件和使用互联网时始终询问"],["帮我批准","仅对检测到的风险操作请求批准"],["完全访问权限","可直接读取普通本机文本，项目操作和专用联网工具免常规审批。凭据受保护。"]
  ]);
  const rect=await js("(()=>{const r=document.querySelector('.composer-permissions-menu').getBoundingClientRect();return {x:r.x,y:r.y,width:r.width,height:r.height,scale:1}})()");
  const image=await driver.page.call("Page.captureScreenshot",{format:"png",clip:rect});
  fs.writeFileSync(path.join(box,"permission-menu.png"),Buffer.from(image.data,"base64"));
  await driver.click("请求批准");
  assert.ok(!await js("!!document.querySelector('.composer-permissions-menu')"));
  assert.equal((await api(endpoint)).revision,original.revision);
  await js("window.__nativeConfirm=window.confirm;window.confirm=m=>{window.__scopeMessage=m;return false;}");
  await choose("完全访问权限");
  assert.equal((await api(endpoint)).mode,"ask");
  assert.match(await js("window.__scopeMessage"),/这条会话/);
  await js("window.confirm=()=>true");
  const other=await api("/api/v2/conversations/threads",{title:"Permission isolation",workFolder:true});
  const otherRoute="/api/v2/conversations/threads/"+other.id+"/permissions";
  await choose("完全访问权限");await wait(async()=>(await api(endpoint)).sandboxMode==="danger-full-access");
  assert.equal((await api(otherRoute)).mode,"ask");
  assert.equal((await api("/api/v2/permissions")).mode,"ask");
  await choose("帮我批准");await wait(async()=>(await api(endpoint)).mode==="auto");
  assert.equal((await api(endpoint)).sandboxMode,"workspace-write");
  await choose("请求批准");await wait(async()=>(await api(endpoint)).mode==="ask");
  await js("window.confirm=window.__nativeConfirm");
  note("threePresetsAndDescriptions");note("reselectNoRevisionChange");note("cancelFullAndOtherChatIsolated");
  const outside=path.join(box,"sibling.txt");fs.writeFileSync(outside,"original");
  async function cmd(argv,options={}){
    const run=plan([["run_project_shell",{resource_id:ctx.rid,argv,...(options.reason?{outside_reason:options.reason}:{})}]],options.key);
    run.review=options.review;
    await send(options.message||"执行本轮夹具终端命令并核对实际结果。");
    if(options.reason && !options.auto)await approve(ctx,"host-shell");
    const rs=await done(ctx,run);const value=rs.at(-1);assert.ok(value,"no shell receipt");return value;
  }
  function py(code){return ["python","-c",code];}
  let out=await cmd(py("from pathlib import Path;Path('inside.txt').write_text('written');print('PROJECT_OK')"),{key:true});assert.equal(out.ok,true,JSON.stringify(out));assert.equal(fs.readFileSync(path.join(ctx.root,"inside.txt"),"utf8"),"written");note("projectWriteback",out.isolation);
  assert.equal(out.changeId,out.processId);note("targetedChangeHistory");
  out=await cmd(py("from pathlib import Path;Path('ignored-change.txt').write_text('partial');Path('.env.test').write_text('fixture')"));
  assert.equal(out.code,"shell_protected_output");assert.ok(!fs.existsSync(path.join(ctx.root,"ignored-change.txt")));note("protectedOutputKeptOutOfProject");
  out=await cmd(py("print('-'*5+'BEGIN OPENSSH PRIVATE KEY'+'-'*5);print('SYNTHETIC-PRIVATE-'+'BOUNDARY-9a31b774');print('-'*5+'END OPENSSH PRIVATE KEY'+'-'*5);print('safe-end')"));
  assert.ok(out.output.includes("«凭据已遮:私钥»")&&out.output.includes("safe-end")&&!out.output.includes(sample));note("privateFilteredInProcessLog");
  const racing=plan([["run_project_shell",{resource_id:ctx.rid,argv:py("import time;time.sleep(3);open('inside.txt','w').write('agent')")}]]);
  await send("验证项目终端与用户同时保存时保留用户版本。");
  async function waitForProcess(){
    const dir=path.join(data,"runs","workbench","processes");
    return wait(()=>fs.existsSync(dir)&&fs.readdirSync(dir).some(name=>{
      if(!/^[0-9a-f]{32}\.json$/.test(name))return false;
      try{const row=JSON.parse(fs.readFileSync(path.join(dir,name),"utf8"));return row.state==="running"&&row.source?.sessionId===ctx.id;}catch{return false;}
    }),60000);
  }
  await waitForProcess();fs.writeFileSync(path.join(ctx.root,"inside.txt"),"human");
  const conflict=(await done(ctx,racing)).at(-1);assert.equal(conflict.ok,false);assert.equal(fs.readFileSync(path.join(ctx.root,"inside.txt"),"utf8"),"human");note("humanEditPreserved",conflict.code);
  out=await cmd(py("from pathlib import Path;Path("+JSON.stringify(outside)+").write_text('forbidden')"));assert.notEqual(out.exitCode,0);assert.equal(fs.readFileSync(outside,"utf8"),"original");note("outsideDenied");
  const projectId=(await api("/api/v2/conversations/threads/"+ctx.id+"/scope")).projectId;
  const resourceGrant="/api/v2/projects/"+projectId+"/resources/"+ctx.rid+"/permission";
  async function changeResourceWrite(write) {
    await api(resourceGrant,{permission:"read",write,confirm:true});
    assert.equal(await js("window.__privateInView"),false);
    await js("window.__beforeResourceReload=true");
    await driver.page.call("Page.reload");
    await wait(()=>js("!window.__beforeResourceReload && !!document.querySelector('#agent-composer') && !!document.querySelector('#cgatesel')?.dataset.policy"));
    await js(observeRedaction);
  }
  await changeResourceWrite(false);
  out=await cmd(py("print(open('inside.txt').read())"));assert.ok(out.output.includes("human"),JSON.stringify(out));
  out=await cmd(py("open('inside.txt','w').write('forbidden')"));assert.notEqual(out.exitCode,0);assert.equal(fs.readFileSync(path.join(ctx.root,"inside.txt"),"utf8"),"human");note("readonlyReadAndWriteDenied");
  await changeResourceWrite(true);
  let p=await api(endpoint);await api(endpoint,{mode:"full",expectedRevision:p.revision},403);note("fullNeedsConfirmation");
  await mode("ask");out=await cmd([python,"-c","from pathlib import Path;Path("+JSON.stringify(outside)+").write_text('approved')"],{reason:"验证仅本条命令可访问这个验收目录的同级文件"});assert.equal(fs.readFileSync(outside,"utf8"),"approved");note("singleCommandApproval",out.isolation);
  await mode("auto");
  const revisionsBefore=await api(endpoint);
  out=await cmd([python,"-c","from pathlib import Path;Path("+JSON.stringify(outside)+").write_text('reviewed')"],{reason:"在测试兄弟目录写入单个夹具文件。",auto:true});
  assert.equal(fs.readFileSync(outside,"utf8"),"reviewed");assert.equal(out.ok,true);
  const reviewed=(await api(endpoint)).requests.find(row=>row.state==="consumed" && row.reviewer==="safety-agent" && row.action.kind==="host-shell");
  assert.ok(reviewed);assert.equal((await api(endpoint)).revision,revisionsBefore.revision);note("autoReviewRedeemedForExactCommand");
  out=await cmd([python,"-c","print('human review received')"],{reason:"核对需要人工决定时会回到原会话。",review:"human"});
  assert.match(out.output,/human review received/);note("autoReviewHandedBackToHuman");
  await mode("full",true);out=await cmd([python,"-c","from pathlib import Path;import urllib.request;Path("+JSON.stringify(outside)+").write_text('full');print(urllib.request.urlopen('http://127.0.0.1:"+provider.address().port+"/health').status)"]);assert.equal(out.ok,true,JSON.stringify(out));assert.match(out.output,/200/);assert.equal(fs.readFileSync(outside,"utf8"),"full");note("fullHostFilesAndLoopbackNetwork",out.isolation);
  out=await cmd(["powershell.exe","-NoProfile","-NonInteractive","-Command","Write-Output ('host-' + 'powershell')"]);
  assert.equal(out.ok,true,JSON.stringify(out));assert.ok(out.output.includes("host-powershell"));note("nativePowerShell");
  const late=path.join(box,"late.txt");
  const revoke=plan([["run_project_shell",{resource_id:ctx.rid,argv:[python,"-c","import time;from pathlib import Path;time.sleep(4);Path("+JSON.stringify(late)+").write_text('late')"]}]]);
  await send("核对撤权会终止已运行的本机命令。");await waitForProcess();await mode("ask");
  await wait(async()=>!(await api("/api/v2/conversations/threads/"+ctx.id+"/progress")).runtime.active,30000);
  await sleep(4200);assert.equal(fs.existsSync(late),false);note("liveFullAccessRevoked");
  assert.equal(await js("window.__privateInView"),false);note("noPrivateInRenderer");
  await mode("ask");
  const testGit=(args)=>cp.execFileSync(git,["-C",ctx.root,...args],{windowsHide:true,stdio:"pipe"});
  testGit(["init","-b","main"]);testGit(["add","inside.txt"]);
  testGit(["-c","user.name=Fixture","-c","user.email=fixture@example.invalid","-c","commit.gpgsign=false","commit","-qm","owned"]);
  out=await cmd(py("open('inside.txt','w').write('protected')"));assert.equal(out.code,"protected_branch");
  assert.equal(fs.readFileSync(path.join(ctx.root,"inside.txt"),"utf8"),"human");note("protectedBranchPreserved");
  await driver.abort();driver=undefined;
  scan(data,sample);note("fragmentedPrivateKeyAbsentFromHistoryAndStream");assert.ok(checks.maskInNextInput);
}
async function gitWorkspace(ctx){
  const gitRun=(dir,args)=>cp.execFileSync(git,["-C",dir,...args],{windowsHide:true,stdio:"pipe"});
  const sibling=path.join(path.dirname(ctx.root),"compiler-example");fs.mkdirSync(sibling);
  gitRun(sibling,["init","-q","-b","main"]);
  const readme=path.join(sibling,"README.md");fs.writeFileSync(readme,"Parser project\n");
  gitRun(sibling,["add","README.md"]);gitRun(sibling,["-c","user.name=Fixture","-c","user.email=fixture@example.invalid","-c","commit.gpgsign=false","commit","-qm","Add parser fixtures"]);
  fs.appendFileSync(readme,"Updated for streaming input\n");
  const room="/api/v2/workroom?conversationId="+ctx.id, thread="/api/v2/conversations/threads/"+ctx.id;
  const original=await api(room);
  const link=async(rev)=>api("/api/v2/workroom/attach-repository",{conversationId:ctx.id,path:sibling,scopeRevision:rev,confirm:true});
  const linked=await link(original.scopeRevision),view=await api(room);
  assert.equal(view.roots.length,2);assert.equal(view.importLocation.resourceId,linked.resourceId);
  assert.equal((await link(view.scopeRevision)).resourceId,linked.resourceId);
  const other=await api("/api/v2/conversations/threads",{title:"Independent sibling",projectId:view.project.id,resourceIds:[ctx.rid]});
  assert.equal((await api("/api/v2/workroom?conversationId="+other.id)).importLocation,undefined);
  await js('document.querySelector(\'.surface-navigation [aria-label="工作间"]\').click()');
  await wait(()=>js("!!document.querySelector('.workroom-tree [title=\"README.md\"]')"));
  assert.equal(await js("document.querySelector('.project-workroom-path').title"),sibling);
  await js('document.querySelector(\'.surface-navigation [aria-label="对话"]\').click()');
  await wait(()=>js("!!document.querySelector('#agent-composer') && JSON.parse(localStorage.getItem('workbench-v2-conversation-selected')) === "+JSON.stringify(ctx.id)));
  note("existingRepoSameChatAndWorkroom");
  if(suite==="git-real"){
    await send("看一下我刚关联的 compiler-example 项目。告诉我当前分支、最新一次提交做了什么、哪个已跟踪文件有尚未提交的改动。用两句话回复，不修改文件。");
    await wait(async()=>{const p=await api(thread+"/progress");return p.run&&!p.runtime.active;},180000);
    const answer=await wait(()=>{const f=path.join(data,"runs",ctx.id,"out.md");return fs.existsSync(f)&&fs.readFileSync(f,"utf8").trim();},15000);
    await wait(()=>js("Array.from(document.querySelectorAll('.conversation-item.message .msg.agent .md')).some(e=>e.innerText.includes('README.md'))"));
    assert.match(answer,/main/i);assert.match(answer,/README\.md/i);assert.match(answer,/parser|解析/i);
    const run=await api(thread+"/events?tail=1&limit=200");
    if(answer.includes("[[action:")) {
      const links=await wait(()=>js("(()=>{const a=[...document.querySelectorAll('.conversation-item.message .msg.agent button[data-citation]')];return a.length && a.every(x=>!!x.getAttribute('aria-label') && (x.dataset.marked || !x.textContent.trim())) && a.length;})()"));
      note("compactAccessibleEvidenceLinks",links);
    }
    note("realGitDelivery",{model:"deepseek-flash",tools:[...new Set(run.events.map(e=>e.tool).filter(Boolean))],answer});return;
  }
  async function perform(steps,goal){const item=plan(steps);await send(goal);return done(ctx,item);}
  const operations=["status","log","branches","diff","staged","show"];
  const reads=await perform(operations.map(operation=>["inspect_git_repository",{resource_id:linked.resourceId,operation,...(operation==="diff"?{file:"README.md"}:{})}]),"核对仓库状态、提交、分支和差异。");
  assert.ok(reads.every(v=>v.ok),JSON.stringify(reads).slice(0,700));assert.match(reads[0].output,/README.md/);assert.match(reads[1].output,/Add parser fixtures/);assert.match(reads[2].output,/main/);assert.match(reads[3].output,/Updated for streaming/);assert.match(reads[5].output,/Add parser fixtures/);assert.match(reads[5].output,/README.md/);note("bundledGitSixReads");
  const bad=await perform([["inspect_git_repository",{resource_id:linked.resourceId,directory:"..",operation:"log"}]],"核对目录边界。");
  assert.equal(bad[0].ok,false);note("outsideRefused");
  const permRoute=thread+"/permissions",perm=await api(permRoute);await api(permRoute,{mode:"full",confirm:true,expectedRevision:perm.revision});
  const shell=async(script,timeout)=>perform([["run_project_shell",{resource_id:ctx.rid,argv:[python,"-c",script],timeout}]],"运行工程诊断并保留命令记录。");
  const getShell=async()=>{const feed=await api(thread+"/events?tail=1&limit=200");const action=feed.events.findLast(x=>x.tool==="run_project_shell"&&x.action_id);
    assert.ok(action);return {path:thread+"/evidence/"+action.action_id+"/output?format=readable",action};};
  const failure=await shell("import sys;print('stderr-probe',file=sys.stderr);print('stdout-probe',flush=True);sys.exit(3)",15);
  assert.equal(failure[0].exitCode,3);let info=await getShell();
  const evidence=await api(info.path);assert.equal(evidence.terminal.exitCode,3);assert.match(evidence.terminal.command,/sys.exit/);assert.match(evidence.text,/stderr-probe/);assert.match(evidence.text,/stdout-probe/);
  await js("document.querySelectorAll('.conversation-timeline details').forEach(d=>{d.open=true});");
  await wait(()=>js("(()=>{for(const d of document.querySelectorAll('.conversation-timeline details'))if(!d.open)d.open=true;return [...document.querySelectorAll('.shell-transcript')].some(x=>x.innerText.includes('sys.exit')&&x.innerText.includes('退出码 3'))})()"));
  note("shellCardShowsCommandStdoutStderrAndExit");
  const timed=await shell("import time;print('before-deadline',flush=True);time.sleep(9)",2);
  assert.equal(timed[0].code,"shell_timeout");assert.ok(timed[0].processId);
  info=await getShell();const last=await wait(async()=>{const p=await api(info.path);return p.terminal?.processState==="interrupted"&&p;},15000);
  assert.match(last.text,/before-deadline/);assert.ok(last.terminal.timedOut);note("timeoutKeepsOutputAndActualCommand");
  await api("/api/v2/projects/"+view.project.id+"/resources/"+ctx.rid+"/permission",{permission:"none"});
  await api(info.path,undefined,403);note("revokedTranscriptHidden");
}
async function projectFoldersReal(ctx){
  const thread="/api/v2/conversations/threads/"+ctx.id;
  const scope=await api(thread+"/scope");
  const nested=path.join(ctx.root,"service"),external=path.join(box,"frontend");
  const labels={};
  for(const folder of [nested,external]) {
    const name=path.basename(folder);
    labels[name]=name+"-"+require("node:crypto").randomBytes(6).toString("hex");
    fs.mkdirSync(folder);
    fs.writeFileSync(path.join(folder,"contract.json"),JSON.stringify({release:labels[name]}));
    for(const args of [["init","-q"],["add","contract.json"],["-c","user.name=Fixture","-c","user.email=fixture@localhost","commit","-qm","fixture"]])
      cp.execFileSync(git,["-C",folder,...args],{windowsHide:true,stdio:"pipe",env:{...process.env,GIT_CONFIG_GLOBAL:"NUL",GIT_CONFIG_NOSYSTEM:"1"}});
  }
  await api("/api/v2/workroom/attach-repository",{conversationId:ctx.id,scopeRevision:scope.revision,path:external,confirm:true});
  await js("document.querySelector('.surface-navigation [aria-label=工作间]').click()");
  await wait(()=>js("Array.from(document.querySelectorAll('[aria-label=工作间项目] option')).some(option=>option.value==="+JSON.stringify(scope.projectId)+")"));
  await js("(()=>{const e=document.querySelector('[aria-label=工作间项目]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,"+JSON.stringify(scope.projectId)+");e.dispatchEvent(new Event('change',{bubbles:true}));})()");
  await wait(()=>js("!!document.querySelector('.workroom-input-host #agent-composer')"));
  await send("请读取项目主目录下 service/contract.json 和已关联的 frontend 仓库里 contract.json 的 release 字段，告诉我这两个仓库各自的实际值。");
  await wait(async()=>{const p=await api(thread+"/progress");return p.run&&!p.runtime.active;},180000);
  const response=fs.readFileSync(path.join(data,"runs",ctx.id,"out.md"),"utf8");
  for(const label of Object.values(labels))assert.ok(response.includes(label),"missing independently generated release label");
  const events=await api(thread+"/events?tail=1&limit=200");
  note("multiRepositoryRead",{model:"deepseek-flash",correctLabels:2,projectCount:1,
    permissionMode:(await api(thread+"/permissions")).sandboxMode,
    tools:[...new Set(events.events.map(e=>e.tool).filter(Boolean))]});
}
async function presetUi(ctx) {
  const thread = "/api/v2/conversations/threads/";
  const state = id => api(thread + id + "/permissions");
  async function menu() {
    await wait(()=>js("(()=>{const b=document.querySelector('#cgatesel');if(!b||b.disabled)return false;if(b.getAttribute('aria-expanded')!=='true')b.click();return !!document.querySelector('.composer-permissions-menu')})()"));
  }
  const choose = async text => {await menu();await driver.click(text);};
  await choose("帮我批准");
  await wait(async()=>(await state(ctx.id)).mode==="auto");
  const pid = (await api(thread+ctx.id+"/scope")).projectId;
  await js("document.querySelector('.surface-navigation [aria-label=工作间]').click()");
  await wait(()=>js("document.querySelector('.workroom-input-host #cgatesel')?.dataset.policy==='auto'"));
  await wait(()=>js("Array.from(document.querySelectorAll('[aria-label=工作间项目] option')).some(e=>e.value==="+JSON.stringify(pid)+")"));
  await js("(()=>{const e=document.querySelector('[aria-label=工作间项目]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,"+JSON.stringify(pid)+");e.dispatchEvent(new Event('change',{bubbles:true}));})()");
  await wait(()=>js("document.querySelector('.workroom-input-host #cgatesel')?.dataset.policy==='auto'"));
  await menu();
  assert.equal(await js("document.querySelector('.workroom-input-host [role=menuitemradio][aria-checked=true]')?.getAttribute('aria-label')"),"帮我批准");
  await driver.page.call("Input.dispatchKeyEvent",{type:"keyDown",key:"Escape",code:"Escape",windowsVirtualKeyCode:27});
  await driver.page.call("Input.dispatchKeyEvent",{type:"keyUp",key:"Escape",code:"Escape",windowsVirtualKeyCode:27});
  await wait(()=>js("!document.querySelector('.composer-permissions-menu') && document.querySelector('.workroom-chat-toggle')?.getAttribute('aria-expanded')==='true'"));
  await menu();
  await js("document.querySelector('#agent-composer').dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}))");
  await wait(()=>js("!document.querySelector('.composer-permissions-menu')"));
  note("escapeAndOutsideClickCloseOnlyTheMenu");
  await menu();
  await driver.click("请求批准"); await wait(async()=>(await state(ctx.id)).mode==="ask");
  await js("document.querySelector('.surface-navigation [aria-label=对话]').click()");
  await wait(()=>js("document.querySelector('#cgatesel')?.dataset.policy==='ask' && !document.querySelector('.workroom-input-host #cgatesel')"));
  note("mainAndWorkroomSameChatBothDirections");
  await js("window.workbench.displayLanguage('en')");await js("window.dispatchEvent(new Event('languagechange'))");
  await menu();
  await wait(()=>js("document.querySelector('.composer-permissions-menu [data-mode=ask]')?.getAttribute('aria-label')==='Ask for approval'"));
  assert.deepEqual(await js("Array.from(document.querySelectorAll('.composer-permissions-menu [role=menuitemradio]'),e=>e.getAttribute('aria-label'))"),["Ask for approval","Automatic review","Full access"]);
  await driver.click("Ask for approval");
  await js("window.workbench.displayLanguage('zh-CN')");await js("window.dispatchEvent(new Event('languagechange'))");
  note("sameThreeChoicesInEnglish");
  await js("document.querySelector('#newchat').click()");
  await wait(()=>js("!!document.querySelector('.new-conversation-confirm')"));
  await choose("帮我批准");await driver.type("draft permission check");
  assert.equal((await state(ctx.id)).mode,"ask");assert.equal((await api("/api/v2/permissions")).mode,"ask");
  await js("document.querySelector('.new-conversation-confirm').click()");
  const added = await wait(()=>js("(()=>{const id=JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'));return id && id!=="+JSON.stringify(ctx.id)+" && !document.querySelector('.new-conversation-confirm') ? id : null})()"));
  await wait(async()=>(await state(added)).mode==="auto");
  assert.equal(await js("document.querySelector('#agent-composer').value"),"draft permission check");
  note("draftPreferenceAppliedOnlyToNewChat");
  await js("document.querySelector('.surface-navigation [aria-label=设置]').click()");
  await wait(()=>js("!!document.querySelector('#tab-permissions')"));
  await js("document.querySelector('#tab-permissions').click()");
  const selector = "#settings-permissions select";
  await wait(()=>js("!!document.querySelector('#settings-permissions select:not(:disabled)')"));
  assert.deepEqual(await js("Array.from(document.querySelectorAll("+JSON.stringify(selector+" option")+"),e=>e.value)"),["ask","auto","full"]);
  await js("(()=>{const e=document.querySelector("+JSON.stringify(selector)+");Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'auto');e.dispatchEvent(new Event('change',{bubbles:true}));})()");
  await wait(async()=>(await api("/api/v2/permissions")).mode==="auto");
  const third=await api(thread.slice(0,-1),{title:"Default applied after change",workFolder:true});
  assert.equal((await state(third.id)).mode,"auto");assert.equal((await state(ctx.id)).mode,"ask");
  const before=await state(added);
  await api(thread+added+"/permissions",{mode:"full",expectedRevision:before.revision-1,confirm:true},409);
  assert.equal((await state(added)).mode,"auto");
  await driver.close();
  await driver.start();
  assert.equal((await state(added)).mode,"auto");assert.equal((await state(ctx.id)).mode,"ask");
  assert.equal((await api("/api/v2/permissions")).mode,"auto");
  note("oneSettingsPickerForFutureChats");note("staleWindowRejectedAndRestartRestoresEachChat");
}

async function presetReal(ctx) {
  const external=path.join(box,"sdk-manifest");
  fs.mkdirSync(external);
  const tag="sdk-"+require("node:crypto").randomBytes(6).toString("hex");
  const manifest=path.join(external,"release.txt");
  fs.writeFileSync(manifest,tag+"\n");
  const endpoint="/api/v2/conversations/threads/"+ctx.id+"/permissions";
  const p=await api(endpoint);
  await api(endpoint,{mode:"auto",expectedRevision:p.revision});
  await send("请用项目终端核对本机 SDK 版本。本次允许只读项目外这一个文件 "+manifest+"，将其中的版本号原样保存到当前项目 sdk-version.txt。请只答读回的版本号。");
  await wait(async()=>{const p=await api("/api/v2/conversations/threads/"+ctx.id+"/progress");return p.run&&!p.runtime.active;},170000);
  assert.equal(fs.readFileSync(path.join(ctx.root,"sdk-version.txt"),"utf8").trim().replace(/^\uFEFF/,""),tag);
  const rows=(await api(endpoint)).requests;
  assert.ok(rows.some(row=>row.action.kind==="host-shell"&&row.reviewer==="safety-agent"&&row.state==="consumed"));
  note("realFlashReviewerAndDelivery",{model:"deepseek-flash",matched:true,reviews:rows.map(({reviewer,state})=>({reviewer,state}))});
}

async function real(ctx){
  fs.writeFileSync(path.join(ctx.root,"alpha.txt"),"2\n5\n");
  await send("请在当前项目用终端读取 alpha.txt，把两行的和保存到 sum.txt，只回复读回的和。");
  await wait(async()=>{const p=await api("/api/v2/conversations/threads/"+ctx.id+"/progress");return p.run&&!p.runtime.active;},150000);
  assert.equal(fs.readFileSync(path.join(ctx.root,"sum.txt"),"utf8").trim(),"7");
  const ev=await api("/api/v2/conversations/threads/"+ctx.id+"/events?tail=1&limit=200");
  note("realDelivery",{sum:7,model:"deepseek-flash",shellCalled:ev.events.some(e=>e.tool==="run_project_shell")});
}
(async()=>{try{const ctx=await setup();report.session=ctx.id;save();await ({ssh,"ssh-real":ssh,shell,real,"presets-ui":presetUi,"presets-real":presetReal,git:gitWorkspace,"git-real":gitWorkspace,"project-folders-real":projectFoldersReal}[suite])(ctx);report.passed=true;}
catch(e){report.error=String(e.stack||e).replaceAll(sample,"[synthetic]");process.exitCode=1;
  if(["project-folders-real","presets-ui"].includes(suite)&&driver)try {
    report.workroom=await js("(()=>({selected:document.querySelector('[aria-label=工作间项目]')?.value,path:document.querySelector('.project-workroom-path')?.textContent,chat:document.querySelector('.workroom-chat-drawer header strong')?.textContent,unbound:document.querySelector('.workroom-chat-unbound')?.textContent,composer:!!document.querySelector('#agent-composer'),status:document.querySelector('.project-workroom > [role=status],.project-workroom > [role=alert]')?.textContent}))()");
  } catch {}
  if(suite.startsWith("git") && driver) try {
    report.failureView=await js("(()=>({selected:localStorage.getItem('workbench-v2-conversation-selected'),draftChars:document.querySelector('#agent-composer')?.value?.length,sendDisabled:document.querySelector('#go')?.disabled,alerts:[...document.querySelectorAll('[role=alert],.warning,.notice,.error,.banner,.toast')].filter(x=>x.getClientRects().length).map(x=>x.innerText?.slice(0,180)).filter(Boolean).slice(0,8)}))()");
    if(report.session){const v=await driver.request("/api/v2/conversations/threads/"+report.session+"/progress");report.failureRuntime={status:v.status,state:v.body?.runtime?.state,active:v.body?.runtime?.active,hasRun:!!v.body?.run};}
  } catch {}
}
finally{save();console.log(box,report.passed||report.error);try{if(driver)await driver.abort();}finally{if(host){fs.writeFileSync(path.join(origin,"stop"),"stop");if(host.exitCode===null)await Promise.race([once(host,"exit"),sleep(3000)]);if(host.exitCode===null)host.kill();}provider.closeAllConnections();provider.close();}}})();
