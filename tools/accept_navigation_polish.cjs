const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {nativeImage} = require("electron");

module.exports = async ({win,js,wait,click,input,request,out,passed,setFixture}) => {
  const base = "/api/v2/conversations/threads";
  const get = route => js(`window.workbench.request({path:${JSON.stringify(route)}})`);
  const check = response => {assert.equal(response.status,200,JSON.stringify(response.body));return response.body;};
  const post = async (route,body) => check(await request(route,body));
  const project = await post("/api/v2/projects",{name:"导航与设置验收"});
  const main = await post(base,{title:"运费规则 · 长对话与子 Agent",projectId:project.id});
  const peer = await post(base,{title:"订单金额 · 留档交错",projectId:project.id});
  const root = `${base}/${main.id}`;
  const titles = ["导航验收一：核对旧运费规则", "导航验收二：更新基础运费", "导航验收三：核对订单金额", "导航验收四：并行复核发布准备"];
  const results = ["已核对旧运费规则。", "已更新基础运费，偏远附加费沿用原规则。", "金额舍入回归已通过。", "两项并行复核已完成，发布准备待人工核对。"];
  function reply(res,content,tools=[]){
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end("data: "+JSON.stringify({choices:[{delta:{content,tool_calls:tools.map((args,index)=>({index,id:`nav-${index}`,type:"function",function:{name:"create_subtask",arguments:JSON.stringify(args)}}))},finish_reason:tools.length?"tool_calls":"stop"}]})+"\n\ndata: [DONE]\n\n");
  }
  let delegated = false;
  setFixture((body,res)=>{
    const messages=body.messages.filter(m=>m.role==="user"&&typeof m.content==="string");
    if(messages[0]?.content.startsWith("导航子任务 ")){reply(res,"已核对本项范围，结论已提交给父 Agent。");return true;}
    const turn=[...messages].reverse().map(m=>titles.findIndex(t=>m.content.includes(t))).find(i=>i>=0);
    if(turn===undefined)return false;
    if(turn===3&&!delegated){
      delegated=true;
      reply(res,"",["地区规则","验收口径"].map((name,index)=>({goal:`导航子任务 ${name}`,kind:"report",resource_ids:[],model_calls:3,request_key:`nav-${index}`})));
    } else reply(res,results[turn]);
    return true;
  });
  const select=async id=>{
    const button=`document.querySelector('[data-conversation-id="${id}"] > button')`;
    if(!await js("document.querySelector('.conversation-sidebar-toggle').getAttribute('aria-expanded')==='true'"))await click("展开会话侧栏");
    await wait(`!!${button}`);await js(`${button}.click()`);
    await wait(`${button}.getAttribute('aria-current')==='page'`);
  };
  const send=async (index,id=main.id)=>{
    await post(`${base}/${id}/send`,{crew:"l0",text:titles[index]});
    await wait(`document.querySelector('#feed').textContent.includes(${JSON.stringify(results[index])})`,45000);
    await wait(`(async()=>!(await window.workbench.request({path:${JSON.stringify(base)}})).body.threads.find(t=>t.id===${JSON.stringify(id)}).runtime.active)()`);
  };
  const shot=async name=>{
    win.webContents.invalidate();
    await win.webContents.capturePage();
    await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
    fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());
  };
  const noDot="!document.querySelector('.side-unread')";
  try {
    await select(main.id);
    await wait(`(()=>{const x=JSON.parse(localStorage.getItem('workbench-v2-side-read-content-v1')||'{}')[${JSON.stringify(main.id)}];return !!(x?.agents&&x?.sources)})()`);
    assert.equal(await js(noDot),true);
    await send(0);await send(1);
    await select(peer.id);await send(2,peer.id);
    await select(main.id);await send(3);
    await wait("!!document.querySelector('.side-unread')");
    const tasks=check(await get(root+"/subtasks/overview")).tasks;
    assert.equal(tasks.length,2);
    assert.equal(new Set(tasks.map(t=>t.nickname)).size,2);
    assert.ok(tasks.every(t=>/^[A-Z][a-z]{5}$/.test(t.nickname)&&t.state==="completed"&&t.summary));
    await post(root+"/attachments",{name:"验收补充.txt",data:Buffer.from("补充核对发布规则。","utf8").toString("base64")});
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(root+"/scope")}});return r.body.resources.some(x=>x.name==='验收补充.txt')})()`);
    await click("对话总览");
    await wait("document.querySelectorAll('.side-agent-icons .subagent-avatar').length===2");
    await click(`查看 ${tasks[0].nickname} 概述`);
    await wait(`document.querySelector('.side-agent-detail')?.textContent.includes(${JSON.stringify(tasks[0].nickname)})`);
    await wait("!!document.querySelector('.side-unread')");
    await shot("02-agent-avatar.png");
    await click("返回列表");
    await click("对话总览");await click("查看全部");
    await wait(noDot);
    await click("收起右侧栏");
    passed.push("real concurrent child nicknames and avatar detail, initial quiet blue dot and independent agent/source acknowledgements");

    await click("项目动态");
    await wait("document.querySelector('.project-activity-group summary')?.textContent.includes('2 条')");
    const log = check(await get(root+"/project-activity?view=progress"));
    assert.deepEqual(log.history.map(r=>r.result),[results[3],results[2],results[1],results[0]]);
    await js("document.querySelector('.project-activity-group summary').click()");
    await shot("03-project-archive.png");
    await js("document.querySelector('dialog[aria-label=项目动态] > header button').click()");
    passed.push("real project results are grouped only for consecutive runs from the same conversation");

    const journal=path.join(process.env.HARNESS_DATA,"runs",main.id,"events.jsonl");
    const last=JSON.parse(fs.readFileSync(journal,"utf8").trim().split(/\r?\n/).at(-1));
    let seq=last.seq;
    const ballast=[];
    for(let turn=1;turn<=36;turn++){
      const fields={run_id:turn.toString(16).padStart(32,"c"),at:Date.now()/1000+turn};
      ballast.push({...fields,seq:++seq,act:"user",text:`长对话验收 ${turn} · 核对发布交付`});
      for(let part=0;part<15;part++)ballast.push({...fields,seq:++seq,act:"agent_thought_chunk",role:"executor",turn:1,text:"核对记录。"});
      ballast.push({...fields,seq:++seq,act:"say",role:"executor",roleSummary:true,text:`第 ${turn} 条发布核对已完成。\n\n`+"本条保留时间、范围和已确认事项。\n\n".repeat(5)});
      ballast.push({...fields,seq:++seq,act:"end",status:"success"});
    }
    fs.appendFileSync(journal,ballast.map(row=>JSON.stringify(row)).join("\n")+"\n");
    const reload=new Promise(resolve=>win.webContents.once("did-finish-load",resolve));win.webContents.reload();await reload;
    await wait("document.querySelector('#feed')?.textContent.includes('第 36 条发布核对已完成')");
    assert.equal(await js("document.querySelector('#feed').textContent.includes('已核对旧运费规则。')"),false);
    await click("加载更早轮次");
    await wait("[...document.querySelectorAll('.history-rail-mark')].some(x=>x.getAttribute('aria-label').includes('导航验收一'))");
    await js("[...document.querySelectorAll('.history-rail-mark')].find(x=>x.getAttribute('aria-label').includes('导航验收一')).click()");
    await wait("document.querySelector('#feed').textContent.includes('已核对旧运费规则。') && !document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')");
    await click("回到最新轮次");
    await wait("document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')");
    await click("项目动态");
    await wait("!!document.querySelector('.project-activity-group summary')");
    await js("document.querySelector('.project-activity-group summary').click()");
    await js("[...document.querySelectorAll('.project-activity-entry')].find(button=>button.textContent.includes('已核对旧运费规则。')).click()");
    await wait("document.querySelector('#feed').textContent.includes('已核对旧运费规则。') && !document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')");
    await click("回到最新轮次");
    await wait("document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')");
    assert.equal(await js(noDot),true);
    passed.push("real older round outside retained feed resolves through indexed history and returns to the newest page after reload");

    await input("验收草稿 · 从设置返回后应保留这句话");
    await js("document.querySelector('#feed').scrollTop=480");
    await wait("Math.abs(document.querySelector('#feed').scrollTop-480)<1");
    const readingPosition=await js("document.querySelector('#feed').scrollTop");
    await click("设置");
    await wait("!!document.querySelector('.settings-page') && document.querySelector('[data-surface=agent]').inert");
    assert.equal(await js("document.querySelector('#feed').scrollTop"),readingPosition);
    assert.ok(await js("document.querySelector('.settings-page').getBoundingClientRect().top>=document.querySelector('.application-titlebar').getBoundingClientRect().bottom"));
    await js("document.querySelector('#tab-models').click()");
    await wait("!document.querySelector('#settings-models').hidden");
    await shot("04-settings-page.png");
    await js(`(()=>{window.savedNavConfirm=window.confirm;window.confirm=()=>false;
      document.querySelector('.model-advanced').open=true;const field=document.querySelector('input[placeholder="档案名称"]');
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(field,'未保存的验收档案');field.dispatchEvent(new Event('input',{bubbles:true}));})()`);
    await js("document.querySelector('.settings-page header button').click()");
    assert.equal(await js("!!document.querySelector('.settings-page')"),true);
    await js("window.confirm=()=>true;document.querySelector('.settings-page header button').click();window.confirm=window.savedNavConfirm;delete window.savedNavConfirm");
    await wait(`!document.querySelector('.settings-page') && document.querySelector('#feed').scrollTop===${readingPosition}`);
    assert.equal(await js("document.querySelector('#agent-composer').value"),"验收草稿 · 从设置返回后应保留这句话");
    await js("document.querySelector('#agent-composer').focus();document.querySelector('#agent-composer').setSelectionRange(0,0)");
    assert.equal(await js("document.activeElement.id"),"agent-composer");
    await click("编辑");await click("全选");
    await wait("document.querySelector('#agent-composer').selectionEnd===document.querySelector('#agent-composer').value.length");
    await js("document.querySelector('#agent-composer').setSelectionRange(0,0);document.querySelector('#agent-composer').blur()");
    await click("帮助");await click("快捷键");await wait("document.querySelector('.application-help')?.textContent.includes('Ctrl+Enter')");await click("关闭");
    const toggleLeft = () => js("document.querySelector('.conversation-sidebar-toggle').click()");
    const toggleRight = () => js("document.querySelector('.side-toggle').click()");
    const state = () => js("[document.querySelector('.conversation-sidebar-toggle').getAttribute('aria-expanded'),document.querySelector('.side-toggle').getAttribute('aria-expanded')]");
    await toggleRight();assert.deepEqual(await state(),["true","true"]);
    await toggleLeft();assert.deepEqual(await state(),["false","true"]);
    await toggleRight();assert.deepEqual(await state(),["false","false"]);
    await toggleLeft();assert.deepEqual(await state(),["true","false"]);
    win.setContentSize(920,680);
    await wait("innerWidth>=900&&innerWidth<=930");
    await toggleLeft();await toggleRight();
    await wait("document.querySelector('.history-rail-marks').getClientRects().length>0");
    const wide=await js(`(()=>{
      const rail=document.querySelector('.history-rail-marks').getBoundingClientRect();
      const role=document.querySelector('.role-rail[data-rail-role=executor]');
      const content=role.getBoundingClientRect().left+parseFloat(getComputedStyle(role).paddingLeft);
      const list=document.querySelector('.history-rail-scroll').getBoundingClientRect();
      const mark=[...document.querySelectorAll('.history-rail-mark')].find(x=>x.getAttribute('aria-current')!=='true'&&x.getBoundingClientRect().top>=list.top&&x.getBoundingClientRect().bottom<=list.bottom);
      const bounds=mark.getBoundingClientRect();
      return {gap:content-rail.right,roleLine:getComputedStyle(role,'::before').content,
        executionLabel:!!document.querySelector('.turn[data-role=executor] .mhead'),transition:getComputedStyle(mark.querySelector('i')).transitionDuration,
        mark:{x:bounds.x+bounds.width/2,y:bounds.y+bounds.height/2}};})()`);
    assert.ok(wide.gap>=8&&wide.transition.includes('0.135s'),JSON.stringify(wide));
    assert.equal(wide.roleLine,"none");
    assert.equal(wide.executionLabel,false);
    const debuggerClient=win.webContents.debugger;
    debuggerClient.attach("1.3");
    try {
      const hit=await js(`document.elementFromPoint(${wide.mark.x},${wide.mark.y})?.closest('.history-rail-mark')?.outerHTML`);
      assert.ok(hit,`History mark is covered at ${JSON.stringify(wide.mark)}`);
      await debuggerClient.sendCommand("Emulation.setFocusEmulationEnabled",{enabled:true});
      await debuggerClient.sendCommand("Input.dispatchMouseEvent",{type:"mouseMoved",...wide.mark});
      // A hidden HWND can omit hover delivery. Hit-test first, then route the
      // matching renderer event so the same UI path is still covered.
      if(!await js("!!document.querySelector('.history-rail-preview')"))
        await js(`document.elementFromPoint(${wide.mark.x},${wide.mark.y}).dispatchEvent(new PointerEvent('pointerover',{bubbles:true,pointerType:'mouse'}))`);
      await wait("!!document.querySelector('.history-rail-preview')");
      await js("Promise.all(document.querySelector('.history-rail-preview').getAnimations().map(a=>a.finished.catch(()=>{})))");
    } finally {debuggerClient.detach();}
    await shot("05-wide-history-preview.png");
    const anchor=()=>js(`(()=>{const f=document.querySelector('#feed'),top=f.getBoundingClientRect().top;
      const a=[...f.querySelectorAll('[data-conversation-item-id]')].find(e=>e.getClientRects().length&&e.getBoundingClientRect().bottom>top+8);
      return {id:a?.dataset.conversationItemId,top:a?.getBoundingClientRect().top-top};})()`);
    const beforeResize=await anchor();
    win.setContentSize(720,680);
    await wait("innerWidth<=730");
    assert.deepEqual(await state(),["false","true"]);
    await wait("!document.querySelector('.history-rail-marks').getClientRects().length&&!document.querySelector('.history-rail-preview')");
    assert.equal((await anchor()).id,beforeResize.id);
    const narrow=await js(`(()=>{
      const role=document.querySelector('.role-rail[data-rail-role=executor]');
      const reading=document.querySelector('.dialogue-reading').getBoundingClientRect();
      const right=document.querySelector('.conversation-side-tabs').getBoundingClientRect();
      const feed=document.querySelector('#feed'),bounds=feed.getBoundingClientRect();
      const content=role.getBoundingClientRect().left+parseFloat(getComputedStyle(role).paddingLeft);
      const status=document.querySelector('.composer-toolbar #state');
      return {width:innerWidth,railHidden:!document.querySelector('.history-rail-marks').getClientRects().length,contentInset:content-bounds.left,sideBySide:right.left>=reading.right-1&&right.width>0,statusOnOneLine:!status||getComputedStyle(status).whiteSpace==='nowrap',overflow:document.documentElement.scrollWidth>innerWidth};})()`);
    assert.ok(narrow.railHidden&&narrow.contentInset>=16&&narrow.sideBySide&&narrow.statusOnOneLine&&!narrow.overflow,JSON.stringify(narrow));
    await shot("01-narrow-history-and-sidebars.png");
    const openHistory=async()=>{await click("视图");await click("对话历史");await wait("!!document.querySelector('dialog[open][aria-label=对话历史]')");};
    await toggleLeft();
    await openHistory();
    debuggerClient.attach("1.3");
    try {
      for(const type of ["keyDown","keyUp"]){
        await debuggerClient.sendCommand("Input.dispatchKeyEvent",{type,key:"Escape",code:"Escape",windowsVirtualKeyCode:27});
      }
    } finally {debuggerClient.detach();}
    await wait("!document.querySelector('dialog[open]')");
    assert.deepEqual(await state(),["true","true"]);
    await toggleLeft();
    await openHistory();
    await shot("06-narrow-history-menu.png");
    await js("[...document.querySelectorAll('dialog[open] .history-menu-list button')].find(b=>b.textContent.includes('导航验收一')).click()");
    await wait("document.querySelector('#feed').textContent.includes('已核对旧运费规则。')&&!document.querySelector('dialog[open]')");
    await openHistory();
    await click("本轮角色进度");await wait("!!document.querySelector('dialog[open][aria-label=本轮角色进度]')");
    await js("document.querySelector('dialog[open][aria-label=本轮角色进度] > header button').click()");
    await openHistory();
    await js("[...document.querySelectorAll('dialog[open] .history-menu-list button')].find(b=>b.textContent.includes('长对话验收 34 ·')).click()");
    await wait("document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')&&!document.querySelector('dialog[open]')");
    await openHistory();await click("回到最新轮次");
    await wait("document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')");
    await click("外观");
    await js("(()=>{const s=document.querySelector('[aria-label=主题]');s.value='light';s.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await wait("document.documentElement.dataset.theme==='light'");await click("关闭");
    await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
    let thumbDragged=false;
    debuggerClient.attach("1.3");
    try {
      await debuggerClient.sendCommand("Emulation.setFocusEmulationEnabled",{enabled:true});
      await js("document.querySelector('#feed').scrollTop=0");
      await wait("document.querySelector('#feed').scrollTop<1");
      const bar=await js(`(()=>{const feed=document.querySelector('#feed'),r=feed.getBoundingClientRect();
        return {x:r.right-(feed.offsetWidth-feed.clientWidth)/2,top:r.top,width:feed.offsetWidth-feed.clientWidth,
          viewport:innerWidth,color:getComputedStyle(feed).scrollbarColor};})()`);
      assert.ok(bar.width>=8&&bar.color!=="auto",JSON.stringify(bar));
      win.webContents.invalidate();
      await win.webContents.capturePage();
      await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
      const screenshot=nativeImage.createFromBuffer((await win.webContents.capturePage()).toPNG());
      const {width}=screenshot.getSize(), pixels=screenshot.toBitmap(), scale=width/bar.viewport;
      const [red,green,blue]=bar.color.match(/\d+/g).map(Number);
      const x=Math.floor(bar.x*scale), thumbRows=[];
      for(let y=Math.ceil(bar.top*scale);y<Math.ceil((bar.top+70)*scale);y++){
        const i=4*(y*width+x);
        if(Math.abs(pixels[i]-blue)<=4&&Math.abs(pixels[i+1]-green)<=4&&Math.abs(pixels[i+2]-red)<=4)thumbRows.push(y);
      }
      if(thumbRows.length<3)fs.writeFileSync(path.join(out,"scrollbar-sampling.png"),screenshot.toPNG());
      assert.ok(thumbRows.length>=3,JSON.stringify({bar,scale,thumbRows}));
      const thumbY=thumbRows[Math.floor(thumbRows.length/2)]/scale;
      await debuggerClient.sendCommand("Input.dispatchMouseEvent",{type:"mouseMoved",x:bar.x,y:thumbY});
      const mouse=(type,y)=>debuggerClient.sendCommand("Input.dispatchMouseEvent",{type,x:bar.x,y,button:"left",buttons:type==="mouseReleased"?0:1,clickCount:1});
      const scrollTop=()=>js("document.querySelector('#feed').scrollTop");
      await mouse("mousePressed",thumbY);
      const beforeDrag=await scrollTop();
      for(const distance of [12,24,36,48,60]){
        await mouse("mouseMoved",thumbY+distance);
        await js("new Promise(resolve=>requestAnimationFrame(resolve))");
      }
      const afterDrag=await scrollTop();
      await mouse("mouseReleased",thumbY+60);
      thumbDragged=beforeDrag<1&&afterDrag>150;
      // Chromium does not always grant scrollbar pointer capture to a hidden
      // HWND. Exercise the native track even on hosts that omit thumb drag.
      if(!thumbDragged){
        await mouse("mousePressed",thumbY+112);await mouse("mouseReleased",thumbY+112);
      }
      await wait("document.querySelector('#feed').scrollTop>150");
      await click("外观");
      await js("(()=>{const s=document.querySelector('[aria-label=主题]');s.value='dark';s.dispatchEvent(new Event('change',{bubbles:true}));})()");
      await wait("document.documentElement.dataset.theme==='dark'");await click("关闭");
      assert.notEqual(await js("getComputedStyle(document.querySelector('#feed')).scrollbarColor"),bar.color);
      assert.equal(await js("getComputedStyle(document.querySelector('.conversation-side-tabs > nav button')).transitionProperty"),"background-color");
      await shot("07-dark-scrollbar.png");
      await debuggerClient.sendCommand("Emulation.setEmulatedMedia",{features:[{name:"forced-colors",value:"active"}]});
      assert.equal(await js("getComputedStyle(document.querySelector('#feed')).scrollbarColor"),"auto");
      await debuggerClient.sendCommand("Emulation.setEmulatedMedia",{features:[{name:"prefers-reduced-motion",value:"reduce"}]});
      await openHistory();
      assert.equal(await js("getComputedStyle(document.querySelector('.history-rail-mark i')).transitionDuration"),"0s");
      await js("[...document.querySelectorAll('dialog[open] .history-menu-list button')].find(b=>b.textContent.includes('导航验收二')).click()");
      await wait("document.querySelector('#feed').textContent.includes('已更新基础运费')&&!document.querySelector('[data-history-landed]')");
      await debuggerClient.sendCommand("Emulation.setEmulatedMedia",{features:[]});
    } finally {debuggerClient.detach();}
    await toggleLeft();assert.deepEqual(await state(),["true","true"]);
    await toggleLeft();assert.deepEqual(await state(),["false","true"]);
    await toggleRight();
    await wait("document.querySelector('.history-rail-marks').getClientRects().length>0");
    await click("回到最新轮次");
    await wait("document.querySelector('#feed').textContent.includes('第 36 条发布核对已完成')");
    await js(`(()=>{const marks=[...document.querySelectorAll('.history-rail-mark')];
      marks.find(b=>b.getAttribute('aria-label').includes('长对话验收 32 ·')).click();
      marks.find(b=>b.getAttribute('aria-label').includes('长对话验收 34 ·')).click();})()`);
    await wait("[...document.querySelectorAll('[data-history-landed]')].some(e=>e.textContent.includes('第 34 条发布核对已完成'))");
    await toggleLeft();
    passed.push("adaptive history rail, pointer preview, retained anchor, menu fallback and role progress, light/dark/forced-colors native scrollbar, reduced motion, rapid jumps, independent sidebars and exact settings return");
    if(thumbDragged)passed.push("native thumb moves the feed while the mouse button is held");
    const options={HARNESS_DATA:"%~dp0data",HARNESS_USER_DATA:"%~dp0profile",HARNESS_MODELS:"%~dp0models.json",HARNESS_CREDS:"%~dp0no-credentials",HARNESS_HOOKS:"%~dp0no-user-hooks.json",HARNESS_PORT:"18998",HARNESS_START_HIDDEN:"",HARNESS_COMPILED_CORE:"",HARNESS_API_KEY:"",HARNESS_MODEL:"",HARNESS_BASE_URL:"",HARNESS_PYTHON:process.env.HARNESS_PYTHON,HARNESS_GIT:process.env.HARNESS_GIT};
    fs.writeFileSync(path.join(out,"Open-Harness-Navigation-Cases.bat"),["@echo off","setlocal DisableDelayedExpansion",...Object.entries(options).map(([key,value])=>`set "${key}=${value}"`),`call "${path.resolve(__dirname,"../desktop/start.bat")}"`,""].join("\r\n"));
    fs.writeFileSync(path.join(out,"cases.json"),JSON.stringify({main:main.id,peer:peer.id,wide,narrow,thumbDragged,titles},null,2));
  } finally {setFixture(null);}
};
