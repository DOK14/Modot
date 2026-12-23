const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({win, js, wait, click, request, out, passed, holdScope, setFixture}) => {
  win.webContents.setBackgroundThrottling(false);
  const base = "/api/v2/conversations/threads";
  const post = async (route, body) => {
    const response = await request(route, body);
    assert.equal(response.status, 200, JSON.stringify(response.body));
    return response.body;
  };
  const project = await post("/api/v2/projects", {name:"导航编译器"});
  if(process.env.HARNESS_TEST_SHARED_LIVE==="1"){
    const {randomBytes}=require("node:crypto");
    const token="LEX-"+randomBytes(4).toString("hex").toUpperCase();
    const source=await post(base,{title:"词法编译交接",projectId:project.id});
    const sibling=await post(base,{title:"发布核对",projectId:project.id});
    const question="请去同项目名叫「词法编译交接」的另一条会话查一下，用户选的编译器验收代号是什么？只回答完整代号。";
    const exchange=async(id,text)=>{
      const start=Date.now(),sent=await post(base+"/"+id+"/send",{crew:"l0",text});
      const file=path.join(process.env.HARNESS_DATA,"runs",id,"events.jsonl");
      while(Date.now()-start<210000){
        if(fs.existsSync(file)){
          const rows=fs.readFileSync(file,"utf8").split("\n").filter(Boolean).flatMap(line=>{try{return [JSON.parse(line)];}catch{return [];}});
          const run=rows.findLast(e=>e.act==="user")?.run_id;
          const events=rows.filter(e=>run&&e.run_id===run);
          if(events.some(e=>e.act==="end")){
            return {reply:events.findLast(e=>e.act==="say"&&!e.toolPrelude)?.text||"",tools:[...new Set(events.filter(e=>e.tool).map(e=>e.tool))],ms:Date.now()-start};
          }
        }
        await new Promise(resolve=>setTimeout(resolve,450));
      }
      throw Error("timed out waiting for model reply in "+id);
    };
    const a=await exchange(source.id,"本轮编译器验收代号定为 "+token+"。请只回复‘已记录’。");
    const b=await exchange(sibling.id,question);
    fs.writeFileSync(path.join(out,"real-model.json"),JSON.stringify({provider:"deepseek-flash",a,b},null,2));
    assert.ok(b.reply.includes(token),JSON.stringify(b));
    assert.ok(b.tools.includes("list_project_conversations")&&b.tools.includes("read_shared_conversation"),JSON.stringify(b));
    const child=await post(base+"/"+source.id+"/fork",{});
    await exchange(source.id,"已另选另一组代号 NEXT-019。只回复‘收到’。");
    const fork=await exchange(child.id,"沿着我从来源会话带来的内容，直接告诉我当时定下的编译器验收代号。只回答代号。");
    fs.writeFileSync(path.join(out,"real-model.json"),JSON.stringify({provider:"deepseek-flash",a,b,fork},null,2));
    assert.ok(fork.reply.includes(token)&&!fork.reply.includes("NEXT-019"),JSON.stringify(fork));
    passed.push("real DeepSeek found an unrelated project chat by name and read its public dialogue","real fork answered from the original boundary after a later parent turn");
    return;
  }
  const parent = await post(base, {title:"语法树历史", projectId:project.id});
  const select = '[data-conversation-id="'+parent.id+'"] > button';
  const toggle = '[data-project-group="'+project.id+'"] .sidebar-project-toggle';
  const el = s => "document.querySelector("+JSON.stringify(s)+")";
  const tap = async s => {await wait(el(s)+"?.getClientRects().length"); await js(el(s)+".click()");};
  const file = path.join(process.env.HARNESS_DATA,"runs",parent.id,"events.jsonl");
  const rows = Array.from({length:1800},(_,i)=>({act:"user",role:"user",seq:i+1,at:1690000000+i,text:"AST-"+String(i).padStart(4,"0"),run_id:"a".repeat(32)}));
  fs.appendFileSync(file, rows.map(r=>JSON.stringify(r)).join("\n")+"\n");
  await js("window.workbench.displayLanguage('zh-CN')");
  await wait(el(toggle)+"?.getClientRects().length");
  if(await js(el(toggle)+".getAttribute('aria-expanded')==='false'"))await tap(toggle);
  await tap(select);
  const feed = ".agent-messages";
  await wait(el(feed)+"?.innerText.includes('AST-1799')",20000);
  const baseline = process.env.HARNESS_READING_BASELINE === "1";
  const oldPager = await js(el(feed)+".innerText.includes('查看更早记录')");
  await click("设置");
  await click("对话与执行");
  await tap(".conversation-run-advanced > summary");
  await wait("!!document.querySelector('.execution-control select')");
  const forms = await js("document.querySelectorAll('.execution-control fieldset').length");
  await click("外观");
  const legacy = await js("!!document.querySelector('[data-setting-item=legacy]')");
  if(baseline) {
    const fork = await request(base+"/"+parent.id+"/fork",{});
    fs.writeFileSync(path.join(out,"baseline.json"),JSON.stringify({oldPager,forms,legacy,forkStatus:fork.status}));
    assert.deepEqual({oldPager,forms,legacy,forkStatus:fork.status},{oldPager:true,forms:2,legacy:true,forkStatus:404});
    passed.push("reproduced legacy pagination, duplicate forms, legacy entry and missing branch operation");
    return;
  }
  assert.equal(forms,1); assert.equal(legacy,false); assert.equal(oldPager,false);
  passed.push("one execution form, retired legacy entry, no manual history pager");
  await click("对话与执行");
  if(!await js(el(".conversation-run-advanced")+".open"))await tap(".conversation-run-advanced > summary");
  const choose=async(sel,value)=>js(`(()=>{const e=document.querySelector(${JSON.stringify(sel)});e.value=${JSON.stringify(value)};e.dispatchEvent(new Event("change",{bubbles:true}));})()`);
  const scope="select[aria-label=应用范围]",budget="select[aria-label=任务推进范围]";
  await choose(budget,"short");await choose(scope,"defaults");await wait(el(budget)+".value!=='short'");
  await choose(budget,"extended");await choose(scope,"conversation");await wait(el(budget)+".value==='short'");
  await choose(scope,"defaults");await wait(el(budget)+".value==='extended'");
  await click("保存运行偏好");await wait("!document.querySelector('.execution-control [role=status]')");
  await choose(scope,"conversation");await click("保存运行偏好");await wait("!document.querySelector('.execution-control [role=status]')");
  const exec=await js("window.workbench.request({path:"+JSON.stringify(base+"/"+parent.id+"/execution")+"}).then(r=>r.body.next)");
  assert.equal(exec.maxTurns,10);assert.equal(exec.modelCalls,16);
  passed.push("per-scope drafts and separate saves preserve defaults and chat values");
  await click("返回");
  await wait("!!document.querySelector('.agent-messages')?.offsetHeight && !document.querySelector('.settings-page button')?.getClientRects().length");
  await new Promise(resolve=>setTimeout(resolve,300));
  const snapshot=(prepare="")=>js(`(()=>{
    const feed=document.querySelector(".agent-messages");
    ${prepare}
    const nodes=Array.from(feed.querySelectorAll('article[data-role=user]'));
    const top=feed.getBoundingClientRect().top;
    const anchors=nodes.filter(n=>n.getBoundingClientRect().bottom>=top+5).slice(0,2);
    return {first:nodes[0]?.innerText.match(/AST-(\\d+)/)?.[1],last:nodes.at(-1)?.innerText.match(/AST-(\\d+)/)?.[1],
      ids:nodes.map(n=>n.dataset.conversationItemId),top:feed.scrollTop,
      anchor:anchors.map(n=>({id:n.dataset.conversationItemId,y:n.getBoundingClientRect().top-top}))};
  })()`);
  const edges=[];
  async function edge(older) {
    const margin = edges.length % 2 ? 28 : 0;
    // Capture the original row before the page can arrive, even if it takes less than 60 ms.
    const at=await snapshot(`feed.dispatchEvent(new WheelEvent("wheel",{deltaY:${older?-6:6},bubbles:true}));
      feed.scrollTop=${older?margin:"feed.scrollHeight-feed.clientHeight-"+margin};`);
    const old=older?at.first:at.last;
    await js(`document.querySelector(".agent-messages").dispatchEvent(new WheelEvent("wheel",{deltaY:${older?-8:8},bubbles:true}))`);
    let next=at;
    for(let i=0;i<45&&(older?next.first:next.last)===old;i++){await new Promise(r=>setTimeout(r,70));next=await snapshot();}
    assert.notEqual(older?next.first:next.last,old,JSON.stringify({older,old,first:next.first,last:next.last,at:at.top,top:next.top}));
    const diff=await js(`(()=>{const a=${JSON.stringify(at.anchor)}[0];const f=document.querySelector(".agent-messages");
      const n=a&&f.querySelector('[data-conversation-item-id="'+CSS.escape(a.id)+'"]');return n?Math.abs(n.getBoundingClientRect().top-f.getBoundingClientRect().top-a.y):null;})()`);
    assert.ok(diff!==null&&diff<=3,"reading anchor drift "+diff+" at "+old);
    assert.equal(new Set(next.ids).size,next.ids.length);assert.ok(next.ids.length<=360);
    assert.equal(Number(next.last)-Number(next.first)+1,next.ids.length,"missing history in viewport");
    edges.push({direction:older?"up":"down",first:next.first,last:next.last,rows:next.ids.length,drift:diff});
    return next;
  }
  let snap=await snapshot();
  for(let i=0;i<25&&snap.first!=="0000";i++)snap=await edge(true);
  assert.equal(snap.first,"0000");
  for(let i=0;i<25&&snap.last!=="1799";i++)snap=await edge(false);
  assert.equal(snap.last,"1799");
  fs.writeFileSync(path.join(out,"scroll.json"),JSON.stringify(edges,null,2));
  passed.push("1800 public messages scroll to the oldest and back with bounded DOM, stable anchors and unique rows");
  await tap('[data-conversation-id="'+parent.id+'"] summary');
  await click("从此会话分支");
  await wait("!!document.querySelector('.fork-origin')");
  const selected=await js("document.querySelector('[data-conversation-id] > [aria-current=page]').parentElement.dataset.conversationId");
  assert.notEqual(selected,parent.id);
  await tap(".fork-origin > summary");
  await wait(el(".fork-origin")+".innerText.includes('AST-1799')");
  fs.appendFileSync(file,JSON.stringify({...rows[0],seq:1801,text:"LATER-PARENT-CHANGE"})+"\n");
  const inherited=await js("window.workbench.request({path:"+JSON.stringify(base+"/"+selected+"/fork")+"}).then(r=>r.body)");
  assert.equal(inherited.boundary,1800);assert.ok(!JSON.stringify(inherited.turns).includes("LATER-PARENT-CHANGE"));
  await tap('[data-conversation-id="'+parent.id+'"] > button');await wait(el(feed)+".innerText.includes('LATER-PARENT-CHANGE')",12000);
  assert.equal(await js("!!document.querySelector('.fork-origin')"),false);
  passed.push("sidebar fork selects an independent chat, preserves its boundary, and switches to the live parent");
  const meta=(await js("window.workbench.request({path:"+JSON.stringify(base+"/"+parent.id+"/events?tail=1&limit=1")+"}).then(r=>r.body)"));
  const firstOffset=await js("Number(document.querySelector('.agent-messages [data-history-offset]').dataset.historyOffset)");
  const params=new URLSearchParams({generation:meta.generation,limit:"120",tail:"1",before_offset:String(firstOffset)});
  let seen;
  const arrived=new Promise(r=>{seen=r;});
  const release=holdScope(base+"/"+parent.id+"/events?"+params,seen);
  try {
    await js(`(()=>{const f=document.querySelector(".agent-messages");f.dispatchEvent(new WheelEvent("wheel",{deltaY:-9,bubbles:true}));f.scrollTop=25;})()`);
    await Promise.race([arrived,new Promise((_,reject)=>setTimeout(()=>reject(Error("old-history request did not arrive")),8000))]);
    await tap('[data-conversation-id="'+selected+'"] > button');
    await wait(el(".fork-origin")+"?.getClientRects().length");
  }finally{release();}
  await new Promise(r=>setTimeout(r,320));
  assert.equal(await js("document.querySelectorAll('.agent-messages article[data-role=user]').length"),0);
  assert.ok(!await js(el(feed)+".innerText.includes('LATER-PARENT-CHANGE')"));
  passed.push("late historical page cannot spill into another chat");

  const running=await post(base,{title:"编译器链接阶段",projectId:project.id});
  const observer=await post(base,{title:"观测链接进度",projectId:project.id});
  let releaseRun,seenStatus;
  const finishResponse=(res,text)=>res.end("data: "+JSON.stringify({choices:[{delta:{content:text},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
  setFixture((body,res,tool)=>{
    const own=body.messages.flatMap(m=>typeof m.content==="string"&&m.role==="user"?[m.content]:[]).join("");
    if(own.includes("KEEP-LINKER-ACTIVE")){
      res.writeHead(200,{"Content-Type":"text/event-stream"});
      releaseRun=()=>finishResponse(res,"链接结束");return true;
    }
    if(!own.includes("OBSERVE-LINKER-STATUS"))return false;
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    if(!body.tools?.some(t=>t.function?.name==="list_project_conversations"))tool(res,"use_tool_group",{group:"history"},"project-status-tools");
    else if(!seenStatus){
      const value=body.messages.filter(m=>m.role==="tool").map(m=>String(m.content)).find(text=>text.includes(running.id));
      if(value){seenStatus=value;finishResponse(res,"状态已读");}
      else tool(res,"list_project_conversations",{query:"编译器链接阶段"},"current-project-status");
    }else finishResponse(res,"状态已读");
    return true;
  });
  await post(base+"/"+running.id+"/send",{crew:"l0",text:"KEEP-LINKER-ACTIVE"});
  for(let i=0;i<75&&!releaseRun;i++)await new Promise(r=>setTimeout(r,100));
  assert.ok(releaseRun);
  try{
    await post(base+"/"+observer.id+"/send",{crew:"l0",text:"OBSERVE-LINKER-STATUS"});
    for(let i=0;i<110&&!seenStatus;i++)await new Promise(r=>setTimeout(r,120));
    const observed=JSON.parse(seenStatus||"{}").conversations?.find(t=>t.id===running.id);
    assert.equal(observed?.active,true);assert.equal(observed.state,"running");
    assert.ok(!seenStatus.includes("KEEP-LINKER-ACTIVE"));
    passed.push("a running peer is discoverable by title and status without automatically returning its input");
  }finally{releaseRun();}
  assert.equal(win.isVisible(),false);
};
