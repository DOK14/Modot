// Hidden Electron presentation acceptance, with actual memory API rows and snapshots.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),crypto=require('node:crypto');
module.exports=async({win,js,wait,request,out,passed})=>{
 const read=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const cases=read(path.join(out,'memory-default-cases.json'));
 const [a,b]=cases.cases,route=t=>'/api/v2/conversations/threads/'+t.id;
 const get=async p=>(await js('window.workbench.request({path:'+JSON.stringify(p)+'})')).body;
 const post=async(p,body)=>{const r=await request(p,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const delay=ms=>new Promise(r=>setTimeout(r,ms));
 const paint=()=>js('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))');
 const select=async(label,value)=>{await js('(()=>{const e=document.querySelector('+JSON.stringify('[aria-label="'+label+'"]')+');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,"value").set.call(e,'+JSON.stringify(value)+');e.dispatchEvent(new Event("change",{bubbles:true}));})()');await paint();};
 const tab=async scope=>{await js('document.querySelector("#memory-tab-'+scope+'").click()');await wait('document.querySelector("#memory-tab-'+scope+'")?.getAttribute("aria-selected")==="true"');await paint();};
 const choose=async id=>{await wait('!!document.querySelector('+JSON.stringify('[data-memory-id="'+id+'"]')+')');await js('document.querySelector('+JSON.stringify('[data-memory-id="'+id+'"]')+').click()');await wait('!!document.querySelector(".memory-node-detail")');await paint();};
 const close=async()=>{await js('document.querySelector(".memory-node-detail>header button").click()');await paint();};
 const fold=async title=>{await js('(()=>{const e=Array.from(document.querySelectorAll(".memory-detail-sections>details")).find(e=>e.querySelector("summary").textContent==='+JSON.stringify(title)+');if(!e.open)e.querySelector("summary").click();})()');await paint();};
 const screenshot=async name=>{await paint();fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());};
 const report={cases:[],sizes:[],hidden:!win.isVisible()};
 // The earlier functional test intentionally revoked this source. Restore access only in this new owned profile.
 const scope=await get(route(a)+'/scope');
 for(const resource of scope.resources||[])await post('/api/v2/projects/'+a.projectId+'/resources/'+resource.id+'/permission',{permission:'read',write:false,execute:false,confirm:true});
 const current=await get(route(a)+'/memory');
 assert.ok(current.nodes.some(n=>n.id===cases.factId&&n.scope==='session'));
 assert.ok(current.nodes.some(n=>n.id===cases.projectId&&n.scope==='project'&&n.tree==='habits'));
 assert.ok(current.nodes.some(n=>n.id===cases.habitId&&n.scope==='habit'));
 await js('document.querySelector(\'button[aria-label="记忆"]\').click()');
 await wait('!!document.querySelector(\'[aria-label="记忆会话"]\')');
 await select('记忆会话',a.id);
 await wait('!!document.querySelector("#memory-tab-habit")');
 const originalBounds=win.getBounds(),originalMinimum=win.getMinimumSize();win.setMinimumSize(280,400);win.setBounds({width:1280,height:900});await delay(150);
 const startWrites=global.memoryScopeRequests.length;
 for(const [scope,id] of [['session',cases.factId],['project',cases.projectId],['habit',cases.habitId]]){
  await tab(scope);
  if(scope==='project')assert.ok((await js('document.querySelector(".memory-scope-heading p").textContent')).includes('默认会话采集与三级升格验收'));
  const expected=current.nodes.filter(n=>n.scope===scope).map(n=>n.id).sort();
  assert.deepEqual((await js('Array.from(document.querySelectorAll(".memory-node-list [data-memory-id]")).map(e=>e.dataset.memoryId)')).sort(),expected);
  assert.equal(await js('!!document.querySelector(".memory-node-detail")'),false);
  assert.equal(await js('document.querySelectorAll(".memory-node-list input").length'),0);
  await choose(id);
  if(scope!=='project')assert.equal(await js('document.querySelectorAll(".memory-detail-sections>details[open]").length'),0);
  const node=current.nodes.find(n=>n.id===id);
  assert.equal(await js('document.querySelector(".memory-node-detail>pre").textContent'),node.body);
  for(const title of ['来源与依据','权重与带入','升格与采纳记录','版本与维护'])await fold(title);
  const detailText=await js('document.querySelector(".memory-node-detail").textContent');
  for(const row of [...(node.sources||[]),...(node.evidence||[]),node.habitProposal||{},node.learning||{}]){
   for(const [key,value] of Object.entries(row)){
    if(value===undefined||value===null||['conversationId','projectId','at','created','resolvedAt','kind','state','status','scope','actor','counterexampleReview'].includes(key))continue;
    if(typeof value==='object'){
     const field=({resourceIds:'来源资料',sourceEvidence:'来源证据'})[key]||key;
     const entries=await js('Array.from(document.querySelectorAll(".memory-record>div")).filter(e=>e.querySelector("dt").textContent==='+JSON.stringify(field)+').map(e=>e.querySelector("dd").textContent)');
     assert.ok(entries.some(text=>{try{assert.deepEqual(JSON.parse(text),value);return true;}catch{return false;}}),'detail omitted structured '+key);
    }else assert.ok(detailText.includes(String(value)),'detail omitted '+key+'='+value);
   }
  }
  assert.ok(detailText.includes(String(node.weight)));
  if(scope!=='habit')assert.ok(detailText.includes('同内容由习惯提供'));
  if(scope==='project')await screenshot('memory-scope-detail-wide.png');
  await close();
 }
 report.cases.push('actual scope, not tree/category/title; same-title adoption chain; full source/evidence/weight/proposal/version details');
 await tab('session');await choose(cases.factId);await fold('版本与维护');
 const draft='UNSAVED_SCOPE_DRAFT_MUST_REMAIN';
 await js('(()=>{const e=document.querySelector(\'textarea[aria-label="记忆正文"]\');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value").set.call(e,'+JSON.stringify(draft)+');e.dispatchEvent(new Event("input",{bubbles:true}));})()');await paint();
 await close();await choose(cases.factId);
 assert.equal(await js('document.querySelector(\'textarea[aria-label="记忆正文"]\').value'),draft);
 await close();await tab('project');await tab('session');await choose(cases.factId);
 assert.equal(await js('document.querySelector(\'textarea[aria-label="记忆正文"]\').value'),draft);
 await select('记忆会话',b.id);await select('记忆会话',a.id);await wait('!!document.querySelector(".memory-node-detail")');
 assert.equal(await js('document.querySelector(\'textarea[aria-label="记忆正文"]\').value'),draft);
 await close();
 report.cases.push('unsaved edit and selected node survive close/reopen, scope and conversation switching');
 // All snapshot details must come from the recorded row, never current promotion/evidence.
 const historicals=[];
 for(const r of current.requests){const v=await get(route(a)+'/memory/snapshot?id='+r.id);if(v.nodes.length)historicals.push({request:r,...v});}
 const hist=historicals.find(v=>v.nodes.some(n=>n.id===cases.factId));
 assert.ok(hist,'actual session snapshot required');
 const hn=hist.nodes.find(n=>n.id===cases.factId);
 await js('document.querySelector(".memory-view-options>summary").click()');
 await select('记忆请求记录',hist.request.id);await tab(hn.scope||'unknown');await choose(hn.id);
 for(const title of ['来源与依据','权重与带入','升格与采纳记录','版本与维护'])await fold(title);
 assert.equal(await js('document.querySelectorAll(".memory-node-detail :is(input,textarea,select)").length'),0);
 assert.equal(await js('document.querySelector(\'[aria-label="记忆选择模式"]\').disabled'),true);
 const histText=await js('document.querySelector(".memory-node-detail").textContent');
 assert.ok(histText.includes('只读'));
 if(!hn.sources)assert.ok(histText.includes('该请求未记录来源'));
 if(!hn.habitProposal)assert.ok(histText.includes('该请求未记录升格或采纳记录'));
 if(!hn.evidence)assert.ok(histText.includes('该请求未记录使用与验证依据'));
 assert.equal(await js('Array.from(document.querySelectorAll(".memory-node-detail button")).some(b=>/保存|采纳|反例|恢复/.test(b.textContent))'),false);
 await screenshot('memory-scope-history-readonly.png');await close();
 // Copy an owned snapshot to verify unrecorded scope instead of guessing from tree or folder.
 const requestDir=path.join(out,'data/runs',a.id,'context-requests'),unknownId=crypto.randomUUID();
 const original=read(path.join(requestDir,hist.request.id+'.json'));original.id=unknownId;
 original.memory.nodes=original.memory.nodes.filter(n=>n.id===hn.id).map(n=>{const copy={...n};delete copy.scope;return copy;});
 fs.writeFileSync(path.join(requestDir,unknownId+'.json'),JSON.stringify(original,null,2));
 await select('记忆请求记录','');await wait('Array.from(document.querySelector(\'[aria-label="记忆请求记录"]\').options).some(o=>o.value==='+JSON.stringify(unknownId)+')',15000);
 await select('记忆请求记录',unknownId);await wait('!!document.querySelector("#memory-tab-unknown")');await tab('unknown');await choose(hn.id);
 assert.ok((await js('document.querySelector(".memory-detail-scope").textContent')).includes('未提供作用域'));
 await close();await select('记忆请求记录','');
 await wait('document.querySelector("#memory-tab-session")?.getAttribute("aria-selected")==="true"');
 const browsing=global.memoryScopeRequests.slice(startWrites);
 assert.equal(browsing.filter(r=>r.method!=='GET').length,0,JSON.stringify(browsing));
 report.cases.push('actual and missing-scope history readonly; absent metadata explicit; no current-state fallback; zero browsing writes');
 await js('document.querySelector(".memory-view-options").open=false');await tab('project');await screenshot('memory-scope-default.png');await tab('session');
 // Populate enough real session rows to cross a page, not a fake global count.
 for(let i=0;i<86;i++){
  const v=await get(route(a)+'/memory');
  await post(route(a)+'/memory',{expectedRevision:v.scopeRevisions.session,scope:'session',title:'位置验收 '+String(i).padStart(2,'0'),body:'固定展示记录 '+i+'\\n'.repeat(2)+'此条只用于分页及位置验收。',weight:10});
 }
 await select('记忆会话',b.id);await select('记忆会话',a.id);await tab('session');
 await wait('!!document.querySelector(\'nav[aria-label="记忆分页"]\')');
 await js('document.querySelector(".memory-tree-content").scrollTop=550');await delay(120);
 const position=await js('document.querySelector(".memory-tree-content").scrollTop');assert.ok(position>0);
 await tab('project');await tab('session');
 assert.ok(Math.abs((await js('document.querySelector(".memory-tree-content").scrollTop'))-position)<2,'scope scroll');
 await choose(cases.factId);
 for(const width of [1280,760,360,320]){
  win.setBounds({width,height:900});await delay(180);await paint();
  const layout=await js('(()=>{const page=document.querySelector(".memory-tree-page"),list=document.querySelector(".memory-tree-content"),detail=document.querySelector(".memory-node-detail");return {width:innerWidth,pageWidth:page.clientWidth,overflow:page.scrollWidth>page.clientWidth+2,detailOverflow:detail.scrollWidth>detail.clientWidth+2,listHidden:getComputedStyle(list).display==="none",detailWidth:detail.getBoundingClientRect().width};})()');
  assert.equal(layout.overflow,false,JSON.stringify(layout));assert.equal(layout.detailOverflow,false,JSON.stringify(layout));
  if(layout.pageWidth<=880){assert.equal(layout.listHidden,true);assert.ok(layout.detailWidth>layout.pageWidth-5,JSON.stringify(layout));}
  report.sizes.push(layout);
  if(width===360)await screenshot('memory-scope-detail-narrow.png');
 }
 await close();await delay(160);
 assert.ok(Math.abs((await js('document.querySelector(".memory-tree-content").scrollTop'))-position)<2,'narrow close scroll');
 win.setBounds({width:1280,height:900});await delay(180);
 await js('Array.from(document.querySelectorAll(\'[aria-label="记忆分页"] button\')).find(b=>b.textContent==="下一页").click()');
 await wait('document.querySelector(\'[aria-label="记忆分页"] span\')?.textContent.startsWith("81")');
 const secondPage=await get(route(a)+'/memory?offset=80');
 const emptyScope=['project','habit'].find(scope=>!secondPage.nodes.some(n=>n.scope===scope));
 if(!emptyScope){await js('Array.from(document.querySelectorAll(\'[aria-label="记忆分页"] button\')).find(b=>b.textContent==="上一页").click()');await wait('document.querySelector(\'[aria-label="记忆分页"] span\')?.textContent.startsWith("1–")');}
 await tab(emptyScope||'project');
 assert.ok((await js('document.querySelector(".memory-tree-content").textContent')).includes('本页没有此作用域'));
 assert.equal(await js('document.querySelector(".memory-tree-content").textContent.includes("当前没有可读取的项目记忆")'),false);
 if(!emptyScope){await js('Array.from(document.querySelectorAll(\'[aria-label="记忆分页"] button\')).find(b=>b.textContent==="下一页").click()');await wait('document.querySelector(\'[aria-label="记忆分页"] span\')?.textContent.startsWith("81")');}
 await tab('session');const page2=await js('Array.from(document.querySelectorAll(".memory-node-list [data-memory-id]")).map(e=>e.dataset.memoryId)');
 assert.ok(page2.length>0);
 await select('记忆会话',b.id);await select('记忆会话',a.id);
 await wait('document.querySelector(\'[aria-label="记忆分页"] span\')?.textContent.startsWith("81")');
 await wait('document.querySelectorAll(".memory-node-list [data-memory-id]").length>0');
 assert.deepEqual(await js('Array.from(document.querySelectorAll(".memory-node-list [data-memory-id]")).map(e=>e.dataset.memoryId)'),page2);
 await js('Array.from(document.querySelectorAll(\'[aria-label="记忆分页"] button\')).find(b=>b.textContent==="上一页").click()');await tab('session');
 await screenshot('memory-scope-list.png');
 report.cases.push('86 real rows, page-specific empty state, per-scope scroll, retained pagination, narrow detail replaces list, no horizontal overflow');
 // Preserve a stale edit after the existing backend version guard rejects it.
 const beforeEdit=await get(route(a)+'/memory'),editNode=beforeEdit.nodes.find(n=>n.title==='位置验收 00');assert.ok(editNode);
 await choose(editNode.id);await fold('版本与维护');
 await js('(()=>{const e=document.querySelector(\'textarea[aria-label="记忆正文"]\');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value").set.call(e,"UNSAVED_STALE_DRAFT");e.dispatchEvent(new Event("input",{bubbles:true}));})()');await paint();
 await post(route(a)+'/memory',{id:editNode.id,scope:'session',expectedRevision:editNode.storeRevision,expectedVersion:editNode.version,title:editNode.title,body:'EXTERNAL_CURRENT_VERSION'});
 await js('Array.from(document.querySelectorAll(".memory-node-detail button")).find(b=>b.textContent==="保存版本").click()');
 await wait('Array.from(document.querySelectorAll(".memory-message[role=alert]")).some(e=>e.textContent.includes("版本"))');
 assert.equal(await js('document.querySelector(\'textarea[aria-label="记忆正文"]\').value'),'UNSAVED_STALE_DRAFT');
 assert.equal((await get(route(a)+'/memory')).nodes.find(n=>n.id===editNode.id).body,'EXTERNAL_CURRENT_VERSION');
 await close();
 for(const theme of ['dark','light','dark']){
  await js('document.querySelector(\'button[aria-label="设置"]\').click()');
  await wait('!!document.querySelector("#tab-appearance")');await js('document.querySelector("#tab-appearance").click()');
  await select('主题',theme);await js('document.querySelector(".settings-page .tool-title button").click()');
  await wait('!document.querySelector(".settings-page")');await paint();
  assert.equal(await js('document.querySelector("[data-surface=memory] .management-page").dataset.theme'),theme);
  await screenshot('memory-scope-list-'+theme+'.png');
 }
 report.cases.push('CAS rejection preserves unsaved draft and external version; settings/theme roundtrip retains page state');
 await choose(cases.factId);await fold('版本与维护');
 for(const resource of scope.resources||[])await post('/api/v2/projects/'+a.projectId+'/resources/'+resource.id+'/permission',{permission:'none',write:false,execute:false,confirm:true});
 await select('记忆会话',b.id);await select('记忆会话',a.id);
 await wait('document.querySelector(".memory-node-detail>header small")?.textContent.includes("来源未授权")');
 assert.equal(await js('document.querySelectorAll(".memory-node-detail textarea").length'),0);
 assert.ok(!(await js('document.querySelector(".memory-node-detail").textContent')).includes(draft));
 assert.ok(!(await js('document.querySelector(".memory-node-detail").textContent')).includes('DEFAULT_SESSION_FACT_UPDATED'));
 report.cases.push('revoked source hides cached body and unsaved editor; restored view never bypasses source permission');
 win.setBounds(originalBounds);win.setMinimumSize(...originalMinimum);
 fs.writeFileSync(path.join(out,'memory-scope-audit.json'),JSON.stringify({...report,browsingRequests:browsing,conversationId:a.id},null,2));
 passed.push('scope display: correct scope and metadata, historical readonly + missing fields, no browsing writes, retained drafts/scroll/page, 1280/760/360/320 hidden Electron');
};
