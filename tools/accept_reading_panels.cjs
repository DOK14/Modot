const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),http=require("node:http");
module.exports=async({win,js,wait,click,request,out,passed,setFixture})=>{
  const base="/api/v2/conversations/threads";
  const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
  const baseline=process.env.HARNESS_TEST_READING_BASELINE==="1";
  win.webContents.setBackgroundThrottling(false);
  const project=await post("/api/v2/projects",{name:"编译器前端"});
  const directory=path.join(out,"compiler");
  fs.mkdirSync(directory);
  fs.writeFileSync(path.join(directory,"index.ts"),"export const version = 1;\n");
  const resource=await post("/api/v2/projects/"+project.id+"/resources",{kind:"code",path:directory});
  await post("/api/v2/projects/"+project.id+"/resources/"+resource.id+"/permission",{permission:"read",write:true,confirm:true});
  const thread=await post(base,{title:"检查词法分析器",projectId:project.id});
  const route=base+"/"+thread.id;
  const select='[data-conversation-id="'+thread.id+'"] > button';
  const q=s=>"document.querySelector("+JSON.stringify(s)+")";
  const tap=async s=>{await wait(q(s)+"?.getClientRects().length");await js(q(s)+".click()");};
  const shot=async name=>{
    win.webContents.invalidate();
    await new Promise(resolve=>setTimeout(resolve,180));
    const image=await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true});
    assert.ok(!image.isEmpty()&&!win.isVisible());
    fs.writeFileSync(path.join(out,name+".png"),image.toPNG());
  };
  await post(route+"/scope",{projectId:project.id,resourceIds:[resource.id]});
  await js("window.workbench.displayLanguage('zh-CN')");
  win.setMinimumSize(400,500);win.setContentSize(1440,900);
  const projectToggle='[data-project-group="'+project.id+'"] .sidebar-project-toggle';
  await wait(q(projectToggle)+"?.getClientRects().length");
  if(await js(q(projectToggle)+".getAttribute('aria-expanded')==='false'"))await tap(projectToggle);
  await tap(select);
  await wait("JSON.parse(localStorage.getItem('workbench-v2-side-read-content-v1')||'{}')["+JSON.stringify(thread.id)+"]?.agents");
  assert.equal(await js(q(".side-unread")+"===null"),true);
  const agents=await js("window.workbench.request({path:"+JSON.stringify(route+"/subtasks/overview")+"}).then(r=>r.body.tasks.length)");
  assert.equal(agents,0);
  if(!baseline){
    const restored=new Promise(resolve=>win.webContents.once("did-finish-load",resolve));
    await js(`(()=>{const key="workbench-v2-conversation-side-tabs",states=JSON.parse(localStorage.getItem(key)||"{}");
      states[${JSON.stringify(thread.id)}]={tabs:["agents"],active:"agents",collapsed:false};localStorage.setItem(key,JSON.stringify(states));})()`);
    win.webContents.reload();await restored;
    await wait(q(projectToggle)+"?.getClientRects().length");
    if(await js(q(projectToggle)+".getAttribute('aria-expanded')==='false'"))await tap(projectToggle);
    await wait(q(select)+"?.getClientRects().length");
    if(!await js(q(select)+".matches('[aria-current=page]')"))await tap(select);
    await wait("!!document.querySelector('.side-start input') && !document.querySelector('.agent-overview,.side-unread')");
    const state=await js("JSON.parse(localStorage.getItem('workbench-v2-conversation-side-tabs'))["+JSON.stringify(thread.id)+"]");
    assert.deepEqual(state.tabs,["start"]);
    await tap(".side-toggle");
    passed.push("after renderer restart a saved Pilot .18 agent tab with zero real tasks restores to navigation without a badge");
  }
  await click("展开右侧栏");
  assert.equal(await js("!!document.querySelector('.side-tab-body:not([hidden]) .agent-overview')"),baseline,"empty sidebar implicitly opens an agent tab");
  if(!baseline){
    await wait(q(".side-start input")+"===document.activeElement");
    assert.ok(!await js(q(".side-start")+".innerText.includes('子 Agent')"));
    await shot("navigation");
    const server=http.createServer((req,res)=>{
      if(req.url==="/go"){res.writeHead(302,{Location:"/build"});res.end();return;}
      res.writeHead(200,{"Content-Type":"text/html; charset=utf-8"});
      res.end("<title>Build preview</title><main>Compiler preview</main>");
    });
    await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
    try{
      const address="127.0.0.1:"+server.address().port+"/go";
      const enter=async text=>js(`(()=>{const input=document.querySelector(".side-start input");Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(input,${JSON.stringify(text)});input.dispatchEvent(new Event("input",{bubbles:true}));input.form.requestSubmit();})()`);
      for(const invalid of ["file:///example.txt","/tmp/build","http://user:password@localhost/"]){
        await enter(invalid);
        await wait(q(".side-start [role=alert]")+"?.getClientRects().length");
      }
      await enter(address);
      await wait(q(".browser-pane h2")+"?.textContent==='Build preview'");
      const view=win.contentView.children.find(view=>view.webContents?.getURL().endsWith("/build"));
      assert.ok(view);assert.equal(await view.webContents.executeJavaScript("document.querySelector('main').textContent"),"Compiler preview");
      assert.equal(await view.webContents.executeJavaScript("typeof require + '/' + typeof window.workbench"),"undefined/undefined");
      await tap('.conversation-side-tabs nav > div[data-current=true] > button:last-child');
      await wait("!!document.querySelector('.side-start input')");
      passed.push("typed loopback HTTP host:port, followed redirect in isolated native view, closing last tab restored shortcuts; file URL rejected");
    } finally {server.close();}
    await click("来源");
    await wait(q(".side-tab-body:not([hidden]) [aria-label=来源汇总]")+"?.getClientRects().length");
    await tap('.conversation-side-tabs nav > div[data-current=true] > button:last-child');
    await wait("!!document.querySelector('.side-start input')");
    passed.push("no false dot or agent shortcut without a delegation; an internal shortcut opens and returns");
  }
  await tap(".side-toggle");
  const fixtureText=Array.from({length:96},(_,index)=>"export const token"+index+" = "+index+";").join("\n")+"\n";
  const thoughts=[
    "先看词法分析器的入口，确认它怎样读取字符，又在哪里生成词法单元。",
    "对照字符串和注释的处理顺序。字符串里的双斜线应该保留，行末的注释应该跳过。",
    "再看换行与文件末尾的边界。输入结束时，最后一个标识符也应该进入结果。",
    "把这几种输入放在一起，逐项核对返回的类型、位置和原文。"
  ].join("\n\n");
  const writeDelta=(res,delta)=>res.write("data: "+JSON.stringify({choices:[{delta,finish_reason:null}]})+"\n\n");
  const end=(res,text)=>res.end("data: "+JSON.stringify({choices:[{delta:{content:text},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
  const updates=["先核对项目里的代码。","写入测试所需的词法表。"];
  async function checkProgress() {
    await wait(`Array.from(document.querySelectorAll(".conversation-timeline [data-tool-prelude]:not([data-generated-tool-prelude]) .body"),
      body=>body.textContent.trim()).join("|")===${JSON.stringify(updates.join("|"))}`);
    const state=await js(`Array.from(document.querySelectorAll(".conversation-timeline [data-tool-prelude]:not([data-generated-tool-prelude])"),row=>({
      text:row.querySelector(".body").textContent.trim(),
      visible:row.checkVisibility(),
      outside:!row.closest(".tool-step-batch,.conversation-process")
    }))`);
    assert.deepEqual(state,updates.map(text=>({text,visible:true,outside:true})),
      "authored progress must be readable once in timeline order while details are folded");
  }
  let step=0,next,finish;
  setFixture((body,res,tool)=>{
    if(!body.messages.some(m=>typeof m.content==="string"&&m.content.includes("生成词法分析器样例")))return false;
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    if(step++===0){
      writeDelta(res,{reasoning_content:thoughts});
      next=()=>{writeDelta(res,{content:updates[0]});tool(res,"inspect_code",{resource_id:resource.id},"inspect-workspace");};
    } else if(step===2){
      writeDelta(res,{content:updates[1]});
      tool(res,"write_project_file",{resource_id:resource.id,relative_path:"tokens.ts",text:fixtureText,create:true},"write-tokens");
    } else if(step===3){
      tool(res,"inspect_code",{resource_id:resource.id},"silent-inspection");
    } else {finish=()=>end(res,"词法表已生成，可在变更中逐行核对。");}
    return true;
  });
  await post(route+"/send",{crew:"l0",text:"生成词法分析器样例"});
  try{
    const thought='.conversation-timeline article.activity > details';
    await wait("!!"+q(thought));
    assert.equal(await js(q(thought)+".open"),baseline);
    if(!baseline){
      await wait(q(thought+" > summary .conversation-step-label")+"?.hasAttribute('data-running')");
      assert.equal(await js(q(thought+" > summary")+".innerText.includes('执行者')"),false);
      assert.equal(await js("getComputedStyle("+q(thought+" .conversation-step-label")+").animationName"),"conversation-step-sweep");
      passed.push("the current reasoning title sweeps blue without an executor label");
    }
    if(!baseline){
      await tap(thought+" > summary");
      await wait(q(thought+" .thought-block")+"?.clientHeight>10");
      await wait(q(thought)+".open && !"+q(thought)+".hasAttribute('data-folding') && "+q(thought)+".getBoundingClientRect().height>50");
      // Hidden HWNDs may paint only one frame per second. Sample Chromium's real transitions
      // on their own timeline without relying on the desktop compositor's sampling frequency.
      const frames=await js(`(async()=>{const d=document.querySelector(${JSON.stringify(thought)}),frames=[];
        d.getBoundingClientRect();d.querySelector("summary").click();await Promise.resolve();
        const content=d.querySelector(":scope > .tool-call-body");const transitions=[...d.getAnimations(),...content.getAnimations()];
        if(transitions.length!==2)throw Error("Expected one height and one text animation, found "+transitions.length);
        for(const a of transitions)a.pause();
        const keyframes=transitions.map(a=>a.effect.getKeyframes());
        for(const time of [0,45,90,135,180]){for(const a of transitions)a.currentTime=time;
          frames.push({time,opacity:Number(getComputedStyle(content).opacity),height:d.getBoundingClientRect().height,text:!!d.querySelector(".thought-block"),...(time===0?{keyframes}:{})});}
        for(const a of transitions)a.finish();return frames;})()`);
      fs.writeFileSync(path.join(out,"fold-frames.json"),JSON.stringify(frames,null,2));
      assert.ok(frames.some(f=>f.opacity>0&&f.opacity<1&&f.text&&f.height>frames.at(-1).height+1),JSON.stringify(frames));
      assert.ok(frames.every((f,i)=>!i||f.height<=frames[i-1].height&&f.opacity<=frames[i-1].opacity));
      await wait("!"+q(thought)+".open && !"+q(thought)+".hasAttribute('data-folding')");
      await tap(thought+" > summary");
      await wait(q(thought)+".getBoundingClientRect().height>50 && !"+q(thought)+".hasAttribute('data-folding')");
      const midway=await js(`(async()=>{const d=document.querySelector(${JSON.stringify(thought)});d.querySelector('summary').click();await Promise.resolve();
        const animations=[...d.getAnimations(),...d.querySelector('.tool-call-body').getAnimations()];
        if(animations.length!==2)throw Error("Missing exit animations on reversal: "+JSON.stringify({count:animations.length,expanded:d.dataset.expanded,native:d.open,folding:d.hasAttribute('data-folding'),connected:d.isConnected,height:d.offsetHeight,reduce:matchMedia('(prefers-reduced-motion:reduce)').matches}));
        for(const a of animations){a.pause();a.currentTime=60;}return d.getBoundingClientRect().height;})()`);
      const reopened=await js(`(async()=>{const d=document.querySelector(${JSON.stringify(thought)});d.querySelector('summary').click();await Promise.resolve();
        return d.getAnimations()[0]?.effect.getKeyframes().map(k=>parseFloat(k.height));})()`);
      assert.ok(reopened&&Math.abs(midway-reopened[0])<1&&reopened[1]>midway,"a fast reversal starts at the visible intermediate height: "+JSON.stringify({midway,reopened}));
      await wait(q(thought)+".open && !"+q(thought)+".hasAttribute('data-folding')");
      if(process.env.HARNESS_TEST_FOLD_PREVIEW==="1"){
        // Seek the actual disclosure and capture its painted pixels in the hidden window.
        const clip=await js(`(()=>{const d=document.querySelector(${JSON.stringify(thought)});
          d.scrollIntoView({block:'center',behavior:'instant'});const b=d.getBoundingClientRect();
          return {x:Math.max(0,Math.floor(b.x)-4),y:Math.max(0,Math.floor(b.y)-4),width:Math.min(760,Math.floor(b.width)+8),height:Math.min(360,Math.ceil(b.height)+32)};})()`);
        await js(`(async()=>{const d=document.querySelector(${JSON.stringify(thought)});d.querySelector('summary').click();
          await Promise.resolve();for(const a of d.getAnimations({subtree:true})){a.pause();a.currentTime=0;}})()`);
        for(let ms=0;ms<=180;ms+=20){
          await js(`(()=>{const d=document.querySelector(${JSON.stringify(thought)});for(const a of d.getAnimations({subtree:true}))a.currentTime=${ms};return d.getBoundingClientRect().height;})()`);
          win.webContents.invalidate();
          await win.webContents.capturePage(clip,{stayHidden:true,stayAwake:true});
          await new Promise(r=>setTimeout(r,65));
          const image=await win.webContents.capturePage(clip,{stayHidden:true,stayAwake:true});
          fs.writeFileSync(path.join(out,`fold-${ms}.png`),image.toPNG());
        }
        await js(q(thought)+".getAnimations({subtree:true}).forEach(a=>a.finish())");
        await wait("!"+q(thought)+".open");
        await tap(thought+" > summary");
      }
      await wait(q(thought)+".open && !"+q(thought)+".hasAttribute('data-folding')");
      win.webContents.debugger.attach();
      try{
        await win.webContents.debugger.sendCommand("Emulation.setEmulatedMedia",{features:[{name:"prefers-reduced-motion",value:"reduce"}]});
        await wait("matchMedia('(prefers-reduced-motion:reduce)').matches");
        const instant=await js(`(async()=>{const d=document.querySelector(${JSON.stringify(thought)});d.querySelector('summary').click();await Promise.resolve();return !d.open&&!d.hasAttribute('data-folding');})()`);
        assert.ok(instant,"reduced motion closes synchronously without a transition");
        await tap(thought+" > summary");
        await wait(q(thought)+".open && !"+q(thought)+".hasAttribute('data-folding')");
      }finally{await win.webContents.debugger.sendCommand("Emulation.setEmulatedMedia",{features:[]});win.webContents.debugger.detach();}
      passed.push("thought starts folded, fades and shrinks together with its text still painted, reopens, and respects reduced motion");
    }
    assert.ok(next);next();
    await wait(q(".conversation-timeline [data-tool-prelude]")+"!==null");
    for(let n=0;!finish&&n<100;n++)await new Promise(r=>setTimeout(r,80));
    assert.ok(finish,"fixture reached the final response");
    assert.equal(fs.readFileSync(path.join(directory,"tokens.ts"),"utf8"),fixtureText);
    assert.equal(await js(q(thought+" .conversation-step-label")+".hasAttribute('data-running')"),false);
    passed.push("completed thought clears its active highlight");
    if(!baseline){
      assert.equal(await js(q(thought)+".open"),true);
      await wait("document.querySelectorAll('.conversation-timeline [data-tool-prelude]:not([data-generated-tool-prelude])').length===2");
      await checkProgress();
      await wait("document.querySelectorAll('.tool-step-batch:not([open]):not([data-folding])').length>=2");
      await wait("!!document.querySelector('.tool-step-batch:not([open]) [data-generated-tool-prelude]')");
      assert.equal(await js(q('[data-generated-tool-prelude]')+".checkVisibility()"),false);
      await tap(thought+" > summary");
      await shot("steps");
      passed.push("the active turn keeps authored progress outside collapsed tools and preserves manual thought expansion");
    }
    finish();
    await wait("document.querySelector('#feed')?.innerText.includes('词法表已生成')");
    if(!baseline){
      await wait("!!document.querySelector('.conversation-process:not([open]):not([data-folding])')");
      await checkProgress();
      assert.equal(await js("!!document.querySelector('.conversation-process[open],.tool-step-batch[open]')"),false);
      await shot("progress-completed");
      passed.push("finished turns preserve visible progress and fold the intervening tool details");
      await wait(q(".side-toggle .side-unread")+"?.getAttribute('aria-label').includes('变更')");
      await click("新标签页");
      await wait(q(".side-start .shortcut-unread")+"?.closest('button')?.textContent==='变更'");
      assert.ok(!await js(q(".side-start")+".innerText.includes('子 Agent')"));
      await tap(".side-start .shortcut-unread");
    } else await click("查看代码改动");
    const file='.code-review-drawer .review-file[title="tokens.ts"]';
    await tap(file);
    const scroller='.code-review-drawer .source-code-scroll';
    await wait(q(scroller+" tr[data-new-line]")+"?.getClientRects().length");
    function geometry(){return js(`(()=>{const r=document.querySelector(${JSON.stringify(scroller)}),b=r.getBoundingClientRect(),p=document.querySelector('.code-review-drawer').getBoundingClientRect();
      return {viewport:[innerWidth,innerHeight],paneWidth:p.width,firstCodeTop:b.top-p.top,fullRows:Array.from(r.querySelectorAll('tr[data-new-line]')).filter(tr=>{const t=tr.getBoundingClientRect();return t.top>=Math.max(0,b.top,p.top)&&t.bottom<=Math.min(b.bottom,p.bottom,innerHeight)}).length};})()`);}
    const metrics={wide:await geometry()};
    await shot("review-wide");
    if(!baseline){
      await click("审查信息");
      await wait("document.querySelector('.review-flyout:popover-open')?.innerText.includes('tokens.ts')");
      win.webContents.sendInputEvent({type:"keyDown",keyCode:"Escape"});win.webContents.sendInputEvent({type:"keyUp",keyCode:"Escape"});
      await wait("!document.querySelector('.review-flyout:popover-open') && !!document.querySelector('.side-tab-body:not([hidden]) .code-review-drawer')");
      await click("阅读选项");
      const layout='.review-flyout:popover-open [aria-label=差异布局]';
      await wait(q(layout)+"?.offsetWidth>0");
      await js(q(layout)+".value='split';"+q(layout)+".dispatchEvent(new Event('change',{bubbles:true}))");
      await wait(q(scroller+" .split")+"!==null");
      await js(q(layout)+".value='unified';"+q(layout)+".dispatchEvent(new Event('change',{bubbles:true}))");
      await js("document.querySelector('.review-flyout:popover-open').hidePopover()");
      await click("返回文件列表");await tap(file);
      await wait(q(scroller+" tr[data-new-line]")+"?.getClientRects().length");
      passed.push("top-bar version and attribution, Escape, floating reading options, split and unified diff, and return to file list");
    }
    win.setContentSize(620,760);
    await wait("innerWidth<800");
    await js("new Promise(r=>setTimeout(r,250))");
    metrics.narrow=await geometry();await shot("review-narrow");
    fs.writeFileSync(path.join(out,"review-metrics.json"),JSON.stringify(metrics,null,2));
    assert.ok(metrics.wide.fullRows>0&&metrics.narrow.fullRows>0);
    if(!baseline){
      assert.ok(metrics.wide.fullRows>19&&metrics.narrow.fullRows>6,"the code must occupy more of both viewports than in Pilot .18");
      assert.ok(metrics.wide.firstCodeTop<128&&metrics.narrow.firstCodeTop<128,"review controls must not push code below the first few lines");
    }
    assert.ok(!win.isVisible());
    passed.push("wide and narrow code viewport captured in hidden Electron; stable final reply and original file content");
    if(!baseline){
      win.setContentSize(1440,900);
      await tap(".side-toggle");
      await wait("!document.querySelector('.side-toggle .side-unread')");
      let parentCalls=0;
      setFixture((body,res,tool)=>{
        const first=body.messages.find(message=>message.role==="user")?.content;
        if(typeof first==="string"&&first.includes("PANEL_CHILD_REPORT")){
          res.writeHead(200,{"Content-Type":"text/event-stream"});end(res,"子任务已完成词法规则复核。");
        }else if(parentCalls++===0)tool(res,"use_tool_group",{group:"subtasks"},"panel-subtasks");
        else if(parentCalls===2)tool(res,"create_subtask",{request_key:"panel-child",goal:"PANEL_CHILD_REPORT 检查词法规则",resource_ids:[],kind:"report",model_calls:2},"panel-delegate");
        else{res.writeHead(200,{"Content-Type":"text/event-stream"});end(res,"已登记委派结果。");}
        return true;
      });
      await post(route+"/send",{crew:"l0",text:"请安排一次独立的词法规则复核。"});
      await wait("window.workbench.request({path:"+JSON.stringify(route+"/subtasks/overview")+"}).then(r=>r.body.tasks.length===1&&r.body.tasks[0].state==='completed')",60000);
      await wait(q(".side-toggle .side-unread")+"?.getAttribute('aria-label').includes('子 Agent')");
      await click("新标签页");
      await wait("Array.from(document.querySelectorAll('.side-start button')).some(b=>b.textContent==='子 Agent'&&b.querySelector('.shortcut-unread'))");
      await click("子 Agent");
      await wait(q(".side-tab-body:not([hidden]) .side-agent-row")+"?.innerText.includes('已完成')");
      await tap(".side-tab-body:not([hidden]) .side-agent-row");
      await wait(q(".side-agent-detail")+"?.innerText.includes('词法规则')");
      await wait("!document.querySelector('.side-toggle .side-unread')?.getAttribute('aria-label').includes('子 Agent')");
      passed.push("a real file change lights only Changes; one completed native delegation lights Agents, shows its actual task and clears after viewing");
    }
  } finally {setFixture(null);}
};
