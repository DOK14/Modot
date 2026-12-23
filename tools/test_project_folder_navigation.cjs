// Exercise folder selection, checkout bindings and file lookup through the desktop UI and IPC.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const cp = require("node:child_process");
const assert = require("node:assert/strict");
const product = process.env.MODOT_NAV_SOURCE || path.resolve(__dirname, "..");

if (process.versions.electron) {
  const {app, dialog} = require("electron");
  app.on("browser-window-created", (_, win) => win.on("show", () => {
    fs.appendFileSync(process.env.MODOT_NAV_WINDOWS, "visible\n");
    win.hide();
  }));
  dialog.showOpenDialog = async (_win, options) => {
    fs.appendFileSync(process.env.MODOT_NAV_PICKER, JSON.stringify(options) + "\n");
    return {canceled:true, filePaths:[]};
  };
  require(path.join(product, "desktop/main.js"));
} else {
  run().catch(error => {console.error(error.stack); process.exitCode=1;});
}

async function run() {
  const {Driver,wait}=require("./electron_cdp.cjs");
  const out=fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "folder-navigation-"));
  const optionsLog=path.join(out,"pickers.jsonl"), visibleLog=path.join(out,"visible.txt");
  const env={HARNESS_DATA:path.join(out,"data"),HARNESS_PYTHON:process.env.HARNESS_PYTHON,
    HARNESS_GIT:process.env.HARNESS_GIT,HARNESS_UI:"v2",PYTHONPATH:process.env.PYTHONPATH,
    PYTHONUTF8:"1",PYTHONDONTWRITEBYTECODE:"1",MODOT_NAV_PICKER:optionsLog,MODOT_NAV_WINDOWS:visibleLog,
    GIT_CONFIG_NOSYSTEM:"1",GIT_CONFIG_GLOBAL:process.platform==="win32"?"NUL":"/dev/null"};
  const driver=new Driver({exe:process.env.HARNESS_ELECTRON||require(path.join(product,"desktop/node_modules/electron")),out,entry:__filename,env});
  const js=expr=>driver.evaluate(expr), q=JSON.stringify;
  const report={checks:[]};
  const check=async (name,test)=>{try {await test();report.checks.push({name,pass:true});}catch(error){report.checks.push({name,pass:false,error:String(error.message).slice(0,400)});}};
  const api=async(route,body)=>{const r=await driver.request(route,body);assert.equal(r.status,200,route+" "+q(r.body).slice(0,180));return r.body;};
  const element=(selector)=>"document.querySelector("+q(selector)+")";
  const click=async(selector)=>{await wait(()=>js("!!"+element(selector)+"?.getClientRects().length"),6000);await js(element(selector)+".click()");};
  const change=(selector,value)=>js("(()=>{const e="+element(selector)+";Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value').set.call(e,"+q(value)+");e.dispatchEvent(new Event(e.tagName==='SELECT'?'change':'input',{bubbles:true}));})()");
  const matches=()=>js("Array.from(document.querySelectorAll('#quick-open-results [role=option] strong'),n=>n.textContent)");
  const dock=()=>js("!!document.querySelector('.workroom-input-host #agent-composer')");
  const selectProject=async id=>{await js("document.querySelector('.workroom-project-picker').open=true");await change("[aria-label='工作间项目']",id);};
  const git=(dir,...args)=>cp.execFileSync(env.HARNESS_GIT||"git",["-C",dir,...args],{env:{...process.env,...env},windowsHide:true,stdio:"pipe"});
  try {
    await driver.start();
    const folders=await api("/api/v2/workroom/folders");
    await click("#newchat");await click(".new-conversation-project");
    async function inspectPicker(expected){
      await driver.click("打开已有文件夹");
      const count=report.pickerCount||0;
      await wait(()=>fs.existsSync(optionsLog)&&fs.readFileSync(optionsLog,"utf8").trim().split("\n").length>count,5000);
      const calls=fs.readFileSync(optionsLog,"utf8").trim().split("\n").map(JSON.parse);
      report.pickerCount=calls.length;
      assert.equal(path.normalize(calls.at(-1).defaultPath||"."),path.normalize(expected));
      assert.ok(fs.statSync(expected).isDirectory());
    }
    await check("default work folder sent to the native project picker",()=>inspectPicker(folders.path));
    const custom=path.join(out,"managed");fs.mkdirSync(custom);
    await api("/api/v2/workroom/folders",{path:custom});
    await check("user-selected work folder sent to the native picker",()=>inspectPicker(custom));
    await click("[aria-label='关闭新建项目']");
    const project=await api("/api/v2/projects",{name:"Project A",createFolder:true});
    const projectB=await api("/api/v2/projects",{name:"Project B",createFolder:true});
    const root=project.resources[project.folderResourceId].path, other=projectB.resources[projectB.folderResourceId].path;
    const seed=path.join(out,"seed");fs.mkdirSync(seed);fs.mkdirSync(path.join(seed,"lib"),{recursive:true});
    fs.writeFileSync(path.join(seed,"lib","Widget.ts"),"export const origin = 'REPOSITORY';\n");
    git(seed,"init","-q");git(seed,"add",".");git(seed,"-c","user.name=Fixture","-c","user.email=test@localhost","commit","-qm","seed");
    for(const [location,tag] of [[root,"PROJECT_A_ROOT"],[other,"PROJECT_B_ROOT"]]){
      fs.mkdirSync(path.join(location,"src","components"),{recursive:true});
      fs.writeFileSync(path.join(location,"src","components","Widget.ts"),"// "+tag+"\n");
    }
    fs.mkdirSync(path.join(root,"_many"));for(let i=0;i<650;i++)fs.writeFileSync(path.join(root,"_many","file-"+i+".txt"),"");
    fs.writeFileSync(path.join(root,"_many","判"),"unique single character");
    git(root,"init","-q");git(root,"add",".");git(root,"-c","user.name=Fixture","-c","user.email=test@localhost","commit","-qm","primary");
    git(root,"switch","-c","agent/git-probe");
    git(root,"clone","-q","--no-hardlinks",seed,"library");
    const thread=await api("/api/v2/conversations/threads",{title:"Folder navigation",projectId:project.id});
    const resource=project.folderResourceId;
    const scope=()=>api("/api/v2/conversations/threads/"+thread.id+"/scope");
    await check("already nested clone reuses the primary resource and retains one logical root",async()=>{
      const s=await scope(),receipt=await api("/api/v2/workroom/attach-repository",{conversationId:thread.id,path:path.join(root,"library"),scopeRevision:s.revision,confirm:true});
      const view=await api("/api/v2/workroom?conversationId="+thread.id);
      assert.equal(receipt.resourceId,resource);assert.equal(view.roots.length,1);assert.equal(view.importLocation.directory,"library");
      assert.equal((await scope()).revision,s.revision);
    });
    const outside=path.join(out,"outside-repo");git(out,"clone","-q","--no-hardlinks",seed,outside);
    const external=(await api("/api/v2/workroom/attach-repository",{conversationId:thread.id,path:outside,scopeRevision:(await scope()).revision,confirm:true})).resourceId;
    await check("explicit external repo stays separate and read-only",async()=>{
      const s=await scope(),ext=s.resources.find(r=>r.id===external);assert.ok(ext&&ext.permission==="read"&&!ext.write&&!ext.execute);
    });
    await check("reopening an additional folder never changes the project's primary folder",async()=>{
      const reopened=await api("/api/v2/projects",{path:outside,confirm:true});
      assert.equal(reopened.id,project.id);assert.equal(reopened.folderResourceId,resource);
    });
    await check("file search stays inside the current project across a directory junction",async()=>{
      fs.writeFileSync(path.join(outside,"outside-only-name.txt"),"external fixture");
      fs.symlinkSync(outside,path.join(root,"linked-outside"),process.platform==="win32"?"junction":"dir");
      const view=await api("/api/v2/workroom?conversationId="+thread.id);
      const opened=await api("/api/v2/workroom/open",{conversationId:thread.id,resourceId:resource,scopeRevision:view.scopeRevision});
      const found=await api("/api/v2/workspaces/"+opened.workspaceId+"/search?content=0&q=outside-only-name");
      assert.deepEqual(found.matches,[]);
    });
    await api("/api/v2/conversations/threads/"+thread.id+"/scope",{projectId:project.id,resourceIds:[resource]});
    await js("localStorage.setItem('workbench-v2-conversation-selected',"+q(JSON.stringify(thread.id))+");location.reload()");
    await wait(()=>js("!!document.querySelector('#agent-composer')"),12000);
    await click(".surface-navigation [aria-label='工作间']");
    await wait(()=>js("!!document.querySelector('.workroom-tree-title')"),12000);
    await selectProject(project.id);
    await check("picking the same project keeps the live chat dock",async()=>{await wait(dock,5000);});
    await check("file-tree search opens both duplicate names by their relative paths",async()=>{
      await click(".workroom-tree-title .workroom-find-file");
      await change(".quick-open-input input","Widget.ts");
      await wait(async()=>(await matches()).length===2,6000);
      assert.deepEqual((await matches()).sort(),["library/lib/Widget.ts","src/components/Widget.ts"]);
      await js("Array.from(document.querySelectorAll('#quick-open-results button')).find(e=>e.textContent.includes('library/lib/Widget.ts')).click()");
      await wait(()=>js("document.querySelector('.cm-content')?.textContent.includes('REPOSITORY')"),6000);
    });
    await check("a nested repository file can be attached to the original chat from the pinned project",async()=>{
      if(await js("document.querySelector('.workroom-chat-toggle').getAttribute('aria-expanded')==='false'"))
        await click(".workroom-chat-toggle");
      await click(".workroom-command-box .workroom-attach:not(:disabled)");
      await wait(()=>js("document.querySelector('.workroom-input-host #agent-composer')?.value.includes('library/lib/Widget.ts')"),6000);
      assert.ok(await js("document.querySelector('.workroom-input-host #agent-composer').value.includes('REPOSITORY')"));
      assert.equal(await js("JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'))"),thread.id);
    });
    await check("Windows relative paths and one-character names work",async()=>{
      await click(".workroom-find-file");await change(".quick-open-input input","SRC\\components\\WID");
      await wait(async()=>(await matches()).join("")==="src/components/Widget.ts",5000);
      await change(".quick-open-input input","判");await wait(async()=>(await matches()).join("")==="_many/判",5000);
      await js("document.querySelector('.modal-backdrop').click()");
    });
    await selectProject(projectB.id);
    await check("another project's file results and chat remain isolated",async()=>{
      await wait(()=>js("document.querySelector('.project-workroom-path')?.textContent==="+q(other)),6000);
      await wait(async()=>!await dock(),6000);await click(".workroom-find-file");await change(".quick-open-input input","Widget.ts");
      await wait(async()=>(await matches()).length===1,6000);await click("#quick-open-results button");
      await wait(()=>js("document.querySelector('.cm-content')?.textContent.includes('PROJECT_B_ROOT')"),6000);
    });
    await check("one click returns to this chat's real working directory",async()=>{
      await driver.click("返回会话工作目录");await wait(dock,6000);
      assert.equal(await js("document.querySelector('.project-workroom-path').textContent"),root);
    });
    // Ignore the separate checkout in this fixture so that the primary can switch as a clean Git checkout.
    fs.appendFileSync(path.join(root,".git","info","exclude"),"\n/library/\n/linked-outside\n");
    await check("switching the chat to a real Git worktree uses that checkout even from the project picker",async()=>{
      const route="/api/v2/conversations/threads/"+thread.id+"/worktree-session";
      const plan=await api(route+"?resource="+resource);assert.deepEqual(plan.blocked,[]);
      await api(route,{resourceId:resource,token:plan.token,confirm:true});
      const live=(await scope()).resources.find(r=>r.worktreeOf===resource);assert.ok(live);assert.notEqual(live.path,root);
      const chosen=await api("/api/v2/workroom/attach-repository",{conversationId:thread.id,path:live.path,confirm:true,scopeRevision:(await scope()).revision});
      assert.equal(chosen.resourceId,live.id);
      await selectProject(project.id);await wait(()=>js("document.querySelector('.project-workroom-path')?.textContent==="+q(live.path)),9000);
      await wait(dock,6000);const refs=git(root,"worktree","list","--porcelain").toString();assert.ok(refs.includes("worktree "));
    });
    await check("removing the selected resource prevents the pinned workroom from handing files to the chat",async()=>{
      await api("/api/v2/conversations/threads/"+thread.id+"/scope",{projectId:project.id,resourceIds:[]});
      await wait(async()=>!await dock(),8000);assert.equal((await scope()).resources.length,0);
    });
  } finally {
    await driver.abort();
    report.noVisibleWindows=!fs.existsSync(visibleLog);
    report.passed=report.noVisibleWindows&&report.checks.length===14&&report.checks.every(c=>c.pass);
    fs.writeFileSync(path.join(out,"result.json"),JSON.stringify(report,null,2));
    console.log(path.join(out,"result.json"));console.log(report.checks.map(c=>(c.pass?"PASS ":"FAIL ")+c.name+(c.error?" "+c.error:"")).join("\n"));
    if(!report.passed)process.exitCode=1;
  }
}

