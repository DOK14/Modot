const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { execFileSync } = require("node:child_process");

module.exports = async ({ win, js, wait, click, request, passed, out, setFixture }) => {
  const base = "/api/v2/conversations/threads";
  const get = route => js(`window.workbench.request({path:${JSON.stringify(route)}})`);
  const post = async (route, body) => {
    const result = await request(route, body);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    return result.body;
  };
  const code = path.join(out, "quote-workspace");
  const isolated = path.join(out, "isolated-worktree");
  fs.mkdirSync(code);
  const original = "BASE_FEE = 8\n";
  const edited = "BASE_FEE = 12\nREMOTE_FEE = 4\n";
  const parallel = "BASE_FEE = 14\nREMOTE_FEE = 4\n";
  const scratch = "notes for verification\n";
  for (const [name, text] of Object.entries({
    "quote.py":original, "scratch.txt":scratch, "obsolete.txt":"old rules\n",
    "verify.py":"from pathlib import Path\nPath('obsolete.txt').unlink(missing_ok=True)\n",
  })) fs.writeFileSync(path.join(code,name),text);
  for (const args of [["init","-b","agent/change-overview"],["add","."],
    ["-c","user.name=Harness Demo","-c","user.email=demo@example.invalid","commit","-m","Fixture baseline"],
    ["worktree","add","-b","agent/change-isolated",isolated]])
    execFileSync(process.env.HARNESS_GIT,args,{cwd:code,windowsHide:true});
  const project=await post("/api/v2/projects",{name:"变更总览验收 · 运费规则"});
  const resources=`/api/v2/projects/${project.id}/resources`;
  const resource=await post(resources,{path:code,kind:"code"});
  const isolatedResource=await post(resources,{path:isolated,kind:"code"});
  const permission=`${resources}/${resource.id}/permission`;
  await post(permission,{permission:"read",write:true,execute:true,confirm:true});
  await post(`${resources}/${isolatedResource.id}/permission`,{permission:"read",write:true,confirm:true});
  const actors = {};
  for (const [key,title] of Object.entries({A:"01 · 运费规则与多文件总览",B:"02 · 同目录写入保护与续跑",READ:"03 · 只读核对",ISOLATED:"04 · 独立工作树同名文件"})) {
    const thread=await post(base,{title,projectId:project.id});
    const route=base+"/"+thread.id;
    await post(route+"/scope",{projectId:project.id,resourceIds:[key==="ISOLATED"?isolatedResource.id:resource.id]});
    actors[key]={id:thread.id,route,step:0,results:[]};
  }
  actors.MORE={id:actors.A.id,route:actors.A.route,step:0,results:[]};
  const hash = text => createHash("sha256").update(text).digest("hex");
  const source = {resource_id:resource.id};
  const write = (name,text,prior) => ["write_project_file",{
    ...source,relative_path:name,text,...(prior===undefined?{create:true}:{expected_revision:hash(prior)}),
  }];
  function answer(res, text) {
    if (!res.headersSent) res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end("data: "+JSON.stringify({choices:[{delta:{content:text},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
  }
  const actions = [
    write("quote.py",edited,original), write("tax.py","TAX_RATE = 0.05\n"),
    write("zones.py","REMOTE_ZONES = {'islands'}\n"),
    write("docs-shipping-rules-for-regional-delivery.txt","Regional delivery uses the remote surcharge.\n"),
    write("scratch.txt","temporary draft\n",scratch),write("scratch.txt",scratch,"temporary draft\n"),
    ["inspect_code",source],
  ];
  setFixture((body,res,tool)=>{
    const user=[...body.messages].reverse().find(message=>message.role==="user")?.content;
    const key=typeof user==="string"&&user.match(/OVERVIEW_CASE_(A|B|READ|ISOLATED|MORE)\b/)?.[1];
    if(!key)return false;
    const actor=actors[key],step=actor.step++;
    const last=body.messages.at(-1);
    const result=last?.role==="tool"?JSON.parse(last.content):null;
    if(result)actor.results.push(result);
    const action=key==="A"?(actions[step]||(step===actions.length&&["run_project_check",
      {...source,argv:[process.env.HARNESS_PYTHON,"verify.py"],expected_revision:result?.projectRevision}])):
      step===0?(key==="MORE"?write("follow-up.txt","follow-up proof\n"):key==="B"?write("quote.py",parallel,edited):key==="ISOLATED"?["write_project_file",{
        resource_id:isolatedResource.id,relative_path:"quote.py",text:"BASE_FEE = 21\n",expected_revision:hash(original),
      }]:["inspect_code",{...source,relative_path:"quote.py"}]):null;
    if(action)tool(res,...action,`overview-${key}-${step}`);
    else if(key==="A"||key==="ISOLATED"&&step===1){
      res.writeHead(200,{"Content-Type":"text/event-stream"});
      res.write(": inspect live changes before finishing\n\n");
      const timer=setInterval(()=>res.write(": waiting\n\n"),200);
      res.on("close",()=>clearInterval(timer));
      actor.release=()=>key==="A"?answer(res,"运费规则已更新，旧规则文件已移除。可以在本轮变更中核对保留版本。"):
        tool(res,"inspect_code",{resource_id:isolatedResource.id,relative_path:"quote.py"},"overview-isolated-after-stop");
    } else answer(res,key==="B"?"第二个会话更新了基础运费。":key==="ISOLATED"?"独立工作树的报价已更新。":"已读取当前运费规则。");
    return true;
  });
  const select=async key=>{
    const target=`[data-conversation-id="${actors[key].id}"] > button`;
    await wait(`!!document.querySelector(${JSON.stringify(target)})`);
    await js(`document.querySelector(${JSON.stringify(target)}).click()`);
    await wait(`document.querySelector(${JSON.stringify(target)})?.getAttribute('aria-current')==='page'`);
  };
  const sendBody=key=>({crew:"l0",text:`OVERVIEW_CASE_${key} `+({
    A:"更新基础运费，新增费率、地区规则和说明，清理旧文件。",B:"更新同一工作区的基础运费。",READ:"只读核对运费规则。",ISOLATED:"在独立工作树修改同名报价文件。",MORE:"新增后续核对说明。"
  })[key]});
  const send=key=>post(actors[key].route+"/send",sendBody(key));
  const done=(key,status="completed")=>wait(`window.workbench.request({path:${JSON.stringify(base)}}).then(r=>r.body.threads.find(t=>t.id===${JSON.stringify(actors[key].id)})?.runtime?.state===${JSON.stringify(status)})`,45000);
  const snapshot=async name=>{
    await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
    fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());
  };
  const live=".running-changes > button";
  const drawer=".code-review-drawer:not([hidden])";
  const card=".run-change-card";
  try{
    await select("A");
    await send("A");
    const heldDeadline=Date.now()+70000;
    while(!actors.A.release&&Date.now()<heldDeadline)await new Promise(resolve=>setTimeout(resolve,100));
    assert.ok(actors.A.release,"fixture still holds the final reply");
    const liveThread=(await get(base)).body.threads.find(thread=>thread.id===actors.A.id);
    const runId=liveThread?.runtime?.run_id;
    assert.ok(liveThread?.runtime?.active&&runId,JSON.stringify(liveThread?.runtime));
    const liveReply=await get(actors.A.route+"/change-ranges?scope=run-summary&runId="+runId);
    fs.writeFileSync(path.join(out,"live-summary.json"),JSON.stringify(liveReply,null,2));
    assert.equal(liveReply.status,200,JSON.stringify(liveReply.body));
    assert.equal(liveReply.body.fileCount,5,JSON.stringify(liveReply.body));
    await wait(`document.querySelector('${live}')?.textContent.includes('5 个文件')`,10000);
    assert.ok(actors.A.results.every(value=>value.ok),JSON.stringify(actors.A.results.map(value=>({ok:value.ok,code:value.code,error:value.error}))));
    await js(`document.querySelector('${live}').dispatchEvent(new MouseEvent('mouseover',{bubbles:true}))`);
    await wait("document.querySelectorAll('.running-change-popover li').length===5");
    await js(`document.querySelector('${live}').click()`);
    assert.equal(await js("document.querySelector('.running-change-popover').textContent.includes('scratch.txt')"),false);
    await snapshot("01-running-popover.png");
    await js("document.querySelector('.running-changes').dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))");
    assert.equal(await js("!!document.querySelector('.running-change-popover')"),false);
    await js(`document.querySelector('${live}').click()`);
    await js("[...document.querySelectorAll('.running-change-popover li button')].find(b=>b.title==='quote.py').click()");
    await wait(`document.querySelector('${drawer} .source-code-table')?.textContent.includes('BASE_FEE = 12')`);
    await click("收起代码审查");
    assert.equal(await js(`document.activeElement===document.querySelector('${live}')`),true);
    const blocked=await request(actors.B.route+"/send",sendBody("B"));
    assert.equal(blocked.status,409,JSON.stringify(blocked.body));
    assert.equal(blocked.body.code,"writer_busy");
    await send("ISOLATED");
    const isolatedDeadline=Date.now()+30000;
    while(!actors.ISOLATED.release&&Date.now()<isolatedDeadline)await new Promise(resolve=>setTimeout(resolve,100));
    assert.ok(actors.ISOLATED.release,"isolated worktree finished writing while A is held");
    assert.equal(fs.readFileSync(path.join(isolated,"quote.py"),"utf8"),"BASE_FEE = 21\n");
    assert.equal(fs.readFileSync(path.join(code,"quote.py"),"utf8"),edited);
    await select("ISOLATED");
    await wait(`document.querySelector('${live}')?.textContent.includes('1 个文件')`);
    await post(actors.ISOLATED.route+"/stop",{});
    actors.ISOLATED.release();
    await done("ISOLATED","interrupted");
    await wait(`document.querySelector('${card}')?.textContent.includes('中断前已改动 1 个文件')`);
    assert.equal(await js("!!document.querySelector('.running-changes')"),false);
    await select("A");
    actors.A.release();
    await done("A");
    await send("B");
    await done("B");
    assert.equal(fs.readFileSync(path.join(code,"quote.py"),"utf8"),parallel);
    assert.equal(fs.existsSync(path.join(code,"obsolete.txt")),false);
    assert.equal(fs.readFileSync(path.join(code,"scratch.txt"),"utf8"),scratch);
    await wait(`document.querySelector('${card}')?.textContent.includes('已编辑 5 个文件')`);
    assert.equal(await js("!!document.querySelector('.running-changes')"),false);
    assert.equal(await js(`document.querySelectorAll('${card} li').length`),3);
    await click("再显示 2 个文件");
    assert.equal(await js(`document.querySelectorAll('${card} li').length`),5);
    await js(`document.querySelector('${card}').scrollIntoView({block:'center'})`);
    await snapshot("02-completed-card.png");
    await click("查看变更");
    await wait(`document.querySelectorAll('${drawer} .review-file').length===5`);
    assert.ok(await js(`document.querySelector('${drawer}').getBoundingClientRect().width>=320&&document.querySelector('.agent-dialogue').getBoundingClientRect().width>=220`));
    assert.equal(await js(`!!document.querySelector('${drawer} .source-code-controls')`),false);
    assert.match(await js(`document.querySelector('${drawer} .review-totals').textContent`),/5 个文件.*\+5.*−2/);
    await snapshot("03-file-overview.png");
    await click("筛选当前页代码文件");
    await wait(`!!document.querySelector('${drawer} input[aria-label=筛选当前页代码文件]')`);
    await js(`(()=>{const e=document.querySelector('${drawer} input[aria-label=筛选当前页代码文件]');e.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));})()`);
    await js(`[...document.querySelectorAll('${drawer} .review-file')].find(b=>b.title==='quote.py').click()`);
    await wait(`document.querySelector('${drawer} .source-code-table')?.textContent.includes('BASE_FEE = 12')`);
    assert.equal(await js(`document.querySelector('${drawer} .source-code-table').textContent.includes('BASE_FEE = 14')`),false);
    assert.equal(await js(`!!document.querySelector('${drawer} .source-code-search')`),false);
    await click("打开保留源码 quote.py");
    await wait(`!!document.querySelector('${drawer} .source-code-search')`);
    await click("收起代码审查");
    passed.push("running preview, completed card and list-first review share five net files; concurrent worktree writes and same-directory exclusion preserve retained history");

    await select("B");
    await wait(`document.querySelector('${card}')?.textContent.includes('已编辑 1 个文件')`);
    await select("READ");
    await send("READ");
    await done("READ");
    assert.equal(await js(`!!document.querySelector('${card},.running-changes')`),false);
    await select("A");
    await post(permission,{permission:"none",confirm:true});
    await wait(`!document.querySelector('${card}')`);
    await post(permission,{permission:"read",write:true,execute:true,confirm:true});
    await wait(`document.querySelector('${card}')?.textContent.includes('已编辑 5 个文件')`);
    const loaded=new Promise(resolve=>win.webContents.once("did-finish-load",resolve));
    win.webContents.reload();
    await loaded;
    await wait(`document.querySelectorAll('${card}').length===1`);
    passed.push("read-only and parallel conversations stay isolated; permission revocation hides the card and reload restores the original run");

    await click("设置");
    await js("document.querySelector('#tab-appearance').click()");
    await wait("!!document.querySelector('.settings-page [aria-label=主题]')");
    await js("(()=>{const e=document.querySelector('.settings-page [aria-label=主题]');e.value='dark';e.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await click("关闭");
    win.setSize(970,760);
    await wait("document.documentElement.dataset.theme==='dark'");
    await js(`document.querySelector('${card}').scrollIntoView({block:'center'})`);
    await click("查看变更");
    await wait(`document.querySelectorAll('${drawer} .review-file').length===5`);
    assert.ok(await js(`document.querySelector('${drawer}').getBoundingClientRect().width>=320&&document.querySelector('.agent-dialogue').getBoundingClientRect().width>=220`));
    await snapshot("04-dark-narrow.png");
    await send("MORE");
    await done("MORE");
    await wait("!!document.querySelector('.side-unread')");
    assert.equal(await js(`document.querySelectorAll('${drawer} .review-file').length`),5);
    await wait(`[...document.querySelectorAll('${card}')].some(card=>card.textContent.includes('follow-up.txt'))`);
    await js(`[...document.querySelectorAll('${card}')].find(card=>card.textContent.includes('follow-up.txt')).querySelector('header button').click()`);
    await wait(`document.querySelector('${drawer} .review-file')?.title==='follow-up.txt'`);
    await wait("!document.querySelector('.side-unread')");
    passed.push("new write stays unread while the previous round is displayed and clears only when the new aggregate is shown");
    await click("收起代码审查");
    fs.writeFileSync(path.join(out,"demo.json"),JSON.stringify({actors:Object.fromEntries(Object.entries(actors).map(([key,{id}])=>[key,id])),code},null,2));
    passed.push("light and dark narrow-window demonstrations retained with hover, keyboard dismissal and source controls");
  }finally{setFixture(null);}
};
