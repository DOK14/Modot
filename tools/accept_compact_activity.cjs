const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {createHash,randomUUID} = require("node:crypto");
const {webContents} = require("electron");

module.exports = async ({win,js,wait,click,request,passed,out,first}) => {
  const events = path.join(process.env.HARNESS_DATA,"runs",first.id,"events.jsonl");
  let seq = Math.max(...fs.readFileSync(events,"utf8").trim().split(/\r?\n/).map(line=>JSON.parse(line).seq||0));
  const run = randomUUID().replaceAll("-","");
  const record = (role,tool,state,args={},error) => ({
    seq:++seq,act:"action",action_id:randomUUID().replaceAll("-",""),run_id:run,
    role,tool,state,args,error,
  });
  const catalog = record("planner","list_plugin_catalog","completed");
  const install = record("executor","install_catalog_plugin","completed",{catalog_id:"github"});
  const enable = record("executor","enable_plugin_components","completed");
  const inspect = record("executor","inspect_plugin_tools","failed",{},"FIXTURE_MCP_UNAVAILABLE");
  const actions = Array.from({length:8},(_,index)=>({
    seq:++seq,act:"action",action_id:randomUUID().replaceAll("-",""),run_id:run,
    role:"reviewer",tool:"read_action_evidence",state:"failed",args:{action_id:install.action_id,run_id:run},
    error:"FIXTURE_403_ATTEMPT_"+(index+1),t:"12:01:"+String(index).padStart(2,"0"),
  }));
  const logDir = path.join(path.dirname(events), "evidence-output");
  fs.mkdirSync(logDir, {recursive:true});
  const output = Buffer.from(JSON.stringify({text:Array.from({length:160}, (_, index) =>
    "实际日志 " + (index + 1) + " " + "日志内容 ".repeat(5)).join("\n")}));
  fs.writeFileSync(path.join(logDir, actions[2].action_id+".json"),output);
  actions[2].outputEvidence = {state:"retained",id:actions[2].action_id,
    bytes:output.length,hash:createHash("sha256").update(output).digest("hex")};
  const reviewerNote = {
    seq:++seq,act:"say",role:"reviewer",run_id:run,roleSummary:true,attempt_id:"test-reviewer",
    text:"回查历史证据遇到阻塞。\n\n"+Array.from({length:40},(_,i)=>"长对话滚动验收 "+(i+1)).join("\n\n")+"\n\n[[action:"+actions[1].action_id+"]]",
    reviewNotes:[{text:"八次回查均失败，无法核对执行者所述的安装结果。",actions:actions.map(a=>a.action_id)}],
  };
  const success = {...actions[0],seq:++seq,action_id:randomUUID().replaceAll("-",""),state:"completed",error:undefined};
  fs.appendFileSync(events,[catalog,install,enable,inspect,...actions,reviewerNote,success].map(value=>JSON.stringify(value)).join("\n")+"\n");
  const timeline = '.conversation-timeline [data-rail-role=reviewer] .tool-step-batch:first-child';
  const evidence = ".evidence-inspector .evidence-actions";
  const progress = '.progress-tool-group[data-tool-group="read_action_evidence"]';
  const selector = value => 'document.querySelector('+JSON.stringify(value)+')';
  await wait(selector(timeline)+'?.textContent.includes("8 步失败")');
  assert.equal(await js('document.querySelectorAll('+JSON.stringify(timeline)+').length'),1);
  assert.equal(await js(selector(timeline)+'.open'),false);
  const rails = '[data-rail-role]';
  await wait('Array.from(document.querySelectorAll('+JSON.stringify(rails)+')).some(e=>e.dataset.railRole==="reviewer")');
  assert.equal(await js("document.querySelector('[data-rail-role=reviewer]').contains("+selector(timeline)+")"),true);
  const measure = () => js(`(() => {
    const box = selector => document.querySelector(selector).getBoundingClientRect();
    const rail = document.querySelector('[data-rail-role=reviewer]');
    const railStyle = getComputedStyle(rail,'::before');
    const feed = document.querySelector('#feed');
    const sidebar = document.querySelector('.agent-sidebar');
    const center = rect => (rect.left + rect.right) / 2;
    return {
      feed: center(box('#feed')),
      composer: center(box('.legacy-composer')),
      content: center(box('[data-rail-role=reviewer] > article')),
      railInset: rail.getBoundingClientRect().left + parseFloat(railStyle.insetInlineStart) - feed.getBoundingClientRect().left,
      sidebarVisible: !!sidebar.getClientRects().length,
      railSidebarGap: rail.getBoundingClientRect().left + parseFloat(railStyle.insetInlineStart) - sidebar.getBoundingClientRect().right,
    };
  })()`);
  const verifyLayout = async sidebarVisible => {
    const view = await measure();
    assert.equal(view.sidebarVisible, sidebarVisible);
    assert.ok(Math.abs(view.feed - view.composer) <= 1, JSON.stringify(view));
    assert.ok(Math.abs(view.content - view.composer) <= 1, JSON.stringify(view));
    assert.ok(view.railInset >= 0 && view.railInset <= 16, JSON.stringify(view));
    if (sidebarVisible) assert.ok(view.railSidebarGap >= 0 && view.railSidebarGap <= 24, JSON.stringify(view));
    return view;
  };
  const initial = await verifyLayout(true);
  await click("收起会话侧栏");
  const collapsed = await verifyLayout(false);
  assert.ok(collapsed.feed < initial.feed);
  await click("展开会话侧栏");
  assert.deepEqual(await verifyLayout(true),initial);
  await click("查看代码改动");
  await wait("!!document.querySelector('.shell.has-code-review')");
  const docked = await measure();
  await verifyLayout(docked.sidebarVisible);
  assert.ok(docked.feed < initial.feed);
  await click("查看代码改动");
  await wait("!document.querySelector('.shell.has-code-review')");
  assert.deepEqual(await verifyLayout(true),initial);
  const shift = await js(`(() => {
    const feed = document.querySelector('#feed');
    const rail = document.querySelector('[data-rail-role=reviewer]');
    feed.style.scrollBehavior = 'auto';
    feed.scrollTop = 0;
    const before = rail.getBoundingClientRect().top;
    feed.scrollTop = 320;
    const delta = before - rail.getBoundingClientRect().top;
    return {scroll:feed.scrollTop,delta,height:rail.getBoundingClientRect().height};
  })()`);
  assert.ok(shift.scroll >= 300 && shift.height > 640, JSON.stringify(shift));
  assert.ok(Math.abs(shift.delta - shift.scroll) <= 1, JSON.stringify(shift));
  passed.push("body and composer share the pane center with sidebar expanded, collapsed and docked review; message groups move with long history");
  const groupedRoles = await js('["planner","executor","reviewer"].every(role=>!!document.querySelector("[data-rail-role="+role+"]"))');
  assert.equal(groupedRoles,true);
  const [width,height]=win.getSize();
  win.setSize(940,height);
  win.webContents.setZoomFactor(1.5);
  await wait("window.innerWidth<=700");
  const overlayBefore = await verifyLayout(true);
  await click("查看代码改动");
  await wait("!!document.querySelector('.shell.has-code-review')");
  assert.deepEqual(await verifyLayout(true),overlayBefore);
  await click("查看代码改动");
  await wait("!document.querySelector('.shell.has-code-review')");
  win.webContents.setZoomFactor(1.25);
  await js("document.querySelector('.agent-home').classList.replace('theme-light','theme-dark')");
  const narrow = await js('Array.from(document.querySelectorAll(".role-rail")).every(e=>e.clientWidth>0&&getComputedStyle(e,"::before").content==="none")');
  assert.equal(narrow,true);
  await js("document.querySelector('.agent-home').classList.replace('theme-dark','theme-light')");
  win.webContents.setZoomFactor(1);
  win.setSize(width,height);
  await js(selector(timeline+' > summary')+'.click()');
  assert.equal(await js(selector(timeline)+'.querySelectorAll("li").length'),8);
  const third = timeline + ' > ol > li:nth-child(3) article > details';
  await js(selector(third + ' > summary')+'.click()');
  const log = selector(third+' [aria-label="工具调用日志"]');
  await wait(log+'?.textContent.includes("实际日志 1 ")');
  assert.ok(await js(log+'.scrollHeight > '+log+'.clientHeight'));
  const initialLogLength = await js(log+'.textContent.length');
  await js(log+'.scrollTop=100');
  await click("加载更多输出");
  await wait(log+"?.textContent.length > "+initialLogLength);
  assert.equal(await js(log+'.scrollTop'),100);
  await click("到已加载末尾");
  assert.ok(await js(log+'.scrollTop > 100'));
  await js(selector(third+' [aria-label="审查这次调用"]')+'.click()');
  const expectEvidence = async action => {
    const card='[aria-label=工具动作详情][data-action-id="'+action.action_id+'"]';
    await wait("!!"+selector(card));
    if(action.error){
      await js(selector(card+" details.evidence-card-body")+".open=true");
      await wait(selector(card)+'?.textContent.includes('+JSON.stringify(action.error)+')');
    }
    assert.equal(await js("document.querySelector('.evidence-actions')?.getClientRects().length || 0"),0);
  };
  await expectEvidence(actions[2]);
  assert.deepEqual(await verifyLayout(true),initial);
  await wait("!!"+selector('[aria-label=调用与文件关系]'));
  assert.equal(await js("document.querySelector('.evidence-detail-card .evidence-status')?.dataset.state"),"failed");
  await click("查看本轮调用");
  await wait("!!"+selector('[data-evidence-action="'+actions[3].action_id+'"]'));
  await js(selector('[data-evidence-action="'+actions[3].action_id+'"]')+'.click()');
  await expectEvidence(actions[3]);
  await click("查看本轮调用");
  await wait("!!"+selector('[data-evidence-action="'+actions[2].action_id+'"]'));
  await js(selector('[data-evidence-action="'+actions[2].action_id+'"]')+'.click()');
  await expectEvidence(actions[2]);
  await click("查看本轮调用");
  await wait(selector(evidence)+"?.querySelectorAll('li').length===13");
  await click("返回单次调用");
  await expectEvidence(actions[2]);
  await click("查看本轮调用");
  await js(selector('[data-evidence-action="'+actions[6].action_id+'"]')+'.click()');
  await expectEvidence(actions[6]);
  await click("关闭证据审查");
  await js("Array.from(document.querySelectorAll('.conversation-timeline article summary')).find(row=>row.textContent.includes('inspect_plugin_tools')).click()");
  await js("Array.from(document.querySelectorAll('.conversation-timeline article summary')).find(row=>row.textContent.includes('inspect_plugin_tools')).querySelector('[aria-label=\"审查这次调用\"]').click()");
  await expectEvidence(inspect);
  await click("关闭证据审查");
  await js(selector('.conversation-timeline [data-citation="'+actions[1].action_id+'"]')+'.click()');
  await wait('!!document.querySelector(".citation-panel [role=alert]")');
  passed.push("retained tool output pages scroll independently; named round calls return to the selected single-action record");
  await js('document.querySelector(".citation-panel header button").click()');
  await js("document.querySelector('#railhint').click()");
  await wait(selector(progress)+"?.querySelectorAll('button').length===8");
  await js(selector(progress+' > summary')+'.click()');
  await js(selector(progress)+'.querySelectorAll("button")[4].click()');
  await expectEvidence(actions[4]);
  await click("查看本轮调用");
  await click("本轮摘要");
  const reviewSummary = '[aria-label=本轮工具摘要]';
  await wait(selector(reviewSummary)+'?.textContent.includes("安装 GitHub 插件")');
  assert.ok(await js(selector('[data-audit-role=reviewer] .evidence-status[data-state=failed]')+'?.textContent.includes("8 次失败")'));
  assert.ok(await js(selector('[data-audit-role=reviewer]')+'?.textContent.includes("未取得可核对的独立实测回执")'));
  assert.ok(await js(selector('[data-audit-role=reviewer]')+'?.textContent.includes("引用本轮记录")'));
  await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  fs.writeFileSync(path.join(out,"github-audit-summary.png"),(await win.webContents.capturePage()).toPNG());
  const reviewer = '[data-audit-role=reviewer]';
  await js(selector(reviewer+" .audit-references > summary")+".click()");
  await js(selector(reviewer+" .audit-references")+'.querySelectorAll("button")[7].click()');
  await expectEvidence(actions[7]);
  await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  fs.writeFileSync(path.join(out,"centered-evidence-card.png"),(await win.webContents.capturePage()).toPNG());
  await click("问 Agent");
  await js("(()=>{const e=document.querySelector('[aria-label=证据追问内容]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'请解释这次失败');e.dispatchEvent(new Event('input',{bubbles:true}));})()");
  await click("在对话中继续");
  await wait("document.querySelector('#agent-composer').value==='请解释这次失败'&&document.querySelector('[aria-label=只读证据追问]')?.getClientRects().length");
  assert.equal(await js("!!document.querySelector('.evidence-inspector')"),false);
  await click("发送");
  const threads=await js("window.workbench.request({path:'/api/v2/conversations/threads'})");
  const child=threads.body.threads.find(t=>t.readonlyEvidence);
  assert.ok(child);
  assert.equal(child.questionOf.conversationId,first.id);
  assert.equal(child.questionOf.actionId,actions[7].action_id);
  await wait("window.workbench.request({path:'/api/v2/conversations/threads/"+child.id+"/progress'}).then(r=>r.body.runtime.state==='completed')");
  await click("返回原始证据");
  await expectEvidence(actions[7]);
  await click("关闭证据审查");
  await js("Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.includes('首聊测试')).click()");
  await wait("!document.querySelector('[aria-label=只读证据追问]')");
  passed.push("single-action evidence retains identity; question opens a visible conversation, sends through the backend and returns to the exact original record");

  await js("document.querySelector('#railhint').click()");
  passed.push("three role groups and GitHub evidence summary present distinct installation, enablement and inspection results; eight failures retain exact evidence and do not count as independent checks");

  for(const [name,description] of [["fixture-a","A short plugin"],["fixture-b","A much longer description ".repeat(18)]]){
    const root = path.join(out,name);
    fs.mkdirSync(path.join(root,".codex-plugin"),{recursive:true});
    fs.mkdirSync(path.join(root,"skills",name),{recursive:true});
    fs.writeFileSync(path.join(root,".codex-plugin","plugin.json"),JSON.stringify({name,description,version:"1.0.0",skills:"./skills/"}));
    fs.writeFileSync(path.join(root,"skills",name,"SKILL.md"),"---\nname: "+name+"\ndescription: Fixture skill\n---\nFixture instructions");
    const preview = await request("/api/v2/plugins/preview",{path:root});
    assert.equal(preview.status,200,JSON.stringify(preview.body));
    const installed = await request("/api/v2/plugins/install",{path:root,fingerprint:preview.body.fingerprint});
    assert.equal(installed.status,200,JSON.stringify(installed.body));
  }
  await js("document.querySelector('.surface-navigation [aria-label=扩展]').click()");
  const rects = scope => 'Array.from(document.querySelectorAll('+JSON.stringify(scope)+')).map(e=>e.getBoundingClientRect().toJSON())';
  const verifyCards = async (scope,name) => {
    await wait(rects(scope)+'.length===2');
    const before = await js(rects(scope));
    assert.equal(before[0].height,before[1].height);
    assert.ok(before[0].height>0);
    await click(name);
    await wait("!!document.querySelector('.extension-details[open]')");
    assert.deepEqual(await js(rects(scope)),before);
    await click("关闭详情");
  };
  await verifyCards('[data-plugin-id]',"查看 fixture-b 详情");
  await js("document.querySelectorAll('[aria-label=扩展分类] button')[1].click()");
  await verifyCards('[aria-label=手动使用本机技能] .extension-card',"查看 fixture-skill-b 详情");
  await click("装了什么");
  let legacy;
  const deadline=Date.now()+15000;
  while(Date.now()<deadline){
    legacy=webContents.getAllWebContents().find(w=>w.getURL().includes("section=skills"));
    if(legacy&&await legacy.executeJavaScript("document.querySelectorAll('#splist .skcard').length===2").catch(()=>false))break;
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  assert.ok(legacy);
  const oldRects=rects("#splist .skcard");
  const before=await legacy.executeJavaScript(oldRects);
  assert.equal(before.length,2);
  assert.equal(before[0].height,before[1].height);
  assert.ok(before[0].height>0);
  await legacy.executeJavaScript("document.querySelector('[data-name=fixture-skill-b]').click()");
  assert.equal(await legacy.executeJavaScript("document.querySelector('#extensionDetail').open"),true);
  assert.deepEqual(await legacy.executeJavaScript(oldRects),before);
  await legacy.executeJavaScript("document.querySelector('#extensionDetail').close()");
  await click("返回对话");
  assert.equal(win.isVisible(),false);
  passed.push("two installed plugins and two local skills keep equal card heights and the same positions while their selected details are open, including native legacy skill management");
};
