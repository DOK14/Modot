const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const {execFileSync}=require("node:child_process");

module.exports=async({win,js,wait,click,input,request,out,passed,setFixture})=>{
  const base="/api/v2/conversations/threads";
  async function post(route,body){
    const result=await request(route,body);
    assert.equal(result.status,200,JSON.stringify(result.body));
    return result.body;
  }
  const make=(title,projectId)=>post(base,{title,projectId});
  const project=await post("/api/v2/projects",{name:"设置验收 · 运费规则"});
  const current=await make("01 · 配色与对话草稿",project.id);
  const archived=await make("02 · 恢复历史运费规则",project.id);
  const retained=await make("03 · 归档恢复验收",project.id);
  const workspace=path.join(out,"shipping-workspace");
  fs.mkdirSync(workspace);
  fs.writeFileSync(path.join(workspace,"shipping.py"),"REMOTE_SURCHARGE = 12\n");
  fs.writeFileSync(path.join(workspace,".gitignore"),"ignored.txt\nsetup-proof.txt\n");
  for(const args of [["init","-b","agent/settings-local"],["add","."],["-c","user.name=Harness","-c","user.email=fixture@example.invalid","commit","-m","Shipping fixture"]])
    execFileSync(process.env.HARNESS_GIT,args,{cwd:workspace,windowsHide:true});
  const resources="/api/v2/projects/"+project.id+"/resources";
  const resource=await post(resources,{path:workspace,kind:"code",name:"运费工作区"});
  await post(resources+"/"+resource.id+"/permission",{permission:"read",write:true,execute:true,confirm:true});
  await post(base+"/"+current.id+"/scope",{projectId:project.id,resourceIds:[resource.id]});
  setFixture((body,res)=>{
    if(!body.messages.some(message=>String(message.content).includes("设置验收运费样例")))return false;
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end('data: '+JSON.stringify({choices:[{delta:{content:"运费规则已核对，偏远附加费保持 12 元。"},finish_reason:"stop"}]})+'\n\ndata: [DONE]\n\n');
    return true;
  });
  const titles="运费规则已核对，偏远附加费保持 12 元。";
  const shot=async name=>{
    await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
    fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());
  };
  const value=(selector,text)=>js('(()=>{const e=document.querySelector('+JSON.stringify(selector)+');Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),"value").set.call(e,'+JSON.stringify(text)+');e.dispatchEvent(new Event("input",{bubbles:true}));})()');
  const settings=(tab)=>js('document.querySelector("#tab-'+tab+'").click()');
  const search=(text)=>value('[aria-label="搜索设置"]',text);
  const theme=(mode)=>js('(()=>{const e=document.querySelector("select[aria-label=主题]");e.value='+JSON.stringify(mode)+';e.dispatchEvent(new Event("change",{bubbles:true}));})()');
  const category=id=>js('Number(document.querySelector("button[data-category='+id+'] small").dataset.categoryBytes)');
  try{
    for(const row of [current,archived,retained]){
      await post(base+"/"+row.id+"/send",{crew:"l0",text:"设置验收运费样例 · "+row.title});
      await wait('(async()=>{const r=await window.workbench.request({path:"'+base+'"});return r.body.threads.find(t=>t.id==="'+row.id+'").runtime.state==="completed";})()',45000);
    }
    for(const row of [archived,retained])await post(base+"/"+row.id+"/archive",{archived:true});
    const handoff=base+"/"+current.id+"/worktree-session";
    const handoffRoute=handoff+"?resource="+resource.id;
    const preview=()=>js('window.workbench.request({path:'+JSON.stringify(handoffRoute)+'})');
    await post(base+"/"+current.id+"/local-environment",{
      resourceId:resource.id,revision:"empty",operation:"save",confirm:true,
      setup:"if ((Get-Content -LiteralPath './shipping.py' -ErrorAction Stop) -notmatch 'REMOTE_SURCHARGE = 12') { exit 5 }; Set-Content -LiteralPath './setup-proof.txt' 'fixture' -ErrorAction Stop; if (!(Test-Path -LiteralPath './setup-proof.txt')) { exit 6 }",actions:[],
    });
    const plan=await preview();
    assert.equal(plan.status,200,JSON.stringify(plan.body));
    assert.deepEqual(plan.body.blocked,[]);
    const confirm=(view,extra={})=>({resourceId:resource.id,token:view.token,confirm:true,...extra});
    const setup=await post(handoff,confirm(plan.body));
    assert.equal(setup.state,"setup");
    const waitSetup=()=>wait('window.workbench.request({path:'+JSON.stringify(handoffRoute)+'}).then(r=>r.body.process?.state==="completed")',45000);
    await waitSetup();
    const sandbox=(await preview()).body;
    assert.equal(sandbox.process.exitCode,0);
    assert.equal(sandbox.setupReady,false);
    assert.equal(sandbox.returning,false);
    assert.equal(fs.existsSync(path.join(sandbox.target,"setup-proof.txt")),false);
    assert.equal((await post(handoff,confirm(sandbox))).state,"setup");
    await waitSetup();
    const switched=await post(handoff,confirm((await preview()).body,{skipSetup:true}));
    assert.equal(switched.state,"switched");
    passed.push("real AppContainer PowerShell reads and writes relative to its task copy, remains pending on repeat, and needs an explicit skip to switch");

    const managed=switched.path;
    fs.writeFileSync(path.join(managed,"ignored.txt"),"committed incoming\n");
    for(const args of [["add","-f","ignored.txt"],["-c","user.name=Harness","-c","user.email=fixture@example.invalid","commit","-m","Incoming ignored name"]])
      execFileSync(process.env.HARNESS_GIT,args,{cwd:managed,windowsHide:true});
    const beforeCollision=(await preview()).body;
    assert.deepEqual(beforeCollision.blocked,[]);
    const ignored=path.join(workspace,"ignored.txt");
    fs.writeFileSync(ignored,"original private file\n");
    assert.match((await preview()).body.blocked.join(" "),/忽略文件/);
    const rejected=await request(handoff,confirm(beforeCollision));
    assert.equal(rejected.status,409,JSON.stringify(rejected.body));
    assert.equal(fs.readFileSync(ignored,"utf8"),"original private file\n");
    assert.equal((await preview()).body.returning,true);
    passed.push("fast-forward handoff blocks an ignored local collision appearing after preview and preserves local bytes and the active worktree");
    const baseDir=process.env.HARNESS_DATA;
    const cache=path.join(baseDir,".harness","code-index","settings-acceptance.bin");
    fs.mkdirSync(path.dirname(cache),{recursive:true});
    fs.writeFileSync(cache,Buffer.alloc(1024));
    const evidence=path.join(baseDir,"runs",current.id,"evidence-output","storage-acceptance.bin");
    fs.mkdirSync(path.dirname(evidence),{recursive:true});
    fs.writeFileSync(evidence,Buffer.alloc(32768));
    const external=path.join(out,"external-sample");
    fs.mkdirSync(external);
    fs.writeFileSync(path.join(external,"outside.bin"),Buffer.alloc(65536));
    fs.symlinkSync(external,path.join(baseDir,"runs","storage-acceptance-junction"),"junction");
    await wait('!!document.querySelector("[data-conversation-id='+current.id+'] > button")');
    await js('document.querySelector("[data-conversation-id='+current.id+'] > button").click()');
    await wait("document.querySelector('#feed').textContent.includes("+JSON.stringify(titles)+")");
    await input("保留这条草稿，验证从设置返回。");
    await click("设置");
    await settings("appearance");
    await theme("dark");
    await wait("document.documentElement.dataset.theme==='dark'");
    assert.equal(await js("getComputedStyle(document.querySelector('.settings-page')).backgroundColor"),"rgb(24, 24, 24)");
    await click("关闭");
    assert.equal(await js("getComputedStyle(document.querySelector('.agent-dialogue')).getPropertyValue('--app-bg').trim()"),"#181818");
    assert.equal(await js("document.querySelector('#agent-composer').value"),"保留这条草稿，验证从设置返回。");
    await shot("01-dark-conversation.png");
    await click("设置");await settings("appearance");await theme("light");
    await wait("document.documentElement.dataset.theme==='light'");
    assert.equal(await js("getComputedStyle(document.querySelector('.settings-page')).backgroundColor"),"rgb(252, 251, 252)");
    const debuggerClient=win.webContents.debugger;
    debuggerClient.attach("1.3");
    try{
      await theme("system");
      await debuggerClient.sendCommand("Emulation.setEmulatedMedia",{features:[{name:"prefers-color-scheme",value:"dark"}]});
      await wait("document.documentElement.dataset.theme==='dark'");
      await debuggerClient.sendCommand("Emulation.setEmulatedMedia",{features:[{name:"prefers-color-scheme",value:"light"}]});
      await wait("document.documentElement.dataset.theme==='light'");
      await theme("contrast");
      await wait("document.documentElement.dataset.theme==='contrast'");
      await theme("light");
    }finally{debuggerClient.detach();}
    passed.push("dark/light palette and live OS theme tracking, high contrast, draft survives settings return");
    win.setContentSize(720,720);
    await wait("innerWidth<=730");
    await click("设置分类");
    await search("Key");
    await click("供应商与 API Key模型");
    await wait("document.querySelector('#settings-models [data-setting-item=key]').dataset.highlight==='true'");
    assert.equal(await js("document.querySelector('.settings-navigation').getClientRects().length"),0);
    assert.equal(await js("document.documentElement.scrollWidth<=innerWidth"),true);
    await click("设置分类");await search("代码字号");
    await js("document.querySelector('[aria-label=搜索设置]').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}))");
    await wait("document.activeElement.getAttribute('aria-label')==='代码字号'");
    await shot("02-narrow-settings-search.png");
    await click("设置分类");await search("worktree");
    await click("托管工作树本地环境与工作树");
    await wait("!!document.querySelector('#settings-worktrees [data-highlight=true]')");
    await wait("document.querySelector('#settings-worktrees').textContent.includes('01 · 配色与对话草稿')");
    passed.push("narrow settings searches Chinese and aliases, focuses code size and highlights the matching row without overflow");
    win.setContentSize(1040,760);
    await wait("innerWidth>1000");
    await click("返回存储空间");
    await wait("!!document.querySelector('[data-storage-total]')?.dataset.storageTotal");
    assert.ok(await category("evidence")>=32768);
    assert.ok(await category("archives")>0);
    assert.ok(await category("worktrees")>0);
    await click("附件与证据"+await js("document.querySelector('button[data-category=evidence] small').textContent"));
    await wait("document.querySelector('.settings-storage-detail').textContent.includes('个文件')");
    assert.match(await js("document.querySelector('.settings-storage-summary').textContent"),/跳过 [1-9][0-9]* 个/);
    const other=await category("other");
    fs.appendFileSync(cache,Buffer.alloc(49152));
    const ownedAdditions=[
      ["task-environments/setup-fixture.log",Buffer.alloc(2048)],
      ["browser-history.jsonl",Buffer.from('{"fixture":"storage"}\n')],
      ["harness/charter.json",Buffer.from(" ".repeat(1024))],
    ];
    for(const [name,contents] of ownedAdditions){
      const target=path.join(baseDir,name);
      fs.mkdirSync(path.dirname(target),{recursive:true});
      fs.appendFileSync(target,contents);
    }
    const expectedOther=other+49152+ownedAdditions.reduce((sum,[,contents])=>sum+contents.length,0);
    fs.appendFileSync(path.join(external,"outside.bin"),Buffer.alloc(28672));
    await click("刷新");
    await wait("Number(document.querySelector('button[data-category=other] small').dataset.categoryBytes)>="+expectedOther);
    assert.equal(await category("other"),expectedOther);
    await shot("03-light-storage.png");
    passed.push("storage refresh counts task environments, browser history and charter with exact byte deltas while skipping a Windows junction");
    const archiveBytes=await category("archives"), conversationBytes=await category("conversations");
    await search("归档");
    await js("document.querySelector('[aria-label=搜索设置]').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}))");
    await wait("document.querySelector('[data-setting-item=archive]').dataset.highlight==='true'");
    await value('[aria-label="搜索归档会话"]',"恢复历史");
    await wait("document.querySelectorAll('[data-archived-id]').length===1");
    await click("恢复");
    await wait("document.querySelector('#settings-storage').textContent.includes('已恢复「02 · 恢复历史运费规则」')");
    await wait("Number(document.querySelector('button[data-category=archives] small').dataset.categoryBytes)<"+archiveBytes);
    assert.ok(await category("conversations")>conversationBytes);
    await click("关闭");
    await wait('!!document.querySelector("[data-conversation-id='+archived.id+'] > button")');
    await js('document.querySelector("[data-conversation-id='+archived.id+'] > button").click()');
    await wait("document.querySelector('#feed').textContent.includes("+JSON.stringify(titles)+")");
    assert.equal(await js("document.querySelector('#agent-composer').disabled"),false);
    await click("设置");await settings("appearance");await theme("dark");await settings("storage");
    await wait("!!document.querySelector('[data-archived-id="+retained.id+"]')");
    await shot("04-dark-storage-and-archive.png");
    passed.push("archive restore updates the live sidebar and measured storage classes, history remains readable");

    const searchThread=await make("来源证据原地改写回归",project.id);
    const wb=path.join(baseDir,"runs","workbench");
    const grant={id:"review-source",fingerprint:"fixture-manifest",revision:1,skillsEnabled:false,remoteEnabled:true};
    const installed=path.join(wb,"plugins","installed.json");
    fs.mkdirSync(path.dirname(installed),{recursive:true});
    fs.writeFileSync(installed,JSON.stringify({plugins:{[grant.id]:grant}}));
    const registryFile=path.join(wb,"registry.json");
    const registry=JSON.parse(fs.readFileSync(registryFile,"utf8"));
    registry.threads[searchThread.id].resourceSnapshot={plugins:[grant]};
    fs.writeFileSync(registryFile,JSON.stringify(registry));
    const sourceDir=path.join(baseDir,"runs",searchThread.id);
    fs.mkdirSync(sourceDir,{recursive:true});
    const events=path.join(sourceDir,"events.jsonl");
    const filler=JSON.stringify({act:"note",padding:"a".repeat(9000)})+"\n";
    const action=JSON.stringify({act:"action",action_id:"b".repeat(32),tool:"call_plugin_tool",role:"executor",run_id:"fixture-search",state:"completed",
      impact:{search:{pluginId:grant.id,fingerprint:grant.fingerprint,revision:grant.revision,tool:"web_search",items:[{url:"https://example.org/old",title:"Rules"}]}}})+"\n";
    const originalLog=filler+action+filler;
    fs.writeFileSync(events,originalLog);
    const getSources=()=>js('window.workbench.request({path:'+JSON.stringify(base+"/"+searchThread.id+"/search-sources")+'})');
    assert.equal((await getSources()).body.items[0].url,"https://example.org/old");
    fs.writeFileSync(events,originalLog.replace("example.org/old","example.org/new")+filler);
    const changed=await getSources();
    assert.equal(changed.status,409,JSON.stringify(changed.body));
    assert.equal(changed.body.code,"evidence_changed");
    assert.equal((await getSources()).body.items[0].url,"https://example.org/new");
    passed.push("search-source IPC refuses a stale projected link after a middle-log rewrite and serves the new URL after reindexing");
    const options={HARNESS_DATA:"%~dp0data",HARNESS_USER_DATA:"%~dp0profile",HARNESS_MODELS:"%~dp0models.json",HARNESS_CREDS:"%~dp0no-credentials",HARNESS_HOOKS:"%~dp0no-user-hooks.json",HARNESS_PORT:"19032",HARNESS_START_HIDDEN:"",HARNESS_COMPILED_CORE:"",HARNESS_API_KEY:"",HARNESS_MODEL:"",HARNESS_BASE_URL:"",HARNESS_PYTHON:process.env.HARNESS_PYTHON,HARNESS_GIT:process.env.HARNESS_GIT};
    fs.writeFileSync(path.join(out,"Open-Harness-Settings-Cases.bat"),["@echo off","setlocal DisableDelayedExpansion",...Object.entries(options).map(([key,v])=>'set "'+key+'='+v+'"'),'call "'+path.resolve(__dirname,"../desktop/start.bat")+'"',""].join("\r\n"));
    fs.writeFileSync(path.join(out,"cases.json"),JSON.stringify({current:current.id,restored:archived.id,archived:retained.id},null,2));
  }finally{setFixture(null);}
};
